# Blaxel to Baseten Sandboxes: API mapping

Translate Blaxel SDK, CLI, configuration, developer agent setup, and REST calls to Baseten Sandboxes. Verified against
`docs.baseten.co`, `https://api.baseten.co/v1/spec`, `@basetenlabs/sandbox@0.6.1`, `baseten==0.16.0`,
`github.com/basetenlabs/baseten-go/sandbox`, and `baseten` CLI `1.10.0` on 2026-12-08.

Both platforms share the `sandbox-api` runtime routes (`/process`, `/filesystem`, `/filesystem-multipart`,
`/drives/mount`, `/archive/export`, `/network/tunnel`, `/codegen`, `/upgrade`, `/environment/reload`, `/mcp`) and
camelCase runtime payloads. Management API endpoints, auth, naming limits, and SDK client patterns change.

## Setup and authentication

| Area | Blaxel | Baseten Sandboxes |
| --- | --- | --- |
| Install | `npm install @blaxel/core`; `pip install blaxel`; `go get github.com/blaxel-ai/sdk-go` | `npm install @basetenlabs/sandbox undici` (add `@basetenlabs/client` for Drives); `pip install baseten "httpx[http2]"`; `go get github.com/basetenlabs/baseten-go/sandbox` |
| Credentials | `BL_API_KEY` + `BL_WORKSPACE`, `bl login WORKSPACE`, or `~/.blaxel/config.yaml` (SDKs auto-load) | `BASETEN_API_KEY` (personal API key, max 90d expiry, or team API key with `WORKSPACE_MANAGE_ALL` / full model access) or Workload Identity Federation (`WorkloadIdentityCredentials`). SDKs do not auto-read env vars: pass `apiKey` / `api_key` / `APIKey` explicitly. `baseten auth login` authenticates CLI only. |
| Service accounts & OAuth | `BL_CLIENT_CREDENTIALS`, `POST /v0/oauth/token` (`grant_type=client_credentials`), `/v0/service_accounts` | GA: Team API key (`baseten org api-key create`, `WORKSPACE_MANAGE_ALL`). Private preview: Workload Identity Federation (`POST /v1/auth/token`, 1h access tokens for GitHub Actions, AWS, GCP, Azure, Baseten, or custom OIDC issuers; `baseten auth workload-identity-token`), then exchange at `POST /v1/token` for 2h sandbox/drive tokens. |
| GitHub Actions CI | `uses: blaxel-ai/bl-action@v1` with `BL_API_KEY` or `BL_CLIENT_CREDENTIALS` | Install `baseten` CLI (Homebrew or release archive from `github.com/basetenlabs/baseten-cli/releases`) and authenticate with `BASETEN_API_KEY` (Team API key) or GitHub Actions OIDC WIF (`BASETEN_WORKLOAD_IDENTITY_TRUST_RULE_ID` + `BASETEN_WORKLOAD_IDENTITY_TOKEN`). |
| Workspace / team | `BL_WORKSPACE`, `-w WS`, `X-Blaxel-Workspace` | Blaxel workspace maps to Baseten team. Optional if in one team; required if in multiple teams: `teamId` (TS), `team_id` (Python), `TeamID` (Go), header `X-Team-Id` or query `team_id` (REST), `--team <TEAM>` (CLI; list via `baseten org team list`). |
| Client setup | TS: `SandboxInstance.*` (`@blaxel/core`). Python: async `SandboxInstance.*` or sync `SyncSandboxInstance.*` (`blaxel.core`). Go: `blaxel.NewClient()` + `client.Sandboxes`. | TS: `new SandboxClient({ apiKey: process.env.BASETEN_API_KEY!, teamId })`. Python: `with SandboxClient(api_key=os.environ["BASETEN_API_KEY"], team_id=...) as client:` (or `AsyncSandboxClient`). Go: `sandbox.NewClient(sandbox.ClientOptions{APIKey: os.Getenv("BASETEN_API_KEY"), TeamID: ...})`. |
| Raw HTTP token | Bearer from `bl token` or `BL_API_KEY` | Exchange `BASETEN_API_KEY` (or WIF bearer token) at `POST https://api.baseten.co/v1/token` with `Authorization: Bearer $BASETEN_API_KEY` and `{"scopes": ["sandboxes"]}` (add `"drives"` for Drive APIs). Returns `{token, expires_at}` valid up to 2 hours (non-renewable; request a fresh token before expiry). Send `Authorization: Bearer <token>` to `https://api.baseten.co/v1/sandboxes/...`, `<sandbox.url>`, and `<sandbox.url>/mcp`. |

## Sandbox lifecycle

| Blaxel (TS / Python) | Baseten (TS / Python) | Notes |
| --- | --- | --- |
| `SandboxInstance.createIfNotExists({ name, image, memory, region, ports, labels, envs, ttl })` / `create_if_not_exists({...})` | `client.create({ name, image, memory, cpu, region, ports, labels, envs, volumes, externalId, filesystem, lifecycle, createIfNotExists: true })` / `client.create(name=..., image=..., memory=..., cpu=..., region=..., ports=..., labels=..., envs=..., volumes=..., external_id=..., filesystem=..., lifecycle=..., create_if_not_exists=True)` | Returns once `DEPLOYED`. Without `createIfNotExists`, a live conflict returns HTTP 409. Names: 1-49 chars `[a-z0-9-]`, alphanumeric start/end (Blaxel allows 63). Immutable after create: `name`, `image`, `memory`, `cpu`, `region`, `ports`, `filesystem`, `volumes`. |
| `SandboxInstance.get("name")` | `client.get({ name })` (handle) or `client.getInfo({ name })` (record) / `client.get(name=...)`, `client.get_info(name=...)` | Handle from URL without lookup: `client.sandboxFromUrl({ url })` / `client.sandbox_from_url(url=...)` (no preview methods on URL-only handles). |
| `SandboxInstance.list()` | `for await (const s of client.list({ query, statuses: ["DEPLOYED"], externalId }))` / `for s in client.list(query=..., statuses=["DEPLOYED"], external_id=...)` | Excludes terminated by default. `external_id` cannot be combined with `statuses`. API paginates with `cursor` until `pagination.has_more` is false. |
| `updateMetadata`, `updateEnvs`, `updateTtl`, `updateLifecycle` | `client.update({ name, labels, envs, lifecycle, externalId })` / `client.update(name=..., labels=..., envs=..., lifecycle=..., external_id=...)` | Any supplied field replaces the full set (including `envs` and `labels`). Omitted fields remain unchanged. |
| `SandboxInstance.delete("name")`, `sandbox.delete()` | `client.delete({ name })` / `client.delete(name=...)` | Async: transitions `DELETING` -> `TERMINATED` (kept for `terminated_retention`, default `5m`) -> `404`. Wait before reusing a name. |
| Status polling (`bl get sandbox NAME --watch`) | `create` waits for `DEPLOYED`; inspect `getInfo(...).status` | Uppercase statuses: `DEPLOYING`, `DEPLOYED`, `FAILED`, `DEACTIVATING`, `DEACTIVATED`, `DELETING`, `TERMINATED`, `ARCHIVING`, `ARCHIVED`, `UNARCHIVING`, `BUILDING`, `UPLOADING`. Standby still reports `DEPLOYED`. |
| `*.bl.run` URLs; `sandbox.fetch` | Exact `sandbox.url` (Go `sb.URL()`); HTTP services at `<url>/port/<PORT>/` with `Authorization: Bearer <sandbox_token>` | Never synthesize sandbox URLs. Python returns `sandbox.url` with a trailing slash (strip `/` before appending paths). Request timeout: 120s on sandbox URL and `/port/<PORT>/`, 60s on preview URLs. |
| `memory: 4096` (MB); `diskPercent`; `runtime.generation` (`mk2`/`mk3`) | `memory` (1024-262144 MiB, default 4096 = 2 vCPU); `cpu` (1-32 vCPU, 1024-8192 MiB/vCPU); `filesystem: { maxMemoryUsage: "80%" }` (default `80%`); omit `generation` | Default memory-to-vCPU map: 2048=1, 4096=2, 8192=4, 16384=6, 32768=8, 65536=16, 131072+=32. Setting only `cpu` defaults memory to `8192 * cpu` MiB capped at account quota. Baseten runs a single Carbon microVM generation (`GET /v1/sandboxes/configuration`); remove `mk2`/`mk3` `generation` fields. |

## Processes, logs, metrics, telemetry, and billing

| Blaxel (TS / Python / REST) | Baseten (TS / Python / REST) | Notes |
| --- | --- | --- |
| `sandbox.process.exec({ name, command, workingDir, env, waitForCompletion: true, timeout: 60 })` | `sandbox.process.exec({ command, name, workingDir, env, waitForCompletion: true, timeout })` / `exec(command=..., name=..., working_dir=..., env=..., wait_for_completion=True, timeout=...)` | Nonzero exit codes still return HTTP 200; always check `result.exitCode` / `result.exit_code`. Supports `execStream` / `exec_stream` for live output. |
| Background with keep-alive and port wait | `exec({ command, name, keepAlive: true, waitForPorts: [3000], restartOnFailure: true, maxRestarts: 3, timeout: 0 })` / snake_case in Python | Without `keepAlive: true`, idle standby pauses running processes. A `keepAlive` process without `timeout` auto-kills after 600s; set `timeout: 0` for no auto-kill. |
| `process.get`, `process.list`, `process.wait`, `process.stop`, `process.kill` | `sandbox.process.get({ identifier })`, `list()`, `wait({ identifier })`, `stop({ identifier })`, `kill({ identifier })` / keyword args in Python | Positional identifier becomes named `identifier` (process name or PID). |
| Per-process logs, streaming, and stdin (`streamLogs(name, { onLog })`) | `sandbox.process.logs({ identifier })`, `streamLogs({ identifier, onLog, onStdout, onStderr })`, `writeStdin({ identifier, data })`, `closeStdin({ identifier })` / snake_case in Python | Per-process streaming is supported with named `identifier`. For interactive input, start the process with `stdin: true`. |
| Sandbox-wide runtime logs (`bl logs sandbox NAME -f`) and metrics | `GET /v1/sandboxes/instances/{name}/logs` (max 7d, cursor-paginated, no streaming, no CLI) and `GET /v1/sandboxes/instances/{name}/metrics` (`CURRENT`, `SUMMARY`, `SERIES`, max 7d, no CLI) | Use `baseten api management` or direct HTTP with a sandbox bearer token. Baseten's org-wide OTLP log/metrics export and Prometheus scrape cover Dedicated Inference, Chains, Training, and Model APIs, not Sandboxes. |
| `@blaxel/telemetry`, `blaxel.telemetry`, `BL_ENABLE_OPENTELEMETRY` | No Sandbox-managed OTel SDK | Instrument workloads with standard OpenTelemetry SDKs exporting to your own OTLP collector. |
| Billing Explorer API (`GET /v0/accounts/{id}/metrics`) | `GET /v1/billing/usage_summary` / `baseten org billing usage` (Dedicated, Model APIs, Training, Loops; max 31d) | Sandboxes and Drives are not included in `/v1/billing/*` yet; use `/v1/sandboxes/instances/{name}/metrics` and the Baseten billing dashboard. |

## Filesystem

| Blaxel (TS / Python) | Baseten (TS / Python) | Notes |
| --- | --- | --- |
| `sandbox.fs.write(path, content)`, `read(path)` | `sandbox.fs.write({ path, content })`, `read({ path })` / `write(path=..., content=...)`, `read(path=...)` | Positional arguments become named fields/keyword arguments. |
| `writeBinary` / `write_binary`, `readBinary` / `read_binary` | `sandbox.fs.writeBytes({ path, content })`, `readBytes({ path })` / `write_bytes(path=..., content=...)`, `read_bytes(path=...)` | Same runtime binary transfer semantics. |
| `fs.ls`, `fs.mkdir`, `fs.rm`, `fs.cp`, `fs.writeTree` | `sandbox.fs.list({ path })`, `mkdir({ path })`, `remove({ path, recursive })`, `copy({ source, destination })`, `writeTree({ rootPath, files })` / snake_case in Python | All wrapped directly in TS, Python, and Go SDKs. |
| `fs.find`, `fs.grep`, `fs.watch` | `sandbox.fs.find({ path, ... })`, `grep({ path, query, ... })`, `watch({ path, ... })` / keyword args in Python | Same runtime search and directory watch capabilities. |
| Multipart upload and raw routes | `sandbox.rawApi` (TS), `sandbox.raw_api` (Python), `sb.API()` (Go) for `/filesystem-multipart/*` and other low-level routes | In TS `@basetenlabs/sandbox@0.6.1`, `sandbox.codegen`, `sandbox.system`, and `sandbox.network` are unimplemented stubs that throw; use `rawApi` instead. Python and Go omit those three namespaces. |

## Previews and preview tokens

| Blaxel (TS / Python) | Baseten (TS / Python) | Notes |
| --- | --- | --- |
| `sandbox.previews.createIfNotExists({ metadata: { name }, spec: { port: 3000, public: true } })` | `sandbox.previews.create({ name, port: 3000, public: true, createIfNotExists: true, requestHeaders, responseHeaders, ttlMs })` / `create(name=..., port=3000, public=True, create_if_not_exists=True, ...)` | Flat fields, no `metadata`/`spec`. Private by default (`public: false`). Bind app to `$HOST`. Port `80` is rejected; ports `443` and `8080` must stay private (`8080` is `sandbox-api`). Preview timeout is 60s. |
| `preview.spec?.url` / `preview.spec.url` | `preview.url` | Always server-assigned (`https://<hash>.<region>.preview.b10.co`). |
| `preview.tokens.create`; `bl_preview_token` or `X-Blaxel-Preview-Token` | `sandbox.previews.createToken({ previewName, expiresAt, createIfNotExists })`, `listTokens`, `deleteToken` / snake_case in Python | Pass token as `preview.url?preview_token=<token>` (first request sets a browser cookie). A sandbox access token does not open a private preview. |
| Update / inspect / list / delete preview | `sandbox.previews.update({ name, public, ttlMs, expiresAt, requestHeaders, responseHeaders })`, `getInfo({ name, showSecrets })`, `list()`, `delete({ name })` / snake_case in Python | `requestHeaders` are masked as `****` unless `showSecrets: true` by a workspace admin. `PATCH` replaces the full header map. Never resend `****`. |
| `prefixUrl` / `customDomain` / `kind: CustomDomain` | No equivalent | Put your own reverse proxy or CDN in front of `preview.url`. |

## Volumes and drives

| Blaxel (TS / Python) | Baseten (TS / Python) | Notes |
| --- | --- | --- |
| `VolumeInstance.createIfNotExists({ name, size: 1024, region, labels })` | `client.volumes.create({ name, size: "10Gi", region, labels })` / `client.volumes.create(name=..., size="10Gi", region=..., labels=...)` | Poll `client.volumes.getInfo({ name })` while status is `DEPLOYING`. Size accepts `"10Gi"`, `"512Mi"`, or integer MiB. Grow-only via `client.volumes.update`. Distinct from BDN sealed volumes (`baseten volume`). |
| `volumes: [{ name, mountPath, readOnly }]` | `volumes: [{ name, mountPath, readOnly }]` / `volumes=[SandboxVolumeMount(name=..., mount_path=..., read_only=...)]` | Set at create only. Max 1 sandbox volume per sandbox, attached to at most 1 sandbox at a time, in the same region and team. |
| `VolumeInstance.list()`, `delete("name")` | `client.volumes.list()`, `client.volumes.delete({ name })` / `list()`, `delete(name=...)` | Delete sandboxes mounting the volume and wait for detachment before deleting the volume. |
| `DriveInstance` + `sandbox.drives.mount` (Agent Drive) | Private preview: `ManagementClient.drives.{create,getInfo,list,update,delete}` + `sandbox.drives.{mount,unmount,listMounts}` (`baseten drive` + `baseten sandbox drive`) | Requires org allowlist (`support@baseten.co`). Available in `us-was-1` and `eu-fra-1` only. Runtime mount only (cannot attach at create). Mounts survive standby. Unmount before deleting a drive. No S3 endpoint (`s3Url`) and no per-sandbox ACL `permissions`. GA fallback: single-sandbox volume or AWS S3 / R2 / GCS. |

## Expiration and lifecycle

| Blaxel | Baseten (TS / Python) | Notes |
| --- | --- | --- |
| `ttl: "24h"` or `ttl-max-age` | `lifecycle: { expirationPolicies: [{ type: "TTL_MAX_AGE", afterMs: 86_400_000, action: "DELETE" }] }` / `SandboxLifecycle(expiration_policies=[SandboxExpirationPolicyMaxAge(after=timedelta(hours=24), action="DELETE")])` | Without an explicit policy, Baseten deletes sandboxes 7 days after creation. `TTL_MAX_AGE` counts from creation, even after an update. |
| `ttl-idle` | `{ type: "TTL_IDLE", afterMs, action: "DELETE" }` / `SandboxExpirationPolicyIdle(after=timedelta(...), action="DELETE")` | Duration strings in API/CLI accept Go units (`30m`, `1h30m`) or whole days/weeks (`7d`, `2w`; never mix `1d12h`, use `36h`). |
| `date` / `expires` | `{ type: "DATE", at: new Date(...), action: "DELETE" }` / `SandboxExpirationPolicyDate(at=datetime(...), action="DELETE")` | API field is `{"type": "DATE", "value": "2026-12-31T00:00:00Z", "action": "DELETE"}`; CLI `--expires-at`. |
| Update lifecycle | `client.update({ name, lifecycle })` / `client.update(name=..., lifecycle=...)` | Replaces the full policy list (cannot be empty on update; CLI v1.11+ adds `--clear-expiration`). `terminated_retention` defaults to `5m`. |

## Images, `blaxel.toml`, declarative YAML manifests, and Dockerfiles

| Blaxel | Baseten | Notes |
| --- | --- | --- |
| `image: "blaxel/<name>:<tag>"` | `image: "baseten/<name>:latest"` | 15 built-in images: `base-image`, `astro`, `chromium`, `cua-xfce`, `docker-in-sandbox`, `expo`, `lightpanda`, `nextjs`, `node`, `playwright-chromium`, `playwright-firefox`, `py-app`, `ts-app`, `vite`, `xfce-vnc`. Base Image has Python and `wget` (not `curl`). Eight unmapped Blaxel hub images (`claude-code`, `codex`, `jupyter-notebook`, `jupyter-server`, `benchmark`, `node-slim`, `tailscale`, `code-mode`) require a custom image. |
| `blaxel.toml` (`type = "sandbox"`) + `Dockerfile` + `bl push` / `bl deploy` | `baseten sandbox image push --name NAME --dir . --wait`, then `image: "NAME:latest"` (SDK) or `--image sandbox/NAME:latest` (CLI) | Keep `COPY --from=ghcr.io/blaxel-ai/sandbox:latest /sandbox-api /usr/local/bin/sandbox-api` (or pinned digest) and `ENTRYPOINT ["/usr/local/bin/sandbox-api"]`. Map `[build].memoryMb` / `[build].volumeMb` to `--memory` / `--volume` (max 5 GB ZIP; HIPAA teams require `--volume 0`). Default ignores skip `.git`, `.blaxel`, `.baseten`, `.env`, `node_modules`, `.venv`, `__pycache__`, `dist`. |
| Declarative YAML (`apiVersion: blaxel.ai/v1alpha1`, `kind: Sandbox | Volume`) + `bl apply -f` | Imperative `baseten sandbox create` / `baseten sandbox volume create` or SDK scripts | Baseten has no YAML apply engine. Map `spec.runtime.*` (`image`, `memory`, `diskPercent`, `ports`, `envs`, `ttl`), `spec.region`, `spec.lifecycle`, and `spec.volumes` (max 1) into create args; flag non-Sandbox kinds (`Agent`, `Job`, `Function`, `Model`, `Application`, `Policy`, `IntegrationConnection`, `CustomDomain`, `VolumeTemplate`, `Drive`). |
| `ImageInstance.fromRegistry(...)` (`@blaxel/core` / `blaxel.core`) | `ImageBuilder.fromRegistry("node:24-alpine3.21").runCommands("...").addFile("/f", "text")` + `client.images.push({ name, builder })` (same fluent methods in Python/Go) | `ImageBuilder` injects `sandbox-api` and entrypoint automatically. Pin with `sandboxApiImage` / `sandbox_api_image` / `SandboxAPIImage`. `client.images.push` builds the reusable image; follow with `client.create({ image: "NAME:latest" })`. |
| Registry `image` in `blaxel.toml` (`--registry-cred`, `--docker-config`) | `baseten sandbox image push --name NAME --registry-image REF --wait [--docker-config ~/.docker/config.json]` | Source image must already bundle and start `/usr/local/bin/sandbox-api`. |
| Cross-workspace image sharing (`bl share image` / `bl unshare image`) | No sharing API (images are team-scoped) | Push the Dockerfile or import the registry image into each target team using `baseten sandbox image push --team <TEAM>`. |
| Image cleanup and tags | `client.images.{list,getInfo,logs,listTags,deleteTag,delete,cleanup,listLibrary}` / `baseten sandbox image {list,describe,logs,list-tags,delete,list-library}` | Tags are service-assigned; `latest` tracks the newest tag. `POST /v1/sandboxes/cleanup_images` reaps unused versions in time-bounded batches (`has_more`). |

## Environment variables and secrets

| Blaxel | Baseten (TS / Python / Go) | Notes |
| --- | --- | --- |
| `envs: [{ name, value }]`, `[env]`, `bl deploy -s K=V` | TS: `envs: { K: { value: "v" }, P: { value: "x", secret: false } }`. Python: `envs={"P": SandboxEnvValue(value="x", secret=False)}`. Go: `Envs: map[string]sandbox.EnvValue{"P": {Value: "x", NonSecret: true}}`. CLI: `--env K=V` (secret), `--plain-env P=x`. | Secret by default (`****` on describe/get). Names must match `^[A-Za-z_][A-Za-z0-9_]*$`. `GET /v1/sandboxes/instances/{name}` does not reveal secret values (no `--show-secrets` flag); verify inside the sandbox via `exec`. |
| Workspace secrets (`SecretInstance`, `/v0/secrets`, `${secrets.NAME}`) | `baseten org secret {list,set,delete}` (for Models, Chains, and Training) vs per-sandbox `envs` | Baseten Sandboxes do not interpolate `${secrets.NAME}` or read org secrets by name; pass per-sandbox secrets via `envs` (secret by default). |
| Update envs | `client.update({ name, envs })` | Replaces the entire env set. Resend every variable with real values, never `****`. Runtime reload endpoint: `POST <url>/environment/reload`. |
| `BL_*` platform env vars inside sandboxes | Transitioning from `BL_*` to `BASETEN_SANDBOX_*` | Audit scripts reading `BL_SANDBOX_*` or hardcoded `/blaxel` paths and verify inside a live Baseten sandbox. Never put `BASETEN_API_KEY` in sandbox envs. |

## Developer coding-agent and IDE setup

| Blaxel | Baseten | Cleanup / uninstall old Blaxel setup |
| --- | --- | --- |
| `bl setup` / `bl skills install` (`blaxel-ai/agent-skills`, `blaxel-cli`, `blaxel-sdk`) | `npx skills add basetenlabs/baseten-skills -g -y` | Run `bl skills autoupdate off`, remove `~/.agents/skills/blaxel-*` and any agent skill symlinks (such as `~/.claude/skills/blaxel-*`), and remove `~/.blaxel/skills`. |
| `bl mcp`, `https://api.blaxel.ai/v0/mcp`, `https://mcp.blaxel.ai` | `npx add-mcp https://api.baseten.co/mcp -g -y` (OAuth; in CI add `--header "Authorization: Bearer ${BASETEN_MCP_KEY}"`; if Claude Desktop is installed, pass explicit `-a claude-code -a cursor`). Note: no `baseten mcp` CLI subcommand. | Remove Blaxel server entries from `.mcp.json`, `.cursor/mcp.json`, `claude_desktop_config.json`, and `opencode.json`, and run `bl logout` to clear local `~/.blaxel` credentials. |
| `https://docs.blaxel.ai/mcp` | `npx add-mcp https://docs.baseten.co/mcp -n baseten_docs -g -y` (and `https://docs.baseten.co/llms.txt`) | Remove `docs.blaxel.ai/mcp` entries from IDE MCP configs and update `AGENTS.md` / `CLAUDE.md` instructions. |
| `blTools` / `bl_tools` (sandbox MCP) | Connect any standard MCP client directly to `<sandbox.url>/mcp` with `Authorization: Bearer <SANDBOX_TOKEN>` from `POST /v1/token` | Never pass `BASETEN_API_KEY` directly to `<sandbox.url>/mcp`. |

## Go SDK (`github.com/blaxel-ai/sdk-go` to `github.com/basetenlabs/baseten-go/sandbox`)

Every Baseten Go call takes `ctx context.Context` first.

| Blaxel Go (`sdk-go`) | Baseten Go (`baseten-go/sandbox` and `baseten-go/client`) |
| --- | --- |
| `blaxel.NewClient()` | `sandbox.NewClient(sandbox.ClientOptions{APIKey: os.Getenv("BASETEN_API_KEY"), TeamID: teamID})` (use `client.NewManagementClient` for Drives) |
| `client.Sandboxes.CreateIfNotExists(ctx, ...)` | `client.Create(ctx, sandbox.CreateOptions{Name, Image, Memory, CPU, Region, Labels, ExternalID, Envs, Ports, Filesystem, Volumes, Lifecycle, CreateIfNotExists: true})` |
| `client.Sandboxes.Get` / `List` / `Update` / `Delete` | `client.Get`, `client.GetInfo`, `for info, err := range client.List(ctx, sandbox.ListOptions{...})`, `client.Update`, `client.Delete`, `client.SandboxFromURL` |
| `sb.Process.Exec` / `Wait` / `List` / `Logs` / `Stop` / `Kill` | `sb.Process().Exec`, `ExecStream`, `Wait`, `Get`, `List`, `Logs`, `StreamLogs`, `Stop`, `Kill`, `WriteStdin`, `CloseStdin` |
| `sb.FS.Read` / `Write` / `LS` / `RM` / `Mkdir` / `Find` / `Grep` / `Watch` | `sb.FS().Read`, `ReadBytes`, `Write`, `WriteBytes`, `WriteTree`, `Mkdir`, `List`, `Remove`, `Copy`, `Find`, `Grep`, `Watch` |
| `sb.Previews.Create` / `Tokens.Create` / `Delete` | `sb.Previews().Create`, `GetInfo`, `List`, `Update`, `Delete`, `CreateToken`, `ListTokens`, `DeleteToken` |
| `client.Volumes.*` | `client.Volumes().Create`, `GetInfo`, `List`, `Update`, `Delete` |
| `client.Drives.*` + `sb.Drives.*` | `mgmt.Drives().{Create,GetInfo,List,Update,Delete}` + `sb.Drives().{Mount,Unmount,ListMounts}` (private preview) |
| Custom image build | `sandbox.NewImageBuilder("node:24-alpine3.21").RunCommands("...").AddFile(...)` + `client.Images().Push(ctx, sandbox.ImagePushOptions{Name, SourceBuilder: builder})` |

## CLI (`bl` to `baseten`)

| Blaxel CLI (`bl`) | Baseten CLI (`baseten`) |
| --- | --- |
| `bl login WS`; `bl workspaces`; `bl token` | `baseten auth login`; `baseten org team list` then `--team <TEAM>`; no token subcommand (`POST /v1/token`); WIF via `baseten auth workload-identity-token` |
| `bl get sandboxes`; `bl get sandbox NAME` | `baseten sandbox list [--status deployed] [--query TEXT] [--external-id ID]`; `baseten sandbox describe --name NAME [--jq '.url']` |
| `bl apply -f sandbox.yaml`; `bl deploy` (sandbox) | `baseten sandbox create --name NAME --image baseten/base-image:latest --memory 4096 --cpu 2 --region us-pdx-1 --env K=V --plain-env P=x --label k=v --max-age 24h --idle-ttl 30m --volume data:/data --if-not-exists` (no `--port` flag on CLI; use SDK/API or `preview create`) |
| `bl delete sandbox NAME` | `baseten sandbox delete --name NAME [--yes]` |
| `bl connect sandbox NAME` | `baseten sandbox connect --name NAME` (`baseten ssh` is for models/training only, not sandboxes) |
| `bl run sandbox NAME --path /process --data '...'` | `baseten sandbox exec --name NAME [--working-dir DIR] [--env K=V] [--timeout 10m] -- CMD` |
| Background process start / list / inspect / wait / logs / stop / kill | `baseten sandbox process {start,list,describe,wait,logs,stop,kill} --name NAME --process-name P` |
| `bl run sandbox NAME --method GET --path /filesystem//app/f` | No `baseten sandbox fs` command: use `baseten sandbox exec --name NAME -- cat /app/f`, SDK `sandbox.fs`, or `baseten api sandbox --sandbox-url "$URL" /filesystem/app/f` |
| `bl logs sandbox NAME` (sandbox-wide) | No CLI subcommand or streaming: use `baseten api management /v1/sandboxes/instances/NAME/logs` (max 7d, cursor) or the dashboard |
| `bl get/delete sandbox NAME previews` | `baseten sandbox preview {list,describe,create,update,delete} --name NAME`; tokens: `baseten sandbox preview token {create,list,delete}` |
| `bl get/delete volumes` | `baseten sandbox volume {list,describe,create,update,delete}` (not `baseten volume`, which manages BDN sealed volumes) |
| `bl drive ...` | Private preview: `baseten drive {list,describe,create,update,delete}` and `baseten sandbox drive {list,mount,unmount}` |
| `bl get sandbox-hub`; `bl get images`; `bl push` | `baseten sandbox image list-library`; `image list`; `image describe --name NAME`; `image list-tags --name NAME`; `image push --name NAME --dir . --wait`; `image logs --name NAME`; `image delete --name NAME` |
| `bl setup`, `bl mcp`, `bl skills install` | `npx skills add basetenlabs/baseten-skills -g -y`, `npx add-mcp https://api.baseten.co/mcp -g -y`, `npx add-mcp https://docs.baseten.co/mcp -n baseten_docs -g -y` |
| `bl share image`, `bl fork`, `bl chat`, `bl serve`, `bl deploy` (agent/job/function/app) | No sandbox CLI equivalent (see `references/feature-parity.md`) |

## Before and after

Create a sandbox with an image, memory, an env var, and a 24h expiration; run a command; write a file; start an HTTP
server; open a public preview; delete the sandbox.

TypeScript, Blaxel:

```typescript
import { SandboxInstance } from "@blaxel/core";

const sandbox = await SandboxInstance.createIfNotExists({
  name: "my-sandbox",
  image: "blaxel/base-image:latest",
  memory: 4096,
  region: "us-pdx-1",
  ports: [{ target: 3000, protocol: "HTTP" }],
  envs: [{ name: "APP_MODE", value: "demo" }],
  ttl: "24h",
});
await sandbox.process.exec({ command: "python3 --version", waitForCompletion: true });
await sandbox.fs.write("/tmp/index.html", "<h1>hello</h1>");
await sandbox.process.exec({
  name: "web",
  command: "python3 -m http.server 3000 --bind 0.0.0.0 --directory /tmp",
  waitForPorts: [3000],
});
const preview = await sandbox.previews.createIfNotExists({
  metadata: { name: "web" },
  spec: { port: 3000, public: true },
});
console.log(preview.spec?.url);
await SandboxInstance.delete("my-sandbox");
```

TypeScript, Baseten:

```typescript
import { SandboxClient } from "@basetenlabs/sandbox";

const client = new SandboxClient({ apiKey: process.env.BASETEN_API_KEY! });
const sandbox = await client.create({
  name: "my-sandbox",
  image: "baseten/base-image:latest",
  memory: 4096,
  region: "us-pdx-1",
  ports: [{ name: "web", target: 3000, protocol: "HTTP" }],
  envs: { APP_MODE: { value: "demo", secret: false } },
  lifecycle: { expirationPolicies: [{ type: "TTL_MAX_AGE", afterMs: 86_400_000, action: "DELETE" }] },
  createIfNotExists: true,
});
const result = await sandbox.process.exec({ command: "python3 --version", waitForCompletion: true });
console.log(result.stdout, result.exitCode);
await sandbox.fs.write({ path: "/tmp/index.html", content: "<h1>hello</h1>" });
await sandbox.process.exec({
  command: 'python3 -m http.server 3000 --bind "$HOST" --directory /tmp',
  name: "web",
  waitForPorts: [3000],
});
const preview = await sandbox.previews.create({ name: "web", port: 3000, public: true, createIfNotExists: true });
console.log(preview.url);
await client.delete({ name: "my-sandbox" });
```

Python, Blaxel:

```python
import asyncio
from blaxel.core import SandboxInstance

async def main():
    sandbox = await SandboxInstance.create_if_not_exists({
        "name": "my-sandbox",
        "image": "blaxel/base-image:latest",
        "memory": 4096,
        "region": "us-pdx-1",
        "ports": [{"target": 3000, "protocol": "HTTP"}],
        "envs": [{"name": "APP_MODE", "value": "demo"}],
        "ttl": "24h",
    })
    await sandbox.process.exec({"command": "python3 --version", "wait_for_completion": True})
    await sandbox.fs.write("/tmp/index.html", "<h1>hello</h1>")
    await sandbox.process.exec({
        "name": "web",
        "command": "python3 -m http.server 3000 --bind 0.0.0.0 --directory /tmp",
        "wait_for_ports": [3000],
    })
    preview = await sandbox.previews.create_if_not_exists({
        "metadata": {"name": "web"},
        "spec": {"port": 3000, "public": True},
    })
    print(preview.spec.url)
    await SandboxInstance.delete("my-sandbox")

asyncio.run(main())
```

Python, Baseten (use `AsyncSandboxClient` if porting async code directly):

```python
import os
from datetime import timedelta

from baseten.sandbox import (
    SandboxClient,
    SandboxEnvValue,
    SandboxExpirationPolicyMaxAge,
    SandboxLifecycle,
    SandboxPort,
)

with SandboxClient(api_key=os.environ["BASETEN_API_KEY"]) as client:
    sandbox = client.create(
        name="my-sandbox",
        image="baseten/base-image:latest",
        memory=4096,
        region="us-pdx-1",
        ports=[SandboxPort(name="web", target=3000, protocol="HTTP")],
        envs={"APP_MODE": SandboxEnvValue(value="demo", secret=False)},
        lifecycle=SandboxLifecycle(
            expiration_policies=[SandboxExpirationPolicyMaxAge(after=timedelta(hours=24), action="DELETE")]
        ),
        create_if_not_exists=True,
    )
    result = sandbox.process.exec(command="python3 --version", wait_for_completion=True)
    print(result.stdout, result.exit_code)
    sandbox.fs.write(path="/tmp/index.html", content="<h1>hello</h1>")
    sandbox.process.exec(
        command='python3 -m http.server 3000 --bind "$HOST" --directory /tmp',
        name="web",
        wait_for_ports=[3000],
    )
    preview = sandbox.previews.create(name="web", port=3000, public=True, create_if_not_exists=True)
    print(preview.url)
    client.delete(name="my-sandbox")
```
