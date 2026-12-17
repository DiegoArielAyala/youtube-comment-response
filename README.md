# YouTube Comment Responder

Human-in-the-loop assistant for YouTube comments:

- Detects new comments on all videos of one channel.
- Drafts replies with Gemini, imitating the channel owner's style.
- Emails each draft with **Publish**, **Edit**, and **Don't reply** actions.
- Publishes only after explicit human approval (1-click + 5-minute undo).

Runs on Oracle Cloud Always Free, with the review panel exposed privately through
Tailscale Serve. Target cost: **$0**.

## Status

**Phase 1.1 — OAuth: done.** `uv run python -m app.cli authorize --limit 5` runs the
consent flow, stores the tokens Fernet-encrypted in `data/app.db` and lists the
channel's latest comments (verified 2026-12-17). The OAuth app is in Google
*Testing* mode, so the refresh token expires after 7 days and `authorize` must
be re-run weekly (plan B — a warning before expiry is still pending).

Earlier phases: **0.2 skeleton**, **0.3 data model** (11 tables + Alembic) and
credentials verified with `scripts/check_credentials.py`.
**Still pending: the Oracle Cloud account (0.1).**

Next: **Phase 2.1 — Gemini wrapper** (free-tier guard, daily/per-run caps,
429 backoff).

See `PLAN.md` for scope and roadmap, and `AGENTS.md` for project rules.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)

## Setup

```bash
uv sync --extra dev
cp .env.example .env
chmod 600 .env
```

Fill `.env` with your credentials. Never commit it.

## Credential check (Fase 0.1)

```bash
uv run python scripts/check_credentials.py
```

Validates the secrets in `.env` (format only, values are never printed), makes one
minimal free-tier Gemini call, and logs into Gmail over STARTTLS without sending
any email. Manual script: it does not run under `pytest`.

## Run

```bash
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Health check:

```bash
curl http://127.0.0.1:8000/health
```

## Database

```bash
alembic upgrade head                          # apply pending migrations
alembic revision --autogenerate -m "change"   # generate a new migration
```

Schema is defined in `app/models.py`; migrations live in `alembic/versions/`.
A test compares both so they cannot drift apart.

## Tests and lint

```bash
uv run pytest -q
uv run ruff check .
```

## Security and cost rules

- Never enable billing in Google Cloud/Gemini.
- Never upgrade Oracle to Pay As You Go.
- Never publish a comment without human approval.
- Keep `FREE_TIER_ONLY=true`.
- Secrets live only in `.env` (mode 600) and backups.
