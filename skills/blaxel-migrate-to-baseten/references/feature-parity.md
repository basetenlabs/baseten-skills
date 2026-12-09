# Feature parity, unsupported features, and workarounds

Comprehensive gap matrix between Blaxel and Baseten Sandboxes verified on 2026-12-08. Every `MISSING`, `PREVIEW`, and
`OUT OF SCOPE` feature below is detected by `scripts/preflight.py` (in code, YAML manifests, `blaxel.toml`, IDE/MCP
configs, Dockerfiles, `.env`, and live Blaxel workspaces) and surfaced up front by `scripts/migrate_sandbox.py`. Never
silently drop any of them during a migration; explain each gap in plain English, show the concrete alternative, and ask
the user how they want to proceed.

## Features with no GA Baseten equivalent (`MISSING`)

| Blaxel feature | Detection signals | Concrete Baseten workaround |
| --- | --- | --- |
| Snapshots, restore, and fork | `sandbox.snapshots.*`, `Snapshot.*`, `sandbox.snapshot()`, `sandbox.fork()`, `sandbox.restore()`, `bl fork`, `bl get snapshots`, `/snapshots` | Bake reusable baseline state into a custom image via `ImageBuilder` or `baseten sandbox image push`, or transfer working directories between sandboxes with `scripts/migrate_sandbox.py --copy`. |
| Fork + dedicated egress IP combination | Both snapshot/fork and dedicated egress IP/VPC detected in the same codebase or workspace | Neither forks nor dedicated egress IPs exist on Baseten. Replace fork templates with versioned custom images and route fixed-IP outbound traffic through an external proxy or NAT gateway you control. |
| Explicit pause, standby, resume, or CRIU control | `POST /standby`, `POST /resume`, `sandbox.standby()`, `sandbox.resume()`, `proxy.standby`, CRIU pause/resume calls | Baseten enters standby automatically when idle and resumes automatically on the next request. Use `keepAlive: true` to keep a sandbox awake for background jobs, or persist state on a volume / export via `POST <url>/archive/export`. |
| Lifecycle signals and standby grace periods | `terminationGracePeriodSeconds`, `standbyGracePeriodSeconds`, `SIGUSR2`, `BLAXEL_STANDBY_READY_FILE` | Flush state explicitly with a `process.exec` step before idle or deletion, or write state continuously to a mounted sandbox volume. |
| Archive and unarchive | `sandbox.archive()`, `sandbox.unarchive()`, `SandboxInstance.archive` | Call `POST <sandbox.url>/archive/export` to your own presigned object-storage URL and unpack into a new sandbox when needed, or keep persistent data on a sandbox volume. |
| Sandbox sessions | `sandbox.sessions.*`, `fromSession`, `from_session`, `session-*` previews | Proxy browser traffic through your own backend, or issue a scoped private preview token (`?preview_token=...`). Never send a sandbox access token to a browser because it carries all team memberships. |
| Sandbox schedules / cron | `sandbox.schedules.*`, `/sandboxes/{name}/schedules`, `/v0/schedules`, `[[triggers]]` (`type = "cron"`) | Run cron, GitHub Actions, Temporal, or your backend scheduler and invoke `sandbox.process.exec` on schedule. |
| Preview custom domains and prefix URLs | `customDomain`, `prefixUrl`, `prefix_url`, `/customdomains`, `kind: CustomDomain`, `X-Blaxel-Fallback` | Baseten previews use server-assigned `preview.url` only (white-label custom domains exist only on Frontier Gateway in limited availability, not Sandboxes). Place your own reverse proxy or CDN (Cloudflare, CloudFront, Nginx) in front of `preview.url`. |
| Outbound proxy with secret and function injection | `network.proxy.routing`, `{{SECRET:...}}`, `{{FUNC:...}}`, `X-Blaxel-Func-`, `proxy.bypass` | Pass short-lived, narrowly scoped credentials as secret envs (never `BASETEN_API_KEY`) or route sensitive third-party API calls through your own backend proxy. |
| Domain allow/deny lists and outbound firewall | `allowedDomains`, `forbiddenDomains`, `allowed_domains`, `forbidden_domains`, `network.firewall`, `Proxy-Error` | For deny-all after setup, call `DELETE <sandbox.url>/network/tunnel` via `rawApi` / HTTP. For domain allowlists, route egress through your own filtering proxy configured with `HTTP_PROXY` / `HTTPS_PROXY` (Baseten's declarative `egress_restrictions` apply only to model deployments, not Sandboxes). |
| Dedicated egress IPs and VPC | `network.egress`, `/vpcs`, `/egressgateways`, `/egressips`, `dedicated` egress mode | Route calls that need a static allowlisted source IP or VPC connectivity through an external proxy or NAT gateway you control (or Enterprise single-tenant / self-hosted BYOC for Dedicated Inference). |
| Custom kernel variants and `extraArgs` | `extraArgs` (`iptables`, `android`, `kernelExtensions`, `landlock`, `tun`), `kernelVariant`, `kernelPreview` | Test the workload on Baseten's default kernel. For Docker workloads use `baseten/docker-in-sandbox:latest`; for Tailscale use userspace networking in a custom image. |
| Multiple volumes per sandbox | More than one persistent volume in `volumes` / `[[volumes]]` | Baseten allows at most 1 sandbox volume per sandbox. Consolidate paths under subdirectories on a single volume, use private-preview Drives (when enabled in `us-was-1`/`eu-fra-1`), or sync secondary data via object storage. |
| Volume templates | `type = "volume-template"`, `kind: VolumeTemplate`, `VolumeInstance.create({ template })`, `/volume_templates` | Bake static starter data into a custom image, or run a one-time setup sandbox that populates a fresh Baseten sandbox volume. |
| Ephemeral volumes | `type = "ephemeral"`, `ephemeralVolumes` | Size sandbox memory and `filesystem.max_memory_usage` (default `80%`) for in-memory scratch space, or create and delete a sandbox volume around the run. |
| CodeInterpreter and Jupyter built-in images | `CodeInterpreter`, `SyncCodeInterpreter`, `create_code_context`, `run_code`, `blaxel/jupyter-notebook`, `blaxel/jupyter-server` | Build a custom image with Python/Jupyter and `/usr/local/bin/sandbox-api`, then run code through `process.exec` or expose a Jupyter server behind a private preview. |
| Agent Drive S3-compatible endpoint | `s3.blaxel.ai`, `s3Url`, `s_3_url`, live `/drives` with `state.s3Url` | Baseten Drives have no S3 endpoint. Store shared objects directly in AWS S3, Cloudflare R2, or GCS when external S3 clients (`aws s3`, `boto3`, AWS SDK) need access, and read or sync them from inside Baseten Sandboxes. |
| Agent Drive per-sandbox ACL permissions | `DriveSpec.permissions`, `DrivePermission`, `/drives/{name}/access-token`, `/drives/jwks.json`, live `/drives` with `spec.permissions` | Baseten Drives are team-wide with no per-sandbox label or path rules. Separate sensitive data into distinct Baseten teams, use single-sandbox volumes, or enforce per-workload IAM policies on AWS S3 / GCS. |
| Cross-workspace and cross-account image sharing | `bl share image`, `bl unshare image`, `/pending-image-shares`, `/images/.../share`, `sourceWorkspace` | Baseten sandbox images are scoped to a single team. Push the Dockerfile or import the registry image (`baseten sandbox image push --team <TEAM>`) into each target Baseten team. |
| Sandbox host plugins and third-party Blaxel providers | `@mastra/blaxel`, `@computesdk/blaxel`, `@openai/agents-extensions/sandbox/blaxel`, `openai-agents[blaxel]`, `@blaxel/dsh-sandbox`, `herdr-blaxel-sandbox-plugin`, `blaxel.sandbox`, `openshell-driver-blaxel`, `openclaw`, Omnara `"provider": "blaxel"`, n8n | No drop-in Baseten Sandbox plugin ships for these Blaxel host drivers yet (Baseten ships `github.com/basetenlabs/n8n-nodes-baseten` for inference workflows). Check host support or replace the Blaxel adapter with `@basetenlabs/sandbox`, `baseten.sandbox`, or `baseten-go/sandbox`. |
| Blaxel OpenTelemetry SDK (`@blaxel/telemetry`, `blaxel.telemetry`) | `@blaxel/telemetry`, `blaxel.telemetry`, `BL_ENABLE_OPENTELEMETRY`, `BL_DEBUG_TELEMETRY` | Baseten's built-in OTLP log export, OTLP metrics export, tracing, and Prometheus scrape (`https://app.baseten.co/metrics`) cover Dedicated Inference, Chains, Training, and Model APIs, not Sandboxes. Export from inside sandboxes with standard OpenTelemetry SDKs to your own OTLP collector, and query sandbox runtime telemetry via `GET /v1/sandboxes/instances/{name}/logs` and `/metrics`. |
| Blaxel Billing Explorer API | `GET /v0/accounts/{accountId}/metrics`, `billingDimension`, `sandbox_compute_runtime_gbs`, `volume_storage_gbs` | `GET /v1/billing/usage_summary` and `baseten org billing usage` (max 31-day window) cover Dedicated Inference, Model APIs, Training, and Loops, without Sandboxes or Drives breakdown. Track sandbox utilization via `GET /v1/sandboxes/instances/{name}/metrics` and the Baseten billing dashboard. |

## Private preview on Baseten (`PREVIEW`)

| Blaxel feature | Current Baseten status (2026-12-08) | Migration guidance |
| --- | --- | --- |
| Agent Drive (`DriveInstance`, `SyncDriveInstance`, `sandbox.drives.*`, `bl drive`, `kind: Drive`, `[build].cacheDrive`) | Baseten Drives are in **private preview** (requires org allowlist via `support@baseten.co`), available only in `us-was-1` and `eu-fra-1`, and support **runtime mounting only** (`ManagementClient.drives` + `sandbox.drives.mount`, `baseten drive` + `baseten sandbox drive`). Mounts survive standby, but create-time mounts, `[build].cacheDrive`, S3 endpoints, and per-sandbox ACLs are not supported. | Request org allowlist from `support@baseten.co` if staying in `us-was-1` / `eu-fra-1` and move drive mounting after `client.create()`. Otherwise use a GA fallback: one sandbox volume per sandbox (for single-writer persistence) or S3/GCS object storage (for multi-sandbox sharing). |

## Non-sandbox Blaxel resources (`OUT OF SCOPE`)

These resources are not Baseten Sandboxes. `scripts/preflight.py` names every instance it finds in code, manifests, or
the live Blaxel workspace so nothing is forgotten during cutover:

| Blaxel resource | Detection signals | Recommended Baseten or external target |
| --- | --- | --- |
| Model Gateway / external models | `blModel`, `BLModel`, `bl_model`, `kind: Model`, `run.blaxel.ai/.../models/...`, live non-default `/models` | Baseten Model APIs (`https://inference.baseten.co/v1`) or Baseten Dedicated Inference (Truss). |
| Agents | `type = "agent"`, `kind: Agent`, `blAgent`, `BlAgent`, `bl_agent`, `bl chat`, `bl serve`, `verifyWebhookFromRequest`, `X-Blaxel-Signature`, `run.blaxel.ai/.../agents/...`, live `/agents` | Host the agent service on your own backend or Baseten Dedicated Inference / Chains, calling Baseten Sandboxes for isolated tool execution. |
| Jobs | `type = "job"`, `kind: Job`, `BlJobWrapper`, `blaxel.core.jobs`, live `/jobs` | Baseten Training Jobs (for GPU training), your existing batch runner/CI, or scheduled calls to Baseten Sandboxes. |
| MCP Functions and `blaxel/code-mode` | `type = "function"`, `kind: Function`, `blaxel/code-mode`, non-sandbox `blTools` / `BlTools`, `run.blaxel.ai/.../functions/...`, live `/functions` | Host custom MCP servers externally or on Dedicated Inference; for sandbox file/shell tools, connect directly to each sandbox's built-in `<sandbox.url>/mcp`. |
| Applications | `ApplicationInstance`, `SyncApplicationInstance`, `type = "application"`, `kind: Application`, live `/applications` | Baseten Dedicated Inference (custom Docker server / Truss) or your own container host. |
| Framework adapters (`@blaxel/*`, `blaxel.*`) | `@blaxel/{langgraph,langchain,vercel,llamaindex,mastra}`, `blaxel.{langgraph,crewai,openai,pydantic,googleadk,llamaindex}` | Use the framework's standard OpenAI-compatible client pointed at Baseten Model APIs (`https://inference.baseten.co/v1`) and a standard MCP client pointed at `<sandbox.url>/mcp`. |
| Integration Connections and managed OAuth | `kind: IntegrationConnection`, `/integrations/connections`, `bl get integrationconnections`, `integrationConnections` | No workspace-level IntegrationConnection registry on Baseten Sandboxes. Replace model provider connections with Baseten Model APIs or Dedicated Inference, and manage third-party OAuth tokens in your own backend or secret store. |
| Governance policies (`location`, `flavor`, `maxToken`) | `kind: Policy`, `/v0/policies`, `bl get policies`, `policies` in `blaxel.toml` or YAML | Baseten compliance policies are Baseten-managed (SOC 2, HIPAA, GDPR) and read-only. Select sandbox `region` explicitly on create, and enforce access or token limits via Baseten teams/RBAC or an external AI gateway. |

## Platform differences and items to verify (`DIFFERENT` / `CHECK`)

- **Declarative YAML manifests and `bl apply` (`DIFFERENT`)**: Baseten Sandboxes do not have a declarative
  `apiVersion: blaxel.ai/v1alpha1` YAML apply engine. Translate `kind: Sandbox` and `kind: Volume` manifests into
  `baseten sandbox create` / `baseten sandbox volume create` CLI commands or SDK scripts; non-Sandbox kinds are listed
  under `OUT OF SCOPE` or `PREVIEW` above.
- **Infrastructure generations (`mk2`, `mk3`, Carbon) (`DIFFERENT`)**: Baseten Sandboxes expose a single Carbon microVM
  generation (`GET /v1/sandboxes/configuration` reports `CARBON`) and do not accept a `generation` field. Remove
  `runtime.generation` from configs. Legacy `mk2` container workloads move to microVMs (`$HOST` binding, 4 regions), and
  Blaxel Carbon-only features (manual snapshots/forks, `android`/`landlock` kernel args) have no Baseten equivalent.
- **Service accounts, OAuth `client_credentials`, and GitHub Actions (`DIFFERENT`)**: Replace `BL_CLIENT_CREDENTIALS`,
  `POST /v0/oauth/token`, and Blaxel service account keys with a Baseten Team API key (`baseten org api-key create` with
  `WORKSPACE_MANAGE_ALL`, GA) or Baseten Workload Identity Federation (private preview: `POST /v1/auth/token`, 1h access
  tokens for GitHub Actions, AWS, GCP, Azure, Baseten, or custom OIDC issuers, then exchange at `POST /v1/token` for 2h
  sandbox tokens). Replace `uses: blaxel-ai/bl-action` with `baseten` CLI installation plus a Team API key or GitHub
  Actions WIF.
- **Workspace secrets and `${secrets.*}` (`DIFFERENT`)**: Baseten's `baseten org secret` store injects secrets into
  Models, Chains, and Training jobs, not Sandboxes, and Sandboxes do not interpolate `${secrets.NAME}`. Pass sandbox
  secrets directly via `envs` (secret by default, masked as `****`).
- **Sandbox-wide log streaming vs per-process logs (`DIFFERENT`)**: Per-process streaming works directly via
  `sandbox.process.streamLogs({ identifier })` / `stream_logs(identifier=...)`. Sandbox-wide logs (`bl logs sandbox -f`)
  have no streaming endpoint and no CLI subcommand on Baseten; poll cursor-paginated
  `GET /v1/sandboxes/instances/{name}/logs` (max 7-day range) or forward logs from inside the sandbox.
- **Developer coding-agent setup (`DIFFERENT`)**: Replace `bl setup`, `bl mcp`, `api.blaxel.ai/v0/mcp`, `mcp.blaxel.ai`,
  `docs.blaxel.ai/mcp`, and `blaxel-cli` / `blaxel-sdk` skills in `.mcp.json`, `.cursor/mcp.json`,
  `claude_desktop_config.json`, `opencode.json`, `AGENTS.md`, and `CLAUDE.md` with Baseten's agent toolkit
  (`npx skills add basetenlabs/baseten-skills -g -y`, `npx add-mcp https://api.baseten.co/mcp -g -y`,
  `npx add-mcp https://docs.baseten.co/mcp -n baseten_docs -g -y`), and uninstall old Blaxel skills/MCP configs (see
  `references/api-mapping.md`).
- **Accounts, workspaces, Baseten-managed workspaces, Domain Capture, SSO, and SCIM (`DIFFERENT`)**: Blaxel accounts map
  to Baseten organizations; Blaxel workspaces map to Baseten teams (`teamId` / `team_id` / `TeamID` / `X-Team-Id` /
  `--team`). If your Blaxel workspace is already Baseten-managed (`basetenTeamId`), your Baseten org/team already
  exists. Baseten Enterprise runs WorkOS SAML/SCIM with **1 SSO domain per org** and **1 org per user**; there is no
  self-serve DNS TXT Domain Capture auto-join API (`_blaxel-sso-verification`), so configure SSO/SCIM with Baseten
  Support. Note that Baseten `GET /v1/audit_logs` covers 22 org/model/chain groups with no Sandbox or Drive events yet.
- **Unmapped Blaxel hub images (`DIFFERENT`)**: 15 built-in images map directly to `baseten/<name>:latest`. Eight Blaxel
  hub images (`claude-code`, `codex`, `jupyter-notebook`, `jupyter-server`, `benchmark`, `node-slim`, `tailscale`,
  `code-mode`) have no Baseten library image and require a custom Dockerfile or `ImageBuilder` build.
- **IPv4-only outbound egress and static IP assumptions (`CHECK`)**: Baseten sandboxes do not provide dedicated IPv4
  egress pools. Test outbound calls to any IPv4-only or IP-allowlisted third-party endpoints from a test sandbox, and
  route them through an external IPv4 proxy if required. Bind servers inside sandboxes to `$HOST` (or `::` fallback).
- **Platform env vars and paths (`CHECK`)**: Inside sandboxes, platform env vars are transitioning from `BL_*` to
  `BASETEN_SANDBOX_*`, and `baseten/base-image:latest` does not create Blaxel's default `/blaxel` working directory.
  Audit hardcoded `BL_SANDBOX_*` checks and `/blaxel/...` paths in scripts, processes, and Dockerfiles.
- **`[build]` settings in `blaxel.toml` (`CHECK`)**: Map `[build].memoryMb` and `[build].volumeMb` to `--memory` and
  `--volume` on `baseten sandbox image push` (HIPAA teams require `--volume 0`). Baseten does not run Blaxel's automatic
  `[build].slim` pass or support `[build].cacheDrive`; inline any `[build.args]` defaults into your `Dockerfile`.
- **Base Image utilities (`CHECK`)**: `baseten/base-image:latest` includes Python and `wget`, not `curl`. Install `curl`
  in a custom image or switch scripts to `wget` / Python.
- **Preview CORS (`CHECK`)**: Set `response_headers` on the Baseten preview and test an `OPTIONS` preflight before
  cutover.
- **Codegen routes (`CHECK`)**: TS `sandbox.codegen` throws `"not implemented yet"` (Python and Go omit it). Call
  `PUT <url>/codegen/fastapply/{path}` and `GET <url>/codegen/reranking/{path}` via `rawApi` / `raw_api` / `API()` or
  direct HTTP and verify behavior.
- **Non-root execution (`CHECK`)**: Keep `--user <USER>` on `/usr/local/bin/sandbox-api` in your Dockerfile entrypoint
  and verify with `whoami` inside the sandbox.
- **Quotas (`CHECK`)**: Baseten enforces per-account sandbox count, max memory, and max vCPU limits server-side (HTTP
  429). Contact `support@baseten.co` before bulk migration if you need higher limits.
