---
name: blaxel-migrate-to-baseten
description: >-
  Migrate Blaxel configurations, YAML manifests, sandboxes, custom images, volumes, previews, SDK code (TypeScript,
  Python, Go), IDE/MCP agent setups, and bl CLI scripts to Baseten Sandboxes. Run a read-only pre-flight audit first,
  warn in plain English about every unsupported or private-preview Blaxel feature with concrete alternatives, ask how
  the user wants to proceed, rewrite supported code and configs, and migrate live sandboxes safely.
---

# Migrate from Blaxel to Baseten Sandboxes

Move Blaxel codebases, `blaxel.toml` projects, declarative `apiVersion: blaxel.ai/...` YAML manifests, Dockerfiles,
IDE/MCP configs, CLI/CI workflows, and live sandboxes to Baseten Sandboxes. This skill is non-destructive on Blaxel: its
scripts never create, modify, or delete Blaxel resources, and pre-flight never blocks a move.

Load `references/api-mapping.md` when rewriting TypeScript, Python, Go, REST, CLI, or developer-agent setup calls. Load
`references/feature-parity.md` when auditing unsupported Blaxel features, private previews, or non-sandbox resources.

## Rules

- Run pre-flight before editing code or touching live resources.
- **Warn and ask, never block and never silently drop**: whenever pre-flight finds any `MISSING`, `PREVIEW`, or
  `OUT OF SCOPE` feature, list every one in plain English with its concrete Baseten or external alternative and ask the
  user how they want to proceed before modifying code or migrating live resources. If the user already specified how to
  handle gaps in their request, follow their instruction while still naming every gap clearly.
- Treat Blaxel as read-only: keep existing Blaxel resources intact until the user verifies Baseten and cuts over.
- Never print, log, or commit API keys, bearer tokens, or secret environment variable values. Never put
  `BASETEN_API_KEY` inside a sandbox environment variable.
- Verify the target Baseten setup (auth, team ID if in multiple teams, regions, quotas) before applying live changes.

## Prerequisites

- **Baseten auth**: export `BASETEN_API_KEY` (personal API key, max 90-day expiry, or team API key with
  `WORKSPACE_MANAGE_ALL` / full model access) for SDKs, REST, and scripts, or use Workload Identity Federation (private
  preview); run `baseten auth login` for CLI workflows. If you belong to more than one Baseten team, list teams with
  `baseten org team list` and pass `--team <TEAM_ID>` (CLI/scripts), `teamId` / `team_id` / `TeamID` (SDKs), or header
  `X-Team-Id` (REST). `scripts/migrate_sandbox.py` calls `https://api.baseten.co` unless `BASETEN_API_URL` points it at
  another Baseten API (for example a staging environment).
- **Blaxel read-only access** (for live inspection or sandbox migration): either `bl login <WORKSPACE>` (active CLI
  token) or `BL_API_KEY` (or `BL_TOKEN`) + `BL_WORKSPACE`.
- **No third-party Python dependencies**: `scripts/preflight.py` and `scripts/migrate_sandbox.py` use Python 3 standard
  library only.

## Step 1: Run pre-flight, warn clearly, and ask how to proceed

Scan the repository, live Blaxel sandboxes, or both before proposing edits or moving live state:

```bash
# Codebase audit (TS/JS, Python/notebooks, Go, YAML manifests, blaxel.toml, Dockerfiles, .mcp.json/AGENTS.md, CI/CLI)
python3 scripts/preflight.py /path/to/repo

# Live Blaxel workspace or specific sandboxes (read-only)
python3 scripts/preflight.py --no-code --sandbox my-sandbox
python3 scripts/preflight.py --no-code --all-sandboxes

# Combined audit with machine-readable output
python3 scripts/preflight.py /path/to/repo --all-sandboxes --json
```

Present the pre-flight findings in plain English in this order:

1. **Summary line**: total detected features by status (`MISSING`, `OUT OF SCOPE`, `PREVIEW`, `CHECK`, `DIFFERENT`,
   `DIRECT`). Pre-flight always reports `blocking: false`.
2. **Unsupported, private-preview, and out-of-scope items first**: name every `MISSING`, `PREVIEW`, and `OUT OF SCOPE`
   feature found (including where it was found), explain plainly what does not exist or works differently on Baseten,
   and give the concrete Baseten or external alternative from `references/feature-parity.md`.
3. **Behavior differences to adjust**: name length (49 chars on Baseten vs 63 on Blaxel), 7-day default expiration,
   secret-by-default env masking, `$HOST` binding, `80%` filesystem RAM share, single-volume limit, private-by-default
   previews, Carbon generation (drop `mk2`/`mk3`), Team API key / WIF auth, developer MCP/skill migration, and org/team
   and WorkOS SSO differences.
4. **Ask the user what they want to do next**: whenever `MISSING`, `PREVIEW`, or `OUT OF SCOPE` features are present
   (and the user has not already told you how to handle them), pause before editing files or creating Baseten resources
   and offer clear options:
   - **Option A**: Port everything supported to Baseten now and leave each unsupported or out-of-scope feature clearly
     marked (never silently deleted) so nothing is lost.
   - **Option B**: Apply specific workarounds the user chooses for each gap (for example, S3/R2 instead of Drive S3,
     custom images instead of forks/unmapped hub images, standard OTel instead of `@blaxel/telemetry`, or requesting
     Drives/WIF private preview) alongside porting supported code.
   - **Option C**: Stay read-only (audit and migration plan only) while the user decides on architecture or requests
     private-preview allowlists.

If the repo has no Blaxel usage, state that cleanly and stop.

## Step 2: Port code, configs, manifests, IDE setups, and CLI scripts

Use `references/api-mapping.md` for exact 2026-12-08 signatures across TypeScript (`@basetenlabs/sandbox`), Python
(`baseten` sync and `AsyncSandboxClient`), Go (`github.com/basetenlabs/baseten-go/sandbox`), REST, and `baseten` CLI.

- **SDK setup**: replace `@blaxel/core` with `@basetenlabs/sandbox` + `undici`, `blaxel` with `baseten` +
  `"httpx[http2]"`, and `github.com/blaxel-ai/sdk-go` with `github.com/basetenlabs/baseten-go/sandbox`. Remember that
  Baseten SDKs do not auto-read `BASETEN_API_KEY`; pass it explicitly (or use `WorkloadIdentityCredentials`).
- **Built-in and unmapped hub images**: rewrite `blaxel/<name>:<tag>` to `baseten/<name>:latest` for the 15 built-in
  images. For the 8 Blaxel hub images not in Baseten's library (`claude-code`, `codex`, `jupyter-notebook`,
  `jupyter-server`, `benchmark`, `node-slim`, `tailscale`, `code-mode`), build a custom image with `ImageBuilder` or a
  Dockerfile.
- **`blaxel.toml`, declarative YAML manifests, and Dockerfiles**:
  - `type = "sandbox"` or `kind: Sandbox`: keep the Dockerfile, ensure `/usr/local/bin/sandbox-api` and
    `ENTRYPOINT ["/usr/local/bin/sandbox-api"]` are present, remove `runtime.generation` (`mk2`/`mk3`), review hardcoded
    `/blaxel` paths and `BL_*` env vars (transitioning to `BASETEN_SANDBOX_*`), replace `bl push` / `bl deploy` with
    `baseten sandbox image push --name <NAME> --dir . --wait` (map `[build].memoryMb` / `[build].volumeMb` to `--memory`
    / `--volume`; flag `[build].slim`, `[build].cacheDrive`, and `[build.args]`), and translate `bl apply -f` YAML into
    `baseten sandbox create` CLI or SDK calls.
  - Non-sandbox kinds (`Agent`, `Job`, `Function`, `Model`, `Application`, `Policy`, `IntegrationConnection`,
    `CustomDomain`, `VolumeTemplate`, `Drive`): do not blindly convert to a sandbox; flag with alternatives in
    `references/feature-parity.md`.
- **Auth, CI, and workspace secrets**: replace `BL_CLIENT_CREDENTIALS` / OAuth `client_credentials` and
  `blaxel-ai/bl-action` with a Baseten Team API key (`WORKSPACE_MANAGE_ALL`) or WIF private preview, and move
  `${secrets.NAME}` references into per-sandbox secret `envs` (or `baseten org secret` for Models/Chains/Training).
- **Developer coding-agent and IDE setup**: replace `bl setup`, `bl mcp`, `api.blaxel.ai/v0/mcp`, `mcp.blaxel.ai`,
  `docs.blaxel.ai/mcp`, and `blaxel-cli`/`blaxel-sdk` skills in `.mcp.json`, `.cursor/mcp.json`,
  `claude_desktop_config.json`, `opencode.json`, `AGENTS.md`, and `CLAUDE.md` with Baseten's toolkit
  (`npx skills add basetenlabs/baseten-skills -g -y`, `npx add-mcp https://api.baseten.co/mcp -g -y`,
  `npx add-mcp https://docs.baseten.co/mcp -n baseten_docs -g -y`), and document removing old Blaxel skills/MCP entries.
- **Apps, ports, logs, and previews**: bind web servers to `$HOST` (not `0.0.0.0` or `localhost`), avoid port `80` and
  `sandbox-api` port `8080`, keep port `443` previews private, update preview tokens from `bl_preview_token` /
  `X-Blaxel-Preview-Token` to `?preview_token=`, update `sandbox.process.streamLogs` to named `identifier`, replace
  sandbox-wide `bl logs sandbox` with `GET /v1/sandboxes/instances/{name}/logs` (max 7d, cursor-paginated), and remember
  Base Image includes `wget` rather than `curl`.
- **Lifecycle and envs**: set an explicit expiration policy on every `create` (default is 7 days after creation), mark
  readable non-secret envs with `secret: false` (TS/Python) / `NonSecret: true` (Go) / `--plain-env` (CLI), and always
  send the complete env map on `update` without masked `****` values.
- **Unsupported features**: never delete or silently omit snapshots, forks, explicit standby/resume, sessions,
  schedules, domain allowlists, outbound proxy `{{SECRET:...}}` / `{{FUNC:...}}` injection, dedicated egress IPs,
  multi-volume mounts, ephemeral volumes, volume templates, custom kernels, CodeInterpreter, Agent Drives, Drive S3
  endpoints, Drive ACL permissions, cross-workspace image sharing, framework adapters, host plugins,
  `@blaxel/telemetry`, or Billing Explorer calls without confirming the user's chosen workaround from
  `references/feature-parity.md`.
- **Re-scan**: run `python3 scripts/preflight.py /path/to/repo` after editing to verify no forgotten Blaxel imports,
  manifests, IDE MCP entries, CLI calls, or env vars remain (aside from intentionally retained items awaiting user
  decision).

## Step 3: Migrate live sandboxes and data

Always dry-run first. The dry run inspects the live Blaxel sandbox and workspace read-only, prints every item that will
not be carried over (with alternatives) before showing the plan, and writes nothing to Baseten:

```bash
python3 scripts/migrate_sandbox.py <BLAXEL_SANDBOX> \
  [--to <BASETEN_NAME>] \
  [--team <TEAM_ID>] \
  [--image <REF> | --build-image <DOCKERFILE_DIR>] \
  [--region <REGION>] [--cpu <N>] \
  [--plain-env KEY] [--env-file PATH] [--env-from-env KEY] [--allow-missing-envs] \
  [--max-age 7d] [--idle-ttl 24h] [--expires-at 2026-12-31T00:00:00Z] \
  [--baseten-volume <VOL_NAME>:<MOUNT_PATH>[:ro]] \
  [--copy <ABS_PATH>] \
  [--previews] [--restart-processes]
```

Review the dry-run plan and the "Not carried over to Baseten by this run" block with the user, confirm how they want to
handle every listed gap and any missing flags (`--build-image` or `--image` for custom templates, `--copy` for files,
`--baseten-volume` for persistent data, `--previews`, `--restart-processes`, `--plain-env`, `--env-file` /
`--env-from-env`, `--team`), then apply:

```bash
python3 scripts/migrate_sandbox.py <BLAXEL_SANDBOX> ... --apply
```

What `--apply` does:

1. Verifies any existing target Baseten sandbox matches the source workspace, sandbox provenance, and planned
   configuration before resuming (refusing unrelated collisions instead of overwriting), then resolves Blaxel-masked env
   var values read-only via the sandbox filesystem API (or from `--env-file` / `--env-from-env`) without logging secrets
   and refuses to proceed if any masked var cannot be resolved unless `--allow-missing-envs` is passed.
2. Optionally builds a custom image (`--build-image DIR`, honoring `.dockerignore` and `.blaxelignore`) and/or
   creates/reuses one Baseten sandbox volume (`--baseten-volume`, sized to match the source Blaxel volume when mounted
   at the same path).
3. Creates the Baseten sandbox idempotently (`create_if_not_exists: true`) with provenance labels and waits for
   `DEPLOYED`.
4. Reads each `--copy <ABS_PATH>` path read-only from Blaxel (no writes on Blaxel), uploads into a private temporary
   directory on Baseten, verifies SHA-256 and file count, and cleans up destination staging.
5. Recreates non-session previews (`--previews`, skipping previews with masked `requestHeaders` so auth headers are not
   silently dropped, and noting private preview tokens must be newly issued) and restarts running processes
   (`--restart-processes`, preserving source timeouts or setting `timeout: 0` for indefinite servers, and warning if any
   command binds to `0.0.0.0` instead of `$HOST`).

If `--apply` is interrupted partway, re-run the exact same command; creation is idempotent.

## Step 4: Verify on Baseten before cutover

Before telling the user to retire Blaxel resources, verify:

1. Sandbox is `DEPLOYED` with expected image, region, memory, vCPUs, labels, and expiration policy
   (`baseten sandbox describe --name <NAME>`).
2. Copied files and mounted volume persist and match expected contents (`baseten sandbox exec --name <NAME> -- ...`).
3. Non-secret env vars read back cleanly and secret env vars are present inside the sandbox while masked as `****` in
   describe output.
4. Public and private previews respond (private preview requires a newly minted `?preview_token=...` and rejects
   unauthenticated requests with HTTP 401/403).
5. Codebase passes its own tests/typechecks against Baseten Sandboxes and all user-chosen workarounds for unsupported
   features are validated.

Leave Blaxel deletion to the user once they confirm cutover.

## Install and uninstall

Install this skill from `basetenlabs/baseten-skills`:

```bash
npx skills add basetenlabs/baseten-skills --skill blaxel-migrate-to-baseten -g -y
```

Remove this skill completely when done (omit `-g` if installed at project scope):

```bash
npx skills remove blaxel-migrate-to-baseten -g -y
```

If installed manually without the Agent Skills CLI, delete the `blaxel-migrate-to-baseten` folder from your agent's
skills directory (for example `~/.agents/skills/blaxel-migrate-to-baseten`).
