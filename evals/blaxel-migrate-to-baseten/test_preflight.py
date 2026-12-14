#!/usr/bin/env python3
import argparse
import contextlib
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPT_DIR = Path(__file__).resolve().parents[2] / "skills" / "blaxel-migrate-to-baseten" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import migrate_sandbox as ms
import preflight as pf

TS_SAMPLE = """
import { SandboxInstance } from "@blaxel/core";

const sandbox = await SandboxInstance.createIfNotExists({
  name: "demo",
  image: "blaxel/nextjs:latest",
  memory: 4096,
  ports: [{ target: 3000 }],
  region: "us-pdx-1",
});
await sandbox.process.exec({ command: "npm run dev", waitForPorts: [3000] });
const preview = await sandbox.previews.create({ metadata: { name: "web" }, spec: { port: 3000, public: true } });
const snap = await sandbox.fork({ name: "copy" });
const session = await sandbox.sessions.create({ expiresAt: new Date(Date.now() + 3600_000) });
"""

PY_SAMPLE = """
from blaxel.core import SandboxInstance

sandbox = await SandboxInstance.create({"name": "py", "image": "blaxel/py-app:latest", "memory": 2048})
await sandbox.fs.write("/app/x.txt", "hi")
"""

GO_SAMPLE = """
package main

import (
    "context"
    blaxel "github.com/blaxel-ai/sdk-go"
)

func run(ctx context.Context) {
    client, _ := blaxel.NewClient()
    sb, _ := client.Sandboxes.CreateIfNotExists(ctx, blaxel.SandboxParams{Name: "go-box", Image: "blaxel/node:latest", Memory: 4096})
    _, _ = sb.Process.Exec(ctx, "node -v")
    _, _ = sb.Snapshots.Create(ctx, "before")
}
"""

CLI_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
bl login my-ws
bl push
bl deploy --yes --wait
bl get sandboxes
bl connect sandbox demo
bl drive create shared-cache
bl fork demo demo-copy
"""

BASETEN_PORTED_TS = """
import { SandboxClient } from "@basetenlabs/sandbox";

const client = new SandboxClient({ apiKey: process.env.BASETEN_API_KEY! });
const sandbox = await client.create({
  name: "my-sandbox",
  image: "baseten/base-image:latest",
  memory: 4096,
  region: "us-pdx-1",
  envs: { APP_MODE: { value: "demo", secret: false } },
  lifecycle: { expirationPolicies: [{ type: "TTL_MAX_AGE", afterMs: 86_400_000, action: "DELETE" }] },
  createIfNotExists: true,
});
await sandbox.process.exec({ command: "python3 --version", waitForCompletion: true });
await sandbox.fs.write({ path: "/tmp/a.txt", content: "ok" });
await sandbox.previews.create({ name: "web", port: 3000, public: true, createIfNotExists: true });
await client.delete({ name: "my-sandbox" });
"""

BASETEN_PORTED_PY = """
import os
from datetime import timedelta
from baseten.sandbox import SandboxClient, SandboxEnvValue, SandboxExpirationPolicyMaxAge, SandboxLifecycle

with SandboxClient(api_key=os.environ["BASETEN_API_KEY"]) as client:
    sb = client.create(
        name="my-sandbox",
        image="baseten/base-image:latest",
        memory=4096,
        region="us-pdx-1",
        envs={"APP_MODE": SandboxEnvValue(value="demo", secret=False)},
        lifecycle=SandboxLifecycle(expiration_policies=[SandboxExpirationPolicyMaxAge(after=timedelta(hours=24), action="DELETE")]),
        create_if_not_exists=True,
    )
    sb.process.exec(command="python3 --version", wait_for_completion=True)
    sb.fs.write(path="/tmp/a.txt", content="ok")
    sb.previews.create(name="web", port=3000, public=True, create_if_not_exists=True)
    client.delete(name="my-sandbox")
"""

UNRELATED = "import requests\nprint('no sandboxes here')\n"


class FakeAPI:
    def __init__(self, routes: dict, workspace: str = "test-ws"):
        self.routes = routes
        self.workspace = workspace

    def get(self, path: str, optional: bool = False):
        val = self.routes.get(path)
        return json.loads(json.dumps(val)) if val is not None else None


def sandbox_json(**runtime_overrides) -> dict:
    runtime = {
        "image": "blaxel/base-image:latest",
        "memory": 4096,
        "ports": [{"name": "sandbox-api", "target": 8080}, {"name": "web", "target": 3000, "protocol": "HTTP"}],
        "envs": [{"name": "APP_MODE", "value": "demo"}, {"name": "API_TOKEN"}],
    }
    runtime.update(runtime_overrides)
    return {
        "metadata": {"name": "Demo_Box", "externalId": "ext-123", "labels": {"app": "demo", "bad key!": "x"}},
        "status": "DEPLOYED",
        "spec": {
            "region": "us-pdx-1",
            "runtime": runtime,
            "lifecycle": {"expirationPolicies": [{"type": "ttl-idle", "value": "30m", "action": "delete"}]},
        },
    }


def plan_args(**over) -> argparse.Namespace:
    base = dict(
        sandbox="demo-box",
        image=None,
        build_image=None,
        image_name=None,
        to=None,
        memory=None,
        cpu=None,
        region=None,
        plain_env=[],
        env_file=None,
        env_from_env=[],
        allow_missing_envs=False,
        max_age=None,
        idle_ttl=None,
        expires_at=None,
        baseten_volume=None,
        copy=[],
        previews=False,
        restart_processes=False,
    )
    base.update(over)
    return argparse.Namespace(**base)


class ScanCodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "src").mkdir()
        (root / "src" / "sandbox.ts").write_text(TS_SAMPLE)
        (root / "src" / "worker.py").write_text(PY_SAMPLE)
        (root / "src" / "other.py").write_text(UNRELATED)
        (root / "node_modules" / "@blaxel" / "core").mkdir(parents=True)
        (root / "node_modules" / "@blaxel" / "core" / "index.js").write_text(TS_SAMPLE)
        (root / "README.md").write_text("Uses @blaxel/core with blaxel/nextjs:latest and sandbox.fork()\n")
        self.scan = pf.scan_code(root)
        self.ids = set(self.scan["findings"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_finds_features_used(self):
        for fid in ("sandbox-core", "images", "memory-cpu", "previews", "snapshots-fork", "sessions", "filesystem", "processes"):
            self.assertIn(fid, self.ids, fid)

    def test_python_dict_keys_and_multi_extensions(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "app.py").write_text(
                'from blaxel.core import SandboxInstance\n'
                'sandbox = await SandboxInstance.create_if_not_exists({\n'
                '    "name": "x", "image": "blaxel/base-image:latest", "memory": 4096, "region": "us-pdx-1",\n'
                '    "ports": [{"target": 3000}], "envs": [{"name": "A", "value": "b"}], "ttl": "24h",\n'
                '    "network": {"proxy": {"routing": [{"destinations": ["x"]}]}, "egress": {"mode": "dedicated"}},\n'
                '})\n'
            )
            (root / "app.mts").write_text(TS_SAMPLE)
            (root / "main.go").write_text(GO_SAMPLE)
            (root / "deploy.sh").write_text(CLI_SCRIPT)
            ids = set(pf.scan_code(root)["findings"])
        for fid in ("memory-cpu", "regions", "ports", "envs", "expiration", "network-proxy", "egress-ip", "snapshots-fork", "fork-dedicated-ip", "drives", "sso-accounts"):
            self.assertIn(fid, ids, fid)

    def test_skips_dependencies_and_unrelated_files(self):
        wheres = [h.where for f in self.scan["findings"].values() for h in f.hits]
        self.assertFalse(any("node_modules" in w for w in wheres))
        self.assertFalse(any("other.py" in w for w in wheres))
        self.assertEqual(self.scan["files_with_blaxel"], 3)

    def test_zero_blaxel_repo_and_ported_baseten_code_have_zero_findings(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "app.py").write_text(UNRELATED)
            (root / "baseten_ts.mts").write_text(BASETEN_PORTED_TS)
            (root / "baseten_py.py").write_text(BASETEN_PORTED_PY)
            res = pf.scan_code(root)
            self.assertEqual(res["files_with_blaxel"], 0)
            self.assertEqual(res["findings"], {})
            self.assertIn("No Blaxel usage found", pf.summary_line(res["findings"]))

    def test_jupyter_notebook_scanned(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            nb = {
                "nbformat": 4,
                "cells": [
                    {"cell_type": "markdown", "source": ["# Notes\n"]},
                    {"cell_type": "code", "source": ["from blaxel.core import CodeInterpreter\n", "ci = await CodeInterpreter.create()\n", "await ci.run_code('print(1)')\n"]},
                ],
            }
            (root / "analysis.ipynb").write_text(json.dumps(nb))
            ids = set(pf.scan_code(root)["findings"])
            self.assertIn("code-interpreter", ids)

    def test_blaxel_toml_all_sections_and_types(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "blaxel.toml").write_text(
                'name = "My_Too_Long_Sandbox_Name_That_Exceeds_Forty_Nine_Characters_Total"\n'
                'type = "sandbox"\n'
                'workspace = "acme-ws"\n'
                'region = "ap-tokyo-1"\n'
                'image = "blaxel/claude-code:latest"\n\n'
                '[build]\n'
                'slim = true\n'
                'memoryMb = 8192\n'
                'volumeMb = 20480\n'
                'cacheDrive = "build-cache"\n'
                'dockerfile = "Dockerfile.prod"\n\n'
                '[build.args]\n'
                'NODE_ENV = "production"\n\n'
                '[runtime]\n'
                'memory = 8192\n'
                'diskPercent = 65\n'
                'terminationGracePeriodSeconds = 30\n'
                'extraArgs = ["quiet"]\n\n'
                '[env]\n'
                'APP_MODE = "prod"\n\n'
                '[[volumes]]\n'
                'name = "v1"\n'
                'mountPath = "/data1"\n\n'
                '[[volumes]]\n'
                'name = "v2"\n'
                'mountPath = "/data2"\n\n'
                '[[volumes]]\n'
                'name = "scratch"\n'
                'type = "ephemeral"\n'
                'mountPath = "/scratch"\n'
            )
            (root / "app-dir").mkdir()
            (root / "app-dir" / "blaxel.toml").write_text('name = "web-app"\ntype = "application"\n')
            (root / "vt-dir").mkdir()
            (root / "vt-dir" / "blaxel.toml").write_text('name = "seed-vol"\ntype = "volume-template"\n')
            (root / ".blaxelignore").write_text("dist/\n")
            res = pf.scan_code(root)
            ids = set(res["findings"])
            for fid in (
                "sandbox-core",
                "name-length",
                "sso-accounts",
                "regions",
                "images",
                "drives",
                "memory-cpu",
                "disk-percent",
                "lifecycle-signals",
                "kernel-args",
                "envs",
                "volumes",
                "multi-volume",
                "ephemeral-volumes",
                "other-blaxel",
                "volume-templates",
            ):
                self.assertIn(fid, ids, fid)
            img_notes = " ".join(res["findings"]["images"].notes)
            self.assertIn("--memory 8192", img_notes)
            self.assertIn("--volume 20480", img_notes)
            self.assertIn(".dockerignore", img_notes)

    def test_dockerfile_and_env_file_secret_redaction(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "Dockerfile").write_text(
                "FROM python:3.12-slim\n"
                "COPY --from=ghcr.io/blaxel-ai/sandbox:latest /sandbox-api /usr/local/bin/sandbox-api\n"
                "WORKDIR /blaxel/work\n"
                "ENV APP_HOST=0.0.0.0\n"
                'ENTRYPOINT ["/usr/local/bin/sandbox-api", "--user", "builder"]\n'
            )
            secret_token = "bl_super_secret_token_987654"
            (root / ".env").write_text(f"BL_API_KEY={secret_token}\nBL_WORKSPACE=my-ws\nBLAXEL_STANDBY_READY_FILE=/tmp/ready\n")
            res = pf.scan_code(root)
            ids = set(res["findings"])
            for fid in ("images", "non-root", "bl-env-paths", "ipv4-egress", "sso-accounts", "lifecycle-signals"):
                self.assertIn(fid, ids, fid)
            serialized = json.dumps(pf.to_json(res["findings"], {}))
            self.assertNotIn(secret_token, serialized)

    def test_pause_resume_archive_applications_and_ipv4(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "ops.py").write_text(
                "from blaxel.core import SandboxInstance, ApplicationInstance, SyncSandboxInstance\n"
                "sb = SyncSandboxInstance.get('box')\n"
                "sb.archive()\n"
                "sb.unarchive()\n"
                "requests.post(f'{url}/standby')\n"
                "requests.post(f'{url}/resume')\n"
                "sb.process.exec({'command': 'curl -4 https://api.example.com'})\n"
                "ApplicationInstance.create({'name': 'frontend'})\n"
            )
            ids = set(pf.scan_code(root)["findings"])
            for fid in ("sandbox-core", "archive", "pause-resume", "ipv4-egress", "other-blaxel"):
                self.assertIn(fid, ids, fid)

    def test_proxy_with_only_domain_lists_is_policy_not_injection(self):
        root = Path(self.tmp.name) / "policy"
        root.mkdir()
        (root / "net.ts").write_text('import "@blaxel/core";\nconst n = { network: { proxy: { allowedDomains: ["registry.npmjs.org"] } } };\n')
        ids = set(pf.scan_code(root)["findings"])
        self.assertIn("network-policy", ids)
        self.assertNotIn("network-proxy", ids)

    def test_entrypoint_user_flag_is_found(self):
        root = Path(self.tmp.name) / "image"
        root.mkdir()
        (root / "entrypoint.sh").write_text('#!/bin/sh\nexec /usr/local/bin/sandbox-api --user builder "$@"\n')
        self.assertIn("non-root", pf.scan_code(root)["findings"])

    def test_code_hits_come_before_docs(self):
        hits = self.scan["findings"]["snapshots-fork"].hits
        self.assertTrue(hits[0].where.startswith("src/"), hits[0].where)

    def test_image_notes_map_hub_images(self):
        notes = self.scan["findings"]["images"].notes
        self.assertIn("blaxel/nextjs:latest -> baseten/nextjs:latest", notes)
        self.assertIn("blaxel/py-app:latest -> baseten/py-app:latest", notes)
        self.assertFalse(any("blaxel/core" in n for n in notes), notes)

    def test_summary_never_blocks(self):
        line = pf.summary_line(self.scan["findings"])
        self.assertIn("Nothing blocks the move", line)
        out = pf.to_json(self.scan["findings"], {})
        self.assertIs(out["blocking"], False)

    def test_table_leads_with_missing(self):
        table = pf.render_table(self.scan["findings"])
        rows = [r for r in table.splitlines() if r.startswith("| ") and not r.startswith(("| Status", "| -"))]
        self.assertTrue(rows[0].startswith("| MISSING"), rows[0])


class MatrixAndReadOnlyTest(unittest.TestCase):
    def test_feature_ids_unique_and_statuses_known(self):
        ids = [f.id for f in pf.FEATURES]
        self.assertEqual(len(ids), len(set(ids)))
        for f in pf.FEATURES:
            self.assertIn(f.status, pf.STATUS_LABEL, f.id)
            self.assertTrue(f.action and f.baseten, f.id)

    def test_missing_and_preview_features_say_what_to_do(self):
        for f in pf.FEATURES:
            if f.status in ("missing", "preview", "out-of-scope"):
                self.assertGreater(len(f.action), 25, f.id)
        drive_feat = pf.FEATURES_BY_ID["drives"]
        self.assertEqual(drive_feat.status, "preview")
        self.assertIn("us-was-1", drive_feat.baseten)
        self.assertIn("eu-fra-1", drive_feat.baseten)
        self.assertIn("support@baseten.co", drive_feat.action)

    def test_map_image_all_15_builtins_and_unmapped(self):
        for img in pf.BASETEN_LIBRARY_IMAGES:
            mapped, _ = pf.map_image(f"blaxel/{img}:latest")
            self.assertEqual(mapped, f"baseten/{img}:latest")
        for missing in pf.UNMAPPED_BLAXEL_HUB_IMAGES:
            mapped, note = pf.map_image(f"blaxel/{missing}:latest")
            self.assertIsNone(mapped)
            self.assertIn("--build-image", note)
        self.assertIsNone(pf.map_image("ghcr.io/acme/custom:2")[0])

    def test_vcpus_follow_baseten_table(self):
        self.assertEqual(pf.vcpus_for(2048), 1)
        self.assertEqual(pf.vcpus_for(4096), 2)
        self.assertEqual(pf.vcpus_for(8192), 4)
        self.assertEqual(pf.vcpus_for(16384), 6)
        self.assertEqual(pf.vcpus_for(32768), 8)
        self.assertEqual(pf.vcpus_for(65536), 16)
        self.assertEqual(pf.vcpus_for(131072), 32)

    def test_blaxel_api_is_strictly_read_only(self):
        src = inspect.getsource(pf.BlaxelAPI)
        self.assertIn('method="GET"', src)
        for verb in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertNotIn(f'"{verb}"', src)


class InspectSandboxTest(unittest.TestCase):
    def test_live_sandbox_findings_and_multi_volume(self):
        sb = sandbox_json(diskPercent=60, extraArgs=["quiet"])
        sb["spec"]["network"] = {"allowedDomains": ["example.com"], "egress": {"mode": "dedicated"}}
        sb["spec"]["volumes"] = [
            {"name": "data1", "mountPath": "/data1"},
            {"name": "data2", "mountPath": "/data2"},
            {"name": "scratch", "type": "ephemeral", "mountPath": "/tmp/s"},
        ]
        sb["spec"]["drives"] = [{"name": "shared"}]
        api = FakeAPI({
            "/sandboxes/demo": sb,
            "/sandboxes/demo/previews": [
                {"metadata": {"name": "web"}, "spec": {"port": 3000, "public": True, "customDomain": "app.example.com", "responseHeaders": {"Access-Control-Allow-Origin": "*"}}},
                {"metadata": {"name": "session-abc"}, "spec": {"port": 8080}},
            ],
            "/sandboxes/demo/schedules": [{"name": "nightly"}],
            "/sandboxes/demo/snapshots": [{"name": "before-upgrade", "id": "snap_1"}],
        })
        findings: dict = {}
        pf.inspect_sandbox(api, "demo", findings)
        for fid in (
            "images",
            "memory-cpu",
            "disk-percent",
            "regions",
            "ports",
            "envs",
            "expiration",
            "kernel-args",
            "network-policy",
            "egress-ip",
            "snapshots-fork",
            "fork-dedicated-ip",
            "volumes",
            "multi-volume",
            "ephemeral-volumes",
            "drives",
            "previews",
            "preview-domains",
            "preview-cors",
            "sessions",
            "schedules",
        ):
            self.assertIn(fid, findings, fid)
        self.assertIn("4096 MB -> 2 vCPU on Baseten", findings["memory-cpu"].notes)

    def test_no_policy_warns_about_seven_days(self):
        sb = sandbox_json()
        del sb["spec"]["lifecycle"]
        findings: dict = {}
        pf.inspect_sandbox(FakeAPI({"/sandboxes/demo": sb}), "demo", findings)
        self.assertTrue(any("7 days" in n for n in findings["expiration"].notes))

    def test_missing_sandbox_raises(self):
        with self.assertRaises(RuntimeError):
            pf.inspect_sandbox(FakeAPI({}), "nope", {})

    def test_workspace_quota_snapshots_drives_vpcs_and_applications(self):
        sandboxes = [{"metadata": {"name": f"s{i}"}, "status": "DEPLOYED"} for i in range(12)]
        api = FakeAPI({
            "/sandboxes": sandboxes,
            "/snapshots": [{"name": "snap"}],
            "/drives": [{"metadata": {"name": "team-drive"}}],
            "/vpcs": [{"metadata": {"name": "prod-vpc"}}],
            "/applications": [{"metadata": {"name": "web-app"}}],
            "/volume_templates": [{"metadata": {"name": "seed-tpl"}}],
        })
        findings: dict = {}
        live = pf.inspect_workspace(api, [], False, findings)
        for fid in ("quotas", "snapshots-fork", "drives", "egress-ip", "fork-dedicated-ip", "other-blaxel", "volume-templates"):
            self.assertIn(fid, findings, fid)
        self.assertEqual(live["sandbox_count"], 12)

    def test_leftovers_name_everything_but_blaxel_defaults(self):
        trial = {"metadata": {"name": "sandbox-openai", "createdBy": ""}, "spec": {"sandbox": True}}
        mine = {"metadata": {"name": "my-model", "createdBy": "user:1"}, "spec": {}}
        api = FakeAPI({
            "/models": [trial, mine],
            "/jobs": [{"metadata": {"name": "nightly"}}],
            "/functions": [{"metadata": {"name": "search-mcp"}}],
            "/agents": [{"metadata": {"name": "bot"}}],
            "/applications": [{"metadata": {"name": "portal"}}],
        })
        findings: dict = {}
        pf.inspect_leftovers(api, findings)
        details = " ".join(h.detail for h in findings["other-blaxel"].hits)
        for name in ("my-model", "nightly", "search-mcp", "bot", "portal"):
            self.assertIn(name, details)
        self.assertNotIn("sandbox-openai", details)
        empty: dict = {}
        pf.inspect_leftovers(FakeAPI({"/models": [trial]}), empty)
        self.assertEqual(empty, {})


class BuildPlanAndSecurityTest(unittest.TestCase):
    def test_payload_and_external_id(self):
        plan = ms.build_plan(sandbox_json(diskPercent=60), plan_args(), workspace="acme-ws")
        p = plan["payload"]
        self.assertEqual(p["name"], "demo-box")
        self.assertEqual(p["image"], "baseten/base-image:latest")
        self.assertEqual(p["memory"], 4096)
        self.assertEqual(p["region"], "us-pdx-1")
        self.assertEqual(p["external_id"], "ext-123")
        self.assertTrue(p["create_if_not_exists"])
        self.assertEqual(p["ports"], [{"name": "web", "target": 3000, "protocol": "HTTP"}])
        self.assertEqual(p["envs"], [{"name": "APP_MODE", "value": "demo", "secret": True}])
        self.assertEqual(plan["read_inside"], ["API_TOKEN"])
        self.assertEqual(
            p["labels"],
            {
                "app": "demo",
                "migrated-from": "blaxel",
                "migrated-source-sandbox": "Demo_Box",
                "migrated-source-workspace": "acme-ws",
            },
        )
        self.assertEqual(p["lifecycle"]["expiration_policies"], [{"type": "TTL_IDLE", "value": "30m", "action": "DELETE"}])
        self.assertEqual(p["filesystem"], {"max_memory_usage": "60%"})
        self.assertEqual(plan["errors"], [])

    def test_flags_override_and_cpu_validation(self):
        plan = ms.build_plan(
            sandbox_json(),
            plan_args(
                to="target",
                image="sandbox/mine:1",
                cpu=4,
                region="eu-fra-1",
                plain_env=["APP_MODE"],
                idle_ttl="2h",
                max_age="30d",
                baseten_volume="vol:/data:ro",
            ),
        )
        p = plan["payload"]
        self.assertEqual((p["name"], p["image"], p["cpu"], p["region"]), ("target", "sandbox/mine:1", 4, "eu-fra-1"))
        self.assertFalse(p["envs"][0]["secret"])
        self.assertEqual(sorted(x["type"] for x in p["lifecycle"]["expiration_policies"]), ["TTL_IDLE", "TTL_MAX_AGE"])
        self.assertEqual(p["volumes"], [{"name": "vol", "mount_path": "/data", "read_only": True}])
        self.assertEqual(plan["errors"], [])

        bad_cpu = ms.build_plan(sandbox_json(memory=2048), plan_args(cpu=8))
        self.assertTrue(any("between 8192 and 65536" in e for e in bad_cpu["errors"]), bad_cpu["errors"])
        out_of_range = ms.build_plan(sandbox_json(), plan_args(cpu=64))
        self.assertTrue(any("between 1 and 32" in e for e in out_of_range["errors"]), out_of_range["errors"])

    def test_rejects_unsafe_copy_paths_and_bad_volume_arg(self):
        for bad in ("relative/path", "/srv/../etc", "/"):
            with self.assertRaises(ValueError):
                ms.validate_copy_path(bad)
        plan = ms.build_plan(sandbox_json(), plan_args(copy=["../escape"], baseten_volume="badformat", to="Invalid_Name"))
        self.assertEqual(len(plan["errors"]), 3, plan["errors"])

    def test_notes_for_what_does_not_carry_over_and_multi_volume(self):
        sb = sandbox_json(image="ghcr.io/acme/custom:2")
        del sb["spec"]["lifecycle"]
        sb["spec"]["region"] = "ap-tokyo-1"
        sb["spec"]["volumes"] = [{"name": "data1", "mountPath": "/data1"}, {"name": "data2", "mountPath": "/data2"}]
        plan = ms.build_plan(sb, plan_args())
        notes = " ".join(plan["notes"])
        not_moved = " ".join(plan["not_moved"])
        self.assertIsNone(plan["payload"]["image"])
        self.assertIn("--image", notes)
        self.assertIn("7 days", notes)
        self.assertIn("ap-tokyo-1", notes)
        self.assertIn("--copy /data1", not_moved)
        self.assertIn("at most 1 volume", not_moved)
        self.assertNotIn("region", plan["payload"])

    def test_build_image_plan(self):
        with tempfile.TemporaryDirectory() as d:
            plan = ms.build_plan(sandbox_json(image="acme-ws/sandbox/my-tpl:abc123"), plan_args(build_image=d, image_name=None))
        self.assertEqual(plan["build"], {"dir": d, "name": "my-tpl"})
        self.assertEqual(plan["payload"]["image"], "my-tpl:latest")
        bare = ms.build_plan(sandbox_json(image="acme-ws/sandbox/my-tpl:abc123"), plan_args())
        self.assertIsNone(bare["payload"]["image"])
        self.assertIn("--build-image", " ".join(bare["notes"]))

    def test_baseten_volume_sized_like_blaxel(self):
        sb = sandbox_json()
        sb["spec"]["volumes"] = [{"name": "data", "mountPath": "/data"}]
        plan = ms.build_plan(sb, plan_args(baseten_volume="keep:/data", copy=["/data"]), {"data": 2048})
        self.assertEqual(plan["volume"], {"name": "keep", "size": 2048, "region": "us-pdx-1"})
        self.assertEqual(plan["payload"]["volumes"], [{"name": "keep", "mount_path": "/data", "read_only": False}])
        self.assertEqual(plan["not_moved"], [])
        unsized = ms.build_plan(sb, plan_args(baseten_volume="keep:/data", copy=["/data"]))
        self.assertEqual(unsized["volume"]["size"], ms.DEFAULT_VOLUME_SIZE)

    def test_not_carried_over_includes_missing_and_preview_items(self):
        class Src:
            def processes(self):
                return [{"name": "web", "command": "npm start", "status": "running"}, {"command": "ls", "status": "completed"}]

        api = FakeAPI({
            "/sandboxes/demo-box/previews": [
                {"metadata": {"name": "web"}, "spec": {"port": 3000, "public": True}},
                {"metadata": {"name": "admin"}, "spec": {"port": 8000, "public": False}},
            ]
        })
        findings = {
            "schedules": pf.Finding(pf.FEATURES_BY_ID["schedules"]),
            "drives": pf.Finding(pf.FEATURES_BY_ID["drives"]),
        }
        findings["schedules"].hits.append(pf.Hit("sandbox:demo-box", "1 schedule(s)"))
        findings["drives"].hits.append(pf.Hit("workspace:ws", "1 drive(s): team-drive"))
        args = plan_args(sandbox="demo-box", previews=False, restart_processes=False)
        plan = ms.build_plan(sandbox_json(), args)
        out = ms.not_carried_over(findings, plan, args, api, Src())
        text = "\n".join(out)
        self.assertIn("Sandbox schedules (cron, at) (1 schedule(s)): no Baseten equivalent. Instead:", text)
        self.assertIn("Agent Drive (shared multi-sandbox storage) (1 drive(s): team-drive): private preview on Baseten. Instead:", text)
        self.assertIn("Files: no --copy given", text)
        self.assertIn("Previews (web, admin): not recreated without --previews", text)
        self.assertIn("Preview tokens (admin)", text)
        self.assertIn("Running processes (web)", text)

    def test_copy_quotes_paths_cleans_up_and_fails_on_mismatch(self):
        tree = {
            "/srv/my dir": {
                "path": "/srv/my dir",
                "files": [
                    {"path": "/srv/my dir/a.txt", "name": "a.txt", "permissions": "644"},
                    {"path": "/srv/my dir/run.sh", "name": "run.sh", "permissions": "755"},
                ],
                "subdirectories": [{"path": "/srv/my dir/sub", "name": "sub"}],
            },
            "/srv/my dir/sub": {
                "path": "/srv/my dir/sub",
                "files": [{"path": "/srv/my dir/sub/b.bin", "name": "b.bin", "permissions": "600"}],
                "subdirectories": [],
            },
            "/srv": {
                "path": "/srv",
                "files": [
                    {"path": "/srv/1.txt", "name": "1.txt", "permissions": "644"},
                    {"path": "/srv/2.txt", "name": "2.txt", "permissions": "644"},
                    {"path": "/srv/3.txt", "name": "3.txt", "permissions": "644"},
                ],
                "subdirectories": [],
            },
        }
        blobs = {
            "/srv/my dir/a.txt": b"alpha",
            "/srv/my dir/run.sh": b"#!/bin/sh\necho hi\n",
            "/srv/my dir/sub/b.bin": b"\x00\x01\x02",
            "/srv/1.txt": b"1",
            "/srv/2.txt": b"2",
            "/srv/3.txt": b"3",
        }

        class SrcRT:
            def __init__(self):
                self.cmds = []

            def exec(self, cmd, timeout_s=60):
                self.cmds.append(cmd)
                raise AssertionError("copy_path must stay read-only and never exec on Blaxel")

            def read_json(self, path):
                return tree[path]

            def download(self, path, dest):
                dest.write_bytes(blobs[path])

        class DstRT:
            def __init__(self, sha_override, files):
                self.sha_override = sha_override
                self.files = files
                self.cmds = []
                self.uploaded_sha = None
                self.uploaded_paths = []

            def exec(self, cmd, timeout_s=60):
                self.cmds.append(cmd)
                if "mktemp -d" in cmd:
                    return {"exitCode": 0, "stdout": "/tmp/blaxel-migrate-abc123\n"}
                if cmd.startswith("rm -rf"):
                    return {"exitCode": 0, "stdout": ""}
                sha = self.sha_override or self.uploaded_sha
                return {"exitCode": 0, "stdout": f"{sha}  /tmp/blaxel-migrate-abc123/archive.tgz\n{self.files}\n"}

            def upload(self, path, src):
                self.uploaded_paths.append(path)
                self.uploaded_sha = hashlib.sha256(src.read_bytes()).hexdigest()

        with tempfile.TemporaryDirectory() as d:
            src = SrcRT()
            dst = DstRT(None, 4)
            ok = ms.copy_path(src, dst, "/srv/my dir", d)
            self.assertEqual(src.cmds, [])
            self.assertEqual(dst.uploaded_paths, ["/tmp/blaxel-migrate-abc123/archive.tgz"])
            self.assertTrue(any("mktemp -d" in c for c in dst.cmds))
            self.assertTrue(any("'/srv/my dir'" in c for c in dst.cmds))
            self.assertTrue(any(c == "rm -rf /tmp/blaxel-migrate-abc123" for c in dst.cmds))
            self.assertEqual((ok["files_blaxel"], ok["files_baseten"]), (3, 4))
            bad_dst = DstRT("0" * 64, 3)
            with self.assertRaises(RuntimeError):
                ms.copy_path(SrcRT(), bad_dst, "/srv", d)
            self.assertTrue(any(c.startswith("rm -rf /tmp/blaxel-migrate-") for c in bad_dst.cmds))
            with self.assertRaises(RuntimeError):
                ms.copy_path(SrcRT(), DstRT(None, 2), "/srv", d)

    def test_long_names_fit_baseten(self):
        name = ms.baseten_name("A" * 48 + "_tail-of-a-long-blaxel-name")
        self.assertLessEqual(len(name), 49)
        self.assertRegex(name, r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")

    def test_redacted_hides_secret_values(self):
        plan = ms.build_plan(sandbox_json(), plan_args())
        self.assertEqual(ms.redacted(plan["payload"])["envs"][0]["value"], "****")
        self.assertEqual(plan["payload"]["envs"][0]["value"], "demo")

    def test_read_envs_recreate_previews_and_restart_processes(self):
        class RT:
            def __init__(self):
                self.started = []
                self.exec_calls = []

            def read_json(self, path):
                if path == "/bl/metadata":
                    return {"content": json.dumps({"generation": 2, "environment": {"API_TOKEN": "tok_secret_123", "BASETEN_API_KEY": "bt_should_skip"}})}
                if path == "/proc/self/environ":
                    return {"content": "FROM_PROC=proc_val\x00API_TOKEN=stale\x00"}
                raise ms.HTTPError(404, "not found", path)

            def exec(self, cmd, timeout_s=60):
                self.exec_calls.append(cmd)
                if cmd.startswith("test -d /srv"):
                    return {"exitCode": 0, "stdout": ""}
                if cmd.startswith("test -d /blaxel"):
                    return {"exitCode": 1, "stdout": ""}
                return {"exitCode": 1, "stdout": ""}

            def processes(self):
                return [
                    {"name": "web", "command": "python3 -m http.server 3000 --bind 0.0.0.0", "status": "running", "workingDir": "/srv"},
                    {"name": "worker", "command": "python3 -c 'import time; time.sleep(60)'", "status": "running", "workingDir": "/blaxel", "timeout": 120},
                    {"name": "done", "command": "echo hi", "status": "completed"},
                ]

            def start(self, body):
                self.started.append(body)
                return {"name": body.get("name"), "pid": 42}

        class FakeBT:
            def __init__(self):
                self.previews = []

            def create_preview(self, sandbox, body):
                self.previews.append((sandbox, body))
                return {"name": body["name"], "url": f"https://{body['name']}.preview.b10.co"}

        src = RT()
        found, missing = ms.read_envs(src, ["API_TOKEN", "FROM_PROC", "BASETEN_API_KEY", "MISSING_KEY", "BAD-KEY!"], [])
        self.assertEqual(src.exec_calls, [])
        self.assertEqual(
            found,
            [
                {"name": "API_TOKEN", "value": "tok_secret_123", "secret": True},
                {"name": "FROM_PROC", "value": "proc_val", "secret": True},
            ],
        )
        self.assertEqual(missing, ["BASETEN_API_KEY", "MISSING_KEY", "BAD-KEY!"])
        api = FakeAPI({
            "/sandboxes/src/previews": [
                {"metadata": {"name": "session-123"}, "spec": {"port": 8080}},
                {"metadata": {"name": "Web_UI"}, "spec": {"port": 3000, "public": True, "requestHeaders": {"X-Ok": "1"}, "responseHeaders": {"Access-Control-Allow-Origin": "*"}}},
                {"metadata": {"name": "Auth_API"}, "spec": {"port": 8000, "public": False, "requestHeaders": {"Authorization": "****", "X-Ok": "1"}}},
            ]
        })
        bt = FakeBT()
        created = ms.recreate_previews(api, bt, "src", "dst")
        self.assertEqual(len(created), 2)
        self.assertEqual(len(bt.previews), 1)
        self.assertEqual(bt.previews[0][1]["name"], "web-ui")
        self.assertEqual(bt.previews[0][1]["request_headers"], {"X-Ok": "1"})
        skipped = [c for c in created if c.get("skipped")]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["name"], "auth-api")
        self.assertEqual(skipped[0]["masked_request_headers"], ["Authorization"])
        class EmptyDst(RT):
            def processes(self):
                return []

        dst = EmptyDst()
        restarted = ms.restart_running_processes(src, dst)
        self.assertEqual(len(restarted), 2)
        self.assertEqual(dst.started[0].get("workingDir"), "/srv")
        self.assertEqual(dst.started[0].get("timeout"), 0)
        self.assertEqual(dst.started[1].get("timeout"), 120)
        self.assertNotIn("workingDir", dst.started[1])
        self.assertIn("/blaxel", restarted[1].get("note", ""))
        self.assertIn("warning", restarted[0])
        self.assertIn("$HOST", restarted[0]["warning"])
        rerun_dst = RT()
        rerun = ms.restart_running_processes(src, rerun_dst)
        self.assertEqual(rerun_dst.started, [])
        self.assertEqual([(r["name"], r.get("already_running")) for r in rerun], [("web", True), ("worker", True)])

        class HostSrc(RT):
            def processes(self):
                return [{"name": "web", "command": 'python3 -m http.server 3000 --bind "${HOST:-0.0.0.0}"', "status": "running"}]

        host_restarted = ms.restart_running_processes(HostSrc(), EmptyDst())
        self.assertNotIn("warning", host_restarted[0])

    def test_unmapped_image_is_listed_as_not_carried_over(self):
        plan = ms.build_plan(sandbox_json(image="blaxel/node-slim:latest"), plan_args())
        self.assertIsNone(plan["payload"]["image"])
        self.assertTrue(any(m.startswith("Image: blaxel/node-slim:latest") for m in plan["not_moved"]))
        self.assertFalse(any(m.startswith("Image:") for m in ms.build_plan(sandbox_json(), plan_args())["not_moved"]))

    def test_workspace_lists_prefix_schedules_and_mark_truncation(self):
        api = FakeAPI({
            "/drives": [{"metadata": {"name": f"d{i}"}} for i in range(6)],
            "/schedules": [
                {"metadata": {"name": "schedule-0"}, "sandboxName": "box-a"},
                {"id": "schedule-0", "sandbox": "box-b", "type": "cron"},
            ],
        })
        findings: dict = {}
        pf.inspect_leftovers(api, findings)
        self.assertEqual(findings["drives"].hits[0].detail, "6 drive(s): d0, d1, d2, d3, d4, ...")
        self.assertEqual(findings["schedules"].hits[0].detail, "2 schedule(s): box-a/schedule-0, box-b/schedule-0")
        self.assertEqual(pf.name_list(["a", "b"]), "a, b")

    def test_multipart_body_and_cli_preflight_idempotency(self):
        body, ctype = ms.multipart_body("file", "archive.tgz", b"abc123")
        self.assertIn("multipart/form-data; boundary=", ctype)
        self.assertIn(b'name="file"; filename="archive.tgz"', body)
        self.assertIn(b"abc123", body)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "services" / "web").mkdir(parents=True)
            (root / "services" / "web" / "index.ts").write_text("console.log('unrelated');\n")
            (root / "services" / "sandbox").mkdir(parents=True)
            (root / "services" / "sandbox" / "blaxel.toml").write_text(
                'name = "sb"\ntype = "sandbox"\n[network]\nallowedDomains = ["pypi.org"]\n[network.proxy]\nstandby = true\nsecrets = ["{{SECRET:OPENAI_API_KEY}}"]\n'
            )
            (root / "services" / "sandbox" / "workflow.yaml").write_text(
                "name: deploy\nsteps:\n  - run: bl deploy --yes\n  - run: bl fork sb sb2\n"
            )
            r1 = pf.to_json(pf.scan_code(root)["findings"], {})
            r2 = pf.to_json(pf.scan_code(root)["findings"], {})
            self.assertEqual(r1, r2)
            ids = {f["id"] for f in r1["features"]}
            for fid in ("sandbox-core", "network-policy", "network-proxy", "pause-resume", "snapshots-fork"):
                self.assertIn(fid, ids, fid)
            self.assertEqual(pf.main([str(root / "does-not-exist")]), 2)

    def test_dockerfile_sandbox_api_copy_does_not_false_positive_blaxel_path_and_leftover_fork_caught(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "Dockerfile").write_text(
                "FROM python:3.12-slim\n"
                "COPY --from=ghcr.io/blaxel-ai/sandbox:latest /sandbox-api /usr/local/bin/sandbox-api\n"
                "WORKDIR /app\n"
                'ENTRYPOINT ["/usr/local/bin/sandbox-api"]\n'
            )
            (root / "ported_with_fork.ts").write_text(
                'import { SandboxClient } from "@basetenlabs/sandbox";\n'
                'const client = new SandboxClient({ apiKey: process.env.BASETEN_API_KEY! });\n'
                'const sandbox = await client.create({ name: "a", image: "baseten/base-image:latest" });\n'
                'const f = await sandbox.fork({ name: "b" });\n'
            )
            res = pf.scan_code(root)
            ids = set(res["findings"])
            self.assertIn("images", ids)
            self.assertNotIn("bl-env-paths", ids)
            self.assertIn("snapshots-fork", ids)

    def test_gap1_declarative_yaml_manifests_and_k8s_no_false_positive(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "blaxel-stack.yaml").write_text(
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: Sandbox\n"
                "metadata:\n"
                "  name: very_long_blaxel_sandbox_manifest_name_exceeding_forty_nine_chars\n"
                "spec:\n"
                "  region: us-pdx-1\n"
                "  vpc: corp-vpc\n"
                "  runtime:\n"
                "    image: blaxel/tailscale:latest\n"
                "    memory: 8192\n"
                "    diskPercent: 70\n"
                "    generation: mk2\n"
                "    ttl: 24h\n"
                "    terminationGracePeriodSeconds: 20\n"
                "    ports:\n"
                "      - name: web\n"
                "        target: 3000\n"
                "    envs:\n"
                "      - name: DB_PASS\n"
                "        value: ${secrets.DB_PASS}\n"
                "    extraArgs:\n"
                "      iptables: enabled\n"
                "  volumes:\n"
                "    - name: v1\n"
                "      mountPath: /data1\n"
                "    - name: v2\n"
                "      mountPath: /data2\n"
                "    - name: tmp\n"
                "      type: ephemeral\n"
                "      mountPath: /scratch\n"
                "  drives:\n"
                "    - name: shared\n"
                "  network:\n"
                "    allowedDomains:\n"
                "      - pypi.org\n"
                "    proxy:\n"
                "      standby: true\n"
                "      routing:\n"
                "        - destinations: [api.openai.com]\n"
                "          headers:\n"
                "            Authorization: Bearer {{SECRET:OPENAI_KEY}}\n"
                "            X-Req: '{{FUNC:uuid()}}'\n"
                "---\n"
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: Volume\n"
                "metadata:\n"
                "  name: v1\n"
                "spec:\n"
                "  region: ap-tokyo-1\n"
                "  template: starter:latest\n"
                "---\n"
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: VolumeTemplate\n"
                "metadata:\n"
                "  name: starter\n"
                "---\n"
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: Drive\n"
                "metadata:\n"
                "  name: shared\n"
                "spec:\n"
                "  region: us-pdx-1\n"
                "  permissions:\n"
                "    - path: /team\n"
                "      mode: read\n"
                "---\n"
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: Policy\n"
                "metadata:\n"
                "  name: eu-only\n"
                "---\n"
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: IntegrationConnection\n"
                "metadata:\n"
                "  name: openai-conn\n"
                "---\n"
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: CustomDomain\n"
                "metadata:\n"
                "  name: preview.example.com\n"
                "---\n"
                "apiVersion: blaxel/v1alpha1\n"
                "kind: Function\n"
                "metadata:\n"
                "  name: code-mode-fn\n"
                "spec:\n"
                "  integrationConnections:\n"
                "    - openai-conn\n"
                "  runtime:\n"
                "    image: blaxel/code-mode:latest\n"
                "    generation: mk3\n"
            )
            (root / "deploy.sh").write_text("#!/usr/bin/env bash\nbl apply -f blaxel-stack.yaml\n")
            res = pf.scan_code(root)
            ids = set(res["findings"])
            for fid in (
                "declarative-manifests",
                "sandbox-core",
                "name-length",
                "regions",
                "images",
                "memory-cpu",
                "disk-percent",
                "generations",
                "ports",
                "envs",
                "workspace-secrets",
                "expiration",
                "lifecycle-signals",
                "kernel-args",
                "volumes",
                "multi-volume",
                "ephemeral-volumes",
                "volume-templates",
                "drives",
                "drive-permissions",
                "network-policy",
                "network-proxy",
                "pause-resume",
                "egress-ip",
                "policies",
                "integration-connections",
                "preview-domains",
                "other-blaxel",
            ):
                self.assertIn(fid, ids, fid)
            self.assertTrue(any("us-pdx-1" in n for n in res["findings"]["drives"].notes))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "k8s.yaml").write_text(
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\nspec:\n  replicas: 2\n"
            )
            res = pf.scan_code(root)
            self.assertEqual(res["files_with_blaxel"], 0)
            self.assertEqual(res["findings"], {})

    def test_gap2_framework_adapters_host_plugins_and_connections(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "adapters.ts").write_text(
                'import { blTools } from "@blaxel/langgraph";\n'
                'import { blModel } from "@blaxel/vercel";\n'
                'import { BlaxelSandbox } from "@mastra/blaxel";\n'
                'import { BlaxelSandboxClient } from "@openai/agents-extensions/sandbox/blaxel";\n'
                'import { createSandbox } from "@computesdk/blaxel";\n'
            )
            (root / "adapters.py").write_text(
                "from blaxel.crewai import bl_tools\n"
                "from blaxel.pydantic import bl_model\n"
                "from blaxel.googleadk import bl_tools as adk_tools\n"
                "from blaxel.openai import bl_model as oai_model\n"
            )
            (root / "herdr.json").write_text(json.dumps({"plugins": ["blaxel.sandbox"], "provider": "blaxel"}))
            (root / "setup.sh").write_text(
                "herdr plugin install blaxel-ai/herdr-blaxel-sandbox-plugin\n"
                "dsh-blaxel web\n"
                "openshell-driver-blaxel start\n"
                "bl get integrationconnections\n"
            )
            ids = set(pf.scan_code(root)["findings"])
            for fid in ("framework-adapters", "host-plugins", "integration-connections", "mcp", "other-blaxel"):
                self.assertIn(fid, ids, fid)

    def test_gap3_service_accounts_ci_secrets_policies_sharing_and_sso(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sa_secret = "Y2xpZW50X2lkOnN1cGVyX3NlY3JldF9rZXk="
            (root / ".env.ci").write_text(f"BL_CLIENT_CREDENTIALS={sa_secret}\n")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "release.yml").write_text(
                "name: release\njobs:\n  push:\n    steps:\n"
                "      - uses: blaxel-ai/bl-action@v1\n"
                "      - run: bl share image sandbox/app --workspace prod\n"
                "      - run: bl get policies\n"
            )
            (root / "auth.ts").write_text(
                'const tokenUrl = "https://api.blaxel.ai/v0/oauth/token";\n'
                'const body = { grant_type: "client_credentials" };\n'
                'const ssoTxt = "_blaxel-sso-verification.example.com";\n'
                'const secUrl = "https://api.blaxel.ai/v0/secrets";\n'
                'const domUrl = "https://api.blaxel.ai/v0/customdomains";\n'
            )
            res = pf.scan_code(root)
            ids = set(res["findings"])
            for fid in (
                "service-accounts",
                "ci-github-action",
                "image-sharing",
                "policies",
                "sso-accounts",
                "workspace-secrets",
                "preview-domains",
            ):
                self.assertIn(fid, ids, fid)
            self.assertNotIn(sa_secret, json.dumps(pf.to_json(res["findings"], {})))

    def test_gap4_drive_s3_and_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "drive.ts").write_text(
                'import { DriveInstance } from "@blaxel/core";\n'
                'const drive = await DriveInstance.create({ name: "shared", permissions: [{ path: "/docs", mode: "read", labels: { team: "ml" } }] });\n'
                'console.log(drive.state?.s3Url, "https://s3.blaxel.ai/bucket");\n'
            )
            ids = set(pf.scan_code(root)["findings"])
            for fid in ("drives", "drive-s3", "drive-permissions"):
                self.assertIn(fid, ids, fid)

    def test_gap5_telemetry_log_streaming_and_billing_explorer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env.telemetry").write_text("BL_ENABLE_OPENTELEMETRY=true\n")
            (root / "obs.ts").write_text(
                'import "@blaxel/telemetry";\n'
                'import { SandboxInstance } from "@blaxel/core";\n'
                'const sb = await SandboxInstance.get("web");\n'
                'sb.process.streamLogs("srv", { onLog: console.log });\n'
                'await fetch("https://api.blaxel.ai/v0/accounts/acc_1/metrics?groupBy=billing_dimension");\n'
            )
            (root / "obs.py").write_text("import blaxel.telemetry\n")
            (root / "tail.sh").write_text("bl logs sandbox web -f\n")
            ids = set(pf.scan_code(root)["findings"])
            for fid in ("telemetry-otel", "sandbox-log-streaming", "billing-explorer"):
                self.assertIn(fid, ids, fid)

    def test_gap6_ide_mcp_configs_and_agents_md_without_baseten_false_positives(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".cursor").mkdir()
            (root / ".mcp.json").write_text(
                json.dumps({"mcpServers": {"blaxel": {"args": ["mcp"], "command": "bl"}}})
            )
            (root / ".cursor" / "mcp.json").write_text(
                json.dumps({"mcpServers": {"bl": {"url": "https://api.blaxel.ai/v0/mcp"}}})
            )
            (root / "claude_desktop_config.json").write_text(
                json.dumps({"mcpServers": {"bl": {"url": "https://mcp.blaxel.ai"}}})
            )
            (root / "opencode.json").write_text(
                json.dumps(
                    {
                        "mcp": {
                            "bl_local": {"command": ["bl", "mcp"]},
                            "bl_docs": {"url": "https://docs.blaxel.ai/mcp"},
                        }
                    }
                )
            )
            (root / "AGENTS.md").write_text("Run `bl setup` and `bl skills install` for blaxel-cli and blaxel-sdk.\n")
            res = pf.scan_code(root)
            self.assertIn("dev-agent-setup", res["findings"])
            wheres = {h.where for h in res["findings"]["dev-agent-setup"].hits}
            for fn in (".mcp.json", ".cursor/mcp.json", "claude_desktop_config.json", "opencode.json", "AGENTS.md"):
                self.assertIn(fn, wheres, wheres)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".mcp.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "baseten": {"url": "https://api.baseten.co/mcp"},
                            "baseten_docs": {"url": "https://docs.baseten.co/mcp"},
                        }
                    }
                )
            )
            (root / "AGENTS.md").write_text("Install skills with `npx skills add basetenlabs/baseten-skills -g -y`.\n")
            clean = pf.scan_code(root)
            self.assertEqual(clean["files_with_blaxel"], 0)
            self.assertEqual(clean["findings"], {})

    def test_gap7_generations_extra_hub_images_and_decision_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "blaxel.toml").write_text(
                'name = "legacy"\ntype = "sandbox"\nimage = "blaxel/node-slim:latest"\n'
                '[runtime]\ngeneration = "mk2"\nmemory = 4096\n'
            )
            (root / "dev.sh").write_text("bl chat my-agent\nbl serve --hotreload\n")
            res = pf.scan_code(root)
            ids = set(res["findings"])
            self.assertIn("generations", ids)
            self.assertIn("images", ids)
            self.assertIn("other-blaxel", ids)
            self.assertTrue(any("no Baseten built-in equivalent" in n for n in res["findings"]["images"].notes))
            prompt = pf.render_decision_prompt(res["findings"])
            self.assertIn("OUT OF SCOPE", prompt)
            self.assertIn("Ask the user how they want to proceed", prompt)
            j = pf.to_json(res["findings"], {})
            self.assertTrue(any(f["id"] == "other-blaxel" for f in j["requires_user_decision"]))

    def test_live_leftovers_expanded_probes_and_optional_http_errors(self):
        sb = sandbox_json()
        sb["nodeGeneration"] = "mk3.1"
        api = FakeAPI(
            {
                "/sandboxes": [sb],
                "/sandboxes/Demo_Box": sb,
                "/drives": [
                    {
                        "metadata": {"name": "team-drive"},
                        "spec": {"permissions": [{"path": "/", "mode": "read"}]},
                        "state": {"s3Url": "https://s3.blaxel.ai/team-drive"},
                    }
                ],
                "/integrations/connections": [{"metadata": {"name": "openai-prod"}}],
                "/secrets": [{"name": "STRIPE_KEY"}],
                "/policies": [{"metadata": {"name": "us-only"}}],
                "/customdomains": [{"metadata": {"name": "preview.acme.test"}}],
                "/service_accounts": [{"client_id": "sa_123"}],
                "/pending-image-shares": [{"id": "share_1"}],
                "/images": [{"metadata": {"name": "shared-img"}, "spec": {"sourceWorkspace": "upstream-ws"}}],
                "/egressgateways": [{"metadata": {"name": "nat-gw"}}],
                "/egressips": [{"metadata": {"name": "static-ip-1"}}],
                "/schedules": [{"name": "ws-nightly", "sandboxName": "other-sb"}],
            }
        )
        findings: dict = {}
        pf.inspect_workspace(api, ["Demo_Box"], False, findings)
        for fid in (
            "generations",
            "drives",
            "drive-permissions",
            "drive-s3",
            "integration-connections",
            "workspace-secrets",
            "policies",
            "preview-domains",
            "service-accounts",
            "image-sharing",
            "egress-ip",
            "schedules",
        ):
            self.assertIn(fid, findings, fid)
        for code in (403, 404, 405, 501):
            orig = pf.urllib.request.urlopen

            def raise_http(req, timeout=30, c=code):
                raise pf.urllib.error.HTTPError(req.full_url, c, "err", {}, None)

            pf.urllib.request.urlopen = raise_http
            try:
                live_api = pf.BlaxelAPI("ws", "tok")
                self.assertIsNone(live_api.get("/policies", optional=True))
            finally:
                pf.urllib.request.urlopen = orig
        not_moved = ms.not_carried_over(findings, ms.build_plan(sb, plan_args()), plan_args(), api, None)
        joined = "\n".join(not_moved)
        self.assertIn("outside Baseten Sandboxes scope", joined)
        self.assertIn("Agent Drive S3-compatible endpoint", joined)

    def test_http_error_strips_query_string_and_cli_omits_api_key_flag(self):
        err = ms.HTTPError(403, "denied", "https://storage.example.com/upload?X-Amz-Signature=secret123")
        self.assertEqual(err.url, "https://storage.example.com/upload")
        self.assertNotIn("secret123", str(err))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as pf_exit:
            pf.main(["--api-key", "tok"])
        self.assertEqual(pf_exit.exception.code, 2)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ms_exit:
            ms.main(["box", "--api-key", "tok"])
        self.assertEqual(ms_exit.exception.code, 2)

    def test_build_context_honors_dockerignore_and_blaxelignore(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "Dockerfile").write_text("FROM alpine\n")
            (root / ".dockerignore").write_text("*.key\nsecrets/\n!secrets/public.txt\n")
            (root / ".blaxelignore").write_text("creds.json\n**/private.pem\n")
            (root / "private.key").write_text("SECRET")
            (root / "creds.json").write_text("{}")
            (root / "app.py").write_text("print('ok')\n")
            (root / "secrets").mkdir()
            (root / "secrets" / "db.txt").write_text("pw")
            (root / "secrets" / "public.txt").write_text("pub")
            (root / "nested").mkdir()
            (root / "nested" / "private.pem").write_text("PEM")
            (root / "nested" / "keep.txt").write_text("ok")
            names = [arc for _, arc in ms.collect_build_files(root)]
            self.assertIn("Dockerfile", names)
            self.assertIn("app.py", names)
            self.assertIn("nested/keep.txt", names)
            self.assertIn("secrets/public.txt", names)
            self.assertNotIn("private.key", names)
            self.assertNotIn("creds.json", names)
            self.assertNotIn("secrets/db.txt", names)
            self.assertNotIn("nested/private.pem", names)

            (root / ".dockerignore").write_text("*\n!app.py\n")
            (root / ".blaxelignore").unlink()
            wildcard_names = [arc for _, arc in ms.collect_build_files(root)]
            self.assertEqual(wildcard_names, ["Dockerfile", "app.py"])

    def test_verify_existing_target_blocks_collision_and_allows_matching_resume(self):
        plan = ms.build_plan(sandbox_json(), plan_args(baseten_volume="vol:/data"), workspace="ws-a")

        class FakeBT:
            def __init__(self, existing):
                self.existing = existing

            def get(self, path):
                return self.existing

        self.assertIsNone(ms.verify_existing_target(FakeBT(None), plan))
        self.assertIsNone(ms.verify_existing_target(FakeBT({"status": "TERMINATED"}), plan))

        matching = {
            "status": "DEPLOYED",
            "region": "us-pdx-1",
            "memory": 4096,
            "image": "registry.baseten.co/baseten/base-image:latest",
            "volumes": [{"name": "vol", "mount_path": "/data", "read_only": False}],
            "labels": {
                "migrated-from": "blaxel",
                "migrated-source-sandbox": "Demo_Box",
                "migrated-source-workspace": "ws-a",
            },
        }
        self.assertEqual(ms.verify_existing_target(FakeBT(matching), plan), matching)

        for mutated in (
            {**matching, "labels": {"app": "unrelated"}},
            {**matching, "labels": {**matching["labels"], "migrated-source-workspace": "ws-b"}},
            {**matching, "labels": {**matching["labels"], "migrated-source-sandbox": "Other_Box"}},
            {**matching, "region": "eu-fra-1"},
            {**matching, "memory": 8192},
            {**matching, "image": "baseten/node:latest"},
            {**matching, "volumes": []},
        ):
            with self.assertRaises(ms.PreApplyError):
                ms.verify_existing_target(FakeBT(mutated), plan)

    def test_rejects_baseten_api_key_in_all_env_paths(self):
        sb = sandbox_json(
            envs=[
                {"name": "APP_MODE", "value": "demo"},
                {"name": "BASETEN_API_KEY", "value": "plain_key"},
                {"name": "API_TOKEN", "value": "${secrets.API_TOKEN}"},
            ]
        )
        plan = ms.build_plan(sb, plan_args())
        self.assertEqual([e["name"] for e in plan["payload"]["envs"]], ["APP_MODE"])
        self.assertEqual(plan["read_inside"], ["API_TOKEN"])
        self.assertEqual(plan["rejected_envs"], ["BASETEN_API_KEY"])
        self.assertTrue(any("BASETEN_API_KEY" in m for m in plan["not_moved"]))

        sb_masked = sandbox_json(envs=[{"name": "BASETEN_API_KEY", "value": "****"}])
        plan_masked = ms.build_plan(sb_masked, plan_args())
        self.assertEqual(plan_masked["read_inside"], [])
        self.assertNotIn("envs", plan_masked["payload"])
        self.assertEqual(plan_masked["rejected_envs"], ["BASETEN_API_KEY"])

        with tempfile.TemporaryDirectory() as d:
            envf = Path(d) / ".env"
            envf.write_text("BASETEN_API_KEY=leak\nAPI_TOKEN=supplied\n")
            plan_file = ms.build_plan(sandbox_json(), plan_args(env_file=str(envf)))
            self.assertTrue(any("BASETEN_API_KEY" in e for e in plan_file["errors"]))
            self.assertEqual(plan_file["read_inside"], [])

        plan_from_env = ms.build_plan(sandbox_json(), plan_args(env_from_env=["BASETEN_API_KEY"]))
        self.assertTrue(any("BASETEN_API_KEY" in e for e in plan_from_env["errors"]))

    def test_rejects_copy_overlapping_readonly_baseten_volume(self):
        for bad_copy in ("/data", "/data/sub", "/"):
            if bad_copy == "/":
                continue
            plan = ms.build_plan(sandbox_json(), plan_args(baseten_volume="vol:/data:ro", copy=[bad_copy]))
            self.assertTrue(any("overlaps read-only volume mount /data" in e for e in plan["errors"]), plan["errors"])
        parent_copy = ms.build_plan(sandbox_json(), plan_args(baseten_volume="vol:/data/sub:ro", copy=["/data"]))
        self.assertTrue(any("overlaps read-only volume mount /data/sub" in e for e in parent_copy["errors"]))
        sibling = ms.build_plan(sandbox_json(), plan_args(baseten_volume="vol:/data:ro", copy=["/data2", "/work"]))
        self.assertEqual(sibling["errors"], [])
        writable = ms.build_plan(sandbox_json(), plan_args(baseten_volume="vol:/data:rw", copy=["/data"]))
        self.assertEqual(writable["errors"], [])

    def test_masked_preview_headers_reported_in_dry_run_and_apply(self):
        api = FakeAPI({
            "/sandboxes/demo-box/previews": [
                {"metadata": {"name": "auth-api"}, "spec": {"port": 8000, "public": False, "requestHeaders": {"Authorization": "****"}}},
                {"metadata": {"name": "web"}, "spec": {"port": 3000, "public": True, "responseHeaders": {"X-Sig": "****"}}},
            ]
        })
        args = plan_args(sandbox="demo-box", previews=True)
        plan = ms.build_plan(sandbox_json(), args)
        out = "\n".join(ms.not_carried_over({}, plan, args, api, None))
        self.assertIn("Preview masked request headers (auth-api: Authorization)", out)
        self.assertIn("Preview masked response headers (web: X-Sig)", out)

    def test_apply_requires_resolved_envs_or_explicit_allow_missing_envs(self):
        sb_no_url = sandbox_json()
        sb_no_url["metadata"].pop("url", None)

        orig_auth = pf.resolve_blaxel_auth
        orig_api = pf.BlaxelAPI
        orig_bt = ms.Baseten
        orig_bt_key = os.environ.get("BASETEN_API_KEY")
        created_payloads = []

        class StubAPI:
            def __init__(self, ws, key):
                self.workspace = ws

            def get(self, path, optional=False):
                if path == "/sandboxes/demo-box":
                    return sb_no_url
                return []

        class StubBT:
            def __init__(self, key, team=None):
                pass

            def get(self, path):
                return None

            def create(self, payload):
                created_payloads.append(payload)
                return {"name": payload["name"], "url": "https://sb.b10.co", "status": "DEPLOYED", "labels": payload["labels"]}

            def headers(self):
                return {}

        try:
            pf.resolve_blaxel_auth = lambda ws=None: ("ws-test", "bl-tok")
            pf.BlaxelAPI = StubAPI
            ms.Baseten = StubBT
            os.environ["BASETEN_API_KEY"] = "test-key"

            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = ms.main(["demo-box", "--apply"])
            self.assertEqual(rc, 2)
            self.assertIn("API_TOKEN", err_buf.getvalue())
            self.assertIn("--allow-missing-envs", err_buf.getvalue())
            self.assertEqual(created_payloads, [])

            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc_allow = ms.main(["demo-box", "--apply", "--allow-missing-envs"])
            self.assertEqual(rc_allow, 0)
            self.assertIn("WARNING: omitted unresolved source env vars (--allow-missing-envs): API_TOKEN", out_buf.getvalue())
            self.assertEqual(len(created_payloads), 1)

            with tempfile.TemporaryDirectory() as d:
                envf = Path(d) / "secrets.env"
                envf.write_text("API_TOKEN=supplied_secret\n")
                out_buf2 = io.StringIO()
                with contextlib.redirect_stdout(out_buf2):
                    rc_file = ms.main(["demo-box", "--apply", "--env-file", str(envf), "--json"])
                self.assertEqual(rc_file, 0)
                parsed = json.loads(out_buf2.getvalue())
                self.assertNotIn("unread_envs", parsed)
                env_map = {e["name"]: e["value"] for e in created_payloads[-1]["envs"]}
                self.assertEqual(env_map["API_TOKEN"], "supplied_secret")
        finally:
            pf.resolve_blaxel_auth = orig_auth
            pf.BlaxelAPI = orig_api
            ms.Baseten = orig_bt
            if orig_bt_key is None:
                os.environ.pop("BASETEN_API_KEY", None)
            else:
                os.environ["BASETEN_API_KEY"] = orig_bt_key

    def test_yaml_manifest_indentless_volumes_sequence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "sandbox.yaml").write_text(
                "apiVersion: blaxel.ai/v1alpha1\n"
                "kind: Sandbox\n"
                "metadata:\n"
                "  name: indentless-sb\n"
                "spec:\n"
                "  volumes:\n"
                "  - name: v1\n"
                "    mountPath: /data1\n"
                "  - name: v2\n"
                "    mountPath: /data2\n"
                "  - name: tmp\n"
                "    type: ephemeral\n"
                "    mountPath: /scratch\n"
                "  drives:\n"
                "  - name: shared\n"
                "  network:\n"
                "    allowedDomains:\n"
                "    - pypi.org\n"
            )
            scan = pf.scan_code(root)
            ids = set(scan["findings"])
            self.assertIn("multi-volume", ids)
            self.assertIn("ephemeral-volumes", ids)
            self.assertIn("drives", ids)
            self.assertIn("network-policy", ids)


if __name__ == "__main__":
    unittest.main()
