#!/usr/bin/env python3
import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import tomllib
import urllib.error
import urllib.parse
import urllib.request

BLAXEL_API = "https://api.blaxel.ai/v0"

BASETEN_REGIONS = ("us-pdx-1", "us-was-1", "eu-lon-1", "eu-fra-1")
DRIVE_PREVIEW_REGIONS = ("us-was-1", "eu-fra-1")

BASETEN_LIBRARY_IMAGES = {
    "base-image",
    "astro",
    "chromium",
    "cua-xfce",
    "docker-in-sandbox",
    "expo",
    "lightpanda",
    "nextjs",
    "node",
    "playwright-chromium",
    "playwright-firefox",
    "py-app",
    "ts-app",
    "vite",
    "xfce-vnc",
}

UNMAPPED_BLAXEL_HUB_IMAGES = {
    "claude-code",
    "codex",
    "jupyter-notebook",
    "jupyter-server",
    "benchmark",
    "node-slim",
    "tailscale",
    "code-mode",
}

BLAXEL_PKG_NAMES = {
    "core",
    "sdk",
    "cli",
    "telemetry",
    "langgraph",
    "langchain",
    "vercel",
    "llamaindex",
    "mastra",
    "dsh-sandbox",
}

VCPU_TIERS = (
    (2048, 1),
    (4096, 2),
    (8192, 4),
    (16384, 6),
    (32768, 8),
    (65536, 16),
    (131072, 32),
)

STATUS_ORDER = {
    "missing": 0,
    "out-of-scope": 1,
    "preview": 2,
    "check": 3,
    "different": 4,
    "direct": 5,
    "same": 6,
}

STATUS_LABEL = {
    "missing": "MISSING",
    "out-of-scope": "OUT OF SCOPE",
    "preview": "PREVIEW",
    "check": "CHECK",
    "different": "DIFFERENT",
    "direct": "DIRECT",
    "same": "SAME",
}

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "target",
    "vendor",
    ".blaxel",
    ".baseten",
    ".cache",
}

CODE_EXTS = {
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".py",
    ".ipynb",
    ".go",
    ".sh",
    ".bash",
    ".zsh",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".tf",
    ".hcl",
}

DOC_EXTS = {".md", ".mdx", ".txt"}

BLAXEL_MARKER_RE = re.compile(
    r"@blaxel/|blaxel\.(?:core|telemetry|langgraph|crewai|openai|pydantic|googleadk|llamaindex|sandbox)|"
    r"blaxel-ai/(?:sdk-go|sandbox|agent-skills|agent-migration-skills|bl-action|blaxel-mcp-server|"
    r"herdr-blaxel-sandbox-plugin|openshell-blaxel|deepseek-harness-blaxel-sandbox|cma-blaxel-sandbox|"
    r"blaxel-openai-agents-api-cookbook|bl-controller|blaxel/blaxel)|"
    r"@mastra/blaxel|@computesdk/blaxel|@openai/agents-extensions/sandbox/blaxel|openai-agents\[blaxel\]|"
    r"\b(?:SandboxInstance|SyncSandboxInstance|ApplicationInstance|SyncApplicationInstance|"
    r"DriveInstance|SyncDriveInstance|VolumeInstance|SyncVolumeInstance|ImageInstance|"
    r"CodeInterpreter|SyncCodeInterpreter|SecretInstance|SyncSecretInstance|"
    r"BlAgent|BlJobWrapper|BLModel|BlTools|BlaxelMcpServerTransport|"
    r"BlaxelSandbox|BlaxelSandboxClient|BlaxelSandboxClientOptions|"
    r"openshell-driver-blaxel|herdr-blaxel-sandbox-plugin|dsh-blaxel|"
    r"blModel|bl_model|blAgent|bl_agent|blTools|bl_tools)\b|"
    r"(?<![@/.])\bblaxel/[a-z0-9][a-z0-9._-]*|"
    r"apiVersion:\s*['\"]?blaxel(?:\.ai)?/|"
    r"blaxel\.toml|blaxel\.ai/install\.(?:sh|ps1)|(?:api|run|s3|mcp|docs|signin|app)\.blaxel\.ai|\.bl\.run|"
    r"\b(?:BL_API_KEY|BLAXEL_API_KEY|BLAXEL_MCP_API_KEY|BL_WORKSPACE|BL_TOKEN|BL_ENV|"
    r"BL_CLIENT_CREDENTIALS|BL_ENABLE_OPENTELEMETRY|BL_DEBUG_TELEMETRY|BL_INSTALL_TRACKING|"
    r"BL_SANDBOX_[A-Z0-9_]+|BLAXEL_STANDBY_READY_FILE)\b|"
    r"X-Blaxel-|Blaxel-Version|bl_preview_token|\{\{SECRET:|\{\{FUNC:|"
    r"_blaxel-sso-verification|blaxel-sso-verify|"
    r"(?<![A-Za-z0-9._-])/blaxel(?:/|(?![A-Za-z0-9_-]))|sandbox-api\s+--user|"
    r"\.(?:snapshots|sessions|schedules)\.|sandbox\.fork\s*\(|"
    r"\bblaxel-(?:cli|sdk|docs)\b|"
    r"[\"']provider[\"']\s*:\s*[\"']blaxel[\"']|^\s*provider:\s*[\"']?blaxel[\"']?\s*$|"
    r"\"command\"\s*:\s*(?:\[\s*\"[^\"]*\bbl\"\s*,\s*\"mcp\"|\"[^\"]*\bbl\"\s*,\s*\"args\"\s*:\s*\[\s*\"mcp\")|"
    r"(?:^|[\s;&|(\"'`])bl\s+(?:login|logout|workspaces|token|get|deploy|push|apply|delete|connect|run|logs|fork|drive|new|serve|chat|setup|mcp|skills|share|unshare|upgrade)\b",
    re.MULTILINE,
)

BL_IMAGE_RE = re.compile(r"(?<![@/.])\bblaxel/([a-z0-9][a-z0-9-]*)(?::([A-Za-z0-9._-]+))?")
ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?(BL_[A-Z0-9_]+|BLAXEL_[A-Z0-9_]+)\s*=", re.MULTILINE)
YAML_APIVERSION_RE = re.compile(r"(?m)^(\s*)apiVersion:\s*['\"]?blaxel(?:\.ai)?/[^\s#'\"]+")


@dataclass(frozen=True)
class Feature:
    id: str
    name: str
    status: str
    baseten: str
    action: str


@dataclass
class Hit:
    where: str
    detail: str
    is_doc: bool = False


@dataclass
class Finding:
    feature: Feature
    hits: list[Hit] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add_hit(self, where: str, detail: str, is_doc: bool = False) -> None:
        if any(h.where == where and h.detail == detail for h in self.hits):
            return
        self.hits.append(Hit(where=where, detail=detail, is_doc=is_doc))

    def add_note(self, note: str) -> None:
        if note and note not in self.notes:
            self.notes.append(note)


FEATURES: tuple[Feature, ...] = (
    Feature(
        "sandbox-core",
        "Sandboxes (create, get, list, update, delete)",
        "direct",
        "SandboxClient in @basetenlabs/sandbox, baseten.sandbox, baseten-go/sandbox, baseten sandbox CLI",
        "Replace SandboxInstance / SyncSandboxInstance / blaxel-ai/sdk-go calls with SandboxClient and pass apiKey explicitly.",
    ),
    Feature(
        "images",
        "Built-in and custom sandbox images",
        "direct",
        "15 baseten/<name>:latest library images, ImageBuilder, baseten sandbox image push",
        "Map blaxel/<name> to baseten/<name>:latest where available, rebuild custom or unmapped hub images via ImageBuilder or baseten sandbox image push --dir . --wait.",
    ),
    Feature(
        "memory-cpu",
        "Memory and vCPU sizing",
        "different",
        "memory 1024-262144 MiB (default 4096 = 2 vCPU); optional cpu 1-32 with 1024-8192 MiB/vCPU",
        "Verify vCPU tier for your memory (2048=1, 4096=2, 8192=4, 16384=6, 32768=8, 65536=16, 131072+=32) or set cpu explicitly within 1024-8192 MiB/vCPU.",
    ),
    Feature(
        "disk-percent",
        "In-memory filesystem size (diskPercent)",
        "different",
        "filesystem.max_memory_usage (default 80% of sandbox memory)",
        "Map diskPercent to filesystem.max_memory_usage (SDK filesystem.maxMemoryUsage / CLI --filesystem-max-memory-usage); Baseten defaults to 80%.",
    ),
    Feature(
        "generations",
        "Infrastructure generations (mk2, mk3, Carbon)",
        "different",
        "Single Carbon/microVM generation on Baseten Sandboxes (no generation field accepted)",
        "Remove runtime.generation (mk2/mk3) from configs; mk2 container workloads move to microVMs ($HOST binding, 4 regions), and Blaxel Carbon-only features (snapshots/forks, landlock/android kernels) have no Baseten equivalent.",
    ),
    Feature(
        "regions",
        "Sandbox regions",
        "different",
        "us-pdx-1, us-was-1, eu-lon-1, eu-fra-1, or 'auto'/omitted (query GET /v1/sandboxes/configuration)",
        "Keep supported regions, use 'auto' or omit region for default selection, and verify enabled org regions via GET /v1/sandboxes/configuration.",
    ),
    Feature(
        "ports",
        "Ports and $HOST binding",
        "different",
        "ports on create (API/SDK); port 80 rejected; 443 and 8080 must stay private (8080 is sandbox-api); bind apps to $HOST",
        "Bind servers to $HOST instead of 0.0.0.0 or localhost, avoid port 80 and sandbox-api port 8080, keep 443 private, and note CLI sandbox create has no --port flag.",
    ),
    Feature(
        "envs",
        "Environment variables and secrets",
        "different",
        "envs are secret by default (masked as ****); update replaces the entire set",
        "Pass secret: false / NonSecret: true / --plain-env for readable config, resend all real values on update (never ****), and never put BASETEN_API_KEY in sandbox env.",
    ),
    Feature(
        "workspace-secrets",
        "Workspace secrets and ${secrets.*} references",
        "different",
        "baseten org secret (team-scoped, for Models/Chains/Training) vs per-sandbox secret envs on Sandboxes",
        "Baseten Sandboxes do not interpolate workspace-level ${secrets.NAME} references; pass sandbox secrets directly via sandbox envs (secret by default) or move model/chain secrets to baseten org secret set.",
    ),
    Feature(
        "expiration",
        "Expiration and TTL policies",
        "different",
        "TTL_MAX_AGE, TTL_IDLE, DATE (action DELETE); default 7 days after creation",
        "Set explicit lifecycle.expiration_policies on every create (TTL_MAX_AGE / TTL_IDLE / DATE) so sandboxes do not inherit the 7-day default.",
    ),
    Feature(
        "filesystem",
        "Filesystem operations",
        "direct",
        "sandbox.fs (read/readBytes/write/writeBytes/writeTree/mkdir/list/remove/copy/find/grep/watch)",
        "Convert positional fs arguments to named options/kwargs; for CLI workflows without sandbox fs, use baseten sandbox exec or baseten api sandbox.",
    ),
    Feature(
        "processes",
        "Process execution and logs",
        "direct",
        "sandbox.process (exec/execStream/get/list/stop/kill/logs/streamLogs/wait/writeStdin/closeStdin)",
        "Use identifier for wait/stop/kill/logs, set keepAlive: true with timeout: 0 for indefinite background jobs, and note 120s sandbox URL timeout vs 60s preview timeout.",
    ),
    Feature(
        "sandbox-log-streaming",
        "Sandbox-wide log streaming (bl logs sandbox, /logs)",
        "different",
        "Per-process streaming via sandbox.process.streamLogs({ identifier }); sandbox-wide logs via cursor-paginated GET /v1/sandboxes/instances/{name}/logs (max 7d, no streaming, no CLI)",
        "Update sandbox.process.streamLogs / stream_logs to named identifier args for single processes; replace sandbox-wide bl logs sandbox -f with polling GET /v1/sandboxes/instances/{name}/logs (or baseten api management) or log forwarding inside the sandbox.",
    ),
    Feature(
        "previews",
        "Application previews and preview tokens",
        "different",
        "sandbox.previews (flat fields, private by default, ?preview_token=)",
        "Remove metadata/spec wrapper, set public explicitly, replace bl_preview_token / X-Blaxel-Preview-Token with ?preview_token=, and reissue private tokens after cutover.",
    ),
    Feature(
        "volumes",
        "Persistent sandbox volumes",
        "different",
        "client.volumes / baseten sandbox volume (max 1 per sandbox, 1 sandbox at a time, grow-only, same region)",
        "Use baseten sandbox volume (not baseten volume BDN sealed volumes), create in the sandbox region, poll until DEPLOYED, and attach at create time.",
    ),
    Feature(
        "multi-volume",
        "Multiple volumes per sandbox",
        "missing",
        "No GA equivalent (Baseten allows at most 1 sandbox volume per sandbox)",
        "Consolidate mounts into subdirectories on one sandbox volume, use private-preview Drives (us-was-1 / eu-fra-1), or sync secondary data through object storage.",
    ),
    Feature(
        "ephemeral-volumes",
        "Ephemeral volumes",
        "missing",
        "No equivalent",
        "Size sandbox memory and filesystem.max_memory_usage for scratch space, or create and delete a sandbox volume around the run.",
    ),
    Feature(
        "volume-templates",
        "Volume templates",
        "missing",
        "No equivalent",
        "Bake static starter files into a custom image, or run a one-time setup sandbox to populate a new Baseten sandbox volume.",
    ),
    Feature(
        "drives",
        "Agent Drive (shared multi-sandbox storage)",
        "preview",
        "Private preview (us-was-1 and eu-fra-1 only, runtime mount only via ManagementClient.drives + sandbox.drives)",
        "Request org allowlist via support@baseten.co and move mounting after create (no create-time mount or build cacheDrive), or use GA single-sandbox volumes / object storage.",
    ),
    Feature(
        "drive-s3",
        "Agent Drive S3-compatible endpoint (s3.blaxel.ai / s3Url)",
        "missing",
        "No S3 endpoint on Baseten Drives",
        "Store shared objects directly in AWS S3, Cloudflare R2, or GCS when external S3 client access (aws s3, boto3, AWS SDK) is required, and access or sync them from inside Baseten Sandboxes.",
    ),
    Feature(
        "drive-permissions",
        "Agent Drive per-sandbox ACL permissions",
        "missing",
        "No per-sandbox Drive ACLs (Baseten Drives are team-scoped with no path or label rules)",
        "Separate sensitive data into distinct Baseten teams, use single-sandbox volumes, or enforce per-workload IAM policies on AWS S3 / GCS instead of Drive permission rules.",
    ),
    Feature(
        "declarative-manifests",
        "Declarative YAML manifests and bl apply GitOps",
        "different",
        "No declarative YAML apply engine (use baseten sandbox create CLI, SDK calls, or IaC wrapper)",
        "Translate apiVersion: blaxel.ai/v1alpha1 (or blaxel/v1alpha1) manifests and bl apply -f workflows into baseten sandbox create commands or SDK scripts; non-Sandbox kinds are flagged separately.",
    ),
    Feature(
        "snapshots-fork",
        "Snapshots, restore, and fork",
        "missing",
        "No equivalent",
        "Bake reusable baseline environments into custom images with ImageBuilder or baseten sandbox image push, or copy directories with scripts/migrate_sandbox.py --copy.",
    ),
    Feature(
        "fork-dedicated-ip",
        "Fork combined with dedicated egress IP",
        "missing",
        "No equivalent (neither forks nor dedicated egress IPs exist on Baseten)",
        "Replace forked templates with versioned custom images and route fixed-IP outbound requests through an external proxy or NAT gateway you control.",
    ),
    Feature(
        "pause-resume",
        "Explicit pause, standby, resume, and CRIU API",
        "missing",
        "No explicit pause/resume API (Baseten enters standby on idle and wakes automatically on next request)",
        "Remove explicit POST /standby and POST /resume calls, rely on automatic standby/wake, use keepAlive: true to prevent idle pause, or persist via volumes / archive export.",
    ),
    Feature(
        "lifecycle-signals",
        "Lifecycle signals and standby grace periods",
        "missing",
        "No equivalent (no terminationGracePeriodSeconds, standbyGracePeriodSeconds, SIGUSR2, or BLAXEL_STANDBY_READY_FILE)",
        "Flush state explicitly via process.exec before idle or delete, or write state continuously to a mounted sandbox volume.",
    ),
    Feature(
        "archive",
        "Archive and unarchive",
        "missing",
        "No management archive API (runtime POST /archive/export only)",
        "Call POST <sandbox.url>/archive/export to your own presigned S3/object-storage URL and unpack into a new sandbox later, or store data on a sandbox volume.",
    ),
    Feature(
        "sessions",
        "Sandbox sessions (fromSession)",
        "missing",
        "No equivalent",
        "Proxy browser calls through your own backend or issue a private preview token; never pass a sandbox access token to a browser.",
    ),
    Feature(
        "schedules",
        "Sandbox schedules (cron, at)",
        "missing",
        "No equivalent",
        "Run cron, GitHub Actions, Temporal, or your backend scheduler and call sandbox.process.exec on schedule.",
    ),
    Feature(
        "preview-domains",
        "Preview custom domains and prefix URLs",
        "missing",
        "No equivalent (server-assigned preview.url only)",
        "Put your own reverse proxy or CDN (Cloudflare, CloudFront, Nginx) in front of the Baseten preview.url.",
    ),
    Feature(
        "network-proxy",
        "Outbound proxy with secret/function injection ({{SECRET:...}}, {{FUNC:...}})",
        "missing",
        "No equivalent",
        "Pass short-lived, narrowly scoped credentials as secret envs (never BASETEN_API_KEY) or route sensitive third-party calls through your own backend proxy.",
    ),
    Feature(
        "network-policy",
        "Domain allow/deny lists and outbound firewall",
        "missing",
        "No declarative firewall (runtime DELETE /network/tunnel only for deny-all)",
        "Use DELETE <sandbox.url>/network/tunnel after setup for deny-all, or route egress through your own filtering proxy via HTTP_PROXY / HTTPS_PROXY.",
    ),
    Feature(
        "egress-ip",
        "Dedicated egress IPs and VPC",
        "missing",
        "No equivalent",
        "Route outbound traffic requiring a static allowlisted IP or VPC access through an external proxy or NAT gateway you control.",
    ),
    Feature(
        "ipv4-egress",
        "IPv4-only egress and static IP assumptions",
        "check",
        "No dedicated IPv4 egress pool; bind sandbox servers to $HOST or ::",
        "Test third-party endpoints that require IPv4 or IP allowlisting from a Baseten sandbox, route through an external IPv4 proxy if needed, and replace 0.0.0.0 binds with $HOST.",
    ),
    Feature(
        "kernel-args",
        "Custom kernel variants and extraArgs",
        "missing",
        "No equivalent (no iptables, tun, landlock, android, kernelExtensions, or kernelPreview flags)",
        "Test your workload on the default Baseten kernel; for Docker workloads use baseten/docker-in-sandbox:latest, and for Tailscale use userspace networking in a custom image.",
    ),
    Feature(
        "code-interpreter",
        "CodeInterpreter and Jupyter built-in images",
        "missing",
        "No equivalent",
        "Build a custom image with Python/Jupyter and /usr/local/bin/sandbox-api, then run code via process.exec or expose Jupyter behind a private preview.",
    ),
    Feature(
        "image-sharing",
        "Cross-workspace and cross-account image sharing",
        "missing",
        "No equivalent (Baseten sandbox images are scoped to a single team)",
        "Replace bl share image / bl unshare image and pending image shares by pushing the Dockerfile or registry image (baseten sandbox image push --team <TEAM>) into each target team.",
    ),
    Feature(
        "service-accounts",
        "Service accounts and OAuth client credentials",
        "different",
        "Team API keys (GA: baseten org api-key create, WORKSPACE_MANAGE_ALL) or Workload Identity Federation (Private Preview: POST /v1/auth/token, WorkloadIdentityCredentials)",
        "Replace BL_CLIENT_CREDENTIALS, OAuth client_credentials, and Blaxel service account keys with a Baseten Team API key (GA) or request WIF private preview via support@baseten.co.",
    ),
    Feature(
        "ci-github-action",
        "GitHub Actions CI (blaxel-ai/bl-action)",
        "different",
        "Install baseten CLI (Homebrew or release archive) with Team API key or GitHub Actions WIF OIDC",
        "Replace uses: blaxel-ai/bl-action with baseten CLI installation and BASETEN_API_KEY (Team API key) or GitHub Actions Workload Identity Federation (private preview: POST /v1/auth/token).",
    ),
    Feature(
        "sso-accounts",
        "Accounts, workspaces, Domain Capture, SSO, WorkOS, and SCIM",
        "different",
        "Blaxel account -> Baseten org; workspace -> team (teamId / --team / X-Team-Id); Enterprise WorkOS SSO/SCIM (1 SSO domain per org, 1 org per user)",
        "Pass teamId / --team when in multiple Baseten teams, check if already on a Baseten-managed workspace, and reconfigure Enterprise SSO/SCIM in Baseten (no self-serve DNS TXT Domain Capture auto-join).",
    ),
    Feature(
        "bl-env-paths",
        "Blaxel runtime paths and BL_* env vars",
        "check",
        "BL_* sandbox env vars are transitioning to BASETEN_SANDBOX_*; Base Image has wget (not curl)",
        "Replace BL_API_KEY with BASETEN_API_KEY, update hardcoded /blaxel paths and BL_* checks, and install curl in custom images if scripts require it.",
    ),
    Feature(
        "mcp",
        "Sandbox MCP tools",
        "different",
        "Direct MCP endpoint at <sandbox.url>/mcp with Bearer sandbox access token",
        "Replace blTools / bl_tools with an MCP client pointed at <sandbox.url>/mcp using a token from POST /v1/token (never BASETEN_API_KEY directly).",
    ),
    Feature(
        "dev-agent-setup",
        "Developer coding-agent setup (MCP servers, skills, bl setup)",
        "different",
        "npx skills add basetenlabs/baseten-skills -g -y, backend MCP https://api.baseten.co/mcp (OAuth), docs MCP https://docs.baseten.co/mcp",
        "Replace bl setup, bl mcp, api.blaxel.ai/v0/mcp, mcp.blaxel.ai, docs.blaxel.ai/mcp, and blaxel-cli/blaxel-sdk skills with Baseten's agent toolkit, remove old Blaxel MCP entries/skills, and update AGENTS.md / CLAUDE.md.",
    ),
    Feature(
        "framework-adapters",
        "Framework adapters (@blaxel/*, blaxel.*)",
        "out-of-scope",
        "OpenAI-compatible Baseten Model APIs (https://inference.baseten.co/v1) and standard MCP clients against <sandbox.url>/mcp",
        "Replace @blaxel/{langgraph,langchain,vercel,llamaindex,mastra} and blaxel.{langgraph,crewai,openai,pydantic,googleadk,llamaindex} with the framework's OpenAI-compatible client pointed at Baseten Model APIs and a standard MCP client for <sandbox.url>/mcp.",
    ),
    Feature(
        "host-plugins",
        "Sandbox host plugins and third-party Blaxel providers",
        "missing",
        "No drop-in Baseten plugin for Blaxel-specific host drivers yet",
        "Check whether your host (OpenClaw, NVIDIA OpenShell, Herdr, Omnara, DeepSeek Harness, ComputeSDK, Mastra BlaxelSandbox, OpenAI Agents BlaxelSandboxClient, n8n) supports Baseten Sandboxes or swap the provider adapter to @basetenlabs/sandbox / baseten.sandbox / baseten-go/sandbox.",
    ),
    Feature(
        "integration-connections",
        "Blaxel Integration Connections and managed OAuth",
        "out-of-scope",
        "No workspace IntegrationConnection registry (use Baseten Model APIs, Dedicated Inference, or pass provider credentials directly)",
        "Replace /integrations/connections, bl get integrationconnections, and kind: IntegrationConnection with Baseten Model APIs or provider credentials managed in your own backend/secrets.",
    ),
    Feature(
        "policies",
        "Blaxel governance policies (location, flavor, maxToken)",
        "out-of-scope",
        "No declarative Policy resource for Sandboxes (set explicit region per sandbox; enforce model limits at org/team or gateway layer)",
        "Replace kind: Policy, /policies, and bl get policies with explicit sandbox region selection and Baseten team/org RBAC or external token rate limiting.",
    ),
    Feature(
        "telemetry-otel",
        "Blaxel OpenTelemetry SDK (@blaxel/telemetry, blaxel.telemetry)",
        "missing",
        "Built-in OTLP log/metrics export, tracing, and Prometheus scrape cover Dedicated Inference / Chains / Training / Model APIs, not Baseten Sandboxes",
        "Replace @blaxel/telemetry, blaxel.telemetry, and BL_ENABLE_OPENTELEMETRY with standard OpenTelemetry SDKs exporting to your own OTLP collector; for sandbox runtime telemetry use GET /v1/sandboxes/instances/{name}/logs and /metrics.",
    ),
    Feature(
        "billing-explorer",
        "Blaxel Billing Explorer API (/accounts/{id}/metrics)",
        "missing",
        "GET /v1/billing/usage_summary and baseten org billing usage cover Dedicated Inference, Model APIs, Training, and Loops (max 31d), without Sandboxes or Drives breakdown",
        "Use GET /v1/billing/usage_summary (or baseten org billing usage) for Dedicated Inference, Model APIs, Training, and Loops spend; monitor sandbox usage via GET /v1/sandboxes/instances/{name}/metrics and the Baseten billing dashboard.",
    ),
    Feature(
        "preview-cors",
        "Preview CORS headers",
        "check",
        "preview response_headers",
        "Set response_headers on the Baseten preview and test an OPTIONS preflight before cutover.",
    ),
    Feature(
        "codegen",
        "Codegen fastapply and reranking",
        "check",
        "Runtime /codegen/fastapply and /codegen/reranking via rawApi / raw_api / API() only",
        "TS sandbox.codegen throws not implemented and Python/Go omit it; call /codegen/fastapply and /codegen/reranking via rawApi or HTTP and verify.",
    ),
    Feature(
        "non-root",
        "Non-root sandbox commands",
        "check",
        "sandbox-api --user in custom Dockerfile entrypoint",
        "Keep --user <USER> on /usr/local/bin/sandbox-api in the Dockerfile entrypoint and verify with whoami.",
    ),
    Feature(
        "name-length",
        "Sandbox or volume names over 49 chars / invalid chars",
        "different",
        "Baseten names: 1-49 chars matching ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$",
        "Shorten names over 49 characters and replace uppercase letters or underscores with hyphens (Blaxel allowed up to 63 chars).",
    ),
    Feature(
        "other-blaxel",
        "Non-sandbox Blaxel resources (agents, jobs, functions, models, applications)",
        "out-of-scope",
        "Not Baseten Sandboxes (use Model APIs, Dedicated Inference / Chains, Training Jobs, or external hosts)",
        "Migrate models to Baseten Model APIs or Dedicated Inference, applications/agents/MCP functions to Dedicated Inference or your backend, and jobs to Training Jobs or external runners.",
    ),
    Feature(
        "quotas",
        "Account sandbox, memory, and vCPU quotas",
        "check",
        "Per-account quotas enforced server-side (HTTP 429)",
        "Confirm your Baseten account sandbox count, memory, and vCPU limits via support@baseten.co before bulk migration.",
    ),
)

FEATURES_BY_ID = {f.id: f for f in FEATURES}

CODE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "sandbox-core",
        re.compile(
            r"\b(?:SandboxInstance|SyncSandboxInstance)\b|@blaxel/(?:core|sdk)\b|blaxel\.core\.sandbox\b|"
            r"github\.com/blaxel-ai/sdk-go|"
            r"(?:^|[\s;&|(])bl\s+(?:get|delete|connect|run|logs|apply)\s+sandbox(?:es)?\b",
            re.MULTILINE,
        ),
        "sandbox API or CLI usage",
    ),
    (
        "ci-github-action",
        re.compile(r"blaxel-ai/bl-action\b"),
        "blaxel-ai/bl-action GitHub Action",
    ),
    (
        "declarative-manifests",
        re.compile(r"(?:^|[\s;&|(\"'`])bl\s+apply\b", re.MULTILINE),
        "bl apply declarative workflow",
    ),
    (
        "images",
        re.compile(
            r"\bImageInstance\b|(?<![@/.])\bblaxel/[a-z0-9][a-z0-9-]*|ghcr\.io/blaxel-ai/sandbox|"
            r"(?:^|[\s;&|(])bl\s+(?:push|deploy|get\s+(?:images?|sandbox-hub))\b",
            re.MULTILINE,
        ),
        "sandbox image or build",
    ),
    (
        "image-sharing",
        re.compile(
            r"(?:^|[\s;&|(\"'`])bl\s+(?:share|unshare)(?:\s+image)?\b|/pending-image-shares\b|"
            r"/images/[^/\s]+/[^/\s]+/share\b|\bsourceWorkspace\b",
            re.MULTILINE,
        ),
        "cross-workspace image sharing",
    ),
    (
        "memory-cpu",
        re.compile(r'["\']?memory["\']?\s*[:=]\s*\d+|\bmemory\s*=\s*\d+'),
        "memory sizing",
    ),
    (
        "disk-percent",
        re.compile(r'["\']?diskPercent["\']?\s*[:=]|["\']?disk_percent["\']?\s*[:=]'),
        "diskPercent setting",
    ),
    (
        "generations",
        re.compile(
            r'["\']?(?:generation|nodeGeneration|node_generation)["\']?\s*[:=]\s*["\']?(?:mk[123](?:\.[01])?|carbon)["\']?|\bmk3\.1\b',
            re.IGNORECASE,
        ),
        "Blaxel infrastructure generation (mk2/mk3/Carbon)",
    ),
    (
        "regions",
        re.compile(r'["\']?region["\']?\s*[:=]\s*["\'][a-z0-9-]+["\']'),
        "region setting",
    ),
    (
        "ports",
        re.compile(r'["\']?ports["\']?\s*[:=]\s*\[|--bind\s+0\.0\.0\.0|\b0\.0\.0\.0:\d+'),
        "ports or 0.0.0.0 bind",
    ),
    (
        "envs",
        re.compile(
            r'["\']?envs["\']?\s*[:=]\s*[\[\{]|'
            r"\bupdate_envs\b|\bupdateEnvs\b|\bbl\s+deploy\b[^\n]*\s-s\s|--build-env-file\b"
        ),
        "sandbox envs or secrets",
    ),
    (
        "workspace-secrets",
        re.compile(
            r"\b(?:SecretInstance|SyncSecretInstance)\b|\$\{secrets\.[^}]+\}|/v0/secrets\b"
        ),
        "workspace secrets or ${secrets.*} reference",
    ),
    (
        "expiration",
        re.compile(
            r'["\']?(?:ttl|expirationPolicies|expiration_policies|ttl-max-age|ttl-idle)["\']?\s*[:=]|'
            r"\b(?:update_ttl|updateTtl|update_lifecycle|updateLifecycle)\b"
        ),
        "TTL or expiration policy",
    ),
    (
        "filesystem",
        re.compile(r"\.fs\.(?:read|write|ls|mkdir|rm|cp|find|grep|watch|writeTree|write_tree|readBinary|writeBinary)|/filesystem(?:/|-multipart)"),
        "filesystem calls",
    ),
    (
        "processes",
        re.compile(r"\.process\.(?:exec|wait|list|get|logs|stop|kill|stream)|/process(?:/|\b)|\bkeepAlive\b|\bkeep_alive\b|\bwaitForPorts\b|\bwait_for_ports\b"),
        "process execution",
    ),
    (
        "sandbox-log-streaming",
        re.compile(
            r"(?:^|[\s;&|(\"'`])bl\s+logs\b|\.streamLogs\s*\(|\.stream_logs\s*\(|"
            r"/sandboxes/[^/\s]+/logs\b|/logs/stream\b",
            re.MULTILINE,
        ),
        "sandbox log streaming or bl logs",
    ),
    (
        "previews",
        re.compile(r"\.previews\.|bl_preview_token|X-Blaxel-Preview-Token|\bbl\s+(?:get|delete)\s+sandbox\b[^\n]*\bpreview"),
        "previews or preview tokens",
    ),
    (
        "volumes",
        re.compile(r"\b(?:VolumeInstance|SyncVolumeInstance)\b|[\"']?volumes[\"']?\s*[:=]\s*\[|\bbl\s+(?:get|delete)\s+volumes?\b"),
        "persistent volume",
    ),
    (
        "ephemeral-volumes",
        re.compile(r'["\']?ephemeralVolumes["\']?|type\s*[:=]\s*["\']ephemeral["\']'),
        "ephemeral volume",
    ),
    (
        "volume-templates",
        re.compile(r'volume[_-]template|VolumeInstance\.create(?:IfNotExists|_if_not_exists)?\([^)]*["\']?template["\']?\s*[:=]|/volume_templates', re.DOTALL),
        "volume template",
    ),
    (
        "drives",
        re.compile(r"\b(?:DriveInstance|SyncDriveInstance)\b|blaxel\.core\.drive\b|\.drives\.|(?:^|[\s;&|(])bl\s+drive\b|\bcacheDrive\b", re.MULTILINE),
        "Agent Drive",
    ),
    (
        "drive-s3",
        re.compile(r"s3\.blaxel\.ai|\bs3Url\b|\bs_3_url\b"),
        "Agent Drive S3 endpoint",
    ),
    (
        "drive-permissions",
        re.compile(
            r"\bDrivePermission\b|/drives/[^/\s]+/access-token|/drives/jwks\.json|"
            r"DriveInstance\.create(?:IfNotExists|_if_not_exists)?\([^)]*[\"']?permissions[\"']?\s*[:=]",
            re.DOTALL,
        ),
        "Agent Drive per-sandbox ACL permissions",
    ),
    (
        "snapshots-fork",
        re.compile(
            r"\.snapshots\.|\bSnapshot\.(?:create|fork|get|list|delete)\s*\(|"
            r"\.(?:snapshot|fork|restore|list_snapshots|delete_snapshot)\s*\(|"
            r"(?:^|[\s;&|(])bl\s+(?:fork|get\s+snapshots?|delete\s+snapshot)\b|/snapshots\b",
            re.MULTILINE,
        ),
        "snapshot, restore, or fork",
    ),
    (
        "pause-resume",
        re.compile(r"/standby\b|/resume\b|\.(?:standby|resume|pause)\s*\(|proxy[^\n]{0,60}standby|[\"']?standby[\"']?\s*[:=]|\bCRIU\b", re.IGNORECASE),
        "explicit standby, pause, or resume",
    ),
    (
        "lifecycle-signals",
        re.compile(r"\b(?:terminationGracePeriodSeconds|standbyGracePeriodSeconds)\b|\bSIGUSR2\b|\bBLAXEL_STANDBY_READY_FILE\b"),
        "standby grace period or signal",
    ),
    (
        "archive",
        re.compile(r"\.(?:archive|unarchive)\s*\(|SandboxInstance\.archive\b"),
        "archive or unarchive",
    ),
    (
        "sessions",
        re.compile(r"\.sessions\.|\bfromSession\b|\bfrom_session\b"),
        "sandbox session",
    ),
    (
        "schedules",
        re.compile(r"\.schedules\.|/sandboxes/[^/\s]+/schedules|/v0/schedules\b"),
        "sandbox schedule",
    ),
    (
        "preview-domains",
        re.compile(r'["\']?(?:customDomain|custom_domain|prefixUrl|prefix_url)["\']?\s*[:=]|/customdomains\b|X-Blaxel-Fallback'),
        "custom domain or prefixUrl",
    ),
    (
        "network-proxy",
        re.compile(
            r"\{\{(?:SECRET|FUNC):[^}]+\}\}|X-Blaxel-Func-|"
            r"[\"']?routing[\"']?\s*[:=]\s*(?:\[|\n\s*-)|"
            r"[\"']?proxy[\"']?\s*[:=]\s*\{[^}]*[\"']?(?:routing|secrets|bypass)[\"']?",
            re.DOTALL,
        ),
        "outbound proxy secret/function injection or routing",
    ),
    (
        "network-policy",
        re.compile(r'["\']?(?:allowedDomains|forbiddenDomains|allowed_domains|forbidden_domains)["\']?\s*[:=]|\bfirewall\b|Proxy-Error'),
        "domain allow/deny list or firewall",
    ),
    (
        "egress-ip",
        re.compile(r'["\']?egress["\']?\s*[:=]\s*\{|/vpcs/|egressgateways|egressips|["\']?mode["\']?\s*[:=]\s*["\']dedicated["\']|dedicated[_-]?egress', re.IGNORECASE),
        "dedicated egress IP or VPC",
    ),
    (
        "ipv4-egress",
        re.compile(r"\bcurl\s+[^\n]*-4\b|\bAF_INET\b|--ipv4\b|--bind\s+0\.0\.0\.0|ipFamily[\"']?\s*[:=]\s*[\"']IPv4[\"']"),
        "IPv4-only assumption or 0.0.0.0 bind",
    ),
    (
        "kernel-args",
        re.compile(r'["\']?(?:extraArgs|extra_args|kernelVariant|kernel_variant|kernelExtensions|kernelPreview|landlock)["\']?\s*[:=]'),
        "kernel extraArgs or custom kernel",
    ),
    (
        "code-interpreter",
        re.compile(r"\b(?:CodeInterpreter|SyncCodeInterpreter|create_code_context|createCodeContext|run_code|runCode)\b|blaxel/jupyter-(?:notebook|server)"),
        "CodeInterpreter or Jupyter image",
    ),
    (
        "service-accounts",
        re.compile(
            r"\bBL_CLIENT_CREDENTIALS\b|client_credentials|/service_accounts\b|"
            r"api\.blaxel\.ai/v0/oauth/token|\bServiceAccount\b"
        ),
        "service account or OAuth client credentials",
    ),
    (
        "sso-accounts",
        re.compile(
            r"\b(?:BL_WORKSPACE|X-Blaxel-Workspace)\b|(?:^|[\s;&|(])bl\s+(?:login|workspaces)\b|"
            r"\b(?:WorkOS|SCIM|SAML)\b|_blaxel-sso-verification|blaxel-sso-verify|\bautoJoinWorkspaces\b|\bbasetenTeamId\b",
            re.MULTILINE,
        ),
        "workspace, Domain Capture, or SSO/WorkOS reference",
    ),
    (
        "bl-env-paths",
        re.compile(
            r"\b(?:BL_API_KEY|BLAXEL_API_KEY|BLAXEL_MCP_API_KEY|BL_TOKEN|BL_ENV|BL_API_URL|"
            r"BL_NAME|BL_TYPE|BL_REGION|BL_CLOUD|BL_SERVER_HOST|BL_SERVER_PORT|"
            r"BL_SANDBOX_[A-Z0-9_]+|BL_AGENT_[A-Z0-9_]+|BL_FUNCTION_[A-Z0-9_]+)\b|"
            r"(?<![A-Za-z0-9._-])/blaxel(?:/|(?![A-Za-z0-9_-]))"
        ),
        "BL_* env var or /blaxel path",
    ),
    (
        "mcp",
        re.compile(r"\b(?:blTools|bl_tools|BlTools|BlaxelMcpServerTransport)\b"),
        "Blaxel MCP tool helper",
    ),
    (
        "dev-agent-setup",
        re.compile(
            r"(?:api\.blaxel\.ai/v0/mcp|mcp\.blaxel\.ai|docs\.blaxel\.ai/mcp)|"
            r"blaxel-ai/(?:agent-skills|agent-migration-skills|blaxel-mcp-server|blaxel/blaxel)|"
            r"blaxel\.ai/install\.(?:sh|ps1)|\bblaxel-(?:cli|sdk|docs)\b|"
            r"\"command\"\s*:\s*(?:\[\s*\"[^\"]*\bbl\"\s*,\s*\"mcp\"|\"[^\"]*\bbl\"\s*,\s*\"args\"\s*:\s*\[\s*\"mcp\")|"
            r"(?:^|[\s;&|(\"'`])bl\s+(?:setup|mcp|skills(?:\s+(?:install|update|status|autoupdate))?)\b",
            re.MULTILINE,
        ),
        "developer coding-agent MCP or skill setup",
    ),
    (
        "framework-adapters",
        re.compile(
            r"@blaxel/(?:langgraph|langchain|vercel|llamaindex|mastra)\b|"
            r"\bblaxel\.(?:langgraph|crewai|openai|pydantic|googleadk|llamaindex)\b"
        ),
        "Blaxel framework adapter",
    ),
    (
        "host-plugins",
        re.compile(
            r"@mastra/blaxel|@computesdk/blaxel|@openai/agents-extensions/sandbox/blaxel|openai-agents\[blaxel\]|"
            r"@blaxel/dsh-sandbox|\bdsh-blaxel\b|\bBlaxelSandbox(?:Client|ClientOptions)?\b|"
            r"herdr-blaxel-sandbox-plugin|\bblaxel\.sandbox\b|openshell-driver-blaxel|openshell-blaxel|"
            r"blaxel-ai/(?:deepseek-harness-blaxel-sandbox|cma-blaxel-sandbox|blaxel-openai-agents-api-cookbook)|"
            r"[\"']provider[\"']\s*:\s*[\"']blaxel[\"']|^\s*provider:\s*[\"']?blaxel[\"']?\s*$|"
            r"\b(?:openclaw|n8n)\b",
            re.MULTILINE | re.IGNORECASE,
        ),
        "sandbox host plugin or third-party Blaxel provider",
    ),
    (
        "integration-connections",
        re.compile(
            r"/integrations/connections\b|"
            r"(?:^|[\s;&|(\"'`])bl\s+(?:get|delete)\s+integrationconnections?\b|"
            r"\bintegrationConnections\b",
            re.MULTILINE,
        ),
        "IntegrationConnection resource",
    ),
    (
        "policies",
        re.compile(
            r"/v0/policies\b|(?:^|[\s;&|(\"'`])bl\s+(?:get|delete)\s+polic(?:y|ies)\b",
            re.MULTILINE,
        ),
        "Blaxel governance policy",
    ),
    (
        "telemetry-otel",
        re.compile(r"@blaxel/telemetry|\bblaxel\.telemetry\b|\bBL_ENABLE_OPENTELEMETRY\b|\bBL_DEBUG_TELEMETRY\b"),
        "Blaxel OpenTelemetry instrumentation",
    ),
    (
        "billing-explorer",
        re.compile(
            r"/accounts/[^/\s]+/metrics(?:/enums/(?:group-by|resource-types))?|"
            r"\b(?:sandbox_compute_runtime_gbs|sandbox_image_storage_gbs|sandbox_snapshot_storage_gbs|"
            r"volume_storage_gbs|billingDimension|billing_dimension)\b"
        ),
        "Blaxel Billing Explorer API",
    ),
    (
        "preview-cors",
        re.compile(r'["\']?(?:responseHeaders|response_headers)["\']?\s*[:=]|Access-Control-Allow-Origin'),
        "preview CORS response headers",
    ),
    (
        "codegen",
        re.compile(r"\.codegen\.|/codegen/(?:fastapply|reranking)|\bcodegenEditFile\b"),
        "codegen fastapply or reranking",
    ),
    (
        "non-root",
        re.compile(r"sandbox-api[^\n]*--user\b|\bBL_SANDBOX_USER(?:_ENABLED)?\b|\bBL_SANDBOX_API_ISOLATION\b"),
        "non-root sandbox-api user",
    ),
    (
        "other-blaxel",
        re.compile(
            r"\b(?:ApplicationInstance|SyncApplicationInstance|BlAgent|BlJobWrapper|BLModel|"
            r"blModel|bl_model|blAgent|bl_agent|verifyWebhookFromRequest|verify_webhook_from_request)\b|"
            r"blaxel\.core\.(?:agents|jobs)\b|run\.blaxel\.ai/[^/\s]+/(?:agents|models|functions)/|"
            r"X-Blaxel-Signature|blaxel-ai/bl-controller|blaxel/code-mode|"
            r"(?:^|[\s;&|(])bl\s+(?:chat|serve|(?:get|delete|run)\s+(?:agents?|jobs?|functions?|mcp|models?|applications?))\b",
            re.MULTILINE,
        ),
        "non-sandbox Blaxel resource",
    ),
)

MULTI_VOLUME_CODE_RE = re.compile(
    r'["\']?volumes["\']?\s*[:=]\s*\[\s*\{[^]]*\}\s*,\s*\{',
    re.DOTALL,
)


def dig(obj, *keys, default=None):
    cur = obj
    for k in keys:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            return default
    return cur


def as_list(val) -> list:
    if isinstance(val, list):
        return val
    if isinstance(val, dict) and isinstance(val.get("data"), list):
        return val["data"]
    return []


def vcpus_for(memory_mb: int) -> int:
    for limit, cpus in VCPU_TIERS:
        if memory_mb <= limit:
            return cpus
    return 32


def valid_baseten_name(name: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,47}[a-z0-9])?", name))


def map_image(ref: str) -> tuple[str | None, str]:
    ref = (ref or "").strip()
    if not ref:
        return "baseten/base-image:latest", "default image -> baseten/base-image:latest"
    if ref.startswith("baseten/"):
        return ref, f"{ref} already uses a Baseten library image"
    m = re.fullmatch(r"blaxel/([a-z0-9][a-z0-9-]*)(?::([A-Za-z0-9._-]+))?", ref)
    if m:
        name = m.group(1)
        if name in BASETEN_LIBRARY_IMAGES:
            target = f"baseten/{name}:latest"
            return target, f"{ref} -> {target}"
        if name in UNMAPPED_BLAXEL_HUB_IMAGES:
            return None, f"{ref} has no Baseten built-in equivalent; build a custom image (--build-image DIR)"
        return None, f"{ref} is not in Baseten's built-in library; build a custom image (--build-image DIR)"
    return None, f"{ref} is a custom or external image; rebuild it on Baseten (--build-image DIR) or import via baseten sandbox image push"


def record(findings: dict[str, Finding], fid: str, where: str, detail: str, is_doc: bool = False, note: str | None = None) -> Finding:
    f = findings.setdefault(fid, Finding(FEATURES_BY_ID[fid]))
    f.add_hit(where, detail, is_doc=is_doc)
    if note:
        f.add_note(note)
    return f


def extract_notebook_code(text: str) -> str:
    try:
        nb = json.loads(text)
    except json.JSONDecodeError:
        return ""
    cells = nb.get("cells") if isinstance(nb, dict) else None
    if not isinstance(cells, list):
        return ""
    chunks = []
    for cell in cells:
        if isinstance(cell, dict) and cell.get("cell_type") == "code":
            src = cell.get("source")
            if isinstance(src, list):
                chunks.append("".join(str(x) for x in src))
            elif isinstance(src, str):
                chunks.append(src)
    return "\n".join(chunks)


def is_scannable_file(path: Path) -> tuple[bool, bool]:
    name = path.name
    lower = name.lower()
    if lower in ("dockerfile", "makefile", "justfile", ".blaxelignore") or lower.startswith("dockerfile.") or lower.endswith(".dockerfile"):
        return True, False
    if lower == "blaxel.toml" or (lower.startswith("blaxel-") and lower.endswith(".toml")):
        return True, False
    if lower == ".env" or lower.startswith(".env."):
        return True, False
    if lower in ("agents.md", "claude.md"):
        return True, False
    ext = path.suffix.lower()
    if ext in CODE_EXTS:
        return True, False
    if ext in DOC_EXTS:
        return True, True
    return False, False


def yaml_block(doc: str, key: str) -> str:
    lines = doc.splitlines()
    out = []
    pat = re.compile(rf"^(\s*){re.escape(key)}\s*:\s*(.*)$")
    i = 0
    while i < len(lines):
        m = pat.match(lines[i])
        if m:
            base_indent = len(m.group(1))
            inline = m.group(2).strip()
            has_inline = bool(inline and not inline.startswith("#"))
            if has_inline:
                out.append(inline)
            same_indent_seq = False
            i += 1
            while i < len(lines):
                raw = lines[i]
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    i += 1
                    continue
                indent = len(raw) - len(raw.lstrip(" "))
                is_seq_item = stripped == "-" or stripped.startswith("- ") or stripped.startswith("-\t")
                if indent < base_indent:
                    break
                if indent == base_indent:
                    if not has_inline and is_seq_item and (not out or same_indent_seq):
                        same_indent_seq = True
                        out.append(raw)
                        i += 1
                        continue
                    break
                out.append(raw)
                i += 1
            break
        i += 1
    return "\n".join(out)


def yaml_list_items(block: str) -> list[str]:
    lines = [l for l in block.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if not lines:
        return []
    first = lines[0].strip()
    if first == "[]" or first == "{}":
        return []
    item_indents = [len(l) - len(l.lstrip(" ")) for l in lines if l.lstrip().startswith("-")]
    if not item_indents:
        return []
    base = min(item_indents)
    items: list[list[str]] = []
    for l in lines:
        indent = len(l) - len(l.lstrip(" "))
        if indent == base and l.lstrip().startswith("-"):
            items.append([l])
        elif items:
            items[-1].append(l)
    return ["\n".join(it) for it in items]


def yaml_scalar(block: str, key: str) -> str | None:
    m = re.search(rf"(?m)^\s*{re.escape(key)}\s*:\s*[\"']?([^\"'\n#]+?)[\"']?\s*(?:#.*)?$", block)
    if not m:
        return None
    val = m.group(1).strip()
    return val if val and val not in ("[]", "{}", "null", "~") else None


def yaml_nonempty(block: str) -> bool:
    for line in block.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and s not in ("[]", "{}", "null", "~"):
            return True
    return False


def scan_yaml_manifest(rel: str, text: str, findings: dict[str, Finding], is_doc: bool = False) -> bool:
    matches = list(YAML_APIVERSION_RE.finditer(text))
    if not matches:
        return False
    raw_docs = re.split(r"(?m)^\s*---\s*$", text)
    found_any = False
    for raw_doc in raw_docs:
        m = YAML_APIVERSION_RE.search(raw_doc)
        if not m:
            continue
        doc = textwrap.dedent(raw_doc[m.start():])
        found_any = True
        kind = yaml_scalar(doc, "kind") or "Resource"
        klow = kind.lower()
        meta_blk = yaml_block(doc, "metadata")
        spec_blk = yaml_block(doc, "spec")
        rname = yaml_scalar(meta_blk, "name") or ""
        label = f"kind: {kind}" + (f" ({rname})" if rname else "")
        record(findings, "declarative-manifests", rel, label, is_doc=is_doc)
        if rname and klow in ("sandbox", "volume") and not valid_baseten_name(rname):
            record(findings, "name-length", rel, f"{label} name '{rname}'", is_doc=is_doc)
        if "${secrets." in doc:
            record(findings, "workspace-secrets", rel, f"${{secrets.*}} in {label}", is_doc=is_doc)
        if "{{SECRET:" in doc or "{{FUNC:" in doc:
            record(findings, "network-proxy", rel, f"proxy placeholder in {label}", is_doc=is_doc)
        if "s3.blaxel.ai" in doc or "s3Url" in doc:
            record(findings, "drive-s3", rel, f"S3 endpoint reference in {label}", is_doc=is_doc)
        if klow == "sandbox":
            record(findings, "sandbox-core", rel, label, is_doc=is_doc)
            runtime_blk = yaml_block(spec_blk, "runtime")
            region = yaml_scalar(spec_blk, "region")
            if region:
                rnote = None if region in BASETEN_REGIONS or region == "auto" else f"region {region} is not on Baseten ({', '.join(BASETEN_REGIONS)})"
                record(findings, "regions", rel, f"region: {region}", is_doc=is_doc, note=rnote)
            image = yaml_scalar(runtime_blk, "image")
            if image:
                _, inote = map_image(image)
                record(findings, "images", rel, f"image: {image}", is_doc=is_doc, note=inote)
                if "jupyter" in image.lower():
                    record(findings, "code-interpreter", rel, image, is_doc=is_doc)
            mem_s = yaml_scalar(runtime_blk, "memory")
            if mem_s and mem_s.isdigit():
                mem = int(mem_s)
                record(findings, "memory-cpu", rel, f"runtime.memory: {mem}", is_doc=is_doc, note=f"{mem} MB -> {vcpus_for(mem)} vCPU on Baseten")
            disk_s = yaml_scalar(runtime_blk, "diskPercent")
            if disk_s is not None:
                record(findings, "disk-percent", rel, f"runtime.diskPercent: {disk_s}", is_doc=is_doc)
            gen = yaml_scalar(runtime_blk, "generation") or yaml_scalar(spec_blk, "generation")
            if gen:
                record(findings, "generations", rel, f"generation: {gen}", is_doc=is_doc)
            if yaml_nonempty(yaml_block(runtime_blk, "ports")):
                record(findings, "ports", rel, f"runtime.ports in {label}", is_doc=is_doc)
            if yaml_nonempty(yaml_block(runtime_blk, "envs")):
                record(findings, "envs", rel, f"runtime.envs in {label}", is_doc=is_doc)
            if yaml_scalar(runtime_blk, "ttl") or yaml_scalar(runtime_blk, "expires") or yaml_nonempty(yaml_block(spec_blk, "expirationPolicies")):
                record(findings, "expiration", rel, f"expiration policy in {label}", is_doc=is_doc)
            if yaml_scalar(runtime_blk, "terminationGracePeriodSeconds") or yaml_scalar(runtime_blk, "standbyGracePeriodSeconds"):
                record(findings, "lifecycle-signals", rel, f"grace period in {label}", is_doc=is_doc)
            if yaml_nonempty(yaml_block(runtime_blk, "extraArgs")):
                record(findings, "kernel-args", rel, f"runtime.extraArgs in {label}", is_doc=is_doc)
            vol_items = yaml_list_items(yaml_block(spec_blk, "volumes"))
            persistent = [v for v in vol_items if (yaml_scalar(v, "type") or "").lower() != "ephemeral"]
            ephemeral = [v for v in vol_items if (yaml_scalar(v, "type") or "").lower() == "ephemeral"]
            if persistent:
                record(findings, "volumes", rel, f"{len(persistent)} persistent volume(s) in {label}", is_doc=is_doc)
            if len(persistent) > 1:
                record(findings, "multi-volume", rel, f"{len(persistent)} persistent volumes in {label}", is_doc=is_doc)
            if ephemeral:
                record(findings, "ephemeral-volumes", rel, f"{len(ephemeral)} ephemeral volume(s) in {label}", is_doc=is_doc)
            if yaml_nonempty(yaml_block(spec_blk, "drives")):
                record(findings, "drives", rel, f"drives in {label}", is_doc=is_doc)
            net_blk = yaml_block(spec_blk, "network")
            if yaml_nonempty(net_blk):
                proxy_blk = yaml_block(net_blk, "proxy")
                if yaml_nonempty(yaml_block(proxy_blk, "routing")) or yaml_nonempty(yaml_block(proxy_blk, "secrets")) or yaml_nonempty(yaml_block(proxy_blk, "bypass")):
                    record(findings, "network-proxy", rel, f"network.proxy routing/secrets in {label}", is_doc=is_doc)
                if yaml_scalar(proxy_blk, "standby") is not None:
                    record(findings, "pause-resume", rel, f"network.proxy.standby in {label}", is_doc=is_doc)
                if yaml_nonempty(yaml_block(net_blk, "allowedDomains")) or yaml_nonempty(yaml_block(net_blk, "forbiddenDomains")) or yaml_nonempty(yaml_block(net_blk, "firewall")):
                    record(findings, "network-policy", rel, f"network domain policy/firewall in {label}", is_doc=is_doc)
                if yaml_nonempty(yaml_block(net_blk, "egress")) or yaml_nonempty(yaml_block(net_blk, "vpc")):
                    record(findings, "egress-ip", rel, f"network.egress/vpc in {label}", is_doc=is_doc)
            if yaml_scalar(spec_blk, "vpc"):
                record(findings, "egress-ip", rel, f"spec.vpc in {label}", is_doc=is_doc)
        elif klow == "volume":
            record(findings, "volumes", rel, label, is_doc=is_doc)
            region = yaml_scalar(spec_blk, "region")
            if region:
                rnote = None if region in BASETEN_REGIONS else f"region {region} is not on Baseten ({', '.join(BASETEN_REGIONS)})"
                record(findings, "regions", rel, f"region: {region}", is_doc=is_doc, note=rnote)
            tpl = yaml_scalar(spec_blk, "template")
            if tpl:
                record(findings, "volume-templates", rel, f"volume template: {tpl}", is_doc=is_doc)
        elif klow in ("volumetemplate", "volume-template"):
            record(findings, "volume-templates", rel, label, is_doc=is_doc)
        elif klow == "drive":
            region = yaml_scalar(spec_blk, "region")
            dnote = f"Drive region {region} is outside Baseten Drive private preview regions ({', '.join(DRIVE_PREVIEW_REGIONS)})" if region and region not in DRIVE_PREVIEW_REGIONS else None
            record(findings, "drives", rel, label, is_doc=is_doc, note=dnote)
            if yaml_nonempty(yaml_block(spec_blk, "permissions")):
                record(findings, "drive-permissions", rel, f"Drive permissions in {label}", is_doc=is_doc)
        elif klow == "policy":
            record(findings, "policies", rel, label, is_doc=is_doc)
        elif klow in ("integrationconnection", "integration-connection"):
            record(findings, "integration-connections", rel, label, is_doc=is_doc)
        elif klow in ("customdomain", "custom-domain"):
            record(findings, "preview-domains", rel, label, is_doc=is_doc)
        elif klow in ("agent", "job", "function", "model", "application"):
            record(findings, "other-blaxel", rel, label, is_doc=is_doc)
            runtime_blk = yaml_block(spec_blk, "runtime")
            gen = yaml_scalar(runtime_blk, "generation") or yaml_scalar(spec_blk, "generation")
            if gen:
                record(findings, "generations", rel, f"generation: {gen}", is_doc=is_doc)
            if yaml_nonempty(yaml_block(spec_blk, "integrationConnections")):
                record(findings, "integration-connections", rel, f"integrationConnections in {label}", is_doc=is_doc)
            if yaml_nonempty(yaml_block(spec_blk, "policies")):
                record(findings, "policies", rel, f"policies in {label}", is_doc=is_doc)
            image = yaml_scalar(runtime_blk, "image") or yaml_scalar(spec_blk, "image")
            if image and "blaxel/code-mode" in image:
                _, inote = map_image(image)
                record(findings, "images", rel, f"image: {image}", is_doc=is_doc, note=inote)
    return found_any


def scan_blaxel_toml(rel: str, text: str, findings: dict[str, Finding]) -> None:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        record(findings, "sandbox-core", rel, "blaxel.toml (could not parse TOML)")
        return
    rtype = str(data.get("type") or "sandbox").lower()
    rname = str(data.get("name") or "")
    if rname and not valid_baseten_name(rname):
        record(findings, "name-length", rel, f'name = "{rname}"')
    if rtype == "sandbox":
        record(findings, "sandbox-core", rel, 'blaxel.toml type = "sandbox"')
        record(findings, "images", rel, "blaxel.toml custom sandbox template", note="Replace bl push/deploy with baseten sandbox image push --name NAME --dir . --wait")
    elif rtype == "volume-template":
        record(findings, "volume-templates", rel, 'blaxel.toml type = "volume-template"')
    elif rtype in ("agent", "job", "function", "application"):
        record(findings, "other-blaxel", rel, f'blaxel.toml type = "{rtype}" ({rname or rel})')
    if data.get("workspace"):
        record(findings, "sso-accounts", rel, f'workspace = "{data["workspace"]}"')
    if data.get("region"):
        reg = str(data["region"])
        note = None if reg in BASETEN_REGIONS else f"region {reg} is not on Baseten ({', '.join(BASETEN_REGIONS)})"
        record(findings, "regions", rel, f'region = "{reg}"', note=note)
    if data.get("image"):
        ref = str(data["image"])
        _, note = map_image(ref)
        record(findings, "images", rel, f'image = "{ref}"', note=note)
    if data.get("generation"):
        record(findings, "generations", rel, f'generation = "{data["generation"]}"')
    if data.get("policies"):
        record(findings, "policies", rel, "policies in blaxel.toml")
    runtime = data.get("runtime") if isinstance(data.get("runtime"), dict) else {}
    if runtime.get("memory"):
        mem = int(runtime["memory"])
        record(findings, "memory-cpu", rel, f"runtime.memory = {mem}", note=f"{mem} MB -> {vcpus_for(mem)} vCPU on Baseten")
    if runtime.get("diskPercent") is not None:
        record(findings, "disk-percent", rel, f"runtime.diskPercent = {runtime['diskPercent']}")
    if runtime.get("generation"):
        record(findings, "generations", rel, f'runtime.generation = "{runtime["generation"]}"')
    if runtime.get("ports"):
        record(findings, "ports", rel, f"{len(runtime['ports'])} port(s) in [runtime]")
    if runtime.get("terminationGracePeriodSeconds") is not None:
        record(findings, "lifecycle-signals", rel, f"terminationGracePeriodSeconds = {runtime['terminationGracePeriodSeconds']}")
    if runtime.get("standbyGracePeriodSeconds") is not None:
        record(findings, "lifecycle-signals", rel, f"standbyGracePeriodSeconds = {runtime['standbyGracePeriodSeconds']}")
    if runtime.get("extraArgs"):
        record(findings, "kernel-args", rel, "runtime.extraArgs")
    build = data.get("build") if isinstance(data.get("build"), dict) else {}
    if build:
        notes = []
        if build.get("memoryMb") is not None:
            notes.append(f"[build].memoryMb={build['memoryMb']} -> pass --memory {build['memoryMb']} on baseten sandbox image push")
        if build.get("volumeMb") is not None:
            notes.append(f"[build].volumeMb={build['volumeMb']} -> pass --volume {build['volumeMb']} on baseten sandbox image push")
        if build.get("slim") is not None:
            notes.append("[build].slim has no Baseten equivalent; slim layers directly in Dockerfile")
        if build.get("args"):
            notes.append("[build.args] has no CLI flag on baseten sandbox image push; set defaults in Dockerfile")
        if build.get("dockerfile"):
            notes.append(f"[build].dockerfile={build['dockerfile']}; Baseten expects Dockerfile at build dir root")
        record(findings, "images", rel, "[build] section in blaxel.toml", note="; ".join(notes) if notes else None)
        if build.get("cacheDrive"):
            record(
                findings,
                "drives",
                rel,
                f'[build].cacheDrive = "{build["cacheDrive"]}"',
                note="Baseten does not support build cache drives; omit cacheDrive and rely on Docker layer structure",
            )
    env_tbl = data.get("env") if isinstance(data.get("env"), dict) else {}
    if env_tbl:
        record(findings, "envs", rel, f"{len(env_tbl)} env var(s) in [env]")
    vols = data.get("volumes") if isinstance(data.get("volumes"), list) else []
    persistent_vols = [v for v in vols if isinstance(v, dict) and str(v.get("type", "")).lower() != "ephemeral"]
    ephemeral_vols = [v for v in vols if isinstance(v, dict) and str(v.get("type", "")).lower() == "ephemeral"]
    if persistent_vols:
        record(findings, "volumes", rel, f"{len(persistent_vols)} persistent [[volumes]] entry(ies)")
    if len(persistent_vols) > 1:
        record(findings, "multi-volume", rel, f"{len(persistent_vols)} persistent volumes in blaxel.toml")
    if ephemeral_vols:
        record(findings, "ephemeral-volumes", rel, f"{len(ephemeral_vols)} ephemeral volume(s) in blaxel.toml")
    triggers = data.get("triggers") if isinstance(data.get("triggers"), list) else []
    for trig in triggers:
        if isinstance(trig, dict):
            ttype = str(trig.get("type") or "").lower()
            if ttype == "cron":
                record(findings, "schedules", rel, "cron trigger in blaxel.toml")
            elif ttype:
                record(findings, "other-blaxel", rel, f'trigger type = "{ttype}" in blaxel.toml')
    net = data.get("network") if isinstance(data.get("network"), dict) else {}
    if net:
        proxy = net.get("proxy") if isinstance(net.get("proxy"), dict) else {}
        if proxy.get("routing") or proxy.get("secrets") or proxy.get("bypass"):
            record(findings, "network-proxy", rel, "[network.proxy] routing/secrets in blaxel.toml")
        if proxy.get("standby") is not None:
            record(findings, "pause-resume", rel, "[network.proxy].standby in blaxel.toml")
        if net.get("allowedDomains") or net.get("forbiddenDomains") or net.get("firewall") or proxy.get("allowedDomains") or proxy.get("forbiddenDomains"):
            record(findings, "network-policy", rel, "domain allow/deny list in blaxel.toml")
        if net.get("egress") or net.get("vpc"):
            record(findings, "egress-ip", rel, "dedicated egress/VPC in blaxel.toml")
    if "{{SECRET:" in text or "{{FUNC:" in text:
        record(findings, "network-proxy", rel, "{{SECRET:...}} or {{FUNC:...}} placeholder in blaxel.toml")
    if "${secrets." in text:
        record(findings, "workspace-secrets", rel, "${secrets.*} placeholder in blaxel.toml")


def scan_env_file(rel: str, text: str, findings: dict[str, Finding]) -> bool:
    keys = sorted(set(ENV_KEY_RE.findall(text)))
    if not keys:
        return False
    for k in keys:
        if k == "BL_WORKSPACE":
            record(findings, "sso-accounts", rel, "BL_WORKSPACE in env file")
        elif k == "BL_CLIENT_CREDENTIALS":
            record(findings, "service-accounts", rel, "BL_CLIENT_CREDENTIALS in env file")
        elif k in ("BL_ENABLE_OPENTELEMETRY", "BL_DEBUG_TELEMETRY"):
            record(findings, "telemetry-otel", rel, f"{k} in env file")
        elif k == "BLAXEL_STANDBY_READY_FILE":
            record(findings, "lifecycle-signals", rel, "BLAXEL_STANDBY_READY_FILE in env file")
        elif k in ("BL_SANDBOX_USER_ENABLED", "BL_SANDBOX_USER", "BL_SANDBOX_API_ISOLATION"):
            record(findings, "non-root", rel, f"{k} in env file")
        else:
            record(findings, "bl-env-paths", rel, f"{k} in env file")
    return True


def scan_dockerfile(rel: str, text: str, findings: dict[str, Finding]) -> bool:
    if not BLAXEL_MARKER_RE.search(text) and "sandbox-api" not in text:
        return False
    if "ghcr.io/blaxel-ai/sandbox" in text:
        record(
            findings,
            "images",
            rel,
            "Dockerfile copies sandbox-api from ghcr.io/blaxel-ai/sandbox",
            note="Keep /usr/local/bin/sandbox-api and ENTRYPOINT [\"/usr/local/bin/sandbox-api\"]; pin a tag/digest for repeatable builds",
        )
    elif "sandbox-api" in text:
        record(findings, "images", rel, "Dockerfile references sandbox-api")
    if re.search(r"sandbox-api[^\n]*--user\b|\bBL_SANDBOX_USER(?:_ENABLED)?\b|\bBL_SANDBOX_API_ISOLATION\b", text):
        record(findings, "non-root", rel, "non-root sandbox-api entrypoint")
    if re.search(r"(?<![A-Za-z0-9._-])/blaxel(?:/|(?![A-Za-z0-9_-]))|\bBL_SANDBOX_[A-Z0-9_]+\b", text):
        record(findings, "bl-env-paths", rel, "Dockerfile references /blaxel or BL_SANDBOX_*")
    if re.search(r"0\.0\.0\.0", text):
        record(findings, "ipv4-egress", rel, "Dockerfile references 0.0.0.0 (prefer $HOST)")
    return True


def scan_json_config(rel: str, text: str, findings: dict[str, Finding], is_doc: bool = False) -> bool:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    matched = False
    for key in ("mcpServers", "mcp", "servers"):
        servers = data.get(key)
        if not isinstance(servers, dict):
            continue
        for sname, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            cmd = cfg.get("command")
            args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
            url = str(cfg.get("url") or cfg.get("serverUrl") or "")
            is_bl_cmd = (
                isinstance(cmd, str)
                and (cmd == "bl" or cmd.endswith("/bl"))
                and any(str(a) == "mcp" for a in args)
            ) or (
                isinstance(cmd, list)
                and bool(cmd)
                and (str(cmd[0]) == "bl" or str(cmd[0]).endswith("/bl"))
                and any(str(a) == "mcp" for a in cmd[1:])
            )
            is_bl_url = bool(re.search(r"(?:api|mcp|docs|run)\.blaxel\.ai|\.bl\.run/mcp", url))
            if is_bl_cmd or is_bl_url:
                matched = True
                detail = f"MCP server '{sname}' ({url or 'bl mcp'})"
                record(findings, "dev-agent-setup", rel, detail, is_doc=is_doc)
    return matched


def finalize_derived_findings(findings: dict[str, Finding]) -> None:
    if "snapshots-fork" in findings and "egress-ip" in findings:
        record(
            findings,
            "fork-dedicated-ip",
            "combined",
            "both snapshot/fork and dedicated egress IP detected",
        )


def scan_code(root: Path, findings: dict[str, Finding] | None = None) -> dict:
    findings = findings if findings is not None else {}
    files_scanned = 0
    files_with_blaxel = 0
    if root.is_file():
        candidates = [root]
        base = root.parent
    else:
        candidates = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for fn in sorted(filenames):
                candidates.append(Path(dirpath) / fn)
        base = root
    for path in candidates:
        ok, is_doc = is_scannable_file(path)
        if not ok:
            continue
        files_scanned += 1
        rel = path.name if root.is_file() else path.relative_to(base).as_posix()
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lower = path.name.lower()
        if lower == ".env" or lower.startswith(".env."):
            if scan_env_file(rel, raw, findings):
                files_with_blaxel += 1
            continue
        if lower == "blaxel.toml" or (lower.startswith("blaxel-") and lower.endswith(".toml")):
            files_with_blaxel += 1
            scan_blaxel_toml(rel, raw, findings)
            continue
        if lower == ".blaxelignore":
            files_with_blaxel += 1
            record(
                findings,
                "images",
                rel,
                ".blaxelignore file",
                note="Replace .blaxelignore with .dockerignore for baseten sandbox image push",
            )
            continue
        if lower == "dockerfile" or lower.startswith("dockerfile.") or lower.endswith(".dockerfile"):
            if scan_dockerfile(rel, raw, findings):
                files_with_blaxel += 1
            continue
        if path.suffix.lower() in (".yaml", ".yml") and re.search(r"(?m)^apiVersion:\s*['\"]?blaxel(?:\.ai)?/", raw):
            files_with_blaxel += 1
            scan_yaml_manifest(rel, raw, findings, is_doc=is_doc)
            continue
        json_matched = False
        if path.suffix.lower() == ".json":
            json_matched = scan_json_config(rel, raw, findings, is_doc=is_doc)
        text = extract_notebook_code(raw) if path.suffix.lower() == ".ipynb" else raw
        if not text or (not json_matched and not BLAXEL_MARKER_RE.search(text)):
            continue
        files_with_blaxel += 1
        if YAML_APIVERSION_RE.search(text):
            scan_yaml_manifest(rel, text, findings, is_doc=is_doc)
        for fid, pattern, detail in CODE_PATTERNS:
            if pattern.search(text):
                record(findings, fid, rel, detail, is_doc=is_doc)
        if MULTI_VOLUME_CODE_RE.search(text):
            record(findings, "multi-volume", rel, "multiple volumes in sandbox create", is_doc=is_doc)
        for m in BL_IMAGE_RE.finditer(text):
            name = m.group(1)
            if name in BLAXEL_PKG_NAMES:
                continue
            ref = m.group(0)
            _, note = map_image(ref)
            record(findings, "images", rel, ref, is_doc=is_doc, note=note)
            if name in ("jupyter-notebook", "jupyter-server"):
                record(findings, "code-interpreter", rel, ref, is_doc=is_doc)
        for m in re.finditer(r'["\']?name["\']?\s*[:=]\s*["\']([^"\']{50,})["\']', text):
            record(findings, "name-length", rel, f"name length {len(m.group(1))} > 49", is_doc=is_doc)
    for f in findings.values():
        f.hits.sort(key=lambda h: (h.is_doc, h.where, h.detail))
    finalize_derived_findings(findings)
    return {
        "files_scanned": files_scanned,
        "files_with_blaxel": files_with_blaxel,
        "findings": findings,
    }


def resolve_blaxel_auth(workspace: str | None = None, api_key: str | None = None) -> tuple[str, str]:
    ws = workspace or os.environ.get("BL_WORKSPACE")
    key = api_key or os.environ.get("BL_API_KEY") or os.environ.get("BL_TOKEN")
    if not ws:
        cfg = Path.home() / ".blaxel" / "config.yaml"
        if cfg.is_file():
            m = re.search(r"^\s*workspace:\s*([^\s#]+)", cfg.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
            if m:
                ws = m.group(1).strip("\"'")
    if not key and ws:
        try:
            p = subprocess.run(["bl", "token", "-w", ws], capture_output=True, text=True, timeout=15)
            if p.returncode == 0 and p.stdout.strip():
                key = p.stdout.strip().splitlines()[-1].strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if not ws or not key:
        raise RuntimeError(
            "Blaxel credentials not found: run 'bl login WORKSPACE' or set BL_WORKSPACE and BL_API_KEY (or BL_TOKEN)"
        )
    return ws, key


class BlaxelAPI:
    def __init__(self, workspace: str, token: str, base_url: str = BLAXEL_API):
        self.workspace = workspace
        self.token = token
        self.base_url = base_url.rstrip("/")

    def get(self, path: str, optional: bool = False):
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-Blaxel-Workspace": self.workspace,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode("utf-8", errors="replace").strip()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 404 or (optional and e.code in (403, 405, 501)):
                e.close()
                return None
            body = e.read().decode("utf-8", errors="replace")[:300]
            e.close()
            raise RuntimeError(f"Blaxel GET {path} -> HTTP {e.code}: {body}") from e


def inspect_sandbox(api, name: str, findings: dict[str, Finding]) -> dict:
    sb = api.get(f"/sandboxes/{urllib.parse.quote(name)}")
    if not isinstance(sb, dict):
        raise RuntimeError(f"Blaxel sandbox '{name}' not found in workspace '{api.workspace}'")
    where = f"sandbox:{name}"
    if not valid_baseten_name(name):
        record(findings, "name-length", where, f"sandbox name '{name}' ({len(name)} chars)")
    record(findings, "sandbox-core", where, f"status {sb.get('status', 'UNKNOWN')}")
    runtime = dig(sb, "spec", "runtime", default={}) or {}
    spec = sb.get("spec") or {}
    image = runtime.get("image") or "blaxel/base-image:latest"
    _, note = map_image(image)
    record(findings, "images", where, image, note=note)
    if "jupyter" in str(image).lower():
        record(findings, "code-interpreter", where, image)
    if runtime.get("memory"):
        mem = int(runtime["memory"])
        record(findings, "memory-cpu", where, f"{mem} MB", note=f"{mem} MB -> {vcpus_for(mem)} vCPU on Baseten")
    if runtime.get("diskPercent") is not None:
        record(findings, "disk-percent", where, f"diskPercent {runtime['diskPercent']}%")
    gen = sb.get("nodeGeneration") or dig(sb, "metadata", "nodeGeneration") or spec.get("nodeGeneration") or runtime.get("generation")
    if gen:
        record(findings, "generations", where, f"generation {gen}")
    region = spec.get("region")
    if region:
        rnote = None if region in BASETEN_REGIONS or region == "auto" else f"region {region} is not on Baseten ({', '.join(BASETEN_REGIONS)})"
        record(findings, "regions", where, region, note=rnote)
    ports = [p for p in runtime.get("ports") or [] if p.get("target") not in (80, 8080) and p.get("name") != "sandbox-api"]
    if ports:
        record(findings, "ports", where, ", ".join(str(p.get("target")) for p in ports))
    envs = runtime.get("envs") or []
    if envs:
        record(findings, "envs", where, f"{len(envs)} env var(s)")
    policies = dig(sb, "spec", "lifecycle", "expirationPolicies", default=[]) or []
    if policies or runtime.get("ttl") or runtime.get("expires"):
        record(findings, "expiration", where, f"{len(policies) or 1} expiration policy(ies)")
    else:
        record(
            findings,
            "expiration",
            where,
            "no expiration policy",
            note="Baseten deletes sandboxes 7 days after creation when no expiration policy is set",
        )
    if runtime.get("terminationGracePeriodSeconds") is not None:
        record(findings, "lifecycle-signals", where, f"terminationGracePeriodSeconds={runtime['terminationGracePeriodSeconds']}")
    if runtime.get("standbyGracePeriodSeconds") is not None:
        record(findings, "lifecycle-signals", where, f"standbyGracePeriodSeconds={runtime['standbyGracePeriodSeconds']}")
    if runtime.get("extraArgs"):
        record(findings, "kernel-args", where, "runtime.extraArgs")
    net = spec.get("network") if isinstance(spec.get("network"), dict) else {}
    if net:
        proxy = net.get("proxy") if isinstance(net.get("proxy"), dict) else {}
        if proxy.get("routing") or proxy.get("secrets") or proxy.get("bypass"):
            record(findings, "network-proxy", where, "network.proxy routing/secrets")
        if net.get("allowedDomains") or net.get("forbiddenDomains") or net.get("firewall") or proxy.get("allowedDomains") or proxy.get("forbiddenDomains"):
            record(findings, "network-policy", where, "domain allow/deny list or firewall")
        if net.get("egress") or net.get("vpc"):
            record(findings, "egress-ip", where, "dedicated egress/VPC")
    if spec.get("vpc"):
        record(findings, "egress-ip", where, f"vpc {spec['vpc']}")
    vols = spec.get("volumes") or []
    persistent = [v for v in vols if isinstance(v, dict) and str(v.get("type", "")).lower() != "ephemeral"]
    ephemeral = [v for v in vols if isinstance(v, dict) and str(v.get("type", "")).lower() == "ephemeral"]
    if persistent:
        record(findings, "volumes", where, ", ".join(f"{v.get('name')}:{v.get('mountPath')}" for v in persistent))
    if len(persistent) > 1:
        record(findings, "multi-volume", where, f"{len(persistent)} volumes attached")
    if ephemeral:
        record(findings, "ephemeral-volumes", where, f"{len(ephemeral)} ephemeral volume(s)")
    drives = spec.get("drives") or []
    if drives:
        record(findings, "drives", where, f"{len(drives)} drive mount(s)")
    previews = as_list(api.get(f"/sandboxes/{urllib.parse.quote(name)}/previews", optional=True))
    if previews:
        normal_previews = []
        session_previews = []
        for pv in previews:
            if not isinstance(pv, dict):
                continue
            pname = str(dig(pv, "metadata", "name", default=""))
            pspec = pv.get("spec") or {}
            if pname.startswith("session-"):
                session_previews.append(pname)
            else:
                normal_previews.append(pname)
            if pspec.get("customDomain") or pspec.get("prefixUrl"):
                record(findings, "preview-domains", where, f"preview {pname} customDomain/prefixUrl")
            if pspec.get("responseHeaders"):
                record(findings, "preview-cors", where, f"preview {pname} responseHeaders")
        if normal_previews:
            record(findings, "previews", where, f"{len(normal_previews)} preview(s): {', '.join(normal_previews)}")
        if session_previews:
            record(findings, "sessions", where, f"{len(session_previews)} session(s)")
    schedules = as_list(api.get(f"/sandboxes/{urllib.parse.quote(name)}/schedules", optional=True))
    if schedules:
        record(findings, "schedules", where, f"{len(schedules)} schedule(s)")
    snaps = as_list(api.get(f"/sandboxes/{urllib.parse.quote(name)}/snapshots", optional=True))
    if snaps:
        snames = [str(s.get("name") or s.get("id") or "snapshot") for s in snaps if isinstance(s, dict)]
        record(findings, "snapshots-fork", where, f"{len(snames)} snapshot(s): {name_list(snames)}")
    finalize_derived_findings(findings)
    return sb


def is_default_blaxel_model(model: dict) -> bool:
    name = str(dig(model, "metadata", "name", default=""))
    created_by = dig(model, "metadata", "createdBy", default=None)
    is_sandbox_trial = bool(dig(model, "spec", "sandbox", default=False))
    return is_sandbox_trial and (not created_by) and name.startswith("sandbox-")


def name_list(names: list, limit: int = 5) -> str:
    shown = ", ".join(map(str, names[:limit]))
    return f"{shown}, ..." if len(names) > limit else shown


def item_name(item: dict, fallback: str) -> str:
    return str(
        dig(item, "metadata", "name", default="")
        or item.get("name")
        or item.get("client_id")
        or item.get("clientId")
        or item.get("id")
        or fallback
    )


def inspect_leftovers(api, findings: dict[str, Finding], inspected_sandboxes: tuple[str, ...] = ()) -> dict:
    leftovers: dict[str, list[str]] = {}
    ws_where = f"workspace:{api.workspace}"
    for kind, path in (
        ("agent", "/agents"),
        ("job", "/jobs"),
        ("function", "/functions"),
        ("application", "/applications"),
        ("model", "/models"),
    ):
        items = as_list(api.get(path, optional=True))
        names = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if kind == "model" and is_default_blaxel_model(item):
                continue
            n = str(dig(item, "metadata", "name", default="") or item.get("name") or "")
            if n:
                names.append(n)
        if names:
            leftovers[kind] = names
            record(findings, "other-blaxel", ws_where, f"{len(names)} {kind}(s): {name_list(names)}")
    drives = as_list(api.get("/drives", optional=True))
    if drives:
        dnames = []
        perm_drives = []
        s3_drives = []
        for d in drives:
            if not isinstance(d, dict):
                continue
            dn = item_name(d, "drive")
            dnames.append(dn)
            if dig(d, "spec", "permissions"):
                perm_drives.append(dn)
            if dig(d, "state", "s3Url"):
                s3_drives.append(dn)
        if dnames:
            leftovers["drives"] = dnames
            record(findings, "drives", ws_where, f"{len(dnames)} drive(s): {name_list(dnames)}")
        if perm_drives:
            leftovers["drive_permissions"] = perm_drives
            record(findings, "drive-permissions", ws_where, f"ACL rules on drive(s): {name_list(perm_drives)}")
        if s3_drives:
            leftovers["drive_s3"] = s3_drives
            record(findings, "drive-s3", ws_where, f"s3Url active on drive(s): {name_list(s3_drives)}")
    vtemplates = as_list(api.get("/volume_templates", optional=True))
    if vtemplates:
        tnames = [item_name(t, "template") for t in vtemplates if isinstance(t, dict)]
        leftovers["volume_templates"] = tnames
        record(findings, "volume-templates", ws_where, f"{len(tnames)} volume template(s): {name_list(tnames)}")
    snaps = as_list(api.get("/snapshots", optional=True))
    if snaps:
        remaining = []
        for s in snaps:
            if not isinstance(s, dict):
                continue
            src = dig(s, "source", "name", default="")
            if src and src in inspected_sandboxes:
                continue
            remaining.append(item_name(s, "snapshot"))
        if remaining:
            leftovers["snapshots"] = remaining
            record(findings, "snapshots-fork", ws_where, f"{len(remaining)} snapshot(s): {name_list(remaining)}")
    vpcs = as_list(api.get("/vpcs", optional=True))
    if vpcs:
        vnames = [item_name(v, "vpc") for v in vpcs if isinstance(v, dict)]
        leftovers["vpcs"] = vnames
        record(findings, "egress-ip", ws_where, f"{len(vnames)} VPC(s): {name_list(vnames)}")
    for key, path, label in (("egress_gateways", "/egressgateways", "egress gateway"), ("egress_ips", "/egressips", "egress IP")):
        eitems = as_list(api.get(path, optional=True))
        if eitems:
            enames = [item_name(e, label) for e in eitems if isinstance(e, dict)]
            leftovers[key] = enames
            record(findings, "egress-ip", ws_where, f"{len(enames)} {label}(s): {name_list(enames)}")
    ws_scheds = as_list(api.get("/schedules", optional=True))
    if ws_scheds:
        snames = []
        for sc in ws_scheds:
            if not isinstance(sc, dict):
                continue
            sb_ref = sc.get("sandboxName") or sc.get("sandbox") or dig(sc, "metadata", "sandbox", default="")
            if sb_ref and sb_ref in inspected_sandboxes:
                continue
            sname = item_name(sc, "schedule")
            snames.append(f"{sb_ref}/{sname}" if sb_ref else sname)
        if snames:
            leftovers["schedules"] = snames
            record(findings, "schedules", ws_where, f"{len(snames)} schedule(s): {name_list(snames)}")
    conns = as_list(api.get("/integrations/connections", optional=True))
    if conns:
        cnames = [item_name(c, "connection") for c in conns if isinstance(c, dict)]
        leftovers["integration_connections"] = cnames
        record(findings, "integration-connections", ws_where, f"{len(cnames)} integration connection(s): {name_list(cnames)}")
    secrets_list = as_list(api.get("/secrets", optional=True))
    if secrets_list:
        sec_names = [item_name(s, "secret") for s in secrets_list if isinstance(s, dict)]
        leftovers["secrets"] = sec_names
        record(findings, "workspace-secrets", ws_where, f"{len(sec_names)} workspace secret(s): {name_list(sec_names)}")
    pols = as_list(api.get("/policies", optional=True))
    if pols:
        pnames = [item_name(p, "policy") for p in pols if isinstance(p, dict)]
        leftovers["policies"] = pnames
        record(findings, "policies", ws_where, f"{len(pnames)} policy(ies): {name_list(pnames)}")
    domains = as_list(api.get("/customdomains", optional=True))
    if domains:
        dom_names = [item_name(d, "domain") for d in domains if isinstance(d, dict)]
        leftovers["custom_domains"] = dom_names
        record(findings, "preview-domains", ws_where, f"{len(dom_names)} custom domain(s): {name_list(dom_names)}")
    sas = as_list(api.get("/service_accounts", optional=True))
    if sas:
        sa_names = [item_name(s, "service-account") for s in sas if isinstance(s, dict)]
        leftovers["service_accounts"] = sa_names
        record(findings, "service-accounts", ws_where, f"{len(sa_names)} service account(s): {name_list(sa_names)}")
    pending_shares = as_list(api.get("/pending-image-shares", optional=True)) + as_list(
        api.get("/pending-image-shares?direction=outgoing", optional=True)
    )
    shared_imgs = []
    for img in as_list(api.get("/images", optional=True)):
        if not isinstance(img, dict):
            continue
        if dig(img, "spec", "sourceWorkspace") or dig(img, "metadata", "sourceWorkspace") or img.get("shares"):
            shared_imgs.append(item_name(img, "image"))
    share_items = [item_name(p, "share") for p in pending_shares if isinstance(p, dict)] + shared_imgs
    if share_items:
        leftovers["image_shares"] = share_items
        record(findings, "image-sharing", ws_where, f"{len(share_items)} shared/pending image(s): {name_list(share_items)}")
    finalize_derived_findings(findings)
    return leftovers


def inspect_workspace(api, sandboxes: list[str], all_sandboxes: bool, findings: dict[str, Finding]) -> dict:
    all_items = as_list(api.get("/sandboxes"))
    live_names = [
        str(dig(s, "metadata", "name", default=""))
        for s in all_items
        if isinstance(s, dict) and dig(s, "metadata", "name")
    ]
    if len(live_names) >= 10:
        record(
            findings,
            "quotas",
            f"workspace:{api.workspace}",
            f"{len(live_names)} sandboxes in workspace",
            note="Verify your Baseten account sandbox count and memory/vCPU quota before bulk migration",
        )
    targets = live_names if all_sandboxes else list(sandboxes)
    for name in targets:
        inspect_sandbox(api, name, findings)
    leftovers = inspect_leftovers(api, findings, tuple(targets))
    return {
        "workspace": api.workspace,
        "sandbox_count": len(live_names),
        "inspected": targets,
        "leftovers": leftovers,
    }


def sorted_findings(findings: dict[str, Finding]) -> list[Finding]:
    return sorted(findings.values(), key=lambda f: (STATUS_ORDER[f.feature.status], f.feature.id))


def user_decision_findings(findings: dict[str, Finding]) -> list[Finding]:
    return [f for f in sorted_findings(findings) if f.feature.status in ("missing", "out-of-scope", "preview")]


def summary_line(findings: dict[str, Finding]) -> str:
    if not findings:
        return "No Blaxel usage found. Nothing blocks the move."
    counts: dict[str, int] = {}
    for f in findings.values():
        counts[f.feature.status] = counts.get(f.feature.status, 0) + 1
    parts = [
        f"{counts[s]} {STATUS_LABEL[s]}"
        for s in ("missing", "out-of-scope", "preview", "check", "different", "direct", "same")
        if s in counts
    ]
    return f"Nothing blocks the move ({len(findings)} feature(s): {', '.join(parts)})."


def render_table(findings: dict[str, Finding]) -> str:
    if not findings:
        return ""
    lines = [
        "| Status | Feature | Found | Baseten | What to do |",
        "| - | - | - | - | - |",
    ]
    for f in sorted_findings(findings):
        found_parts = [f"{h.where}: {h.detail}" for h in f.hits[:3]]
        if len(f.hits) > 3:
            found_parts.append(f"+{len(f.hits) - 3} more")
        action = f.feature.action
        if f.notes:
            action = f"{action} ({'; '.join(f.notes[:3])})"
        row = [
            STATUS_LABEL[f.feature.status],
            f.feature.name,
            "; ".join(found_parts),
            f.feature.baseten,
            action,
        ]
        escaped = [c.replace("|", "\\|").replace("\n", " ") for c in row]
        lines.append("| " + " | ".join(escaped) + " |")
    return "\n".join(lines)


def render_decision_prompt(findings: dict[str, Finding]) -> str:
    gaps = user_decision_findings(findings)
    if not gaps:
        return ""
    lines = ["Gaps to review with the user before editing or migrating:"]
    for f in gaps:
        found = "; ".join(f"{h.where}: {h.detail}" for h in f.hits[:2])
        lines.append(f"- [{STATUS_LABEL[f.feature.status]}] {f.feature.name} ({found}) -> {f.feature.action}")
    lines.append(
        "Ask the user how they want to proceed (port supported parts and mark gaps, apply specific workarounds, or audit-only)."
    )
    return "\n".join(lines)


def serialize_finding(f: Finding) -> dict:
    return {
        "id": f.feature.id,
        "name": f.feature.name,
        "status": f.feature.status,
        "label": STATUS_LABEL[f.feature.status],
        "baseten": f.feature.baseten,
        "action": f.feature.action,
        "hits": [{"where": h.where, "detail": h.detail, "is_doc": h.is_doc} for h in f.hits],
        "notes": f.notes,
    }


def to_json(findings: dict[str, Finding], meta: dict) -> dict:
    return {
        "blocking": False,
        "summary": summary_line(findings),
        "meta": meta,
        "requires_user_decision": [serialize_finding(f) for f in user_decision_findings(findings)],
        "features": [serialize_finding(f) for f in sorted_findings(findings)],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Read-only pre-flight audit of a Blaxel codebase and/or live Blaxel workspace before migrating to Baseten Sandboxes."
    )
    ap.add_argument("path", nargs="?", default=".", help="Repository or file path to scan (default: .)")
    ap.add_argument("--no-code", action="store_true", help="Skip scanning local files")
    ap.add_argument("--sandbox", action="append", default=[], help="Live Blaxel sandbox name to inspect (repeatable)")
    ap.add_argument("--all-sandboxes", action="store_true", help="Inspect every sandbox in the Blaxel workspace")
    ap.add_argument("--workspace", help="Blaxel workspace name (overrides BL_WORKSPACE)")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    args = ap.parse_args(argv)

    findings: dict[str, Finding] = {}
    meta: dict = {}

    if not args.no_code:
        target = Path(args.path).resolve()
        if not target.exists():
            sys.stderr.write(f"error: path not found: {target}\n")
            return 2
        res = scan_code(target, findings)
        meta["code"] = {
            "path": str(target),
            "files_scanned": res["files_scanned"],
            "files_with_blaxel": res["files_with_blaxel"],
        }

    if args.sandbox or args.all_sandboxes:
        try:
            ws, key = resolve_blaxel_auth(args.workspace)
            api = BlaxelAPI(ws, key)
            meta["live"] = inspect_workspace(api, args.sandbox, args.all_sandboxes, findings)
        except RuntimeError as e:
            sys.stderr.write(f"error: {e}\n")
            return 2

    if args.json:
        print(json.dumps(to_json(findings, meta), indent=2))
        return 0

    print(summary_line(findings))
    if "code" in meta:
        c = meta["code"]
        print(f"Scanned {c['files_scanned']} file(s) under {c['path']} ({c['files_with_blaxel']} with Blaxel references).")
    if "live" in meta:
        lv = meta["live"]
        print(f"Inspected {len(lv['inspected'])} sandbox(es) in workspace {lv['workspace']} ({lv['sandbox_count']} total).")
    table = render_table(findings)
    if table:
        print()
        print(table)
    decision = render_decision_prompt(findings)
    if decision:
        print()
        print(decision)
    return 0


if __name__ == "__main__":
    sys.exit(main())
