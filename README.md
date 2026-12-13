# Foundry

**An open-source, contract-first multi-agent software engineering platform targeting both web cloud (`foundr.ai`) and zero-Docker local desktop/CLI workflows.**

You describe the application you want, and Foundry coordinates a 3-layer hierarchy of AI agents across **staged contracts**, **serialized foundation waves**, **isolated sandboxes**, and **machine-checked verification gates** while keeping humans in control through the Control Plane UI and Decision Inbox.

See [foundry_design_document.md](foundry_design_document.md) (`v1.4.1`) for the core architecture specification, [docs/DEPLOYMENT_ROADMAP.md](docs/DEPLOYMENT_ROADMAP.md) for the **dual-track zero-Docker Web + Desktop roadmap**, and [AGENTS.md](AGENTS.md) for engineering invariants.

---

## Deployment Targets (Zero-Docker Architecture)

Foundry is built around strict `Protocol` interfaces so **neither public web users nor future desktop app users need to install Docker**:

| Track | Status | Target Stack |
|---|---|---|
| **Track A: Web-First Cloud** | **Active (`W0` → `W4`)** | **Vercel Hobby** (`dashboard/` SPA) + **Render Free** (FastAPI + WebSockets + LangGraph, zero-rewrite upgrade to Render Starter/Railway) + **Neon Free Postgres** (`pgvector`) + **Clerk Free Auth** + **Cloud Sandboxes** (Modal / E2B) |
| **Track B: Downloadable Desktop & CLI** | **Planned Next (`L1` → `L3`)** | **Tauri** desktop app + `foundry` CLI + **`SQLiteBlackboardRepository`** (`~/.foundry/foundry.db`) + **`NativeLocalSandboxProvider`** (Seatbelt / `bubblewrap` / Windows) + optional cloud sync |
| **Optional Legacy Local Docker** | **Self-Host / Dev Only** | `LocalDockerProvider` + `infra/docker-compose.yml` (`foundry up` / `foundry down`) — no longer a prerequisite |

Full architecture, Render Free 512 MB RAM guardrails, compatibility matrix, and phased rollout details live in [docs/DEPLOYMENT_ROADMAP.md](docs/DEPLOYMENT_ROADMAP.md).

---

## Key Architectural Principles

- **Zero-LiteLLM First-Party SDK Gateway (`foundry.gateway`):** Only three thin official SDK transports (`openai_compat` via `openai`, `google_genai` via `google-genai`, and `anthropic` via `anthropic`) plus local Ollama/vLLM. Enforces pre-prompt secret scanning, encrypted local credential storage (`keyring` with scrypt + Fernet vault fallback), partitioned USD/call/wall-clock kill-switches, and `$0` prompt-normalized record/replay cassettes.
- **Hard / Fuzzy Memory Split & Postgres-Only Outbox (`foundry.blackboard`):** Exact facts (contracts, tasks, decisions, write reservations) live in PostgreSQL 16 rows rather than vector RAG. `pgvector` indexes code chunks, lessons, and local docs, while a transactional `LISTEN/NOTIFY` outbox assigns strictly monotonic `publish_seq` values via Postgres advisory locks (no Redis in v1).
- **Hardened `.git`-Free Sandboxes (`foundry.sandbox`, `foundry.security`):** Agents never execute `git` inside containers and `/workspace/.git` never exists in Docker. Before any host tool reads a workspace or worktree, a deterministic pre-walk rejects symlinks (`mode 120000`), FIFOs, device nodes, and YAML bombs. Each task uses an isolated logical Postgres DB (`sbx_<task>` cloned from `app_template` with `REVOKE CONNECT` protecting `foundry_blackboard`), a read-only rootfs, internal no-DNS networking, a scoped `tinyproxy` egress allowlist for approved `install_package` calls, and a 2-slot priority `HeavyExecSemaphore` built for 16 GB laptops.
- **Contract-First Coordination & Binary Decision Inbox (`foundry.contracts`, `foundry.decisions`, `foundry.supervisor`):** Staged contract locking (`Data -> Backend -> Frontend || Infra`) validates RFC 6901 `pinned_pointers`, `x-foundry-rules`, and UI `data-testid`s. Wave 1 Foundation (`F1 -> F2 -> F3 || F4`) merges cleanly before Wave 2 Feature tasks run across independent LangGraph threads (`AsyncPostgresSaver`), supervised via binary governance presets (`Auto` / `Approve` / `Human`) and the `foundry decisions` CLI inbox.

---

## Roadmap & Build Status

Foundry is being built cleanly across four lean MIV modules:

| Module & Phases | Status | Scope Delivered / Planned |
|---|---|---|
| **Module 1 (P0–P2): Kernel, Gateway, Hardened Sandbox & Builder v0.1 (`B1`)** | **Complete** | Zero-LiteLLM SDK transports, secret scanner & encrypted vault, `$0` cassette store, digest-pinned Docker sandbox + `tinyproxy` + logical DBs, symlink/git guard, `fastapi-react-postgres` stack pack, G1/G2 gates (`ruff`, strict `mypy`, `pytest`, in-sandbox `openapi.json`, bounded `Schemathesis`), Single-Agent Builder v0.1, Dev Spec S1 (`s1_bookmarks`) + hidden acceptance suite |
| **Module 2 (P3): Postgres Blackboard, Decision Inbox, Staged Contracts & Wave 1 → 2** | **Complete** | Alembic-managed Blackboard schema + pgvector indexes, monotonic `publish_seq` outbox + `EventDispatcher`, `DecisionService` presets & CLI Decision Inbox, staged Lead contracts (`Data -> Backend -> Frontend || Infra`), `blackboard-mcp`, independent LangGraph threads + `AsyncPostgresSaver`, and Wave 1 → Wave 2 orchestration |
| **Module 3 (P4–P5): Parallel Concurrency, Cross-Family G3 & Dashboard `v0.5`** | **Complete** | Advisory-locked prefix-aware `write_reservations`, serial rebase-and-test Merge Queue, contract-change classification/batching/freeze caps, cross-family black-box G3 (`Test-Validator` + Dispute Protocol), G4 risk review, Control Plane v0.5 SPA (`?after_seq=` WebSocket stream, clean chat-first UX, right-sidebar workbench, named API keys, editable 3-layer agent hierarchy, key-first filtered models, opt-in Codex CLI) |
| **Track A (`W0`–`W4`): $0 Web-First Cloud (Zero Docker)** | **Active** | Dual-track roadmap docs (`W0`), Neon Postgres + server-side encrypted per-user keys/settings (`W1`), Vercel + Render Free + Clerk Auth (`W2`), Modal/E2B Cloud `SandboxProvider` (`W3`), live Web Wave 1→2 execution (`W4`) |
| **Track B (`L1`–`L3`): Zero-Docker Desktop & CLI App** | **Planned Next** | `SQLiteBlackboardRepository` (`L1`), OS-native `NativeLocalSandboxProvider` (`L2`), Tauri desktop installer + optional `foundr.ai` cloud sync/offload (`L3`) |
| **Module 4 (P6–P7): Blue/Green CI/CD & Held-Out Benchmark** | **Planned** | `LocalComposeTarget` Caddy blue/green deploy, `squawk` expand-only migration gate, Playwright E2E smoke suite + auto-rollback, and held-out benchmark (`S3–S6`, `B1` vs `F0` paired bootstrap CIs) |

Deferred Post-MIV items (`VercelRenderNeonTarget` Stage A, Dashboard `v1.0`, core ablations, Mergiraf, dynamic write-set expansion, `Notify+Undo`, Redis Streams, Terraform Stage B, brownfield adoption) live behind existing `Protocol` boundaries in Section 26.2 of [foundry_design_document.md](foundry_design_document.md).

---

## Repository Structure

```text
Foundry/
├── AGENTS.md                        # Mandatory Plan-First rules & architectural guardrails
├── foundry_design_document.md       # Authoritative design spec (v1.4.1)
├── docs/DEPLOYMENT_ROADMAP.md       # Dual-track zero-Docker roadmap (Track A Web + Track B Desktop)
├── pyproject.toml & uv.lock         # Hash-verified dependencies, ruff/mypy/pytest config
├── dashboard/                       # Control Plane v0.5 SPA (React 18 + Vite + TypeScript + Tailwind)
├── infra/                           # Optional legacy docker-compose.yml, sandbox.Dockerfile, tinyproxy
├── packages/foundry/
│   ├── api/                         # FastAPI Control Plane API, `/ws/runs/{id}` stream & SPA serving
│   ├── cli/                         # `foundry` Typer CLI (`init`, `serve`, `up`, `db`, `decisions`, `run`, `build`, `bench`)
│   ├── config/                      # Runtime/project schemas, provider catalog, and YAML loaders
│   ├── security/                    # Secret scanner, encrypted vault, hardened git & symlink/FIFO guard
│   ├── gateway/                     # First-party SDK transports (+ opt-in local Codex CLI), router, budgets, cassettes
│   ├── sandbox/                     # SandboxProvider protocol, LocalDockerProvider (legacy), HeavyExecSemaphore
│   ├── stack_packs/                 # StackPack protocol & `fastapi-react-postgres` Wave 0 generator
│   ├── verification/                # G1/G2/G3/G4 gate runners, OpenAPI breaking diff & pinned-pointer checks
│   ├── blackboard/                  # SQLAlchemy 2 models, Alembic migrations, repositories, LISTEN/NOTIFY relay
│   ├── decisions/                   # Governance preset matrix, idempotent decisions, ADR writer
│   ├── contracts/                   # Staged contract service, validator & pinned-pointer enforcement
│   ├── mcp_servers/                 # `sandbox-mcp`, `git-mcp`, and `blackboard-mcp` (official `mcp` SDK)
│   ├── agents/                      # Single-agent builder (`B1`), module prompts, Project & Lead LangGraph graphs
│   └── supervisor/                  # RunSupervisor, merge queue, AsyncPostgresSaver & Wave 1 -> Wave 2 scheduler
├── bench/                           # `s1_bookmarks` spec, pinned stubs, hidden API tests & B1 runner
├── scripts/                         # Digest pinning & maintenance helpers
└── tests/                           # Offline `$0` replay unit suite, cassettes & live integration tests
```

---

## Quick Start

### Prerequisites
- **Python 3.12+** managed with [`uv`](https://docs.astral.sh/uv/)
- **Node.js 22+** with `pnpm` *(only needed if editing/building `dashboard/` locally)*
- *(Docker is **no longer required** for standard local UI/API exploration with `--state-file` or a remote Neon Postgres DSN — see [Optional Legacy Local Docker Mode](#optional-legacy-local-docker-mode) below if you want local Docker isolation.)*

### Installation

```bash
uv sync --frozen
uv run --no-sync foundry --help
```

### Run Control Plane UI (Zero Docker)

```bash
# Option 1: Lightweight local JSON state (zero external services, zero Docker)
uv run --no-sync foundry serve --state-file ./foundry_state.json --no-manage-infra

# Option 2: Zero-Docker remote Neon Postgres (Track A prep)
export FOUNDRY_DATABASE_URL="postgresql://user:pass@ep-example.neon.tech/foundry?sslmode=require"
uv run --no-sync foundry db migrate
uv run --no-sync foundry serve --no-manage-infra
```

Open `http://127.0.0.1:4200` in your browser.

### Core CLI Commands

```bash
# Configure official API keys or local Ollama/vLLM and verify providers
foundry models list
foundry models add-key openai
foundry models assign coder openai:gpt-4o-mini
foundry models test

# Inspect stack pack
foundry stack scaffold ./my-app

# Replay benchmark smoke test ($0) or run single-agent builder
foundry bench run-b1 --replay
foundry build --spec "Bookmark manager with tags" --workspace ./my-app

# Orchestrate multi-thread runs and answer human-in-the-loop decisions
foundry run start --spec path/to/spec.md
foundry run status <run_id>
foundry decisions list
foundry decisions show <decision_id>
foundry decisions resolve <decision_id> --approve
foundry run resume <run_id>
```

### Optional Legacy Local Docker Mode

If you want local Docker Postgres + `tinyproxy` sandbox isolation on your own workstation:

```bash
# Automatically brings up Docker Postgres/tinyproxy on start and tears them down on Ctrl+C
UV_LINK_MODE=copy uv run foundry serve

# Or manage containers manually
foundry init
foundry up
foundry status
foundry db migrate
foundry sandbox check
foundry down
```

---

## Development & Verification

All offline unit and orchestration tests run at **$0 API cost** using normalized record/replay cassettes:

```bash
# Formatting, linting, and strict type checks
uv run --no-sync ruff format --check packages tests scripts bench
uv run --no-sync ruff check packages tests scripts bench
uv run --no-sync mypy packages/foundry bench

# Offline $0 test suite (default CI suite)
uv run --no-sync pytest -v -m "not live_docker"

# Live Postgres + Docker integration suite (requires Docker Engine running)
uv run --no-sync foundry up
uv run --no-sync foundry db migrate
uv run --no-sync pytest -v -m live_docker
uv run --no-sync foundry down
```

---

## License

Licensed under the [Apache License 2.0](LICENSE).
