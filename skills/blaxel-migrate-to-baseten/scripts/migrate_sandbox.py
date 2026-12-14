#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tarfile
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

BASETEN_API = os.environ.get("BASETEN_API_URL", "").strip().rstrip("/") or "https://api.baseten.co"
DEFAULT_VOLUME_SIZE = 1024
PART_SIZE = 4 * 1024 * 1024
READY_TIMEOUT_S = 300
IMAGE_TIMEOUT_S = 1800
SECRET_REF = "${"
FORBIDDEN_SANDBOX_ENVS = {"BASETEN_API_KEY"}
IGNORE_FILES = (".dockerignore", ".blaxelignore")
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


class PreApplyError(RuntimeError):
    pass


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

    def read_json(self, remote_path: str):
        encoded = urllib.parse.quote(remote_path.lstrip("/"), safe="/")
        url = f"{self.base_url}/filesystem//{encoded}"
        return request("GET", url, {**self.headers_fn(), "Accept": "application/json"}, timeout=120)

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
                for p, arcname in collect_build_files(directory):
                    z.write(p, arcname)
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


def _glob_to_regex(pattern: str) -> re.Pattern:
    out = ["^"]
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
                i += 1
            else:
                inner = pattern[i + 1 : j].replace("\\", "\\\\")
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append("$")
    try:
        return re.compile("".join(out))
    except re.error:
        return re.compile("^" + re.escape(pattern) + "$")


def load_ignore_rules(directory: Path) -> list[tuple[bool, bool, bool, re.Pattern]]:
    rules: list[tuple[bool, bool, bool, re.Pattern]] = []
    for fname in IGNORE_FILES:
        fpath = directory / fname
        if not fpath.is_file():
            continue
        is_docker = fname == ".dockerignore"
        for raw in fpath.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negated = line.startswith("!")
            if negated:
                line = line[1:].strip()
            if not line:
                continue
            dir_only = line.endswith("/")
            anchored = line.startswith("/")
            while line.startswith("./"):
                line = line[2:]
            line = line.strip("/")
            if not line:
                continue
            anchored = anchored or ("/" in line) or (is_docker and negated)
            rules.append((negated, anchored, dir_only, _glob_to_regex(line)))
    return rules


def is_ignored_build_path(rel: Path, rules: list[tuple[bool, bool, bool, re.Pattern]]) -> bool:
    posix = rel.as_posix()
    if posix == "Dockerfile":
        return False
    if any(part in IMAGE_SKIP or part.startswith(".env") for part in rel.parts):
        return True
    parts = rel.parts
    prefixes = ["/".join(parts[:k]) for k in range(1, len(parts) + 1)]
    dir_prefixes = prefixes[:-1]
    dir_parts = parts[:-1]
    ignored = False
    for negated, anchored, dir_only, regex in rules:
        if dir_only:
            matched = any(regex.match(p) for p in dir_prefixes) if anchored else any(regex.match(seg) for seg in dir_parts)
        elif anchored:
            matched = any(regex.match(p) for p in prefixes)
        else:
            matched = any(regex.match(seg) for seg in parts) or bool(regex.match(posix))
        if matched:
            ignored = not negated
    return ignored


def collect_build_files(directory: Path) -> list[tuple[Path, str]]:
    rules = load_ignore_rules(directory)
    files: list[tuple[Path, str]] = []
    for root, dirnames, filenames in os.walk(directory, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IMAGE_SKIP and not d.startswith(".env"))
        root_path = Path(root)
        for fname in sorted(filenames):
            p = root_path / fname
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(directory)
            if not is_ignored_build_path(rel, rules):
                files.append((p, rel.as_posix()))
    files.sort(key=lambda item: item[1])
    return files


def safe_label_value(value: str) -> str:
    raw = str(value)
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", raw).strip("-")
    if len(cleaned) <= 63 and cleaned == raw and cleaned:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    prefix = cleaned[:54].strip("-")
    return f"{prefix}-{digest}" if prefix else digest


def paths_overlap(a: str, b: str) -> bool:
    na = validate_copy_path(a)
    nb = validate_copy_path(b)
    return na == nb or na.startswith(nb + "/") or nb.startswith(na + "/")


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for idx, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ValueError(f"{path}:{idx}: expected KEY=VALUE")
        key, val = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{path}:{idx}: invalid env var name {key!r}")
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _normalize_image_ref(ref: str | None) -> str:
    if not ref:
        return ""
    s = ref.strip()
    if ":" not in s.rsplit("/", 1)[-1] and "@" not in s:
        s += ":latest"
    return s


def _images_compatible(want: str | None, existing: str | None) -> bool:
    if not want or not existing:
        return True
    w = _normalize_image_ref(want)
    e = _normalize_image_ref(existing)
    return w == e or e.endswith("/" + w) or w.endswith("/" + e)


def _normalize_volumes(vols: list | None) -> list[tuple[str, str, bool]]:
    out = []
    for v in vols or []:
        if not isinstance(v, dict):
            continue
        out.append((str(v.get("name") or ""), str(v.get("mount_path") or v.get("mountPath") or ""), bool(v.get("read_only", v.get("readOnly", False)))))
    return sorted(out)


def verify_sandbox_matches_plan(existing: dict, plan: dict) -> None:
    payload = plan["payload"]
    target_name = payload["name"]
    want_labels = payload.get("labels") or {}
    got_labels = existing.get("labels") or {}
    for key in ("migrated-from", "migrated-source-sandbox", "migrated-source-workspace"):
        expected = want_labels.get(key)
        if expected and got_labels.get(key) != expected:
            raise PreApplyError(
                f"Baseten sandbox {target_name!r} already exists with different provenance "
                f"({key}={got_labels.get(key)!r}, expected {expected!r}); pass --to <NEW_NAME>"
            )
    if payload.get("region") and existing.get("region") and existing.get("region") != payload["region"]:
        raise PreApplyError(
            f"Baseten sandbox {target_name!r} already exists in region {existing.get('region')!r} "
            f"(planned {payload['region']!r}); pass --to <NEW_NAME>"
        )
    if payload.get("memory") and existing.get("memory") and int(existing["memory"]) != int(payload["memory"]):
        raise PreApplyError(
            f"Baseten sandbox {target_name!r} already exists with memory {existing.get('memory')} MiB "
            f"(planned {payload['memory']} MiB); pass --to <NEW_NAME>"
        )
    if payload.get("cpu") and existing.get("cpu") and int(existing["cpu"]) != int(payload["cpu"]):
        raise PreApplyError(
            f"Baseten sandbox {target_name!r} already exists with cpu {existing.get('cpu')} "
            f"(planned {payload['cpu']}); pass --to <NEW_NAME>"
        )
    if not _images_compatible(payload.get("image"), existing.get("image")):
        raise PreApplyError(
            f"Baseten sandbox {target_name!r} already exists with image {existing.get('image')!r} "
            f"(planned {payload.get('image')!r}); pass --to <NEW_NAME>"
        )
    if _normalize_volumes(payload.get("volumes")) != _normalize_volumes(existing.get("volumes")):
        raise PreApplyError(
            f"Baseten sandbox {target_name!r} already exists with different volumes; pass --to <NEW_NAME>"
        )


def verify_existing_target(bt: Baseten, plan: dict) -> dict | None:
    target_name = plan["payload"]["name"]
    existing = bt.get(f"/v1/sandboxes/instances/{urllib.parse.quote(target_name)}")
    if not existing or str(existing.get("status", "")).upper() in ("TERMINATED", "DELETED"):
        return None
    verify_sandbox_matches_plan(existing, plan)
    return existing


def is_symlink_perm(raw_perm) -> bool:
    if raw_perm is None:
        return False
    s = str(raw_perm).strip()
    if s.startswith("l"):
        return True
    try:
        return bool(int(s, 8) & (1 << 27))
    except ValueError:
        return False


def parse_mode(raw_perm, default: int = 0o644) -> int:
    if raw_perm is None:
        return default
    s = str(raw_perm).strip()
    if not s:
        return default
    if len(s) >= 10 and s[0] in ("-", "d", "l"):
        bits = 0
        for idx, flag in ((1, 0o400), (2, 0o200), (3, 0o100), (4, 0o040), (5, 0o020), (6, 0o010), (7, 0o004), (8, 0o002), (9, 0o001)):
            if s[idx] != "-":
                bits |= flag
        return bits or default
    try:
        mode = int(s, 8) & 0o7777
        return mode or default
    except ValueError:
        return default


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


def build_plan(sb: dict, args, volume_sizes: dict | None = None, workspace: str | None = None) -> dict:
    runtime = preflight.dig(sb, "spec", "runtime", default={}) or {}
    name = preflight.dig(sb, "metadata", "name") or "sandbox"
    notes: list[str] = []
    errors: list[str] = []
    not_moved: list[str] = []
    image, build = args.image, None
    if not image and getattr(args, "build_image", None):
        build = {"dir": str(args.build_image), "name": getattr(args, "image_name", None) or image_name_for(runtime.get("image") or name)}
        image = f"{build['name']}:latest"
        notes.append(f"image: built on Baseten from {args.build_image} as {build['name']} at --apply")
    if not image:
        image, note = preflight.map_image(runtime.get("image") or "blaxel/base-image:latest")
        if not image:
            notes.append(note + "; or pass --image REF")
            not_moved.append(f"Image: {note}; or pass --image REF")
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
    local_overrides: dict[str, str] = {}
    env_file = getattr(args, "env_file", None)
    if env_file:
        try:
            file_vals = parse_env_file(Path(env_file))
            for k in sorted(set(file_vals) & FORBIDDEN_SANDBOX_ENVS):
                errors.append(f"--env-file cannot set reserved credential {k} inside a sandbox")
            for k, v in file_vals.items():
                if k not in FORBIDDEN_SANDBOX_ENVS:
                    local_overrides[k] = v
        except (OSError, ValueError) as e:
            errors.append(f"--env-file error: {e}")
    for k in getattr(args, "env_from_env", None) or []:
        if k in FORBIDDEN_SANDBOX_ENVS:
            errors.append(f"--env-from-env cannot pass reserved credential {k} inside a sandbox")
        elif not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            errors.append(f"--env-from-env invalid variable name {k!r}")
        elif k not in os.environ:
            errors.append(f"--env-from-env variable {k} is not set in the local environment")
        else:
            local_overrides[k] = os.environ[k]
    envs, unread, rejected_envs, seen_env_names = [], [], [], set()
    for e in runtime.get("envs") or []:
        if not isinstance(e, dict) or not e.get("name"):
            continue
        ename = str(e["name"])
        if ename in FORBIDDEN_SANDBOX_ENVS:
            rejected_envs.append(ename)
            msg = f"Reserved env var {ename}: rejected and never migrated into a Baseten sandbox (keep management credentials outside sandboxes)"
            not_moved.append(msg)
            notes.append(msg)
            continue
        seen_env_names.add(ename)
        if ename in local_overrides:
            envs.append({"name": ename, "value": local_overrides[ename], "secret": ename not in args.plain_env})
            continue
        value = e.get("value")
        if value is None or str(value).startswith(SECRET_REF) or value == "****":
            unread.append(ename)
            continue
        envs.append({"name": ename, "value": str(value), "secret": ename not in args.plain_env})
    for ename, val in local_overrides.items():
        if ename not in seen_env_names:
            envs.append({"name": ename, "value": val, "secret": ename not in args.plain_env})
    if envs:
        payload["envs"] = envs
    if unread:
        notes.append(
            "env values the Blaxel API does not return are read read-only from sandbox metadata/environ at --apply "
            f"(or supply via --env-file / --env-from-env): {', '.join(unread)}"
        )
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
    labels["migrated-source-sandbox"] = safe_label_value(name)
    if workspace:
        labels["migrated-source-workspace"] = safe_label_value(workspace)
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
    volume = None
    baseten_mount = None
    if args.baseten_volume:
        vname, sep, rest = args.baseten_volume.partition(":")
        mount, _, mode = rest.partition(":")
        if not sep or not vname or not mount or not mount.startswith("/") or ".." in mount.split("/") or mode not in ("", "ro", "rw"):
            errors.append(f"--baseten-volume must be NAME:/abs/mount[:ro] (got {args.baseten_volume!r})")
        else:
            norm_mount = "/" if not mount.strip("/") else validate_copy_path(mount)
            baseten_mount = norm_mount
            is_ro = mode == "ro"
            payload["volumes"] = [{"name": vname, "mount_path": norm_mount, "read_only": is_ro}]
            if is_ro:
                for cp in normalized_copies:
                    if norm_mount == "/" or paths_overlap(cp, norm_mount):
                        errors.append(
                            f"--copy {cp} overlaps read-only volume mount {norm_mount}; populate the volume "
                            "through a writable mount first, then attach it read-only to the final sandbox"
                        )
            source = next((v for v in blaxel_volumes if v.get("mountPath") == norm_mount), None)
            size_mb = (volume_sizes or {}).get(source.get("name")) if source else None
            volume = {"name": vname, "size": int(size_mb) if size_mb else DEFAULT_VOLUME_SIZE, "region": payload.get("region")}
            notes.append(
                f"Baseten volume {vname} at {norm_mount}: used if it exists, else created at --apply "
                f"({volume['size']} Mi{' like Blaxel volume ' + source.get('name') if size_mb else ''})"
            )
    for v in blaxel_volumes:
        mount = v.get("mountPath")
        if mount and mount not in normalized_copies:
            not_moved.append(
                f"Blaxel volume {v.get('name')} at {mount}: its files are not copied. Instead: add --copy {mount} "
                f"(and --baseten-volume NAME:{mount} to keep them on a Baseten volume)"
            )
        elif mount and baseten_mount != mount:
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
        "rejected_envs": rejected_envs,
        "build": build,
        "volume": volume,
        "copies": normalized_copies,
        "not_moved": not_moved,
    }


def masked_preview_headers(pv: dict) -> tuple[list[str], list[str]]:
    spec = pv.get("spec") or {}
    req_masked = sorted(
        k
        for k, v in (spec.get("requestHeaders") or {}).items()
        if isinstance(spec.get("requestHeaders"), dict) and (v == "****" or str(v).startswith(SECRET_REF))
    )
    resp_masked = sorted(
        k
        for k, v in (spec.get("responseHeaders") or {}).items()
        if isinstance(spec.get("responseHeaders"), dict) and (v == "****" or str(v).startswith(SECRET_REF))
    )
    return req_masked, resp_masked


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
    for pv in previews:
        pname = str(preflight.dig(pv, "metadata", "name", default=""))
        req_masked, resp_masked = masked_preview_headers(pv)
        if req_masked:
            out.append(
                f"Preview masked request headers ({pname}: {', '.join(req_masked)}): Blaxel masks these header values, "
                "so this preview is skipped even with --previews to avoid recreating it without auth. Recreate it "
                "manually on Baseten with replacement header values"
            )
        if resp_masked:
            out.append(
                f"Preview masked response headers ({pname}: {', '.join(resp_masked)}): Blaxel masks these header values, "
                "so they cannot be carried over automatically"
            )
    private = [str(preflight.dig(p, "metadata", "name")) for p in previews if not (p.get("spec") or {}).get("public")]
    if private:
        out.append(
            f"Preview tokens ({', '.join(private)}): Blaxel preview tokens do not carry over. After the move, "
            "create one per private preview on Baseten (POST /v1/sandboxes/instances/NAME/previews/PREVIEW/tokens) "
            "and hand it out instead"
        )
    if plan.get("read_inside") and not src:
        out.append(
            f"Masked env vars ({', '.join(plan['read_inside'])}): source sandbox has no runtime URL, so values cannot "
            "be read automatically. Supply them via --env-file PATH or --env-from-env NAME, or pass --allow-missing-envs"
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
            out.append(f"Running processes ({preflight.name_list(running)}): not started on Baseten without --restart-processes")
    return out


def redacted(payload: dict) -> dict:
    out = json.loads(json.dumps(payload))
    for e in out.get("envs", []):
        e["value"] = "****" if e.get("secret") else e["value"]
    return out


def output_of(proc: dict) -> str:
    return (proc or {}).get("stdout") or (proc or {}).get("logs") or ""


def _parse_proc_environ(raw: str) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for entry in raw.split("\x00"):
        if "=" in entry:
            k, v = entry.split("=", 1)
            if k:
                env_map[k] = v
    return env_map


def read_envs(src: Runtime, names: list[str], plain: list[str]) -> tuple[list[dict], list[str]]:
    valid_names = [n for n in names if n not in FORBIDDEN_SANDBOX_ENVS and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n)]
    env_map: dict[str, str] = {}
    if valid_names:
        try:
            meta_doc = src.read_json("/bl/metadata")
        except Exception:
            meta_doc = None
        if isinstance(meta_doc, dict) and isinstance(meta_doc.get("content"), str) and meta_doc["content"]:
            try:
                parsed = json.loads(meta_doc["content"])
                if isinstance(parsed, dict) and isinstance(parsed.get("environment"), dict):
                    for k, v in parsed["environment"].items():
                        env_map[str(k)] = str(v)
            except ValueError:
                pass
        for proc_path in ("/proc/self/environ", "/proc/1/environ"):
            if all(n in env_map for n in valid_names):
                break
            try:
                doc = src.read_json(proc_path)
            except Exception:
                doc = None
            if isinstance(doc, dict) and isinstance(doc.get("content"), str) and doc["content"]:
                for k, v in _parse_proc_environ(doc["content"]).items():
                    env_map.setdefault(k, v)
    found, missing = [], []
    for name in names:
        if name in FORBIDDEN_SANDBOX_ENVS or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            missing.append(name)
            continue
        if name in env_map:
            found.append({"name": name, "value": env_map[name], "secret": name not in plain})
        else:
            missing.append(name)
    return found, missing


def copy_path(src: Runtime, dst: Runtime, path: str, tmpdir: str) -> dict:
    clean = validate_copy_path(path)
    slug = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]
    local_tgz = Path(tmpdir) / f"mig-{slug}.tgz"
    q_clean = shlex.quote(clean)
    src_files = 0
    skipped_symlinks: list[str] = []
    is_dir = True
    root_doc = src.read_json(clean)
    if not isinstance(root_doc, dict):
        raise RuntimeError(f"cannot inspect {clean} on Blaxel")
    with tarfile.open(local_tgz, "w:gz") as tf:
        if "files" in root_doc or "subdirectories" in root_doc:
            queue = [(clean, root_doc)]
            visited = {clean}
            idx = 0
            while queue:
                cur_path, doc = queue.pop(0)
                dinfo = tarfile.TarInfo(name=cur_path.lstrip("/"))
                dinfo.type = tarfile.DIRTYPE
                dinfo.mode = 0o755
                tf.addfile(dinfo)
                for fentry in doc.get("files") or []:
                    raw_fpath = str(fentry.get("path") or "")
                    fpath = raw_fpath if raw_fpath.startswith("/") else f"{cur_path.rstrip('/')}/{fentry.get('name', '')}"
                    fpath = validate_copy_path(fpath)
                    tmp_item = Path(tmpdir) / f"item-{slug}-{idx}"
                    idx += 1
                    try:
                        try:
                            src.download(fpath, tmp_item)
                        except HTTPError as e:
                            if is_symlink_perm(fentry.get("permissions")) and e.status in (400, 422):
                                skipped_symlinks.append(fpath)
                                continue
                            raise
                        tinfo = tf.gettarinfo(str(tmp_item), arcname=fpath.lstrip("/"))
                        tinfo.mode = parse_mode(fentry.get("permissions"), 0o644)
                        with tmp_item.open("rb") as fh:
                            tf.addfile(tinfo, fh)
                        src_files += 1
                    finally:
                        tmp_item.unlink(missing_ok=True)
                for sub in doc.get("subdirectories") or []:
                    raw_spath = str(sub.get("path") or "")
                    spath = raw_spath if raw_spath.startswith("/") else f"{cur_path.rstrip('/')}/{sub.get('name', '')}"
                    spath = validate_copy_path(spath)
                    if spath in visited:
                        continue
                    visited.add(spath)
                    sub_doc = src.read_json(spath)
                    if isinstance(sub_doc, dict) and ("files" in sub_doc or "subdirectories" in sub_doc):
                        queue.append((spath, sub_doc))
        else:
            is_dir = False
            tmp_item = Path(tmpdir) / f"item-{slug}-0"
            try:
                src.download(clean, tmp_item)
                tinfo = tf.gettarinfo(str(tmp_item), arcname=clean.lstrip("/"))
                tinfo.mode = parse_mode(root_doc.get("permissions"), 0o644)
                with tmp_item.open("rb") as fh:
                    tf.addfile(tinfo, fh)
                src_files = 1
            finally:
                tmp_item.unlink(missing_ok=True)
    hasher = hashlib.sha256()
    with local_tgz.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            hasher.update(chunk)
    local_sha = hasher.hexdigest()
    dst_tmp = None
    try:
        mk = dst.exec("umask 077 && mktemp -d /tmp/blaxel-migrate-XXXXXX", timeout_s=30)
        if mk.get("exitCode") not in (0, None):
            raise RuntimeError(f"failed to allocate temp dir on Baseten: {output_of(mk)[-400:]}")
        mk_lines = [l.strip() for l in output_of(mk).splitlines() if l.strip()]
        candidate = mk_lines[-1] if mk_lines else ""
        if not re.fullmatch(r"/tmp/blaxel-migrate-[A-Za-z0-9._-]+", candidate):
            raise RuntimeError(f"unexpected temp dir path from Baseten: {candidate!r}")
        dst_tmp = candidate
        dst_tgz = f"{dst_tmp}/archive.tgz"
        q_dst_tgz = shlex.quote(dst_tgz)
        dst.upload(dst_tgz, local_tgz)
        if is_dir:
            unpack_cmd = (
                f"sha256sum {q_dst_tgz} && mkdir -p {q_clean} && tar -xzf {q_dst_tgz} -C / && "
                f"find {q_clean} -type f | wc -l"
            )
        else:
            parent_dir = str(Path(clean).parent)
            unpack_cmd = (
                f"sha256sum {q_dst_tgz} && mkdir -p {shlex.quote(parent_dir)} && tar -xzf {q_dst_tgz} -C / && "
                f"test -f {q_clean} && echo 1"
            )
        unpacked = dst.exec(unpack_cmd, timeout_s=600)
        if unpacked.get("exitCode") not in (0, None):
            raise RuntimeError(f"unpack {clean} failed on Baseten: {output_of(unpacked)[-400:]}")
        ulines = [l.strip() for l in output_of(unpacked).splitlines() if l.strip()]
        if len(ulines) < 2:
            raise RuntimeError(f"unexpected unpack output for {clean}: {ulines!r}")
        dst_sha = ulines[0].split()[0]
        dst_files = int(ulines[-1])
        if dst_sha != local_sha:
            raise RuntimeError(f"SHA-256 mismatch on Baseten for {clean}: expected={local_sha} got={dst_sha}")
        if dst_files < src_files:
            raise RuntimeError(f"file count mismatch for {clean}: Blaxel={src_files} Baseten={dst_files}")
        info = {"path": clean, "sha256": local_sha, "bytes": local_tgz.stat().st_size, "files_blaxel": src_files, "files_baseten": dst_files}
        if skipped_symlinks:
            info["skipped_symlinks"] = skipped_symlinks
        return info
    finally:
        if dst_tmp:
            try:
                dst.exec(f"rm -rf {shlex.quote(dst_tmp)}", timeout_s=30)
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
        req_masked, resp_masked = masked_preview_headers(pv)
        if req_masked:
            created.append(
                {
                    "name": baseten_name(pname),
                    "source_name": pname,
                    "port": int(port),
                    "public": bool(spec.get("public", False)),
                    "skipped": True,
                    "masked_request_headers": req_masked,
                    "reason": "requestHeaders contain masked values that cannot be copied automatically",
                }
            )
            continue
        body: dict = {
            "name": baseten_name(pname),
            "port": int(port),
            "public": bool(spec.get("public", False)),
            "create_if_not_exists": True,
        }
        if isinstance(spec.get("responseHeaders"), dict) and spec["responseHeaders"]:
            clean_resp = {k: v for k, v in spec["responseHeaders"].items() if v != "****" and not str(v).startswith(SECRET_REF)}
            if clean_resp:
                body["response_headers"] = clean_resp
        if isinstance(spec.get("requestHeaders"), dict) and spec["requestHeaders"]:
            body["request_headers"] = dict(spec["requestHeaders"])
        res = bt.create_preview(dst_name, body)
        entry = {"name": res.get("name", body["name"]), "port": int(port), "public": body["public"], "url": res.get("url")}
        if resp_masked:
            entry["dropped_masked_response_headers"] = resp_masked
        created.append(entry)
    return created


def restart_running_processes(src: Runtime, dst: Runtime) -> list[dict]:
    started = []
    dir_exists: dict[str, bool] = {}
    running_dst = {q.get("name") for q in dst.processes() if str(q.get("status", "")).lower() == "running" and q.get("name")}
    for p in src.processes():
        if str(p.get("status", "")).lower() != "running":
            continue
        cmd = p.get("command")
        if not cmd:
            continue
        keep_alive = bool(p.get("keepAlive", True))
        body: dict = {"command": cmd, "keepAlive": keep_alive}
        raw_timeout = p.get("timeout")
        if raw_timeout is not None:
            tval = int(raw_timeout)
            body["timeout"] = tval if tval >= 0 else 0
        else:
            body["timeout"] = 0
        if p.get("name"):
            body["name"] = p["name"]
            if p["name"] in running_dst:
                started.append({"name": p["name"], "command": cmd, "already_running": True})
                continue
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
        if ("0.0.0.0" in cmd or "localhost" in cmd or "127.0.0.1" in cmd) and "HOST" not in cmd:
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
    ap.add_argument("--env-file", help="Local KEY=VALUE file supplying env/secret values (avoids reading masked values from Blaxel)")
    ap.add_argument("--env-from-env", action="append", default=[], help="Local environment variable name to supply to the target sandbox (repeatable)")
    ap.add_argument("--allow-missing-envs", action="store_true", help="Proceed with --apply even if masked Blaxel env values cannot be resolved")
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

    plan = build_plan(sb, args, volume_sizes, workspace=ws)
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
        verify_existing_target(bt, plan)
        if plan["read_inside"]:
            if src:
                found_envs, missing_envs = read_envs(src, plan["read_inside"], args.plain_env)
            else:
                found_envs, missing_envs = [], list(plan["read_inside"])
            if found_envs:
                plan["payload"].setdefault("envs", []).extend(found_envs)
            if missing_envs:
                if not args.allow_missing_envs:
                    reason = " (source sandbox has no runtime URL)" if not src else ""
                    raise PreApplyError(
                        f"could not resolve masked source env var(s) {', '.join(missing_envs)}{reason}; "
                        "supply them via --env-file PATH or --env-from-env NAME, or pass --allow-missing-envs to omit them"
                    )
                result["unread_envs"] = missing_envs
        if plan["build"]:
            img_ref = bt.push_image(plan["build"]["name"], Path(plan["build"]["dir"]))
            plan["payload"]["image"] = img_ref
            result["image_built"] = img_ref
        if plan["volume"]:
            vol_obj, created = bt.ensure_volume(plan["volume"]["name"], plan["volume"]["size"], plan["volume"]["region"])
            result["volume"] = {"name": plan["volume"]["name"], "created": created, "size_mi": plan["volume"]["size"], "status": vol_obj.get("status")}
        created_sb = bt.create(plan["payload"])
        if created_sb.get("labels"):
            verify_sandbox_matches_plan(created_sb, plan)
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
    except PreApplyError as e:
        sys.stderr.write(f"error: {e}\n")
        return 2
    except Exception as e:
        sys.stderr.write(f"error: {e}\nRun the same command again to resume idempotently.\n")
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Created Baseten sandbox {result['sandbox']['name']} ({result['sandbox']['url']})")
        if result.get("unread_envs"):
            print(f"\nWARNING: omitted unresolved source env vars (--allow-missing-envs): {', '.join(result['unread_envs'])}")
        skipped_previews = [p for p in result.get("previews") or [] if p.get("skipped")]
        if skipped_previews:
            print("\nSkipped previews (masked request headers; recreate manually with replacement values):")
            for sp in skipped_previews:
                print(f"- {sp['name']} (port {sp['port']}): {', '.join(sp.get('masked_request_headers') or [])}")
        if not_moved:
            print("\nNot carried over:")
            for item in not_moved:
                print(f"- {item}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
