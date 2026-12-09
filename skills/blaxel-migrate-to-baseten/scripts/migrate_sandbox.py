#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import preflight

BASETEN_API = "https://api.baseten.co"
DEFAULT_VOLUME_SIZE = 1024
PART_SIZE = 4 * 1024 * 1024
READY_TIMEOUT_S = 300
IMAGE_TIMEOUT_S = 1800
SECRET_REF = "${"
POLICY_TYPES = {
    "ttl-max-age": "TTL_MAX_AGE",
    "ttl_max_age": "TTL_MAX_AGE",
    "ttl-idle": "TTL_IDLE",
    "ttl_idle": "TTL_IDLE",
    "date": "DATE",
}
IMAGE_SKIP = {
    ".git",
    ".blaxel",
    ".baseten",
    ".docker",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    ".next",
}


class HTTPError(RuntimeError):
    def __init__(self, status: int, body: str, url: str):
        self.status = status
        self.body = body
        self.url = url.split("?", 1)[0]
        super().__init__(f"HTTP {status} for {self.url}: {body[:400]}")


def request(method: str, url: str, headers: dict, body=None, content_type: str | None = None, timeout: int = 120):
    hdrs = dict(headers)
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            if content_type:
                hdrs["Content-Type"] = content_type
        else:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = content_type or "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type", "")
            if not raw:
                return None
            if "json" in ct or raw[:1] in (b"{", b"["):
                return json.loads(raw.decode("utf-8", errors="replace"))
            return raw
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise HTTPError(e.code, err_body, url) from e


def multipart_body(field: str, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    return head + content + f"\r\n--{boundary}--\r\n".encode("utf-8"), f"multipart/form-data; boundary={boundary}"


class Runtime:
    def __init__(self, base_url: str, headers_fn):
        self.base_url = base_url.rstrip("/")
        self.headers_fn = headers_fn

    def exec(self, command: str, timeout_s: int = 120, env: dict | None = None, name: str | None = None) -> dict:
        body: dict = {"command": command, "waitForCompletion": True, "timeout": timeout_s}
        if env:
            body["env"] = env
        if name:
            body["name"] = name
        return request("POST", f"{self.base_url}/process", self.headers_fn(), body, timeout=max(timeout_s + 30, 120))

    def start(self, body: dict) -> dict:
        return request("POST", f"{self.base_url}/process", self.headers_fn(), body, timeout=120)

    def processes(self) -> list:
        res = request("GET", f"{self.base_url}/process", self.headers_fn(), timeout=60)
        return res if isinstance(res, list) else []

    def download(self, remote_path: str, dest: Path) -> None:
        encoded = urllib.parse.quote(remote_path.lstrip("/"), safe="/")
        url = f"{self.base_url}/filesystem//{encoded}?download=true"
        req = urllib.request.Request(url, headers={**self.headers_fn(), "Accept": "application/octet-stream"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as out:
                while chunk := r.read(1 << 20):
                    out.write(chunk)
        except urllib.error.HTTPError as e:
            raise HTTPError(e.code, e.read().decode("utf-8", errors="replace"), url) from e

    def upload(self, remote_path: str, src: Path) -> None:
        encoded = urllib.parse.quote(remote_path.lstrip("/"), safe="/")
        size = src.stat().st_size
        if size <= PART_SIZE:
            body, ctype = multipart_body("file", Path(remote_path).name, src.read_bytes())
            url = f"{self.base_url}/filesystem//{encoded}"
            request("PUT", url, self.headers_fn(), body, content_type=ctype, timeout=600)
            return
        init = request(
            "POST",
            f"{self.base_url}/filesystem-multipart/initiate//{encoded}",
            self.headers_fn(),
            {"permissions": "0600"},
            timeout=120,
        )
        upload_id = init["uploadId"]
        parts = []
        try:
            with src.open("rb") as fh:
                part_num = 1
                while chunk := fh.read(PART_SIZE):
                    body, ctype = multipart_body("file", f"part-{part_num}", chunk)
                    res = request(
                        "PUT",
                        f"{self.base_url}/filesystem-multipart/{urllib.parse.quote(upload_id)}/part?partNumber={part_num}",
                        self.headers_fn(),
                        body,
                        content_type=ctype,
                        timeout=600,
                    )
                    parts.append({"partNumber": res.get("partNumber", part_num), "etag": res["etag"]})
                    part_num += 1
            request(
                "POST",
                f"{self.base_url}/filesystem-multipart/{urllib.parse.quote(upload_id)}/complete",
                self.headers_fn(),
                {"parts": parts},
                timeout=300,
            )
        except Exception:
            try:
                request("DELETE", f"{self.base_url}/filesystem-multipart/{urllib.parse.quote(upload_id)}/abort", self.headers_fn(), timeout=60)
            except Exception:
                pass
            raise


class Baseten:
    def __init__(self, api_key: str, team: str | None = None):
        self.api_key = api_key
        self.team = team
        self._token: str | None = None
        self._exp: float = 0.0

    def token(self) -> str:
        if self._token and time.time() < self._exp - 120:
            return self._token
        res = request(
            "POST",
            f"{BASETEN_API}/v1/token",
            {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"},
            {"scopes": ["sandboxes"]},
            timeout=60,
        )
        self._token = res["token"]
        self._exp = time.time() + 3600
        return self._token

    def headers(self) -> dict:
        h = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
        if self.team:
            h["X-Team-Id"] = self.team
        return h

    def get(self, path: str):
        try:
            return request("GET", f"{BASETEN_API}{path}", self.headers())
        except HTTPError as e:
            if e.status == 404:
                return None
            raise

    def create(self, payload: dict) -> dict:
        try:
            sb = request("POST", f"{BASETEN_API}/v1/sandboxes/instances", self.headers(), payload, timeout=READY_TIMEOUT_S)
        except HTTPError as e:
            if e.status == 400 and "team" in e.body.lower() and not self.team:
                raise RuntimeError(f"{e} (hint: pass --team <TEAM_ID>; run 'baseten org team list' to find it)") from e
            raise
        deadline = time.time() + READY_TIMEOUT_S
        while not (sb.get("url") and sb.get("status") == "DEPLOYED"):
            if sb.get("status") in ("FAILED", "TERMINATED"):
                raise RuntimeError(f"Baseten sandbox {sb.get('name')} is {sb.get('status')}; see baseten sandbox describe --name {sb.get('name')}")
            if time.time() > deadline:
                raise RuntimeError(f"Baseten sandbox {sb.get('name')} not ready after {READY_TIMEOUT_S}s ({sb.get('status')})")
            time.sleep(1)
            sb = request("GET", f"{BASETEN_API}/v1/sandboxes/instances/{urllib.parse.quote(sb['name'])}", self.headers())
        return sb

    def create_preview(self, sandbox: str, body: dict) -> dict:
        return request("POST", f"{BASETEN_API}/v1/sandboxes/instances/{urllib.parse.quote(sandbox)}/previews", self.headers(), body)

    def ensure_volume(self, name: str, size: int, region: str | None) -> tuple:
        path = f"/v1/sandboxes/volumes/{urllib.parse.quote(name)}"
        vol, created = self.get(path), False
        if vol is None:
            body = {"name": name, "size": size, "labels": {"migrated-from": "blaxel"}}
            if region:
                body["region"] = region
            vol, created = request("POST", f"{BASETEN_API}/v1/sandboxes/volumes", self.headers(), body), True
        deadline = time.time() + READY_TIMEOUT_S
        while str(vol.get("status", "")).upper() in ("DEPLOYING", "PENDING", "CREATING", "PROVISIONING"):
            if time.time() > deadline:
                raise RuntimeError(f"Baseten volume {name} not ready after {READY_TIMEOUT_S}s ({vol.get('status')})")
            time.sleep(2)
            vol = self.get(path) or vol
        if str(vol.get("status", "")).upper() == "FAILED":
            raise RuntimeError(f"Baseten volume {name} failed; see baseten sandbox volume describe --name {name}")
        return vol, created

    def push_image(self, name: str, directory: Path) -> str:
        if not (directory / "Dockerfile").is_file():
            raise RuntimeError(f"{directory} has no Dockerfile")
        path = f"/v1/sandboxes/images/{urllib.parse.quote(name)}"
        before = (self.get(path) or {}).get("tag_count", 0)
        with tempfile.TemporaryDirectory(prefix="blaxel-migrate-image-") as tmp:
            archive = Path(tmp) / "source.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
                for p in sorted(directory.rglob("*")):
                    rel = p.relative_to(directory)
                    if p.is_file() and not p.is_symlink() and not any(part in IMAGE_SKIP or part.startswith(".env") for part in rel.parts):
                        z.write(p, rel.as_posix())
            r = request("POST", f"{BASETEN_API}/v1/sandboxes/images", self.headers(), {"name": name})
            request("PUT", r["upload_url"], dict(r.get("upload_headers") or {}), archive.read_bytes(), content_type="application/zip", timeout=1800)
        pushed, building = time.time(), False
        while True:
            img = self.get(path) or {}
            status = str(img.get("status", "")).upper()
            if status == "BUILT" and img.get("tag_count", 0) > before:
                return r.get("image") or f"{name}:latest"
            building = building or status not in ("BUILT", "FAILED", "")
            if status == "FAILED" and (building or time.time() - pushed > 60):
                raise RuntimeError(f"Baseten image {name} failed to build; see baseten sandbox image logs --name {name}")
            if time.time() - pushed > IMAGE_TIMEOUT_S:
                raise RuntimeError(f"Baseten image {name} not built after {IMAGE_TIMEOUT_S}s ({status})")
            time.sleep(5)


def baseten_name(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:49].strip("-")
    return cleaned or "migrated-sandbox"


def image_name_for(ref: str) -> str:
    return baseten_name(ref.rsplit("/", 1)[-1].split(":", 1)[0].split("@", 1)[0]) or "migrated-image"


def validate_copy_path(path: str) -> str:
    if not path or not path.startswith("/"):
        raise ValueError(f"--copy path must be absolute (got {path!r})")
    parts = [p for p in path.split("/") if p]
    if not parts:
        raise ValueError("--copy path cannot be '/'")
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"--copy path cannot contain '.' or '..' segments (got {path!r})")
    return "/" + "/".join(parts)


def validate_cpu_memory(cpu: int | None, memory: int | None) -> str | None:
    if cpu is None:
        return None
    if cpu < 1 or cpu > 32:
        return f"cpu must be an integer between 1 and 32 (got {cpu})"
    if memory is not None:
        low, high = cpu * 1024, cpu * 8192
        if memory < low or memory > high:
            return f"for {cpu} vCPU, memory must be between {low} and {high} MiB (got {memory} MiB)"
    return None


def map_lifecycle(sb: dict) -> tuple[list[dict], list[str]]:
    runtime = preflight.dig(sb, "spec", "runtime", default={}) or {}
    policies, notes = [], []
    for p in preflight.dig(sb, "spec", "lifecycle", "expirationPolicies", default=[]) or []:
        t = POLICY_TYPES.get(str(p.get("type", "")).lower())
        if t and p.get("value"):
            policies.append({"type": t, "value": str(p["value"]), "action": "DELETE"})
        else:
            notes.append(f"expiration policy {p} not mapped")
    if runtime.get("ttl") and not any(p["type"] == "TTL_MAX_AGE" for p in policies):
        policies.append({"type": "TTL_MAX_AGE", "value": str(runtime["ttl"]), "action": "DELETE"})
    if runtime.get("expires") and not any(p["type"] == "DATE" for p in policies):
        policies.append({"type": "DATE", "value": str(runtime["expires"]), "action": "DELETE"})
    return policies, notes


def build_plan(sb: dict, args, volume_sizes: dict | None = None) -> dict:
    runtime = preflight.dig(sb, "spec", "runtime", default={}) or {}
    name = preflight.dig(sb, "metadata", "name") or "sandbox"
    notes: list[str] = []
    errors: list[str] = []
    image, build = args.image, None
    if not image and getattr(args, "build_image", None):
        build = {"dir": str(args.build_image), "name": getattr(args, "image_name", None) or image_name_for(runtime.get("image") or name)}
        image = f"{build['name']}:latest"
        notes.append(f"image: built on Baseten from {args.build_image} as {build['name']} at --apply")
    if not image:
        image, note = preflight.map_image(runtime.get("image") or "blaxel/base-image:latest")
        if not image:
            notes.append(note + "; or pass --image REF")
    target_name = args.to or baseten_name(name)
    if args.to and not preflight.valid_baseten_name(args.to):
        errors.append(f"--to name '{args.to}' must be 1-49 chars matching ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    payload: dict = {"name": target_name, "image": image, "create_if_not_exists": True}
    memory_val = getattr(args, "memory", None) or (int(runtime["memory"]) if runtime.get("memory") else None)
    if memory_val:
        payload["memory"] = int(memory_val)
    if args.cpu is not None:
        payload["cpu"] = int(args.cpu)
        cpu_err = validate_cpu_memory(int(args.cpu), payload.get("memory"))
        if cpu_err:
            errors.append(cpu_err)
    region = args.region or preflight.dig(sb, "spec", "region")
    if region in preflight.BASETEN_REGIONS:
        payload["region"] = region
    elif region and region != "auto":
        notes.append(f"region {region} is not on Baseten; Baseten picks one (pass --region)")
    ext_id = preflight.dig(sb, "metadata", "externalId")
    if ext_id and re.fullmatch(r"[A-Za-z0-9-]{1,64}", str(ext_id)):
        payload["external_id"] = str(ext_id)
    envs, unread = [], []
    for e in runtime.get("envs") or []:
        if not isinstance(e, dict) or not e.get("name"):
            continue
        value = e.get("value")
        if value is None or str(value).startswith(SECRET_REF) or value == "****":
            unread.append(e["name"])
            continue
        envs.append({"name": e["name"], "value": str(value), "secret": e["name"] not in args.plain_env})
    if envs:
        payload["envs"] = envs
    if unread:
        notes.append(f"env values the Blaxel API does not return are read inside the sandbox at --apply: {', '.join(unread)}")
    ports = [
        {"name": p.get("name") or f"p{p.get('target')}", "target": int(p["target"]), "protocol": str(p.get("protocol") or "HTTP").upper()}
        for p in runtime.get("ports") or []
        if p.get("target") and int(p["target"]) not in (80, 8080) and p.get("name") != "sandbox-api"
    ]
    if ports:
        payload["ports"] = ports
    labels = {
        k: str(v)
        for k, v in (preflight.dig(sb, "metadata", "labels", default={}) or {}).items()
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", str(k))
    }
    labels["migrated-from"] = "blaxel"
    payload["labels"] = labels
    policies, pnotes = map_lifecycle(sb)
    notes += pnotes
    for flag, ptype in ((args.max_age, "TTL_MAX_AGE"), (args.idle_ttl, "TTL_IDLE"), (args.expires_at, "DATE")):
        if flag:
            policies = [p for p in policies if p["type"] != ptype] + [{"type": ptype, "value": flag, "action": "DELETE"}]
    if policies:
        payload["lifecycle"] = {"expiration_policies": policies}
    else:
        notes.append("no expiration policy: Baseten deletes the sandbox 7 days after creation (pass --max-age or --expires-at)")
    if runtime.get("diskPercent"):
        payload["filesystem"] = {"max_memory_usage": f"{int(runtime['diskPercent'])}%"}
    normalized_copies = []
    for raw_cp in args.copy or []:
        try:
            normalized_copies.append(validate_copy_path(raw_cp))
        except ValueError as e:
            errors.append(str(e))
    blaxel_volumes = [v for v in preflight.dig(sb, "spec", "volumes", default=[]) or [] if str(v.get("type", "")).lower() != "ephemeral"]
    volume, not_moved = None, []
    if args.baseten_volume:
        vname, sep, rest = args.baseten_volume.partition(":")
        mount, _, mode = rest.partition(":")
        if not sep or not vname or not mount or not mount.startswith("/") or ".." in mount.split("/"):
            errors.append(f"--baseten-volume must be NAME:/abs/mount[:ro] (got {args.baseten_volume!r})")
        else:
            payload["volumes"] = [{"name": vname, "mount_path": mount, "read_only": mode == "ro"}]
            source = next((v for v in blaxel_volumes if v.get("mountPath") == mount), None)
            size_mb = (volume_sizes or {}).get(source.get("name")) if source else None
            volume = {"name": vname, "size": int(size_mb) if size_mb else DEFAULT_VOLUME_SIZE, "region": payload.get("region")}
            notes.append(
                f"Baseten volume {vname} at {mount}: used if it exists, else created at --apply "
                f"({volume['size']} Mi{' like Blaxel volume ' + source.get('name') if size_mb else ''})"
            )
    for v in blaxel_volumes:
        mount = v.get("mountPath")
        if mount and mount not in normalized_copies:
            not_moved.append(
                f"Blaxel volume {v.get('name')} at {mount}: its files are not copied. Instead: add --copy {mount} "
                f"(and --baseten-volume NAME:{mount} to keep them on a Baseten volume)"
            )
        elif mount and not (args.baseten_volume and args.baseten_volume.split(":")[1:2] == [mount]):
            notes.append(
                f"Blaxel volume {v.get('name')} at {mount} is copied into the sandbox's own disk, which goes away with it: "
                f"add --baseten-volume NAME:{mount} to keep it on a Baseten volume"
            )
    if len(blaxel_volumes) > 1:
        not_moved.append(
            f"Multiple volumes ({len(blaxel_volumes)} attached on Blaxel): Baseten allows at most 1 volume per sandbox. "
            "Instead: consolidate data onto one volume, copy extra mounts into the sandbox filesystem (--copy), or use private-preview Drives / object storage"
        )
    return {
        "source": name,
        "payload": payload,
        "notes": notes,
        "errors": errors,
        "read_inside": unread,
        "build": build,
        "volume": volume,
        "copies": normalized_copies,
        "not_moved": not_moved,
    }


def not_carried_over(findings: dict, plan: dict, args, api, src) -> list[str]:
    out = []
    for f in preflight.sorted_findings(findings):
        if f.feature.status in ("missing", "out-of-scope", "preview"):
            details = "; ".join(h.detail for h in f.hits[:3])
            if f.feature.status == "preview":
                kind = "private preview on Baseten"
            elif f.feature.status == "out-of-scope":
                kind = "outside Baseten Sandboxes scope"
            else:
                kind = "no Baseten equivalent"
            out.append(f"{f.feature.name} ({details}): {kind}. Instead: {f.feature.action}")
    if not args.copy:
        out.append(
            "Files: no --copy given, so nothing in the sandbox's filesystem moves. Pass --copy PATH for each "
            "directory to bring (the image's own files come with the image)"
        )
    out += plan.get("not_moved", [])
    previews = [
        p
        for p in preflight.as_list(api.get(f"/sandboxes/{urllib.parse.quote(args.sandbox)}/previews", optional=True))
        if not str(preflight.dig(p, "metadata", "name", default="")).startswith("session-")
    ]
    if previews and not args.previews:
        names = ", ".join(str(preflight.dig(p, "metadata", "name")) for p in previews)
        out.append(f"Previews ({names}): not recreated without --previews")
    private = [str(preflight.dig(p, "metadata", "name")) for p in previews if not (p.get("spec") or {}).get("public")]
    if private:
        out.append(
            f"Preview tokens ({', '.join(private)}): Blaxel preview tokens do not carry over. After the move, "
            "create one per private preview on Baseten (POST /v1/sandboxes/instances/NAME/previews/PREVIEW/tokens) "
            "and hand it out instead"
        )
    if src and not args.restart_processes:
        try:
            running = [
                p.get("name") or p.get("command")
                for p in src.processes()
                if str(p.get("status", "")).lower() == "running"
            ]
        except (RuntimeError, OSError):
            running = []
        if running:
            out.append(f"Running processes ({', '.join(map(str, running[:5]))}): not started on Baseten without --restart-processes")
    return out


def redacted(payload: dict) -> dict:
    out = json.loads(json.dumps(payload))
    for e in out.get("envs", []):
        e["value"] = "****" if e.get("secret") else e["value"]
    return out


def output_of(proc: dict) -> str:
    return (proc or {}).get("stdout") or (proc or {}).get("logs") or ""


def read_envs(src: Runtime, names: list[str], plain: list[str]) -> tuple[list[dict], list[str]]:
    found, missing = [], []
    for name in names:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            missing.append(name)
            continue
        r = src.exec(f"printenv {shlex.quote(name)}")
        if r.get("exitCode") == 0:
            value = output_of(r)
            found.append({"name": name, "value": value[:-1] if value.endswith("\n") else value, "secret": name not in plain})
        else:
            missing.append(name)
    return found, missing


def copy_path(src: Runtime, dst: Runtime, path: str, tmpdir: str) -> dict:
    clean = validate_copy_path(path)
    rel = clean.lstrip("/")
    slug = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]
    remote_tgz = f"/tmp/mig-{slug}.tgz"
    local_tgz = Path(tmpdir) / f"mig-{slug}.tgz"
    q_clean = shlex.quote(clean)
    q_rel = shlex.quote(rel)
    q_tgz = shlex.quote(remote_tgz)
    try:
        pack_cmd = f"tar -czf {q_tgz} -C / {q_rel} && sha256sum {q_tgz} && find {q_clean} -type f | wc -l"
        packed = src.exec(pack_cmd, timeout_s=600)
        if packed.get("exitCode") not in (0, None):
            raise RuntimeError(f"pack {clean} failed on Blaxel: {output_of(packed)[-400:]}")
        lines = [l.strip() for l in output_of(packed).splitlines() if l.strip()]
        if len(lines) < 2:
            raise RuntimeError(f"unexpected pack output for {clean}: {lines!r}")
        src_sha = lines[-2].split()[0]
        src_files = int(lines[-1])
        src.download(remote_tgz, local_tgz)
        hasher = hashlib.sha256()
        with local_tgz.open("rb") as fh:
            while chunk := fh.read(1 << 20):
                hasher.update(chunk)
        local_sha = hasher.hexdigest()
        if local_sha != src_sha:
            raise RuntimeError(f"SHA-256 mismatch downloading {clean}: Blaxel={src_sha} local={local_sha}")
        dst.upload(remote_tgz, local_tgz)
        unpack_cmd = (
            f"sha256sum {q_tgz} && mkdir -p {q_clean} && tar -xzf {q_tgz} -C / && "
            f"find {q_clean} -type f | wc -l"
        )
        unpacked = dst.exec(unpack_cmd, timeout_s=600)
        if unpacked.get("exitCode") not in (0, None):
            raise RuntimeError(f"unpack {clean} failed on Baseten: {output_of(unpacked)[-400:]}")
        ulines = [l.strip() for l in output_of(unpacked).splitlines() if l.strip()]
        if len(ulines) < 2:
            raise RuntimeError(f"unexpected unpack output for {clean}: {ulines!r}")
        dst_sha = ulines[0].split()[0]
        dst_files = int(ulines[-1])
        if dst_sha != src_sha:
            raise RuntimeError(f"SHA-256 mismatch on Baseten for {clean}: expected={src_sha} got={dst_sha}")
        if dst_files < src_files:
            raise RuntimeError(f"file count mismatch for {clean}: Blaxel={src_files} Baseten={dst_files}")
        return {"path": clean, "sha256": src_sha, "bytes": local_tgz.stat().st_size, "files_blaxel": src_files, "files_baseten": dst_files}
    finally:
        for rt in (src, dst):
            try:
                rt.exec(f"rm -f {q_tgz}", timeout_s=30)
            except Exception:
                pass


def recreate_previews(api, bt: Baseten, src_name: str, dst_name: str) -> list[dict]:
    created = []
    previews = api.get(f"/sandboxes/{urllib.parse.quote(src_name)}/previews", optional=True) or []
    for pv in previews if isinstance(previews, list) else []:
        pname = str(preflight.dig(pv, "metadata", "name", default=""))
        if not pname or pname.startswith("session-"):
            continue
        spec = pv.get("spec") or {}
        port = spec.get("port")
        if not port:
            continue
        body: dict = {
            "name": baseten_name(pname),
            "port": int(port),
            "public": bool(spec.get("public", False)),
            "create_if_not_exists": True,
        }
        if isinstance(spec.get("responseHeaders"), dict) and spec["responseHeaders"]:
            body["response_headers"] = spec["responseHeaders"]
        if isinstance(spec.get("requestHeaders"), dict) and spec["requestHeaders"]:
            clean_req = {k: v for k, v in spec["requestHeaders"].items() if v != "****"}
            if clean_req:
                body["request_headers"] = clean_req
        res = bt.create_preview(dst_name, body)
        created.append({"name": res.get("name", body["name"]), "port": int(port), "public": body["public"], "url": res.get("url")})
    return created


def restart_running_processes(src: Runtime, dst: Runtime) -> list[dict]:
    started = []
    dir_exists: dict[str, bool] = {}
    for p in src.processes():
        if str(p.get("status", "")).lower() != "running":
            continue
        cmd = p.get("command")
        if not cmd:
            continue
        body: dict = {"command": cmd, "keepAlive": bool(p.get("keepAlive", True))}
        if p.get("name"):
            body["name"] = p["name"]
        wd = p.get("workingDir")
        dropped_wd = None
        if wd:
            if wd not in dir_exists:
                chk = dst.exec(f"test -d {shlex.quote(wd)}", timeout_s=30)
                dir_exists[wd] = chk.get("exitCode") == 0
            if dir_exists[wd]:
                body["workingDir"] = wd
            else:
                dropped_wd = wd
        res = dst.start(body)
        entry = {"name": res.get("name") or p.get("name"), "command": cmd, "pid": res.get("pid")}
        if dropped_wd:
            entry["note"] = f"source workingDir {dropped_wd} does not exist on Baseten; used sandbox default"
        if "0.0.0.0" in cmd or "localhost" in cmd or "127.0.0.1" in cmd:
            entry["warning"] = "command binds to 0.0.0.0 or localhost; verify preview reachability and prefer $HOST"
        started.append(entry)
    return started


def render_plan(findings: dict, plan: dict, not_moved: list[str]) -> str:
    lines = [preflight.summary_line(findings), ""]
    if not_moved:
        lines.append("Not carried over to Baseten by this run:")
        for item in not_moved:
            lines.append(f"- {item}")
        lines.append("")
    table = preflight.render_table(findings)
    if table:
        lines.append(table)
        lines.append("")
    for err in plan.get("errors") or []:
        lines.append(f"error: {err}")
    for note in plan.get("notes") or []:
        lines.append(f"note: {note}")
    lines.append("")
    lines.append("Baseten sandbox create payload (secrets masked):")
    lines.append(json.dumps(redacted(plan["payload"]), indent=2))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Plan or apply a live sandbox migration from Blaxel to Baseten Sandboxes (read-only on Blaxel)."
    )
    ap.add_argument("sandbox", help="Source Blaxel sandbox name")
    ap.add_argument("--to", help="Target Baseten sandbox name (default: sanitized source name)")
    ap.add_argument("--team", help="Baseten team ID (required if you belong to multiple teams)")
    ap.add_argument("--workspace", help="Blaxel workspace name (overrides BL_WORKSPACE)")
    ap.add_argument("--image", help="Override target Baseten image reference")
    ap.add_argument("--build-image", help="Local Dockerfile directory to build as a Baseten custom image at --apply")
    ap.add_argument("--image-name", help="Custom Baseten image name when using --build-image")
    ap.add_argument("--memory", type=int, help="Override memory in MiB")
    ap.add_argument("--cpu", type=int, help="Set custom vCPU count (1-32, 1024-8192 MiB/vCPU)")
    ap.add_argument("--region", help="Override target Baseten region")
    ap.add_argument("--plain-env", action="append", default=[], help="Env var name to store as non-secret on Baseten (repeatable)")
    ap.add_argument("--max-age", help="Set TTL_MAX_AGE expiration (e.g. 24h, 7d)")
    ap.add_argument("--idle-ttl", help="Set TTL_IDLE expiration (e.g. 30m, 2h)")
    ap.add_argument("--expires-at", help="Set DATE expiration (RFC 3339 timestamp)")
    ap.add_argument("--baseten-volume", help="Mount or create a Baseten volume: NAME:/abs/mount[:ro]")
    ap.add_argument("--copy", action="append", default=[], help="Absolute directory path to copy and verify via SHA-256 (repeatable)")
    ap.add_argument("--previews", action="store_true", help="Recreate non-session previews on Baseten")
    ap.add_argument("--restart-processes", action="store_true", help="Restart running processes on Baseten")
    ap.add_argument("--apply", action="store_true", help="Create resources on Baseten (default is dry-run plan)")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    args = ap.parse_args(argv)

    try:
        ws, bl_key = preflight.resolve_blaxel_auth(args.workspace)
        api = preflight.BlaxelAPI(ws, bl_key)
        findings: dict = {}
        sb = preflight.inspect_sandbox(api, args.sandbox, findings)
        preflight.inspect_leftovers(api, findings, (args.sandbox,))
    except RuntimeError as e:
        sys.stderr.write(f"error: {e}\n")
        return 2

    bl_headers = lambda: {"Authorization": f"Bearer {bl_key}", "X-Blaxel-Workspace": ws, "Accept": "application/json"}
    src_url = preflight.dig(sb, "metadata", "url")
    src = Runtime(src_url, bl_headers) if src_url else None

    volume_sizes = {}
    for v in preflight.dig(sb, "spec", "volumes", default=[]) or []:
        vname = v.get("name")
        if vname:
            vobj = api.get(f"/volumes/{urllib.parse.quote(vname)}", optional=True)
            if isinstance(vobj, dict) and preflight.dig(vobj, "spec", "size"):
                volume_sizes[vname] = int(preflight.dig(vobj, "spec", "size"))

    plan = build_plan(sb, args, volume_sizes)
    not_moved = not_carried_over(findings, plan, args, api, src)

    if not args.apply:
        if args.json:
            print(
                json.dumps(
                    {
                        "applied": False,
                        "source": plan["source"],
                        "plan": redacted(plan["payload"]),
                        "notes": plan["notes"],
                        "errors": plan["errors"],
                        "not_moved": not_moved,
                        "preflight": preflight.to_json(findings, {"workspace": ws}),
                    },
                    indent=2,
                )
            )
        else:
            print(render_plan(findings, plan, not_moved))
        return 0

    if plan["errors"]:
        sys.stderr.write("error: " + "; ".join(plan["errors"]) + "\n")
        return 2
    if not plan["payload"].get("image"):
        sys.stderr.write(
            "error: source image has no built-in Baseten mapping; pass --build-image DIR or --image REF\n"
        )
        return 2

    bt_key = os.environ.get("BASETEN_API_KEY", "").strip()
    if not bt_key:
        sys.stderr.write("error: BASETEN_API_KEY is not set\n")
        return 2
    bt = Baseten(bt_key, args.team)

    result: dict = {
        "applied": False,
        "source": plan["source"],
        "not_moved": not_moved,
    }
    try:
        if plan["build"]:
            img_ref = bt.push_image(plan["build"]["name"], Path(plan["build"]["dir"]))
            plan["payload"]["image"] = img_ref
            result["image_built"] = img_ref
        if plan["volume"]:
            vol_obj, created = bt.ensure_volume(plan["volume"]["name"], plan["volume"]["size"], plan["volume"]["region"])
            result["volume"] = {"name": plan["volume"]["name"], "created": created, "size_mi": plan["volume"]["size"], "status": vol_obj.get("status")}
        if plan["read_inside"] and src:
            found_envs, missing_envs = read_envs(src, plan["read_inside"], args.plain_env)
            if found_envs:
                plan["payload"].setdefault("envs", []).extend(found_envs)
            if missing_envs:
                result["unread_envs"] = missing_envs
        created_sb = bt.create(plan["payload"])
        dst_name = created_sb["name"]
        dst_url = created_sb["url"]
        result["sandbox"] = {"name": dst_name, "url": dst_url, "status": created_sb.get("status")}
        dst = Runtime(dst_url, bt.headers)
        if plan["copies"]:
            if not src:
                raise RuntimeError("source Blaxel sandbox has no runtime URL for --copy")
            copied = []
            with tempfile.TemporaryDirectory(prefix="blaxel-migrate-copy-") as tmpdir:
                for p in plan["copies"]:
                    copied.append(copy_path(src, dst, p, tmpdir))
            result["copied"] = copied
        if args.previews:
            result["previews"] = recreate_previews(api, bt, args.sandbox, dst_name)
        if args.restart_processes and src:
            result["processes"] = restart_running_processes(src, dst)
        result["applied"] = True
        result["plan"] = redacted(plan["payload"])
    except Exception as e:
        sys.stderr.write(f"error: {e}\nRun the same command again to resume idempotently.\n")
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Created Baseten sandbox {result['sandbox']['name']} ({result['sandbox']['url']})")
        if not_moved:
            print("\nNot carried over:")
            for item in not_moved:
                print(f"- {item}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
