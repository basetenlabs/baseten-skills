#!/usr/bin/env python3
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request

SKILL = Path(__file__).resolve().parents[2] / "skills" / "blaxel-migrate-to-baseten"
sys.path.insert(0, str(SKILL / "scripts"))
import migrate_sandbox as ms
import preflight


def stub_snapshots(fake: str, script: str, argv: list) -> None:
    real_get = preflight.BlaxelAPI.get

    def get(self, path, *a, **k):
        if path.startswith("/sandboxes/") and path.endswith("/snapshots"):
            return [
                {
                    "name": fake.partition("@")[0],
                    "id": "snap_stub",
                    "status": "READY",
                    "source": {"kind": "sandbox", "name": path.split("/")[2]},
                }
            ]
        if path == "/snapshots":
            name, _, source = fake.partition("@")
            return [{"name": name, "id": "snap_stub", "status": "READY", "source": {"kind": "sandbox", "name": source}}]
        return real_get(self, path, *a, **k)

    preflight.BlaxelAPI.get = get
    sys.argv = [script, *argv]
    runpy.run_path(str(SKILL / "scripts" / script), run_name="__main__")


def extract_login_credentials(login_ws: str, fallback_token: str) -> dict[str, str]:
    creds = {"access_token": fallback_token, "expires_in": "3600"}
    cfg_path = Path.home() / ".blaxel" / "config.yaml"
    if not cfg_path.is_file():
        return creds
    in_ws = False
    in_creds = False
    for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("- name:"):
            in_ws = stripped.split(":", 1)[1].strip().strip("\"'") == login_ws
            in_creds = False
            continue
        if not in_ws:
            continue
        if stripped == "credentials:":
            in_creds = True
            continue
        if in_creds:
            if not raw_line.startswith(("    ", "\t")):
                in_creds = False
                continue
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                k, v = k.strip(), v.strip().strip("\"'")
                if k in ("access_token", "refresh_token", "device_code", "expires_in") and v:
                    creds[k] = v
    creds["access_token"] = fallback_token
    return creds


def create_throwaway_workspace(login_ws: str, prefix: str) -> tuple[str, str, Path]:
    p = subprocess.run(["bl", "token", "-w", login_ws], capture_output=True, text=True, timeout=20)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(f"bl token -w {login_ws} failed: {p.stderr}")
    token = p.stdout.strip().splitlines()[-1].strip()
    ws_name = f"{prefix}-{secrets.token_hex(3)}".lower()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    ms.request("POST", "https://api.blaxel.ai/v0/workspaces", headers, {"name": ws_name, "displayName": ws_name}, timeout=60)
    ws_headers = {**headers, "X-Blaxel-Workspace": ws_name}
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            ms.request("GET", "https://api.blaxel.ai/v0/sandboxes", ws_headers, timeout=20)
            break
        except ms.HTTPError as e:
            if e.status not in (401, 403, 404, 503):
                raise
            time.sleep(2)
    time.sleep(5)
    creds = extract_login_credentials(login_ws, token)
    tmp_home = Path(tempfile.mkdtemp(prefix=f"blhome-{ws_name}-"))
    bl_dir = tmp_home / ".blaxel"
    bl_dir.mkdir(parents=True, exist_ok=True)
    cred_lines = "\n".join(f"      {k}: {v}" for k, v in creds.items())
    cfg = (
        f"context:\n  workspace: {ws_name}\n"
        f"workspaces:\n  - name: {ws_name}\n"
        f"    credentials:\n{cred_lines}\n"
    )
    (bl_dir / "config.yaml").write_text(cfg)
    (bl_dir / "config.yaml").chmod(0o600)
    return ws_name, token, tmp_home


def delete_throwaway_workspace(ws_name: str, token: str) -> str:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        ms.request("DELETE", f"https://api.blaxel.ai/v0/workspaces/{ws_name}", headers, timeout=60)
    except Exception as e:
        return f"delete error: {e}"
    for _ in range(10):
        try:
            ms.request("GET", f"https://api.blaxel.ai/v0/workspaces/{ws_name}", headers, timeout=30)
            time.sleep(2)
        except ms.HTTPError as e:
            if e.status in (403, 404):
                return f"deleted (verified HTTP {e.status})"
    return "delete requested"


if len(sys.argv) > 1 and sys.argv[1] == "--stub-snapshots":
    stub_snapshots(sys.argv[2], sys.argv[3], sys.argv[4:])
    sys.exit(0)

ap = argparse.ArgumentParser(
    description="Live end-to-end scenario matrix for blaxel-migrate-to-baseten on throwaway Blaxel workspaces and Baseten Sandboxes."
)
ap.add_argument("scenario", help="Scenario ID: S01..S17")
ap.add_argument("out", help="Output directory")
ap.add_argument("--login-workspace", help="Logged-in Blaxel workspace used only to read existing user OAuth token for creating a fresh throwaway workspace")
ap.add_argument("--team", help="Baseten team ID")
ap.add_argument("--baseten-key-file", help="Optional file containing BASETEN_API_KEY")
ap.add_argument("--python", default=sys.executable, help="Python executable with blaxel and baseten installed (S10)")
ap.add_argument("--node-dir", help="Directory whose node_modules has @blaxel/core, @basetenlabs/sandbox, and tsx (S11)")
ap.add_argument("--node", default=shutil.which("node"), help="Node binary for S11")
ap.add_argument("--go-repo", help="Optional path to baseten-go repo for S16 Go compile verification")
ARGS = ap.parse_args()

SCEN = ARGS.scenario.upper()
OUT = Path(ARGS.out).resolve() / SCEN
if OUT.exists():
    shutil.rmtree(OUT)
OUT.mkdir(parents=True)

BASETEN_KEY = Path(ARGS.baseten_key_file).read_text().strip() if ARGS.baseten_key_file else os.environ.get("BASETEN_API_KEY", "").strip()
if not BASETEN_KEY:
    sys.exit("pass --baseten-key-file or set BASETEN_API_KEY")
os.environ["BASETEN_API_KEY"] = BASETEN_KEY

NEEDS_BLAXEL_WS = SCEN in {"S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09", "S10", "S11", "S14"}
BROKERING = False
TMP_HOME: Path | None = None
API = "https://api.blaxel.ai/v0"
KEY = os.environ.get("BL_API_KEY") or os.environ.get("BL_TOKEN") or ""
WS = os.environ.get("BL_WORKSPACE") or ""

if NEEDS_BLAXEL_WS and not (KEY and WS):
    if not ARGS.login_workspace:
        sys.exit("set BL_WORKSPACE + BL_API_KEY/BL_TOKEN or pass --login-workspace to create a throwaway workspace")
    WS, KEY, TMP_HOME = create_throwaway_workspace(ARGS.login_workspace, f"mig-{SCEN.lower()}")
    BROKERING = True
    os.environ["BL_WORKSPACE"] = WS
    os.environ["BL_TOKEN"] = KEY
    os.environ.pop("BL_API_KEY", None)

H = {"Authorization": f"Bearer {KEY}", "X-Blaxel-Workspace": WS, "Accept": "application/json"}
BT = ms.BASETEN_API
bt = ms.Baseten(BASETEN_KEY, ARGS.team)
PY = sys.executable
TAG = secrets.token_hex(3)
REGION = "us-pdx-1"
TEAM_ARGS = ["--team", ARGS.team] if ARGS.team else []

transcript, timings, checks, quotes = [], {}, {}, {}
made = {"blaxel": [], "sandboxes": [], "volumes": [], "images": []}
result: dict = {"scenario": SCEN, "workspace": WS or None, "tag": TAG}
STUB: list[str] = []


def say(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    transcript.append(line)


def base_env(extra: dict | None = None) -> dict:
    env = {**os.environ}
    if TMP_HOME is not None:
        env["HOME"] = str(TMP_HOME)
    if extra:
        env.update(extra)
    return env


def run(cmd, label: str, env=None, cwd=None, timeout: int = 1800):
    say("$ " + " ".join(str(c) for c in cmd))
    t = time.time()
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, env=env or base_env(), cwd=cwd, timeout=timeout)
    timings[label] = round(time.time() - t, 2)
    transcript.append(p.stdout.rstrip())
    if p.stderr.strip():
        transcript.append("[stderr] " + p.stderr.strip()[-3000:])
    transcript.append(f"(exit {p.returncode}, {timings[label]}s)")
    (OUT / f"{label}.txt").write_text(
        p.stdout + (f"\n[stderr]\n{p.stderr}" if p.stderr.strip() else "") + f"\n(exit {p.returncode})\n"
    )
    return p


def settle(fn, label: str, timeout: int = 120):
    deadline = time.time() + timeout
    while True:
        try:
            return fn()
        except ms.HTTPError as e:
            if e.status not in (401, 403, 404, 409, 503) or time.time() > deadline:
                raise
            say(f"{label}: HTTP {e.status}, retrying")
            time.sleep(3)


def bl(method: str, path: str, body=None, timeout: int = 120):
    return settle(lambda: ms.request(method, f"{API}{path}", H, body), f"{method} {path}", timeout)


def skill_cmd(script: str) -> list:
    if STUB:
        return [PY, Path(__file__).resolve(), "--stub-snapshots", STUB[0], script]
    return [PY, SKILL / "scripts" / script]


def settle_runtime(name: str, need: int = 3, limit: int = 180) -> None:
    sb = bl("GET", f"/sandboxes/{name}")
    rt = ms.Runtime(sb["metadata"]["url"], lambda: dict(H))
    t, ok, denied = time.time(), 0, 0
    while ok < need and time.time() - t < limit:
        try:
            rt.exec("true", timeout_s=30)
            ok += 1
        except ms.HTTPError as e:
            if e.status != 403:
                raise
            ok, denied = 0, denied + 1
        time.sleep(2)
    if denied:
        say(f"Blaxel runtime denied {denied} calls to {name} before ready ({round(time.time() - t)}s)")


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks[name] = {"ok": bool(ok), "detail": detail}
    say(f"check {name}: {'PASS' if ok else 'FAIL'} {detail}".rstrip())
    return bool(ok)


def wait_deployed(name: str, t0: float, limit: int = 600) -> dict:
    while True:
        sb = bl("GET", f"/sandboxes/{name}")
        if sb.get("status") == "DEPLOYED":
            return sb
        if sb.get("status") == "FAILED" or time.time() - t0 > limit:
            raise RuntimeError(f"Blaxel sandbox {name} {sb.get('status')}")
        time.sleep(2)


def make_sandbox(name: str, runtime=None, spec=None, labels=None, policies=None):
    runtime = {"image": "blaxel/base-image:latest", "memory": 2048, **(runtime or {})}
    body = {
        "metadata": {"name": name, "labels": {"scenario": SCEN.lower(), **(labels or {})}},
        "spec": {
            "region": REGION,
            "runtime": runtime,
            "lifecycle": {"expirationPolicies": policies or [{"type": "ttl-max-age", "value": "1h", "action": "delete"}]},
            **(spec or {}),
        },
    }
    t = time.time()
    bl("POST", "/sandboxes", body)
    made["blaxel"].append(("sandboxes", name))
    sb = wait_deployed(name, t)
    say(f"Blaxel sandbox {name} DEPLOYED in {round(time.time() - t, 1)}s")
    return sb, ms.Runtime(sb["metadata"]["url"], lambda: dict(H))


def sh(rt: ms.Runtime, cmd: str, label: str | None = None) -> str:
    r = settle(lambda: rt.exec(cmd, timeout_s=120), label or cmd[:40])
    out = ms.output_of(r)
    if r.get("exitCode") not in (0, None):
        raise RuntimeError(f"{cmd[:80]} -> exit {r.get('exitCode')}: {out[-400:]}")
    return out


def tree_sum(rt: ms.Runtime, path: str) -> list[str]:
    return sh(rt, f"cd {path} && find . -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-16; find . -type f | wc -l").split()


def preflight_live(names: list[str], label: str = "preflight_live", extra=()):
    args = skill_cmd("preflight.py") + ["--no-code", *extra]
    for n in names:
        args += ["--sandbox", n]
    text = run(args, label)
    js = run(args + ["--json"], label + "_json")
    data = json.loads(js.stdout)
    result.setdefault("preflight", {})[label] = {
        "summary": data["summary"],
        "statuses": {f["id"]: f["status"] for f in data["features"]},
    }
    return text.stdout, data


def migrate(src: str, dst: str, *flags, label: str = "migrate"):
    settle_runtime(src)
    base = skill_cmd("migrate_sandbox.py") + [src, "--to", dst, *TEAM_ARGS, *flags]
    plan = run(base, f"{label}_plan")
    made["sandboxes"].append(dst)
    p = run(base + ["--apply", "--json"], f"{label}_apply")
    for attempt in range(1, 3):
        if p.returncode == 0 or "Run the same command again" not in p.stderr:
            break
        say(f"apply stopped partway; retrying idempotently (attempt {attempt + 1})")
        time.sleep(10)
        settle_runtime(src)
        p = run(base + ["--apply", "--json"], f"{label}_apply_resumed{attempt}")
    if p.returncode != 0:
        raise RuntimeError(f"migrate --apply exit {p.returncode}: {p.stderr[-800:]}")
    applied = json.loads(p.stdout)
    (OUT / f"{label}_result.json").write_text(json.dumps(applied, indent=2))
    return plan.stdout, applied


def bt_instance(name: str) -> dict:
    return ms.request("GET", f"{BT}/v1/sandboxes/instances/{name}", bt.headers())


def bt_rt(name: str) -> ms.Runtime:
    return ms.Runtime(bt_instance(name)["url"], bt.headers)


def section(text: str, start: str, end: str | None = None) -> str:
    i = text.find(start)
    if i < 0:
        return ""
    j = text.find(end, i + len(start)) if end else -1
    return text[i : j if j > 0 else None].strip()


def quote_plan(plan_text: str, key: str = "plan") -> dict:
    q = {
        "summary": plan_text.splitlines()[0] if plan_text else "",
        "not_carried_over": section(plan_text, "Not carried over", "\n\n"),
        "notes": [l for l in plan_text.splitlines() if l.startswith("note: ")],
        "table_rows": [l for l in plan_text.splitlines() if l.startswith("| ") and not l.startswith(("| Status", "| -"))],
    }
    quotes[key] = q
    return q


def fetch(url: str, headers=None, tries: int = 20, want: str | None = None):
    last = (None, "")
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "migration-matrix", **(headers or {})})
            with urllib.request.urlopen(req, timeout=20) as r:
                last = (r.status, r.read().decode(errors="replace"))
            if want is None or want in last[1]:
                return last
        except urllib.error.HTTPError as e:
            last = (e.code, e.read().decode(errors="replace")[:300])
            if want is None:
                return last
        except Exception as e:
            last = (None, repr(e))
        time.sleep(3)
    return last


def wait_gone(name: str, limit: int = 180) -> bool:
    t = time.time()
    while time.time() - t < limit:
        try:
            if bt_instance(name).get("status") in ("TERMINATED", "DELETED"):
                return True
        except ms.HTTPError as e:
            if e.status == 404:
                return True
        except OSError:
            pass
        time.sleep(3)
    return False


def s01():
    src, dst = f"plain-{TAG}", f"plain-{TAG}-bt"
    _, rt = make_sandbox(src)
    sh(rt, "mkdir -p /work/sub && printf 'hello plain\\n' > /work/hello.txt && head -c 1000000 /dev/urandom > /work/sub/blob.bin")
    before = tree_sum(rt, "/work")
    pf_text, pf_data = preflight_live([src])
    quotes["preflight"] = pf_text.splitlines()[0]
    plan, applied = migrate(src, dst, "--copy", "/work")
    quote_plan(plan)
    after = tree_sum(bt_rt(dst), "/work")
    inst = bt_instance(dst)
    check("nothing_missing", not any(f["status"] in ("missing", "out-of-scope") for f in pf_data["features"]), pf_data["summary"])
    check("not_moved_empty", applied.get("not_moved") == [], json.dumps(applied.get("not_moved")))
    check("files_identical", before == after, f"{before} vs {after}")
    exp = (inst.get("lifecycle") or {}).get("expiration_policies")
    check("expiration_mapped", any(p.get("type") == "TTL_MAX_AGE" for p in exp or []), json.dumps(exp))
    check("image_mapped", inst.get("image", "").startswith("baseten/base-image"), inst.get("image"))


def s02():
    src, dst = f"envs-{TAG}", f"envs-{TAG}-bt"
    hidden = "s3cr3t-" + secrets.token_hex(6)
    make_sandbox(src, {"envs": [{"name": "APP_MODE", "value": "demo"}, {"name": "DB_PASSWORD", "value": hidden, "secret": True}]})
    plan, applied = migrate(src, dst, "--plain-env", "APP_MODE")
    q = quote_plan(plan)
    values_match = sh(bt_rt(dst), "printf '%s|%s' \"$APP_MODE\" \"$DB_PASSWORD\"") == f"demo|{hidden}"
    inst = bt_instance(dst)
    envs = inst.get("envs") or []
    envs = {e["name"]: e for e in envs} if isinstance(envs, list) else envs
    check("values_inside_baseten", values_match)
    kept = (envs.get("DB_PASSWORD") or {}).get("secret") is True and (envs.get("DB_PASSWORD") or {}).get("value") == "****"
    plain = envs.get("APP_MODE")
    check("secret_flag_kept", kept)
    check("plain_flag", bool(plain) and plain.get("secret") is False and plain.get("value") == "demo")
    check("secret_not_printed", hidden not in plan and hidden not in json.dumps(applied))
    check("env_change_shown", any("Environment variables" in r for r in q["table_rows"]))


def s03():
    src, dst = f"web-{TAG}", f"web-{TAG}-bt"
    marker_pub, marker_priv = f"pub-{secrets.token_hex(4)}", f"priv-{secrets.token_hex(4)}"
    _, rt = make_sandbox(
        src,
        {"ports": [{"name": "web", "target": 3000, "protocol": "HTTP"}, {"name": "api", "target": 8000, "protocol": "HTTP"}]},
    )
    sh(rt, f"mkdir -p /srv/pub /srv/priv && printf '{marker_pub}' > /srv/pub/index.html && printf '{marker_priv}' > /srv/priv/index.html")
    for name, port, d in (("web", 3000, "pub"), ("api", 8000, "priv")):
        rt.start({"command": f'python3 -m http.server {port} --bind "${{HOST:-0.0.0.0}}" --directory /srv/{d}', "name": name, "keepAlive": True, "waitForPorts": [port]})
    bl("POST", f"/sandboxes/{src}/previews", {"metadata": {"name": "web"}, "spec": {"port": 3000, "public": True}})
    bl("POST", f"/sandboxes/{src}/previews", {"metadata": {"name": "api"}, "spec": {"port": 8000, "public": False}})
    plan_bare = run(skill_cmd("migrate_sandbox.py") + [src, "--to", dst, *TEAM_ARGS], "migrate_plan_without_flags")
    quote_plan(plan_bare.stdout, "plan_without_flags")
    plan, applied = migrate(src, dst, "--copy", "/srv", "--previews", "--restart-processes")
    q = quote_plan(plan)
    pv = {p["name"]: p for p in applied.get("previews") or []}
    check("both_previews", set(pv) == {"web", "api"} and pv["web"]["public"] and not pv["api"]["public"])
    st, body = fetch(pv["web"]["url"], want=marker_pub)
    check("public_serves", marker_pub in body, f"HTTP {st}")
    st, _ = fetch(pv["api"]["url"])
    check("private_denied_without_token", st in (401, 403), f"HTTP {st}")
    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tok = ms.request("POST", f"{BT}/v1/sandboxes/instances/{dst}/previews/api/tokens", bt.headers(), {"expires_at": exp})
    st, body = fetch(pv["api"]["url"] + "?preview_token=" + tok["token"], want=marker_priv)
    check("private_serves_with_new_token", marker_priv in body, f"HTTP {st}")
    check("told_about_tokens", "Preview tokens (api)" in plan)
    bare = quotes["plan_without_flags"]["not_carried_over"]
    check("told_without_flags", all(s in bare for s in ("Previews (", "Running processes (", "Files: no --copy")))


def s04():
    name, dst = f"tpl-{TAG}", f"tpl-{TAG}-bt"
    marker = f"template-{secrets.token_hex(4)}"
    proj = OUT / "template"
    proj.mkdir()
    (proj / "Dockerfile").write_text(
        "FROM python:3.12-alpine\n"
        "COPY --from=ghcr.io/blaxel-ai/sandbox:latest /sandbox-api /usr/local/bin/sandbox-api\n"
        "RUN apk add --no-cache bash coreutils findutils\n"
        f"RUN printf '{marker}\\n' > /opt/marker.txt\n"
        'ENTRYPOINT ["/usr/local/bin/sandbox-api"]\n'
    )
    (proj / "blaxel.toml").write_text(f'name = "{name}"\ntype = "sandbox"\n\n[runtime]\nmemory = 2048\n')
    t = time.time()
    made["blaxel"].append(("sandboxes", name))
    made["blaxel"].append(("images/sandbox", name))
    p = run(["bl", "deploy", "--yes", "--wait"], "bl_deploy", cwd=proj)
    if p.returncode != 0:
        raise RuntimeError("bl deploy failed: " + (p.stdout + p.stderr)[-800:])
    sb = wait_deployed(name, t, 900)
    result["blaxel_image"] = sb["spec"]["runtime"].get("image")
    rt = ms.Runtime(sb["metadata"]["url"], lambda: dict(H))
    check("marker_on_blaxel", marker in sh(rt, "cat /opt/marker.txt"))
    sh(rt, "mkdir -p /work && printf 'app state\\n' > /work/state.txt")
    plan0 = run(skill_cmd("migrate_sandbox.py") + [name, "--to", dst, *TEAM_ARGS, "--copy", "/work"], "migrate_plan_no_image")
    refuse = run(skill_cmd("migrate_sandbox.py") + [name, "--to", dst, *TEAM_ARGS, "--copy", "/work", "--apply"], "migrate_apply_no_image")
    check("refuses_without_image", refuse.returncode == 2 and "--build-image" in refuse.stderr, refuse.stderr.strip()[:200])
    check("plan_says_rebuild", "rebuild it on Baseten" in plan0.stdout)
    planned_img = ms.image_name_for(result["blaxel_image"] or name)
    made["images"].append(planned_img)
    plan, applied = migrate(name, dst, "--copy", "/work", "--build-image", proj)
    quote_plan(plan)
    built_img = applied.get("image_built", "").split(":")[0].split("/")[-1]
    if built_img:
        made["images"].append(built_img)
    brt = bt_rt(dst)
    check("marker_on_baseten", marker in sh(brt, "cat /opt/marker.txt"))
    check("files_on_baseten", "app state" in sh(brt, "cat /work/state.txt"))


def s05():
    vname, src, dst, bvol = f"data-{TAG}", f"vol-{TAG}", f"vol-{TAG}-bt", f"mig-data-{TAG}"
    bl("POST", "/volumes", {"metadata": {"name": vname}, "spec": {"size": 1024, "region": REGION}})
    made["blaxel"].append(("volumes", vname))
    t = time.time()
    while (bl("GET", f"/volumes/{vname}") or {}).get("status") not in ("READY", "DEPLOYED", "CREATED") and time.time() - t < 180:
        time.sleep(2)
    _, rt = make_sandbox(src, spec={"volumes": [{"name": vname, "mountPath": "/data", "readOnly": False}]})
    sh(rt, "mkdir -p /data/db && printf 'persist me\\n' > /data/db/notes.txt && head -c 2000000 /dev/urandom > /data/db/blob.bin")
    before = tree_sum(rt, "/data")
    preflight_live([src])
    bare = run(skill_cmd("migrate_sandbox.py") + [src, "--to", dst, *TEAM_ARGS], "migrate_plan_without_flags")
    check("volume_not_dropped_silently", f"Blaxel volume {vname} at /data: its files are not copied" in bare.stdout)
    made["volumes"].append(bvol)
    plan, applied = migrate(src, dst, "--copy", "/data", "--baseten-volume", f"{bvol}:/data")
    quote_plan(plan)
    check("volume_created_same_size", (applied.get("volume") or {}).get("created") and (applied.get("volume") or {}).get("size_mi") == 1024)
    check("files_identical", tree_sum(bt_rt(dst), "/data") == before)
    payload = json.loads((OUT / "migrate_result.json").read_text())["plan"]
    ms.request("DELETE", f"{BT}/v1/sandboxes/instances/{dst}", bt.headers())
    wait_gone(dst)
    second = f"vol-{TAG}-bt2"
    made["sandboxes"].append(second)
    body = {**{k: v for k, v in payload.items() if k not in ("envs",)}, "name": second}
    t = time.time()
    while True:
        try:
            bt.create(body)
            break
        except ms.HTTPError as e:
            if e.status not in (400, 409, 422) or time.time() - t > 240:
                raise
            time.sleep(5)
    check("files_persist_on_volume", tree_sum(bt_rt(second), "/data") == before)


def s06():
    src, dst = f"snap-{TAG}", f"snap-{TAG}-bt"
    _, rt = make_sandbox(src)
    sh(rt, "mkdir -p /work && printf 'v1\\n' > /work/state.txt")
    snap = None
    for body in ({"name": f"before-{TAG}"}, {"metadata": {"name": f"before-{TAG}"}}, {}):
        try:
            snap = ms.request("POST", f"{API}/sandboxes/{src}/snapshots", H, body)
            break
        except ms.HTTPError:
            pass
    if snap is None:
        STUB.append(f"before-{TAG}@{src}")
    wait_deployed(src, time.time(), 300)
    sh(rt, "printf 'v2\\n' > /work/state.txt")
    plan, applied = migrate(src, dst, "--copy", "/work")
    quote_plan(plan)
    nm = applied.get("not_moved") or []
    check("snapshot_named_with_alternative", any(l.startswith("Snapshots, restore, and fork") and "Instead:" in l for l in nm), json.dumps(nm)[:300])
    check("said_before_table", 0 <= plan.find("Not carried over") < plan.find("| Status"))
    check("sandbox_still_created", applied.get("applied") is True)
    check("current_files_moved", "v2" in sh(bt_rt(dst), "cat /work/state.txt"))


def s07():
    names = [f"multi-{c}-{TAG}" for c in "ab"]
    sums = {}
    for n in names:
        _, rt = make_sandbox(n, labels={"app": "multi"})
        sh(rt, f"mkdir -p /work && printf '{n}\\n' > /work/who.txt")
        sums[n] = tree_sum(rt, "/work")
    pf_text = run(skill_cmd("preflight.py") + ["--no-code", "--all-sandboxes"], "preflight_all")
    check("preflight_saw_all", "Inspected 2 sandbox(es)" in pf_text.stdout)
    ok = True
    for n in names:
        migrate(n, n + "-bt", "--copy", "/work", label=f"migrate_{n.split('-')[1]}")
        ok &= tree_sum(bt_rt(n + "-bt"), "/work") == sums[n]
        ms.request("DELETE", f"{BT}/v1/sandboxes/instances/{n}-bt", bt.headers())
    check("all_moved", ok)


def s08():
    src, dst = f"np-{TAG}", f"np-{TAG}-bt"
    runtime = {"terminationGracePeriodSeconds": 30}
    spec = {"network": {"proxy": {"allowedDomains": ["pypi.org", "github.com"]}}}
    policies = [{"type": "ttl-max-age", "value": "1h", "action": "delete"}, {"type": "ttl-idle", "value": "30m", "action": "delete"}]
    try:
        make_sandbox(src, runtime, spec, policies=policies)
    except ms.HTTPError:
        try:
            make_sandbox(src, runtime, {"network": {"forbiddenDomains": ["example.com"]}}, policies=policies)
        except ms.HTTPError:
            make_sandbox(src, runtime, policies=policies)
    for body in ({"type": "cron", "value": "0 * * * *", "input": {"command": "date"}}, {"type": "cron", "value": "0 * * * *"}):
        try:
            bl("POST", f"/sandboxes/{src}/schedules", body)
            break
        except ms.HTTPError:
            pass
    _, pf_data = preflight_live([src])
    plan, applied = migrate(src, dst)
    q = quote_plan(plan)
    nm = applied.get("not_moved") or []
    expect = {"network-policy": "Domain allow/deny lists", "lifecycle-signals": "Lifecycle signals", "schedules": "Sandbox schedules"}
    present = {k: v for k, v in expect.items() if any(f["id"] == k for f in pf_data["features"])}
    for k, v in present.items():
        check(f"named_{k}", any(l.startswith(v) and "Instead:" in l for l in nm))
    check("summary_warns_not_blocks", "Nothing blocks the move" in q["summary"] and "MISSING" in q["summary"])
    check("said_before_table", 0 <= plan.find("Not carried over") < plan.find("| Status"))
    check("sandbox_still_created", applied.get("applied") is True)
    inst = bt_instance(dst)
    exp = (inst.get("lifecycle") or {}).get("expiration_policies") or []
    check("idle_ttl_mapped", any(p.get("type") == "TTL_IDLE" for p in exp))


def s09():
    src, dst = f"side-{TAG}", f"side-{TAG}-bt"
    created = {}
    for kind, path in (("job", "/jobs"), ("function", "/functions"), ("agent", "/agents")):
        name = f"{kind}-{TAG}"
        for body in (
            {"metadata": {"name": name}, "spec": {"runtime": {"image": "blaxel/base-image:latest", "memory": 2048}}},
            {"metadata": {"name": name}, "spec": {}},
        ):
            try:
                bl("POST", path, body, timeout=30)
                created[kind] = name
                made["blaxel"].append((path.strip("/"), name))
                break
            except ms.HTTPError:
                pass
    _, rt = make_sandbox(src)
    sh(rt, "mkdir -p /work && printf 'x\\n' > /work/x.txt")
    preflight_live([src])
    plan, applied = migrate(src, dst, "--copy", "/work")
    quote_plan(plan)
    nm = " ".join(applied.get("not_moved") or [])
    for kind in ("job", "function", "agent"):
        if kind in created:
            check(f"names_{kind}", created[kind] in nm)
    check("out_of_scope_says_instead", "Non-sandbox Blaxel resources" in nm and "Instead:" in nm)
    check("sandbox_still_created", applied.get("applied") is True)


def served(stdout: str) -> bool:
    return any(l.startswith("PREVIEW") and "hello" in l for l in stdout.splitlines())


def sdk(lang: str):
    mapping = (SKILL / "references/api-mapping.md").read_text()
    ba = mapping[mapping.index("## Before and after") :]
    fence = "python" if lang == "py" else "typescript"
    blocks = []
    i = 0
    while True:
        i = ba.find("```" + fence, i)
        if i < 0:
            break
        j = ba.index("```", i + 3 + len(fence))
        blocks.append(ba[i + 3 + len(fence) : j].strip("\n"))
        i = j + 3
    before, after = blocks[0], blocks[1]
    name_bl, name_bt = f"sdk-{lang}-{TAG}", f"sdk-{lang}-{TAG}-bt"
    if lang == "ts" and not ARGS.node_dir:
        raise RuntimeError("S11 needs --node-dir")
    proj = (Path(ARGS.node_dir) / f"proj-{SCEN}-{TAG}") if lang == "ts" else (OUT / "project")
    proj.mkdir(parents=True, exist_ok=True)
    made["sandboxes"].append(name_bt)

    def instrument(code: str, name: str, is_bt: bool) -> str:
        code = code.replace('"my-sandbox"', f'"{name}"')
        if is_bt and ARGS.team:
            if lang == "py":
                code = code.replace('SandboxClient(api_key=os.environ["BASETEN_API_KEY"])', f'SandboxClient(api_key=os.environ["BASETEN_API_KEY"], team_id="{ARGS.team}")')
            else:
                code = code.replace('new SandboxClient({ apiKey: process.env.BASETEN_API_KEY! })', f'new SandboxClient({{ apiKey: process.env.BASETEN_API_KEY!, teamId: "{ARGS.team}" }})')
        if lang == "py":
            probe = (
                "    import urllib.request as _u, time as _t\n"
                "    for _ in range(20):\n"
                "        try:\n"
                "            print('PREVIEW', _u.urlopen(URL, timeout=20).read().decode()[:60]); break\n"
                "        except Exception as e:\n"
                "            print('retry', e); _t.sleep(3)\n"
            )
            if "print(preview.spec.url)" in code:
                code = code.replace("    print(preview.spec.url)\n", "    print(preview.spec.url)\n" + probe.replace("URL", "preview.spec.url"))
            else:
                code = code.replace("    print(preview.url)\n", "    print(preview.url)\n" + probe.replace("URL", "preview.url"))
        else:
            probe = (
                "for (let i = 0; i < 20; i++) { try { const r = await fetch(URL); const t = await r.text(); "
                "console.log('PREVIEW', r.status, t.slice(0, 60)); if (r.ok) break; } catch (e) { console.log('retry', String(e)); } "
                "await new Promise(r => setTimeout(r, 3000)); }\n"
            )
            if "console.log(preview.spec?.url);" in code:
                code = code.replace("console.log(preview.spec?.url);\n", "console.log(preview.spec?.url);\n" + probe.replace("URL", "preview.spec!.url!"))
            else:
                code = code.replace("console.log(preview.url);\n", "console.log(preview.url);\n" + probe.replace("URL", "preview.url"))
        return code

    ext = "py" if lang == "py" else "mts"
    (proj / f"blaxel_app.{ext}").write_text(instrument(before, name_bl, False))
    made["blaxel"].append(("sandboxes", name_bl))
    runner = [ARGS.python] if lang == "py" else [str(Path(ARGS.node_dir) / "node_modules/.bin/tsx")]
    env = base_env()
    if lang == "ts":
        if not ARGS.node:
            raise RuntimeError("S11 needs --node")
        env["PATH"] = f"{Path(ARGS.node).parent}:{env.get('PATH', '')}"
    p = run(runner + [proj / f"blaxel_app.{ext}"], "blaxel_sample", env=env, cwd=proj)
    if p.returncode != 0 and "403" in p.stderr:
        say("blaxel_sample hit transient 403 on fresh workspace; retrying after 8s")
        time.sleep(8)
        p = run(runner + [proj / f"blaxel_app.{ext}"], "blaxel_sample_retry", env=env, cwd=proj)
    check("blaxel_sample_runs", p.returncode == 0 and served(p.stdout), p.stdout.strip()[-200:])
    pfj = json.loads(run(skill_cmd("preflight.py") + [proj, "--json"], "preflight_code_json").stdout)
    ids = {f["id"] for f in pfj["features"]}
    check("code_scan_finds_sdk_use", {"sandbox-core", "previews", "processes"} <= ids, ", ".join(sorted(ids)))
    (proj / f"baseten_app.{ext}").write_text(instrument(after, name_bt, True))
    p = run(runner + [proj / f"baseten_app.{ext}"], "baseten_sample", env=env, cwd=proj)
    check("baseten_sample_runs", p.returncode == 0 and served(p.stdout), p.stdout.strip()[-200:])
    pfj2 = json.loads(run(skill_cmd("preflight.py") + [proj / f"baseten_app.{ext}", "--json"], "preflight_after_json").stdout)
    check("ported_code_has_no_blaxel_left", not pfj2["features"], pfj2["summary"])
    if lang == "ts":
        shutil.copytree(proj, OUT / "project", dirs_exist_ok=True)
        shutil.rmtree(proj, ignore_errors=True)


def s10():
    sdk("py")


def s11():
    sdk("ts")


def s12():
    dst = f"cpu-{TAG}-bt"
    made["sandboxes"].append(dst)
    payload = {
        "name": dst,
        "image": "baseten/base-image:latest",
        "memory": 2048,
        "cpu": 2,
        "region": REGION,
        "lifecycle": {"expiration_policies": [{"type": "TTL_MAX_AGE", "value": "1h", "action": "DELETE"}]},
    }
    sb = bt.create(payload)
    check("custom_cpu_created", sb.get("cpu") == 2 and sb.get("memory") == 2048, f"cpu={sb.get('cpu')} mem={sb.get('memory')}")
    nproc = sh(bt_rt(dst), "nproc").strip()
    check("nproc_matches", nproc == "2", f"nproc={nproc}")
    err = ms.validate_cpu_memory(8, 2048)
    check("invalid_ratio_rejected_locally", bool(err and "between 8192 and 65536" in err), str(err))


def s13():
    dst = f"net-{TAG}-bt"
    made["sandboxes"].append(dst)
    bt.create(
        {
            "name": dst,
            "image": "baseten/base-image:latest",
            "memory": 2048,
            "region": REGION,
            "lifecycle": {"expiration_policies": [{"type": "TTL_MAX_AGE", "value": "1h", "action": "DELETE"}]},
        }
    )
    rt = bt_rt(dst)
    probe = sh(rt, "printf 'HOST=%s|WGET=%s|CURL=%s' \"${HOST:-unset}\" \"$(command -v wget >/dev/null && echo yes || echo no)\" \"$(command -v curl >/dev/null && echo yes || echo no)\"")
    check("host_env_present", "HOST=" in probe and "HOST=unset" not in probe, probe)
    check("base_image_has_wget", "WGET=yes" in probe, probe)
    proj = OUT / "net_repo"
    proj.mkdir()
    (proj / "fetch.sh").write_text("#!/bin/bash\nbl get sandboxes\ncurl -4 https://api.example.com\npython3 -m http.server 3000 --bind 0.0.0.0\n")
    pfj = json.loads(run(skill_cmd("preflight.py") + [proj, "--json"], "preflight_net").stdout)
    ids = {f["id"] for f in pfj["features"]}
    check("ipv4_and_ports_flagged", {"ipv4-egress", "ports"} <= ids, ", ".join(sorted(ids)))


def s14():
    src = f"fkip-{TAG}"
    make_sandbox(src)
    proj = OUT / "fork_ip_repo"
    proj.mkdir()
    (proj / "app.ts").write_text(
        'import { SandboxInstance } from "@blaxel/core";\n'
        'const s = await SandboxInstance.create({ name: "a", network: { egress: { mode: "dedicated" } } });\n'
        'await s.fork({ name: "b" });\n'
    )
    pfj = json.loads(run(skill_cmd("preflight.py") + [proj, "--sandbox", src, "--json"], "preflight_fork_ip").stdout)
    ids = {f["id"] for f in pfj["features"]}
    check("fork_detected", "snapshots-fork" in ids)
    check("dedicated_ip_detected", "egress-ip" in ids)
    check("combined_fork_dedicated_ip_detected", "fork-dedicated-ip" in ids, ", ".join(sorted(ids)))


def s15():
    proj = OUT / "custom_repo"
    proj.mkdir()
    marker = f"port-{secrets.token_hex(4)}"
    (proj / "blaxel.toml").write_text(
        'name = "port-demo"\ntype = "sandbox"\n\n[build]\nmemoryMb = 4096\nslim = true\n\n[runtime]\nmemory = 2048\n'
    )
    (proj / "Dockerfile").write_text(
        "FROM python:3.12-alpine\n"
        "COPY --from=ghcr.io/blaxel-ai/sandbox:latest /sandbox-api /usr/local/bin/sandbox-api\n"
        "RUN apk add --no-cache bash curl\n"
        f"RUN mkdir -p /blaxel && printf '{marker}\\n' > /blaxel/marker.txt\n"
        'ENTRYPOINT ["/usr/local/bin/sandbox-api"]\n'
    )
    pfj = json.loads(run(skill_cmd("preflight.py") + [proj, "--json"], "preflight_repo").stdout)
    ids = {f["id"] for f in pfj["features"]}
    check("repo_preflight_flags_build_and_blaxel_paths", {"sandbox-core", "images", "bl-env-paths"} <= ids, ", ".join(sorted(ids)))
    img_name = f"port-{TAG}"
    made["images"].append(img_name)
    ref = bt.push_image(img_name, proj)
    dst = f"port-{TAG}-bt"
    made["sandboxes"].append(dst)
    bt.create(
        {
            "name": dst,
            "image": ref,
            "memory": 2048,
            "region": REGION,
            "lifecycle": {"expiration_policies": [{"type": "TTL_MAX_AGE", "value": "1h", "action": "DELETE"}]},
        }
    )
    out = sh(bt_rt(dst), "cat /blaxel/marker.txt && curl --version | head -n 1")
    check("built_custom_image_runs_with_curl_and_marker", marker in out and "curl" in out, out[:120])


def s16():
    proj = OUT / "go_cli_repo"
    proj.mkdir()
    (proj / "main.go").write_text(
        'package main\nimport blaxel "github.com/blaxel-ai/sdk-go"\n'
        'func f() { c, _ := blaxel.NewClient(); _ = c }\n'
    )
    (proj / "ops.sh").write_text("#!/bin/bash\nbl get sandboxes\nbl get volumes\nbl drive list\n")
    pfj = json.loads(run(skill_cmd("preflight.py") + [proj, "--json"], "preflight_go_cli").stdout)
    ids = {f["id"] for f in pfj["features"]}
    check("go_and_cli_detected", {"sandbox-core", "volumes", "drives"} <= ids, ", ".join(sorted(ids)))
    cli_name = f"cli-{TAG}-bt"
    made["sandboxes"].append(cli_name)
    c1 = run(["baseten", "sandbox", "create", "--name", cli_name, *TEAM_ARGS, "--memory", "2048", "--region", REGION, "--max-age", "1h", "--output", "json"], "cli_create")
    check("cli_create_ok", c1.returncode == 0, c1.stderr[:200])
    c2 = run(["baseten", "sandbox", "exec", "--name", cli_name, *TEAM_ARGS, "--", "python3", "-c", "print('cli-ok')"], "cli_exec")
    check("cli_exec_ok", c2.returncode == 0 and "cli-ok" in c2.stdout, c2.stdout[:120])
    c3 = run(["baseten", "sandbox", "describe", "--name", cli_name, *TEAM_ARGS, "--output", "json"], "cli_describe")
    check("cli_describe_ok", c3.returncode == 0 and '"DEPLOYED"' in c3.stdout)
    c4 = run(["baseten", "sandbox", "delete", "--name", cli_name, *TEAM_ARGS, "--yes"], "cli_delete")
    check("cli_delete_ok", c4.returncode == 0)
    if ARGS.go_repo and Path(ARGS.go_repo).is_dir():
        g = run(["go", "vet", "./sandbox/..."], "go_vet_baseten_go", cwd=ARGS.go_repo)
        check("baseten_go_sdk_compiles", g.returncode == 0, g.stderr[:200])


def s17():
    proj = OUT / "clean_repo"
    proj.mkdir()
    (proj / "main.py").write_text("import json\nprint(json.dumps({'ok': True}))\n")
    (proj / "README.md").write_text("# Clean Repo\nNo cloud sandbox dependencies.\n")
    p1 = run(skill_cmd("preflight.py") + [proj, "--json"], "preflight_clean_1")
    p2 = run(skill_cmd("preflight.py") + [proj, "--json"], "preflight_clean_2")
    d1, d2 = json.loads(p1.stdout), json.loads(p2.stdout)
    check("zero_blaxel_exit_0", p1.returncode == 0 and d1["blocking"] is False)
    check("zero_blaxel_no_features", d1["features"] == [] and d1["meta"]["code"]["files_with_blaxel"] == 0)
    check("idempotent_output", d1 == d2)


SCENARIOS = {
    "S01": s01,
    "S02": s02,
    "S03": s03,
    "S04": s04,
    "S05": s05,
    "S06": s06,
    "S07": s07,
    "S08": s08,
    "S09": s09,
    "S10": s10,
    "S11": s11,
    "S12": s12,
    "S13": s13,
    "S14": s14,
    "S15": s15,
    "S16": s16,
    "S17": s17,
}

t0 = time.time()
try:
    SCENARIOS[SCEN]()
except Exception as e:
    result["error"] = f"{type(e).__name__}: {e}"
    say("ERROR " + traceback.format_exc()[-2500:])
finally:
    cleaned = []
    for name in dict.fromkeys(made["sandboxes"]):
        try:
            ms.request("DELETE", f"{BT}/v1/sandboxes/instances/{name}", bt.headers())
            cleaned.append(f"sandbox {name}: deleted")
        except Exception as e:
            gone = getattr(e, "status", None) == 404
            cleaned.append(f"sandbox {name}: {'not there' if gone else f'DELETE FAILED ({e})'}")
    if made["volumes"] or made["images"]:
        for name in dict.fromkeys(made["sandboxes"]):
            wait_gone(name, 120)
    for name in dict.fromkeys(made["volumes"]):
        for _ in range(20):
            try:
                ms.request("DELETE", f"{BT}/v1/sandboxes/volumes/{name}", bt.headers())
                cleaned.append(f"volume {name}: deleted")
                break
            except Exception as e:
                if getattr(e, "status", None) == 404:
                    cleaned.append(f"volume {name}: not there")
                    break
                time.sleep(6)
        else:
            cleaned.append(f"volume {name}: DELETE FAILED")
    for name in dict.fromkeys(made["images"]):
        for _ in range(10):
            try:
                ms.request("DELETE", f"{BT}/v1/sandboxes/images/{name}", bt.headers())
                cleaned.append(f"image {name}: deleted")
                break
            except Exception as e:
                if getattr(e, "status", None) == 404:
                    cleaned.append(f"image {name}: not there")
                    break
                time.sleep(5)
        else:
            cleaned.append(f"image {name}: DELETE FAILED")
    if BROKERING and WS:
        cleaned.append(f"blaxel workspace {WS}: {delete_throwaway_workspace(WS, KEY)}")
    elif WS and KEY and made["blaxel"]:
        bl_items = list(dict.fromkeys(made["blaxel"]))
        primary_kinds = {"sandboxes", "jobs", "functions", "agents"}
        primary = [item for item in bl_items if item[0] in primary_kinds]
        secondary = [item for item in bl_items if item[0] not in primary_kinds]
        for kind, name in primary:
            try:
                ms.request("DELETE", f"{API}/{kind}/{name}", H, timeout=60)
                cleaned.append(f"blaxel {kind}/{name}: deleted")
            except Exception as e:
                gone = getattr(e, "status", None) == 404
                cleaned.append(f"blaxel {kind}/{name}: {'not there' if gone else f'DELETE FAILED ({e})'}")
        if secondary:
            for kind, name in primary:
                if kind != "sandboxes":
                    continue
                deadline = time.time() + 120
                while time.time() < deadline:
                    try:
                        sb_obj = ms.request("GET", f"{API}/sandboxes/{name}", H, timeout=30)
                        if str((sb_obj or {}).get("status", "")).upper() in ("TERMINATED", "DELETED"):
                            break
                    except ms.HTTPError as e:
                        if e.status == 404:
                            break
                    except Exception:
                        break
                    time.sleep(3)
        for kind, name in secondary:
            for _ in range(10):
                try:
                    ms.request("DELETE", f"{API}/{kind}/{name}", H, timeout=60)
                    cleaned.append(f"blaxel {kind}/{name}: deleted")
                    break
                except Exception as e:
                    if getattr(e, "status", None) == 404:
                        cleaned.append(f"blaxel {kind}/{name}: not there")
                        break
                    time.sleep(5)
            else:
                cleaned.append(f"blaxel {kind}/{name}: DELETE FAILED")
    if TMP_HOME and TMP_HOME.exists():
        shutil.rmtree(TMP_HOME, ignore_errors=True)
    result["cleanup"] = cleaned
    result["checks"] = checks
    result["quotes"] = quotes
    result["timings"] = {**timings, "total": round(time.time() - t0, 1)}
    result["pass"] = bool(checks) and all(c["ok"] for c in checks.values()) and "error" not in result
    (OUT / "result.json").write_text(json.dumps(result, indent=2))
    (OUT / "transcript.txt").write_text("\n".join(transcript))
    print(
        json.dumps(
            {
                "scenario": SCEN,
                "pass": result["pass"],
                "error": result.get("error"),
                "checks": {k: v["ok"] for k, v in checks.items()},
                "cleanup": cleaned,
            },
            indent=2,
        )
    )
    sys.exit(0 if result["pass"] else 1)
