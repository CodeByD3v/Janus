# Janus — Adversarial Code Review

<div align="center">
    <img alt="Janus" src="https://github.com/user-attachments/assets/925849f9-1ab4-4a39-be99-0c264601a5ba" />
</div>

A production service for adversarial code-review debates. A Patcher agent
proposes fixes, a Reviewer agent critiques them with executable
counterexamples, and a deterministic gate (real lint/type/test/security
tooling) has sole merge authority. Deployed as a multi-tenant API with
persistence, observability, and container-isolated gate execution.

```
Patcher proposes → Reviewer critiques (with a failing test it wrote and ran)
  → Patcher fixes or pushes back → repeat (≤5 rounds) → deterministic gate
  → MERGE or REJECT
```

---

## What This Is — and What It Isn't

**What is real and deployed:**

- **Structural role asymmetry** enforced via MCP tool filters. The Reviewer
  literally cannot edit source files or call `run_full_gate` — this is
  enforced by the tool dispatch, not by prompt instruction.
- **A Reviewer grounded in retrieval-augmented few-shot examples** pulled
  from a persistent, growable vector store of historical "real catch" review
  comments. The store starts with 25 curated examples and grows via batch
  ingestion (`retrieval_pipeline/ingest.py`) without service restarts.
- **A deterministic gate** (ruff, mypy, pytest, bandit) executed inside
  locked-down, resource-capped Docker containers. The gate is the ONLY
  thing with merge authority — not the LLMs.
- **Production infrastructure**: persistent DB (SQLite dev / Postgres prod),
  authenticated API, per-key rate limiting, structured logging, Prometheus
  metrics, cost tracking, queue-based workers with atomic claiming.
- **GitHub App integration**: installation registration/revocation,
  installation-scoped credentials, `/janus review` and automatic triggers,
  exact-commit materialization, fail-closed fork protection, notifications,
  and optional SHA-pinned auto-merge.
- **Admin visibility**: a fail-closed admin credential tier, cross-tenant
  debate summaries through `GET /admin/debates`, and the `/admin` operator
  dashboard. Sensitive debate fields are excluded from admin responses.
- **Reviewer evidence enforcement and calibration telemetry**: an
  `ISSUE_FOUND` verdict is accepted only when a newly written exact test
  actually executes and fails; invalid evidence becomes `INCONCLUSIVE`. Debate
  controls are configurable and verdict, evidence, context, and round-cap
  metrics are exposed for later calibration.
- **Deployment alternatives**: the established Docker Compose VM path plus an
  offline-rendered Kubernetes bundle with a dedicated Docker-socket worker and
  ordered migration release script.
- **Open-item operational tooling**: read-only calibration reports from saved
  Prometheus snapshots, manifest-driven evaluation over operator-supplied local
  repositories, an independent async-stall watchdog, and an explicitly
  confirmed signed GitHub webhook smoke test.

**What is explicitly future work:**

- **Fine-tuning the Reviewer remains unstarted as a model-training operation.**
  The new `training/dataset.py` and `scripts/prepare_reviewer_dataset.py` form
  a provider-neutral boundary that rejects records without provenance and
  executable before/after evidence. The 25-example retrieval seed is not
  training-ready, and no model training or upload is claimed. See
  [training/README.md](training/README.md).
- **Live failure-path and Kubernetes validation remain pending.** A
  screenshot-backed GitHub App run recorded a successful review, patch, gate
  pass, and auto-merge. The Kubernetes bundle has offline render and manifest
  regressions and still needs a target cluster.
  The async MCP/event-loop root cause still needs persistent-terminal plus
  `py-spy` diagnosis even though the reproduction script now records process
  state independently and can automate optional snapshots.
- **Calibration and corpus claims remain bounded.** Thresholds are not
  auto-tuned, and the committed language fixtures are not a benchmark over real
  repositories. Supply production/replay metrics and an explicit local corpus
  manifest when making those evaluations.

---

## Project Layout

The API and database layers live in `api/` and `storage/`. Run the worker with
`python -m backend.worker`. The `core/` package forwards legacy imports to
the same backend modules, including the gate used by the MCP server.

| Symptom | Where to look |
|---|---|
| A debate stays queued or stops reporting heartbeats | [Worker service](backend/worker/service.py) and [worker state](backend/worker/state.py) |
| An agent times out or returns unusable output | [Agent turns](backend/review/orchestrator/agent_turn.py) and [debate flow](backend/review/orchestrator/debate_loop.py) |
| A check fails to start or runs in the wrong workspace | [Command execution](backend/sandbox/commands.py) and [workspace handling](backend/sandbox/workspace.py) |
| A PR status or patch fails to publish | [Commit statuses](backend/github/statuses.py) and [patch publication](backend/github/publication.py) |

```
├── backend/
│   ├── accounts/                     Tenant credentials, quotas, and billing
│   ├── github/                       Installation tokens, checkouts, publication, merge
│   ├── knowledge/                    Chroma retrieval and repository context
│   ├── notifications/                GitHub review delivery and outbound webhooks
│   ├── review/                       Agents, providers, prompts, and debate orchestration
│   ├── runtime/                      Settings, logging, metrics, and diagnostics
│   ├── sandbox/                      Workspace paths, command execution, and validation
│   └── worker/                       Queue service, heartbeat, and database operations
│
├── core/                             Compatibility imports and legacy entry points
│
├── api/
│   ├── app.py                         FastAPI API + admin dashboard/listing
│   ├── auth.py                        Role-aware tenant/admin API keys + rate limiting
│   ├── github_app.py                  HMAC-verified GitHub webhook router
│   └── schemas.py                     Pydantic request/response models
│
├── storage/
│   ├── models.py                      DebateSession + Round + WorkerHeartbeat ORM models (SQLAlchemy)
│   └── db.py                          Engine, session factory, atomic claiming
│
├── retrieval_pipeline/
│   ├── schema.py                      RealCatchExample Pydantic model
│   └── ingest.py                      Batch ingestion CLI
│
├── training/
│   ├── dataset.py                     Provenance/evidence-gated SFT export boundary
│   └── README.md                      Training-data governance and limitations
├── scripts/
│   ├── reviewer_calibration_report.py Read-only metrics calibration report
│   ├── evaluate_repo_context_corpus.py Manifest-driven corpus runner
│   ├── smoke_github_app.py            Explicitly confirmed signed webhook smoke test
│   └── reproduce_persist_hang.sh      Async-stall reproduction and watchdog
│
├── k8s/
│   ├── *.yaml                         Kubernetes alternative manifests
│   └── deploy.sh                      Ordered immutable-image release script
│
├── data/
│   └── real_catch_examples.seed.jsonl 25 curated "real catch" examples
│
├── docs/
│   ├── ARCHITECTURE.md                Live architecture and security model
│   ├── RUNBOOK.md                     Setup and operations guide
│   ├── Roadmap.md                     Current status and deliberate future work
│   └── JANUS_WORKFLOW.mmd             Detailed end-to-end Mermaid workflow
│
├── mcp_server/server.py               FastMCP stdio server (gate tools for agents)
├── demo_repo/                         Intentionally buggy inventory module
├── evals/                             eval_gate, eval_retrieval, eval_api, eval_reviewer
│
├── web/                               React SPA (Customer Dashboard + Admin Console)
│   ├── src/components/                Live Debate View, Pipeline Stepper, Diff Viewer
│   └── dist/                          Production build (served by FastAPI)
│
├── assets/                            Media assets, banners, and UI design mockups
├── Dockerfile                         Service image (API + worker)
├── docker/sandbox.Dockerfile          Locked-down gate-execution image
├── docker-compose.yml                 Local dev stack (builds from source)
├── docker-compose.prod.yml            Production stack (pulls CI-built images, GAP 16)
├── .env.example                       Secret-free runtime configuration template
├── .github/workflows/                 CI (lint/type/evals) and deploy (build/push/migrate/roll out)
└── AGENTS.md                          Agent behavioral contract (internal)

```

---

## Quick Start

### Run the deterministic gate alone (no API key needed)

```bash
pip install -r requirements.txt
python -m backend.sandbox.gate
```

Runs lint/type/test/security checks against `demo_repo/`. On the unmodified
demo repo this **passes** despite two real bugs — the existing test suite is
deliberately weak. That gap is exactly what the Reviewer agent closes.

### Local development (builds images from source)

```bash
# 1. Create the ignored local environment file, then edit its placeholders
cp .env.example .env
# Set ALLOWED_REPO_ROOTS to the absolute path for repositories under review.
# Add a real LLM key and tenant API key in .env; never commit that file.

# 2. Build the sandbox image
docker compose --profile build build sandbox-builder

# 3. Start API + worker + Postgres
docker compose up --build
```

This builds from source every time — fine for local dev, not what production
deploys run. See **Production Deployment** below for the CI-built,
CI-tested path.

### Seed the retrieval store

The store is auto-seeded on first boot from `data/real_catch_examples.seed.jsonl`.
An embedded Chroma store permits one Janus process per directory. Stop the
worker before ingesting into its embedded store. Set `CHROMA_SERVER_URL` to a
shared Chroma server on a trusted network for multiple worker processes or live
ingestion. Point the ingestion command and workers at the same server and collection.

```bash
python -m retrieval_pipeline.ingest path/to/new_examples.jsonl
```

---

## API Usage

### Enqueue a debate

```bash
curl -X POST http://localhost:8000/debates \
  -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "repo_ref": "demo_repo",
    "target_file": "inventory.py",
    "ticket": "average_price() should return 0.0 for an empty list. apply_bulk_discount() must not mutate the caller input."
  }'
# → {"debate_id": "...", "status": "queued"}
```

### Poll debate status

```bash
curl http://localhost:8000/debates/{debate_id} -H "X-API-Key: $KEY"
# → Full debate state: status, rounds, gate results, cost
```

### Health check

```bash
curl http://localhost:8000/healthz
# → {"status": "healthy", "db_reachable": true, "sandbox_image_present": true}
```

### Metrics

```bash
curl -H "Authorization: Bearer $METRICS_BEARER_TOKEN" http://localhost:8000/metrics
# → Prometheus-format counters and histograms
```

Configure `METRICS_BEARER_TOKEN` for a scraper, or use an admin `X-API-Key` for
an authenticated request. The production Compose and Kubernetes configurations
require API keys of at least 32 characters by default.

### Admin dashboard and cross-tenant listing

Configure `ADMIN_API_KEYS` as comma-separated `key:operator_id` entries. Open
`http://localhost:8000/admin` and enter an admin key to view non-sensitive
summaries across tenants. The API endpoint supports optional `tenant_id`,
`status`, `limit`, and `offset` query parameters:

```bash
curl "http://localhost:8000/admin/debates?status=running&limit=50" \
  -H "X-API-Key: $ADMIN_KEY"
```

Tenant keys are rejected with `403`, and the endpoint is unavailable unless a
key is explicitly registered with the admin role. The response excludes ticket
text, webhook URLs, encrypted BYOK material, round transcripts, and gate
command details.

### Live Agent Workflow Dashboard

<p align="center">
  <img src="assets/UI.png" alt="Janus Live Agent Workflow Dashboard" width="850" />
</p>

Janus includes a React-based dashboard with two surfaces:

- **Customer Dashboard** (`/dashboard`) -- tenant-scoped view showing only that
  tenant's debates. Features a Review Operations Overview with metric cards and
  sparklines, and a Live Debate View that streams the adversarial debate in real
  time via SSE. The centerpiece is a visual pipeline stepper (Reviewer, Patcher,
  Gate) with syntax-highlighted code diffs, distinct agent voices, and per-round
  gate result checklists.

- **Admin Console** (`/admin`) -- cross-tenant operational visibility with
  all-tenant debate tables, worker heartbeat telemetry, and reviewer calibration
  metrics.

Both surfaces share the same underlying components but enforce strict data
scoping: the customer path filters all queries to `request.tenant_id` and never
exposes cross-tenant data, worker internals, or other tenants' repository names.

SSE streaming endpoints (`/debates/{id}/stream` and `/admin/debates/{id}/stream`)
push round-by-round updates for in-progress debates. Completed debates replay
their full history as a backlog of events on connection.

---

#### Workflow graph

Open a debate and select **Graph** for the read-only execution canvas, or
**Timeline** for round details. **Workflow demo** on the Overview page opens
a two-round sample with search, an inspector, and replay.

![Janus workflow graph sample](assets/workflow-graph.png)

Running debates record stage transitions for context retrieval, the Reviewer,
executable evidence, the Patcher, validation checks, and GitHub publication and
merge results. The dashboard opens a snapshot and resumes the event stream from
its last sequence. Completed runs replay recorded transitions and timings.
Older debates display **Reconstructed from summary** using their saved rounds.

The Reviewer and Patcher submit a validated JSON response with a dedicated
`final_answer` field for the dashboard and notifications. The Reviewer verdict
and replacement source have separate fields. Older rounds and graph events
retain their recorded verdicts, diffs, and checks. Model prose from before the
structured format is kept out of the public views.

- `GET /debates/{id}/graph` returns the latest version of each node and `last_seq`.
- `GET /debates/{id}/events?after_seq=N` replays newer events and follows live updates.
  Clients can resume using `Last-Event-ID`.
- `GET /debates/{id}/nodes/{node_id}` retrieves the larger recorded payload when the preview is shortened.

These routes also exist under `/admin/debates/{id}` for authorized operators.
The normal deployment migration creates the additive `debate_events` table on
SQLite and PostgreSQL. `DEBATE_EVENTS_ENABLED` defaults to true. Set it to false
on the API and workers to fall back to round summaries for new runs. Recorded
events remain readable. Workflow event writes are best effort and tracked by
`acr_debate_events_dropped_total`.

Run the dashboard checks with `npm test` and `npm run build` from `web/`.

## Architecture

| Concept | Implementation |
|---|---|
| **Agent / Multi-agent system (ADK)** | `backend/review/agents.py` — two `LlmAgent`s, each with its own `InMemoryRunner` and session in `backend/review/orchestrator/debate_loop.py` |
| **MCP Server** | `mcp_server/server.py` — `FastMCP` stdio server; both agents connect via `MCPToolset` with different `tool_filter`s |
| **Retrieval-Augmented Generation** | `backend/knowledge/retrieval.py` — ChromaDB persistent store, per-round retrieval, few-shot injection into Reviewer's instruction |
| **Structural asymmetry** | MCP `tool_filter` enforces different capabilities — the Reviewer cannot write source or call `run_full_gate` |
| **Deterministic gate** | `backend/sandbox/gate.py` — ruff/mypy/pytest/bandit, optionally containerized with `--network none`, memory/CPU/PID limits |
| **Persistence** | `storage/` — SQLAlchemy ORM, per-round persistence, survives crashes |
| **API** | `api/app.py` — FastAPI enqueue/status routes, admin dashboard/listing, health, and metrics |
| **Auth + rate limiting** | `api/auth.py` — hashed role-aware tenant/admin keys, disjoint privilege domains, per-key token bucket |
| **GitHub App** | `api/github_app.py` + `backend/github/credentials.py` — signed webhooks, installation-scoped tokens, exact-commit review inputs |

| **Worker** | `backend/worker/service.py` — DB-polling, atomic claiming, configurable concurrency |
| **Observability** | `backend/runtime/observability.py` — structured JSON logging, Prometheus metrics, cost tracking |
| **Container isolation** | `docker/sandbox.Dockerfile` + `backend/sandbox/commands.py` |

---

## Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `GOOGLE_API_KEY` | Gemini worker | — | Gemini API key |
| `API_KEYS` | API | — | `key:tenant,key:tenant` — tenant-scoped API keys |
| `ADMIN_API_KEYS` | API | empty | `key:operator,key:operator` — admin-only keys for `/admin/debates`; empty disables admin access |
| `ALLOWED_REPO_ROOTS` | API/worker | empty | Comma-separated absolute roots allowed for local `repo_ref` values; empty fails closed |
| `DATABASE_URL` | Yes | `sqlite:///./adversarial_code_review.db` | DB connection |
| `ADV_REVIEW_MODEL` | No | `gemini-2.5-flash` | LLM model |
| `OLLAMA_ENABLED` | No | `false` | Enable a local Ollama runtime as an LLM provider |
| `OLLAMA_API_BASE` | No | `http://localhost:11434` | Local Ollama API base URL |
| `USE_CONTAINERIZED_GATE` | No | `false` | Docker sandbox |
| `SANDBOX_IMAGE` | If containerized | `adv-review-sandbox:latest` | Sandbox image |
| `ADV_REVIEW_MAX_ROUNDS` | No | `5` | Debate round cap; must be at least 1 |
| `ADV_REVIEW_CIRCUIT_FAILURE_THRESHOLD` | No | `5` | Consecutive LLM failures before opening the breaker; must be at least 1 |
| `ADV_REVIEW_CIRCUIT_COOLDOWN_SECONDS` | No | `60` | Breaker cooldown before one half-open probe; cannot be negative |

| `CHROMA_PERSIST_DIR` | No | `./chroma_store` | Vector store path |
| `LOG_LEVEL` | No | `INFO` | Log level |
| `WORKER_POLL_INTERVAL` | No | `5` | Worker poll seconds |
| `WORKER_MAX_CONCURRENT` | No | `4` | Max parallel debates |
| `GITHUB_APP_ID` | For GitHub App mode | — | Numeric GitHub App identifier |
| `GITHUB_APP_PRIVATE_KEY` | For GitHub App mode | — | PEM private key, injected through a secret manager; do not commit or log it |
| `GITHUB_APP_JWT_TTL_SECONDS` | No | `540` | Short-lived App JWT lifetime |
| `GITHUB_TOKEN_CACHE_SKEW_SECONDS` | No | `60` | Refresh installation tokens before expiry |
| `GITHUB_TOKEN` | Legacy only | — | Static PAT fallback when no installation ID is supplied; not used by webhook-triggered App reviews |

To use a local Ollama model, start Ollama, pull a model with tool support, and
set `OLLAMA_ENABLED=true` and `ADV_REVIEW_MODEL=ollama/<model>` (or pass
`model_provider` as `ollama` and `model_name` in `POST /debates`). Set
`OLLAMA_API_BASE` to an endpoint reachable from the worker. A process on the
same host can use `http://localhost:11434`. Docker Desktop workers can use
`http://host.docker.internal:11434`, and Kubernetes workers can use a cluster
service address. The worker image includes LiteLLM and uses Ollama's chat
endpoint for tool calls.

Set Ollama's context length to accommodate the source, retrieved examples, and
tool calls. If Ollama logs a context shift during review, increase the context
length on the Ollama server. [Ollama context settings](https://docs.ollama.com/context-length)

### GitHub App credential isolation

For multi-tenant deployments, install the App separately wherever repository access is required. Signed installation creation and deletion events maintain the tenant-to-installation registry. Redeliver the installation's creation event if a preexisting installation has no registry entry. Review deliveries resolve tenant ownership through this registry and duplicate deliveries reuse the existing debate. Repository owners, organization members, and collaborators can trigger comment-based reviews. Auto-merge requires approval from `janus.yaml` on the PR base commit, a passing review of the exact head commit, and a passing gate.

### Choose when Janus reviews a PR

Set `trigger: automatic` in `janus.yaml` on the PR's base branch to review
same-repository PRs when they open, reopen, receive commits, or become ready for
review. Drafts wait until they are ready. `trigger: manual` is the default and
uses `/janus review`. The comment command also works in automatic mode.
Automatic review, patch publication, and auto-merge are separate opt-ins.

GitHub reviews identify the selected source file, explain the behavior and
impact of confirmed findings, and describe a suggested change. Janus anchors
the finding inline when it can confirm an added line on the reviewed commit.
The review body carries the finding if GitHub cannot place it inline.

### Apply a validated patch to a PR

Opt in on the **base branch** before opening the PR:

```yaml
apply_patch: true
auto_merge: true
auto_merge_branches: ["fix/*"]
auto_merge_authors: ["trusted-login"]
```

`apply_patch` and `auto_merge` default to false and are independent. Janus
persists the proposed target file and new Python counterexamples before deleting
the debate sandbox. Publishing uses GitHub's atomic `createCommitOnBranch`
mutation with `expectedHeadOid`; a moved head or fork blocks the write. Janus
downloads the resulting commit and runs the complete containerized gate again,
with all tests required to pass. Only that published SHA is eligible for merge.
A failed validation leaves the patch visible on the PR for human intervention.
If GitHub's response is lost, the worker checks the PR head against the durable
proposal and runs the same validation on a matching commit. The worker uses
read-only reconciliation and stops if it cannot confirm the proposed commit.

`GET /debates/{id}` exposes a separate `publication` outcome with file names,
published SHA and gate result. `merged` remains the original debate gate outcome;
it does not assert that GitHub merged the PR. Unsupported changes, existing test
rewrites and unrelated source/configuration edits are not published. The full
published commit is validated again precisely because those files are excluded.
See [public rollout instructions](docs/public-onboarding.md) for permissions and
live verification requirements.

### Public onboarding and subscriptions

The Account screen supports GitHub-owner-verified sign-in, one-time API key
issuance and rotation, monthly/concurrent usage, Stripe Checkout and Customer
Portal, and account data deletion. API key hashes and quota reservations live in
the database. Both API and webhook queueing reserve quotas in the same transaction
as the new debate; rolling back enqueueing refunds the reservation. Self-serve
tenants trigger reviews through their registered GitHub installation.

Public signup is disabled by default. Configure the GitHub App OAuth callback,
Stripe price/webhook, public policies and environment variables using
[docs/public-onboarding.md](docs/public-onboarding.md). Marketplace listing and
live subscription/publication smoke tests still require operator-owned accounts;
this repository does not claim those external steps have run.

Provide `GITHUB_APP_PRIVATE_KEY` through the deployment secret manager. Use `\\n` for PEM newlines on platforms that require a single-line value. Direct API requests may include a `github_installation_id` registered to their tenant. Use a static `GITHUB_TOKEN` only for a single-tenant legacy deployment without App mode.

To rotate BYOK encryption, deploy a new `BYOK_ENCRYPTION_KEY` and keep the old
key in `BYOK_PREVIOUS_ENCRYPTION_KEYS` until debates encrypted with it finish.
Provide the same key configuration to the API and all workers during the transition.

---

## Production Deployment

`.github/workflows/deploy.yml` builds and pushes both images, runs DB
migrations, then **actually rolls the new images out** — it doesn't stop at
"pushed to a registry" (GAP 16).

### Established target: a single VM via SSH + docker-compose

The worker mounts the Docker socket to spawn sandbox containers for the gate
(`gate.py`'s container isolation — see `docker-compose.prod.yml`'s `worker`
service). That one dependency shapes the whole deployment decision:

- **Serverless platforms are out.** Cloud Run and Fargate (without
  privileged mode) don't allow a container to spawn sibling containers —
  the gate's per-check isolation model doesn't fit that execution model at
  all, not just awkwardly.
- **Kubernetes is possible, but not free.** Running the worker as a pod that
  can spawn sandbox containers means either a Docker-in-Docker sidecar or
  mounting the host's Docker socket into the pod. The implemented bundle uses
  the latter with a non-root worker, read-only socket mount, explicit socket
  group configuration, and a dedicated tainted node pool. The socket still
  represents broad host control, and many managed clusters restrict or block
  this pattern for good reasons. Treat that node pool as a smaller trust
  boundary than the rest of the cluster and validate its Pod Security policy
  explicitly.

- **A plain VM avoids the tradeoff entirely** — the whole point of choosing
  it here. `docker-compose.prod.yml` mirrors `docker-compose.yml`'s
  topology but pulls pre-built, pre-tested images from the registry instead
  of building from source on the deploy host.

If your priorities differ — you're already running Kubernetes for
 everything else, or you need the deploy host itself to be untrusted — use the
 implemented `k8s/` path and its ordered `k8s/deploy.sh` release script. It
 requires a dedicated node pool for the worker's Docker-socket boundary,
 deployment-specific socket-group configuration, RWX storage for the shared
 cache volumes, and live cluster validation. It is not a drop-in security
 equivalent to the VM path.

### Required GitHub secrets

| Secret | Required | Description |
|---|---|---|
| `DEPLOY_HOST` | Yes | Deploy target's hostname/IP |
| `DEPLOY_USER` | Yes | SSH user on the deploy host |
| `DEPLOY_SSH_KEY` | Yes | Private key for that user (add the public half to the host's `authorized_keys`) |
| `DEPLOY_PATH` | Yes | Directory on the host where `docker-compose.prod.yml` lives and `.env` is managed |
| `DEPLOY_PORT` | No | SSH port, defaults to `22` |
| `DOCKER_REGISTRY` | No | Defaults to `ghcr.io` |
| `DOCKER_IMAGE_PREFIX` | No | Defaults to the GitHub repo name |
| `DOCKER_USERNAME` / `DOCKER_PASSWORD` | No | Defaults to `github.actor` / `GITHUB_TOKEN`, fine for GHCR |

### One-time deploy host setup

Set `POSTGRES_PASSWORD` for a new production database. On an existing
volume, rotate the PostgreSQL role password before changing the Compose
setting. The previous default is retained for existing deployments.

```bash
# On the deploy host:
mkdir -p /opt/janus && cd /opt/janus
# Real secrets live here, managed directly on the host — the deploy
# pipeline never writes secrets to disk itself, only pulls images and
# restarts containers.
cat > .env <<'EOF'
GOOGLE_API_KEYS=key-one,key-two
API_KEYS=your-api-key:your-tenant-id
POSTGRES_PASSWORD=replace-with-a-strong-generated-password
ADMIN_API_KEYS=your-admin-key:operations
EOF

```
Point `DEPLOY_PATH` at `/opt/janus` (or wherever you chose). After that,
every push to `main` builds, pushes, migrates, and rolls out automatically
— `deploy.yml`'s last step polls `/healthz` and fails the job loudly if the
new containers don't come up healthy within 50 seconds, rather than
silently leaving a broken deploy running.

---


```bash
# Pure-logic tests (no API key, no Docker needed)
pytest evals/eval_gate.py -v
pytest evals/eval_retrieval.py -v
pytest evals/eval_api.py -v

# Containerized gate tests (requires Docker)
pytest evals/eval_gate.py -v -k "Containerized"

# Integration test (requires GOOGLE_API_KEY)
GOOGLE_API_KEY=your-key pytest evals/eval_reviewer.py -v -m integration
```

Both `ruff check .` and `mypy --ignore-missing-imports .` should pass clean.

---

## Design Honesty

This project does NOT claim to have fine-tuned two models with different
incentives. It IS claiming to have built:

1. **Structural role asymmetry** enforced via MCP tool filters — not prompts
2. **A Reviewer that can only prove bugs exist** via executable
   counterexamples — it cannot fix code
3. **A deterministic gate** executed in isolated containers — the only thing
   with merge authority, not the LLMs
4. **RAG-augmented Reviewer** grounded in a persistent, growable retrieval
   store of historical review comments
5. **Production infrastructure** around all of the above: persistence,
   authenticated API, observability, concurrency, CI/CD

Fine-tuning a Reviewer on a large mined PR dataset is explicit **future
work** — the retrieval store starts curated and is designed to grow, but
nothing here claims fine-tuned weights exist.
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full architecture
and [docs/RUNBOOK.md](docs/RUNBOOK.md) for operations.

---

## Key Rotation

1. Add new key to `API_KEYS`: `oldkey:tenant,newkey:tenant`
2. Restart the API (rolling restart is safe)
3. Migrate callers to the new key
4. Remove old key

---

## Known Limitations

- The private GitHub App smoke test covered a rejected patch, a failed gate,
  `REQUEST_CHANGES`, and a refused merge. Captured GitHub events were relayed to
  local Janus because the public test webhook was offline. Reviews and statuses
  were verified on GitHub, with the gate running in Docker.
- Linux `py-spy` profiling reproduced debates left `running`: cross-task MCP
  teardown canceled the debate before it could persist its final status. The
  stdio session now opens and closes in one owner task. The older report of
  a full event-loop freeze remains unconfirmed. See `docs/Roadmap.md` §4.
- Seed retrieval store has 25 examples — quality improves as it grows.
- `MAX_ROUNDS` and circuit-breaker thresholds are configurable and instrumented
  for calibration, but are not auto-tuned or validated against production
  false-positive rates.
- The committed Python/TypeScript/Go fixtures are regression coverage, not a
  corpus-level evaluation across many real repositories.
- Prose `ISSUE_FOUND` critiques without executable failing evidence are now
  rejected and normalized to `INCONCLUSIVE`; their rejected/confirmed counts
  remain observable through metrics.
- Target deployment validation with multiple workers and a live webhook, and
  live Kubernetes validation, remain open.
