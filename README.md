# Aaptor AI workspace engine

Runs the workspaces for Aaptor's AI-Assisted Development competency: one isolated VS Code in the
browser (code-server) per attempt, with the Cline agent, a terminal and app preview. Aaptor's
`ai-dev-workspace-service` is the only caller of its API. Candidates' browsers open the IDE directly
on this engine's host, inside the Aaptor take page.

Run it on its own Docker host: each workspace needs 2 to 3 GB of memory, and the engine controls
Docker on the machine it runs on.

## Pieces

| Container | Job |
|---|---|
| `aiws-api` | Engine API. Starts a workspace's container, network, volume and LiteLLM key; on finish saves the snapshot and stops it; finishes workspaces left past their end time or idle; deletes what an ended workspace left (volume, saved files, events, prompt log) after `AIWS_RETENTION_HOURS`, 24 by default. |
| `aiws-gateway` | nginx on port 8090. `/ide/<token>/` goes to that workspace's code-server after the API checks the token; `/engine/` goes to the API. |
| `aiws-litellm` (+ Postgres) | The only AI endpoint workspaces can reach. Holds the real Anthropic key (and, for Qwen, the AWS key). Each workspace gets its own key with one allowed model, a spending cap, a request rate limit and an expiry. Keeps each request's prompt and reply. |
| `aiws-squid` | Outbound allowlist for workspaces: npm and PyPI only. |
| `aiws-redis` | Workspace records, tokens and events. |
| `aiws-ws-<id>` | One per workspace, from `workspace/Dockerfile`. |
| `aiws-ev-<id>-*` | Short-lived evaluation steps: install, build and test from the workspace image, the security scan from `scanner/Dockerfile` (Semgrep with Aaptor's own rules in `scanner/rules`, gitleaks, npm audit, pip-audit). |
| `aiws-sonarqube`, `aiws-sonar-db` | SonarQube Community Build and its Postgres, for the evaluation quality check. No published port. On first start the engine replaces the default admin password with `AIWS_SONAR_ADMIN_PASSWORD` and makes "Sonar way comprehensive" the default profile. Each evaluation gets a private project `aiws-ev-<id>` and a token for that project only; both are deleted once the results are read. Needs `vm.max_map_count` of at least 262144 on the Docker host. |

## Run it

```bash
cp .env.example .env        # fill in the values; AIWS_ENGINE_KEY must match Aaptor's
scripts/build-images.sh     # every image; CONTAINER_CLI=podman for Podman
docker compose up -d --build
```

LiteLLM takes a few seconds to start; creating a workspace before then fails with a 503.

## Deploy (CI/CD)

Every push to `main` deploys to the engine server through
[.github/workflows/deploy.yml](.github/workflows/deploy.yml), on a self-hosted runner registered
to this repository on the server. The workflow copies the code to `/home/gisuladmin/ai-workspace-engine`
(leaving the server's `.env` alone), builds every image (names written out in full, as Podman
needs) with [scripts/build-images.sh](scripts/build-images.sh) (the first
run takes hours, later ones reuse the cache), starts and waits for the health check. It also runs
from the Actions tab (**Run workflow**).

One-time setup on the server:

1. Create `/home/gisuladmin/ai-workspace-engine/.env` from `.env.example`. Add `CONTAINER_SOCKET=/run/podman/podman.sock`
   so a manual `podman compose up` mounts the right socket, and set
   `vm.max_map_count=262144` for SonarQube (the workflow checks both).
2. Register a runner for this repository. On GitHub: **Settings > Actions > Runners > New
   self-hosted runner > Linux x64**, then on the server as `gisuladmin`:

   ```bash
   mkdir -p ~/actions-runner-aiws && cd ~/actions-runner-aiws
   # download and extract the runner with the two commands GitHub shows, then:
   ./config.sh --url https://github.com/gisul-ecosystem/Ai-Ide_workspace-Engine --token <token from that page>      --name aaptor-engine-Ai-Ide_workspace-Engine --labels self-hosted,Linux,X64 --unattended
   sudo ./svc.sh install gisuladmin && sudo ./svc.sh start
   ```

The runner reaches rootful Podman through `/run/podman/podman.sock`, the same way the other
engines' runners do (see their PODMAN.md).

## API

`/engine/v1/workspaces*` needs the `X-Engine-Key` header.

| Method | Path | |
|---|---|---|
| POST | `/engine/v1/workspaces` | Start one. Multipart form: `spec` (JSON: `label`, `title`, `brief`, `ai_mode`, `budget_usd`, `requests_per_minute`, `minutes`, `agent`) and optional `starter_zip`. Returns `workspace_id`, `ide_url`, `expires_at`, `agent`, `agent_model`. |
| GET | `/engine/v1/workspaces/{id}` | State, seconds left, AI spend, and which files are ready. |
| POST | `/engine/v1/workspaces/{id}/finish` | Save the files and stop it. Body `{"reason": ""}`. Returns once the files are ready. |
| POST | `/engine/v1/workspaces/{id}/stop` | Stop it without saving. |
| GET | `/engine/v1/workspaces/{id}/files/{name}` | `workspace.tar.gz`, `prompts.json`, `events.json` or `meta.json`. |

The Aaptor extension inside each workspace calls `/engine/v1/ws/status` and `/engine/v1/ws/events`
with that workspace's own token.

AI modes (`ai_mode`): `agent` (Cline reads, edits and runs safe commands on its own), `approve`
(every step needs a click), `plan` (starts in Plan mode), `off` (no Cline, no key).

Agent model (`agent`): `claude` (default; `aiws-agent`, `AIWS_UPSTREAM_MODEL` with the Anthropic key)
or `qwen` (`aiws-agent-qwen`, Qwen3 Coder 480B on Amazon Bedrock in Mumbai). Aaptor sends the choice
its super-admin made for the organisation ("AI coding agent"). Qwen is refused with a 422 until
`AIWS_QWEN_ENABLED=true` and `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` are in `.env` (an AWS user
allowed only `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on
`qwen.qwen3-coder-480b-a35b-v1:0` in `ap-south-1`); restart `aiws-api` and `aiws-litellm` after changing
them. The choice is fixed when the workspace starts and is recorded in `meta.json` (`agent`,
`agent_model`). Some Bedrock hosts of this model allow 131,072 tokens in total, so LiteLLM tells Cline
96k input plus 16k output: Cline condenses older history before the limit. Bedrock has no prompt caching
for Qwen, so condensing sooner also keeps each step's cost down. (Qwen3 Coder 30B is not used: on
Bedrock it returns file edits as tool-call text, so the agent could not change code.)

## Isolation for each workspace

- Its own Docker network marked `internal`: no route to the internet or other workspaces. Only the
  gateway, LiteLLM and Squid are attached to it.
- Read-only root filesystem; `/home/coder` and `/tmp` on tmpfs; `~/work` on its own volume.
- No Linux capabilities, `no-new-privileges`, no sudo, no Docker socket.
- CPU, memory and process limits (`AIWS_CPUS`, `AIWS_MEMORY`, `AIWS_PIDS_LIMIT`).
- No extension gallery is reachable.

## Known limits

- `aiws-api` mounts the Docker socket, which gives it full control of the host's Docker.
- Anyone with a workspace's IDE URL can open it until it finishes.
- Docker Desktop can't put a size quota on the workspace volume.
