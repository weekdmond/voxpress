# AGENTS.md — SpeechFolio (`VoxPress`) Engineering Guide

## 1. Architecture & Non-Negotiable Invariants

- **Product vs. Package Naming**: User-facing brand is **SpeechFolio** (`app.speechfolio.com`); Python package and directory names remain `voxpress` / `voxpress-api`.
- **Strict Per-Tenant Schema Isolation**:
  - Public control-plane tables (`app_users`, `auth_sessions`, `auth_login_limits`, `audit_events`) live in `public` (`voxpress/auth.py`).
  - All business tables (`creators`, `videos`, `articles`, `transcripts`, `transcript_segments`, `tasks`, `task_artifacts`, `task_stage_runs`, `system_job_runs`, `settings`) live inside each account's dedicated `tenant_<uuid_hex>` PostgreSQL schema.
  - `voxpress/db.py` binds `SET LOCAL search_path` to `"tenant_<hex>", pg_catalog` (intentionally excluding `public` so missing tenant tables fail closed). Never bypass `tenant_scope` when accessing business models, local media (`settings.tenant_audio_dir` / `tenant_video_dir`), OSS object keys (`object_key_prefix()`), or SSE channels (`event_channel()`).
- **Authentication & CSRF**:
  - Only `GET /api/health`, `POST /api/auth/login`, and `GET /api/auth/session` are public (`voxpress/auth_middleware.py`).
  - Every mutating request (`POST`, `PATCH`, `PUT`, `DELETE`) other than `/api/auth/login` requires a valid session cookie plus matching `X-CSRF-Token` header and trusted `Origin`.
- **Upgrade Design Log**:
  - Any schema migration, pipeline/prompt/taxonomy change, new background job, or major workflow change must record a concise design doc under `docs/upgrades/YYYY-MM-DD-*.md` and link it in `docs/UPGRADES.md`.

## 2. Subprojects & Verification Commands

- **Backend (`voxpress-api/`)**:
  - Manage dependencies and run tools with `uv`:
    - `cd voxpress-api && uv run pytest -q -rs -m 'not live'` explicitly excludes tests that call external services. Plain `pytest` also collects `live` tests.
    - `cd voxpress-api && uv run ruff check .`
  - Run isolation and migration tests against a disposable PostgreSQL database as described in [account operations](docs/accounts-operations.md). These tests clean up database objects. Never point them at a production or development workspace.
  - Migrations must work across existing tenant schemas as well as newly provisioned users (`voxpress/auth.py:provision_user`).
- **Frontend (`voxpress/`)**:
  - `cd voxpress && npm run typecheck`
  - `cd voxpress && npm run build`
- **Prompt Workbench (`voxpress-prompt-lab/`)**:
  - Standalone prompt eval package (`pl`); keep decoupled from `voxpress-api` runtime and production DB.

## 3. Security & Operational Hygiene

- Never commit `.env`, `.env.local`, `cookies.txt`, API keys, `.dump` backups (`backups/`), or local scratch (`_local_archive/`).
- Ignore superseded April 2026 local-macOS docs in `docs/archive/2026-04/` when reasoning about current cloud production behavior; consult `DEPLOYMENT.md`, `RUNBOOK.md`, and `docs/accounts-operations.md` instead.
