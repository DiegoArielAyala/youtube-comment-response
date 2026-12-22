# YouTube Comment Responder

Human-in-the-loop assistant for YouTube comments:

- Detects new comments on all videos of one channel.
- Drafts replies with Gemini, imitating the channel owner's style.
- Emails each draft with **Publish**, **Edit**, and **Don't reply** actions.
- Publishes only after explicit human approval (2-step: the email link opens
  the review page, then a confirming POST; 5-minute undo).

Runs on Oracle Cloud Always Free, with the review panel exposed privately through
Tailscale Serve. Target cost: **$0**.

## Status

**Step 0.4 — dev/prod separation: done.** Configuration is selected by
`APP_ENV`, exported **in the shell**: `dev` reads `.env.dev` (development
channel, `data/dev.db`), `prod` reads `.env.prod` (real channel, `data/app.db`),
`test` reads no file at all. A missing or unknown `APP_ENV` stops the app
(`app.config.ConfigError`) — never fall back to the wrong channel (plan §11.4).

**Phase 1.1 — OAuth: done, against the dev channel.** On 2026-12-21
`APP_ENV=dev uv run python -m app.cli authorize` completed the consent flow,
stored the Fernet-encrypted tokens in **`data/dev.db`** and listed the dev
channel's latest comments (verified: channel `UCSskora…` ≠ real channel). The
OAuth app is in Google *Testing* mode, so the refresh token expires after 7 days
and `authorize` must be re-run weekly (plan B — a warning before expiry is still
pending).

Also done: **0.2 skeleton**, **0.3 data model** (11 tables + Alembic, applied to
`data/dev.db`), **YouTube API key** and **Gmail** verified with
`scripts/check_credentials.py` (the Gemini check failed on 2026-12-21 with an
external 503/timeout — retry pending). **Still pending: the Oracle Cloud
account (0.1).**

**2026-12-18:** comments are read with a read-only API key — `youtube.readonly`
cannot read them (403 `insufficientPermissions`) — and OAuth is kept for
publishing.

**2026-12-20:** all development and testing runs against a **second YouTube
channel** (the token carries `force-ssl` but is authorized only against the dev
channel); the real channel is connected at the end of the project via a
`YOUTUBE_CHANNEL_ID` swap + re-authorization + user checkpoint (plan §11.4).
`.env.prod` stays incomplete until that switch.

Next: **Phase 2.1 — Gemini wrapper** (free-tier guard, daily/per-run caps,
429 backoff).

See `PLAN.md` for scope and roadmap, and `AGENTS.md` for project rules.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)

## Setup

```bash
uv sync --extra dev
cp .env.example .env.dev     # development (dev channel, data/dev.db)
chmod 600 .env.dev
```

Fill `.env.dev` with your credentials. `.env.prod` mirrors it for production
and is only completed at the final switch (plan §11.4). Never commit either:
`.gitignore` covers `.env.*` except `.env.example`.

`APP_ENV` is **not** inside those files — it selects which one is read:

| `APP_ENV` | File | Database |
|---|---|---|
| `dev` | `.env.dev` | `data/dev.db` |
| `prod` | `.env.prod` | `data/app.db` |
| `test` | none (tests use defaults) | temp DB per test |

Missing or unknown `APP_ENV` → the app refuses to start.

## Credential check (Fase 0.1)

```bash
APP_ENV=dev uv run python scripts/check_credentials.py
```

Validates the secrets of the selected environment (format only, values are
never printed), reads one comment thread with the YouTube API key (read-only,
1 quota unit), makes one minimal free-tier Gemini call, and logs into Gmail over
STARTTLS without sending any email. Manual script: it does not run under
`pytest`.

## Run

```bash
APP_ENV=dev uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Health check (echoes the active environment):

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok","env":"dev","free_tier_only":true,"kill_switch":false}
```

Other entry points also need `APP_ENV`, e.g.
`APP_ENV=dev uv run python -m app.cli authorize`.

## Database

```bash
APP_ENV=dev uv run alembic upgrade head                # create/migrate data/dev.db
APP_ENV=dev uv run alembic revision --autogenerate -m "change"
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
- Opening a link never publishes: email links only open the review page
  (`GET` never mutates); the mutation is a confirming POST with an action
  token (plan §11.5).
- Keep `FREE_TIER_ONLY=true`.
- Secrets live only in `.env.dev` / `.env.prod` (mode 600) and backups — never
  in the repo, the logs, or the chat.
- Reads go through a read-only API key (`YOUTUBE_API_KEY`) — a key cannot write
  by design — and the OAuth token (`force-ssl`, read + reply) is authorized
  only against the **development channel** until the production switch
  (plan §11.4). Every service instance also passes through the allow-list
  guard (`app/youtube_guard.py`): the app can never edit/delete videos, the
  channel, or third-party comments. The only deletion ever possible is the
  5-minute undo of a comment this service published, confirmed by the channel
  owner.
