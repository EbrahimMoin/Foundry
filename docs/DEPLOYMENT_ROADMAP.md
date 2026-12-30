# Foundry Dual-Track Deployment Roadmap (Zero-Docker Architecture)

**Status:** Active Blueprint (`W0` — December 2026)  
**Authoritative Spec:** [foundry_design_document.md](../foundry_design_document.md) (`v1.4.1`) | **Agent Rules:** [AGENTS.md](../AGENTS.md)

---

## 1. Vision & Why Zero-Docker

Foundry is designed as a daily-driver coding product with **two distribution surfaces**:
1. **Public Web Control Plane** (e.g. `foundr.ai` on the open web).
2. **Downloadable Desktop & CLI App** (zero-friction install comparable to Claude Code, Codex, and Antigravity).

Asking regular developers or web users to install Docker Desktop, configure WSL2, and run local Postgres containers is too much friction. Accordingly, **neither production web deployments nor standard end-user local installs may require Docker**. Existing `LocalDockerProvider` and `infra/docker-compose.yml` remain strictly optional legacy/self-hosted adapters behind Foundry's `SandboxProvider` protocol.

---

## 2. Track A (ACTIVE FOCUS) — $0/Month Web-First Cloud Architecture

Track A prioritizes getting Foundry running cleanly on the public web at **$0/month during development**, while preserving a zero-rewrite upgrade path for launch and paid scale.

### 2.1 Free-Tier Stack Overview

| Layer | Provider (Dev Tier) | Cost | Why This Choice Fits Foundry |
| --- | --- | --- | --- |
| **Frontend (`dashboard/` Vite React SPA)** | **Vercel Hobby** | **$0 / forever** | Fast global CDN, instant Git previews, custom domain (`foundr.ai`), zero backend coupling. |
| **Backend (`packages/foundry/api/` Python 3.12 + FastAPI + LangGraph)** | **Render Free Web Service** | **$0 / forever** | Native Python 3.12 runtime, persistent WebSockets while awake, **no 300s serverless timeout**. Sleeps after ~15 min idle (~40s cold wake), acceptable during dev. |
| **Database (PostgreSQL 16 + `pgvector`)** | **Neon Free Tier** | **$0 / forever** | Unlike Render's free Postgres (which expires after 30 days), Neon Free does not expire, includes `pgvector`, supports DB branching, and works for zero-Docker local dev. |
| **Authentication** | **Clerk Free Tier** | **$0 / forever** (up to 10k MAU) | Drop-in React auth UI (`@clerk/react`) + stateless JWKS JWT verification in FastAPI (~30 lines of Python); avoids hosting a separate Node auth server. |
| **Cloud Code Execution Sandboxes** | **Modal Free** ($30/mo credit) or **E2B Hobby** ($100 credit) | **$0 dev tier** | Native Python SDKs behind `foundry.sandbox.protocol.SandboxProvider`, sub-second isolated microVMs replacing local Docker + `tinyproxy`. |

### 2.2 Render Free (512 MB RAM & Sleep) Guardrails

To run reliably inside Render Free's **512 MB RAM** limit and survive sleep/restart cycles cleanly:
- **No heavy in-process ONNX models:** Skip loading `fastembed` inside the Render Free web process; use an API embedder or `DeterministicHashEmbedder` in cloud web mode until upgraded.
- **Lean connection pooling:** Configure `BlackboardDB` SQLAlchemy `asyncpg` pools conservatively (`pool_size=3`, `max_overflow=2`, `pool_pre_ping=True`) alongside Neon's pooled connection string (`-pooler`).
- **Crash- and sleep-safe persistence:** All LangGraph checkpoints (`AsyncPostgresSaver`), decisions, chat messages, and `publish_seq` outbox events are persisted in Neon Postgres so waking from sleep resumes cleanly without losing run state.
- **WebSocket keepalive:** Emit lightweight periodic heartbeats during active builds and reconnect cleanly on `/ws/runs/{run_id}?after_seq=`.

### 2.3 Zero-Rewrite Paid Upgrade Path (and Alternative Architectures)

- **Scale-Up Path (Zero Code Changes):** When transitioning from development to selling/production:
  - Flip **Render Free → Render Starter ($7/mo always-on, no sleep)** or move `packages/foundry/api/` to **Railway ($5+/mo usage-based)** with higher RAM and private networking.
  - Upgrade Neon / Clerk / Modal or E2B tiers strictly via environment variables.
- **All-Vercel Alternative (Not Selected for Track A):** Hosting FastAPI on Vercel Functions/Services + Vercel Workflow + Vercel Sandbox (`@vercel/sandbox`) remains viable if Foundry's orchestrator is ever rewritten around Vercel Workflows (TypeScript-first) and stateless pub/sub (Upstash Redis) to work around serverless function duration limits (300s Hobby / 800s–1800s Pro) and Beta Services/Daemons constraints.

### 2.4 Phased Build Plan (`W0`–`W4`)

| Slice | Scope | Key Deliverables |
| --- | --- | --- |
| **`W0`** *(Completed)* | Dual-Track Roadmap Docs | `docs/DEPLOYMENT_ROADMAP.md`, updated `README.md` build status & zero-Docker Quick Start, updated `AGENTS.md` architecture pointer. |
| **`W1`** *(Completed)* | Zero-Docker Neon Storage & Per-User Vault | SSL-aware `DATABASE_URL` / `POSTGRES_URL` resolution in `packages/foundry/blackboard/dsn.py`; Alembic `0003_cloud_multi_tenant_and_settings.py` (`user_settings`, server-side `FOUNDRY_MASTER_KEY` envelope-encrypted `user_api_keys`, `owner_user_id` on `runs`); `SettingsStore` & `SecretStore` protocols; Dockerless `foundry serve` when remote DSN or `--state-file` is set. |
| **`W2`** *(Completed)* | Live $0 Cloud Deploy + Clerk Auth | `render.yaml` for FastAPI service, `dashboard/vercel.json` SPA rewrites & API env config, dynamic CORS allowlist, Clerk `@clerk/react` sign-in + FastAPI JWKS verification (`FOUNDRY_AUTH_MODE=clerk|local`), live `foundr.ai` staging deploy. |
| **`W3`** *(Completed)* | Cloud `SandboxProvider` (Modal / E2B) | Implement `ModalSandboxProvider` behind `foundry.sandbox.protocol.SandboxProvider`, handle workspace sync & security pre-walk in cloud microVMs, expose live sandbox app preview URLs in Workspace pane. |
| **`W4`** *(Completed)* | End-to-End Live Multi-Agent Runs | Wire `NewChatView` / `POST /api/runs` to full Wave 1 → Wave 2 supervisor orchestration streaming live progress, contracts, decisions, and diffs; hide local-only `OpenAI Subscription (Codex CLI)` adapter when running in Cloud Web mode (`A7-2`). |
| **`W5`** *(Completed)* | Durable Snapshots, Code Export & Full Gates | Alembic `0004_run_workspaces` Postgres workspace tar snapshots surviving Render sleep; Code Explorer, Diff Viewer, ZIP download, and SecretScanner-guarded GitHub Git Data API push; full cross-family `G3` + `G4` + `G5` verification wired into `RunOrchestrationService`; cloud sandbox ephemeral SQLite test DB (`aiosqlite`). |

---

## 3. Track B (PLANNED NEXT) — Zero-Docker Downloadable Desktop & CLI App

Once Track A proves the core control plane on the web, Track B packages the same UI and core orchestrator into a lightweight, **zero-Docker local application** (no Docker Desktop, no WSL2, no external database setup required).

### 3.1 Architecture Overview

| Layer | Local Technology | Why |
| --- | --- | --- |
| **Desktop Shell & CLI** | **Tauri** (~10–15 MB native binary) + standalone `foundry` CLI | Wraps the exact same `dashboard/` Vite React SPA in a lightweight native window across Windows, macOS, and Linux. |
| **Local Database** | **`SQLiteBlackboardRepository`** (`~/.foundry/foundry.db`) | Implements `BlackboardRepository` using SQLite + WAL mode — zero database daemon or container needed. |
| **Local Code Execution** | **`NativeLocalSandboxProvider`** | Implements `SandboxProvider` using OS-native isolation: macOS `sandbox-exec` (Seatbelt), Linux `bubblewrap` / Landlock, and Windows restricted subprocess + workspace guard + interactive approval prompts. |
| **Hybrid Cloud Sync / Offload** | Optional `foundr.ai` account sign-in | Lets desktop users keep local-only privacy/local CLI adapters (`OpenAI Subscription Codex CLI`, local Ollama) OR offload heavy multi-agent builds to Track A cloud sandboxes. |

### 3.2 Phased Build Plan (`L1`–`L3`)

| Slice | Scope | Deliverables |
| --- | --- | --- |
| **`L1`** *(Completed — Phase A)* | Embedded SQLite Storage & Local Control Plane | Implemented `SQLiteBlackboardRepository` (`~/.foundry/foundry.db`, WAL mode, monotonic outbox `outbox_seq`, optimistic locking, prefix-aware reservations); made `foundry serve` default to zero-Docker SQLite; added official local-only stdio ACP worker adapters (`agy acp`, Gemini CLI, Claude Code ACP, Codex ACP, OpenCode, Goose) and isolated `foundry/<run_id>` Existing-Repo (brownfield) mode. |
| **`L2`** | OS-Native Sandboxing | Implement `NativeLocalSandboxProvider` with deterministic symlink/path pre-walk, OS-native filesystem/network restrictions, and human approval prompts for package installs. |
| **`L3`** | Native Tauri App & Cloud Hybrid | Package `dashboard/` + local daemon in Tauri installers (`.msi`/`.dmg`/`.AppImage`) plus optional sign-in to sync/offload to `foundr.ai`. |

---

## 4. Shared Protocol Compatibility Matrix

Foundry's strict `typing.Protocol` boundaries keep **~85% of the codebase** (`dashboard/`, `gateway/`, `agents/`, `contracts/`, `decisions/`, `verification/`, `supervisor/`, `stack_packs/`) identical across deployment modes:

| Protocol / Subsystem | Track A: Web Cloud (Active) | Track B: Zero-Docker Desktop/CLI (Next) | Optional Legacy Local Docker |
| --- | --- | --- | --- |
| **`BlackboardRepository`** | `PostgresBlackboardRepository` (Neon Free + `pgvector`) | `SQLiteBlackboardRepository` (`~/.foundry/foundry.db`) | `PostgresBlackboardRepository` (`foundry-postgres`) |
| **`SandboxProvider`** | `ModalSandboxProvider` / `E2BSandboxProvider` | `NativeLocalSandboxProvider` (Seatbelt / `bwrap` / Win) | `LocalDockerProvider` (`infra/docker-compose.yml`) |
| **`SettingsStore` / `SecretStore`** | Postgres (`user_settings` + `FOUNDRY_MASTER_KEY` encrypted `user_api_keys`) | Local YAML (`~/foundry/config/`) + OS `keyring` / `scrypt`+`Fernet` vault | Local YAML + OS `keyring` / vault |
| **`AuthProvider`** | Clerk (`FOUNDRY_AUTH_MODE=clerk`, JWKS JWT verification) | Local single-user (`FOUNDRY_AUTH_MODE=local`) + optional Cloud sign-in | Local single-user |
| **`ModelTransport`** | First-party HTTP SDKs (`google_genai`, `openai_compat`, `anthropic`) | HTTP SDKs + local Ollama/vLLM + opt-in local `codex` CLI (`A7-2`) | HTTP SDKs + opt-in local CLI |
