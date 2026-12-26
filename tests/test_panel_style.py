"""Phase 3.3b — style profile editor inside the admin panel
(plan §10.4, §8.4, roadmap step 21).

Adds to the existing panel (3.3): a read-only view of the versioned profile,
a JSON editor that always stores a NEW version, a revert button and the two
AI recalculation buttons. Invariants asserted here:

- without a session nothing is reachable, and no ``GET`` ever mutates (§11.5);
- every mutating ``POST`` carries the CSRF token bound to the session;
- an edit that does not validate against ``StyleProfileSchema`` stores nothing;
- an unchanged edit stores nothing (decision 2026-12-26);
- the AI buttons go through the budgeted ``AIClient`` with a fake backend:
  no network and no real Gemini call (project invariant).

The Gemini backend is swapped by patching ``GeminiGenerator.from_settings``
(a pre-existing symbol), so the production dependency stays untouched.
"""

from __future__ import annotations

import json

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import auth
from app.ai import GeminiGenerator, GenerationResult, GeneratorError
from app.config import Settings
from app.db import get_db
from app.enums import StyleExampleSource, StyleProfileSource
from app.main import app
from app.models import AuditLog, Channel, Run, StyleExample, StyleProfile
from app.routes.review import settings_dependency

CHANNEL_ID = "UC_STYLE"
SECRET = "hmac-secret-for-style-tests"
SESSION_SECRET = "session-secret-for-style-tests"
PASSWORD = "correct horse battery staple"
COOKIE = "panel_session"

# Hashed once at import: argon2 is deliberately slow, no need to pay per test.
_HASH = PasswordHasher(time_cost=1, memory_cost=8192).hash(PASSWORD)

PROFILE_JSON: dict[str, object] = {
    "languages": ["es"],
    "tone": "cercano y sarcástico",
    "formality": "informal",
    "humor": "ironía liviana",
    "length_distribution": {"short": 0.5, "medium": 0.4, "long": 0.1},
    "greetings": ["¡Hola!"],
    "sign_offs": ["nos vemos"],
    "fillers": ["che"],
    "punctuation": "pocos signos de exclamación",
    "emoji_palette": ["🔥", "👍"],
    "emoji_frequency": "ocasional",
    "does": ["responde con preguntas"],
    "avoids": ["nunca saluda dos veces"],
    "spam_policy": "ignora el spam sin responder",
    "emoji_only_policy": "responde con un emoji de la paleta",
    "examples": ["¡Buena onda!"],
}


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "hmac_secret": SECRET,
        "session_secret": SESSION_SECRET,
        "base_url": "http://127.0.0.1:8000",
        "youtube_channel_id": CHANNEL_ID,
        "gemini_api_key": "test-key",
        "admin_password_hash": _HASH,
        "session_ttl_hours": 12,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture()
def settings() -> Settings:
    return make_settings()


@pytest.fixture()
def channel(db_session: Session) -> Channel:
    row = Channel(channel_id=CHANNEL_ID, title="Canal de pruebas")
    db_session.add(row)
    db_session.commit()
    return row


@pytest.fixture()
def api(client: TestClient, db_session: Session, settings: Settings) -> TestClient:
    def override_get_db() -> object:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[settings_dependency] = lambda: settings
    yield client
    app.dependency_overrides.clear()


class FakeBackend:
    """Stands in for Gemini: scripted answers and errors, zero network."""

    def __init__(self, *steps: object) -> None:
        self.calls: list[dict[str, object]] = []
        self._steps = steps

    def generate(self, *, prompt: str, model: str, max_output_tokens: int) -> object:
        self.calls.append({"prompt": prompt, "model": model})
        step = self._steps[min(len(self.calls) - 1, len(self._steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return step


def patch_backend(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> None:
    """Route the production dependency to a fake instead of the real SDK."""
    monkeypatch.setattr(GeminiGenerator, "from_settings", lambda settings: backend)


def add_profile(
    db: Session,
    version: int,
    *,
    active: bool,
    source: StyleProfileSource = StyleProfileSource.BOOTSTRAP,
    data: dict[str, object] | None = None,
) -> StyleProfile:
    row = StyleProfile(
        channel_id=CHANNEL_ID,
        version=version,
        profile_json=dict(PROFILE_JSON) if data is None else data,
        source=source,
        active=active,
    )
    db.add(row)
    db.commit()
    return row


def add_examples(db: Session, count: int) -> None:
    for index in range(count):
        db.add(
            StyleExample(
                channel_id=CHANNEL_ID,
                text=f"ejemplo {index}",
                source=StyleExampleSource.HISTORY,
            )
        )
    db.commit()


def versions(db: Session) -> list[StyleProfile]:
    return list(
        db.scalars(
            select(StyleProfile).where(StyleProfile.channel_id == CHANNEL_ID)
        ).all()
    )


def audit_actions(db: Session) -> list[str]:
    return [
        row.action for row in db.scalars(select(AuditLog).order_by(AuditLog.id))
    ]


def style_snapshot(db: Session) -> tuple[object, ...]:
    return (
        [
            (row.id, row.version, row.active, row.source, row.profile_json)
            for row in versions(db)
        ],
        db.scalar(select(func.count()).select_from(AuditLog)),
        db.scalar(select(func.count()).select_from(Run)),
    )


def login(api: TestClient, password: str = PASSWORD) -> Response:
    return api.post(
        "/panel/login", data={"password": password}, follow_redirects=False
    )


def csrf(api: TestClient, settings: Settings) -> str:
    return auth.csrf_for(api.cookies.get(COOKIE, ""), settings)


POST_URLS = (
    "/panel/style/edit",
    "/panel/style/revert",
    "/panel/style/refresh",
    "/panel/style/force-refresh",
)


# --- Acceso: sesión y CSRF (§11.1) -------------------------------------------


def test_style_page_and_posts_require_a_session(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    add_profile(db_session, 1, active=True)

    page = api.get("/panel/style", follow_redirects=False)

    assert page.status_code == 303
    assert page.headers["location"] == "/panel/login"
    for url in POST_URLS:
        response = api.post(
            url, data={"csrf": "whatever"}, follow_redirects=False
        )
        assert response.status_code == 403
    assert len(versions(db_session)) == 1


@pytest.mark.parametrize("url", POST_URLS)
def test_style_posts_require_the_session_csrf_token(
    api: TestClient, db_session: Session, channel: Channel, url: str
) -> None:
    add_profile(db_session, 1, active=True)
    login(api)
    before = style_snapshot(db_session)

    response = api.post(url, data={"profile": "{}"}, follow_redirects=False)

    assert response.status_code == 403
    assert "CSRF" in response.text
    assert style_snapshot(db_session) == before


# --- Vista: solo muestra (§11.5) ---------------------------------------------


def test_style_page_renders_profile_history_editor_and_no_secrets(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    add_profile(db_session, 1, active=False)
    add_profile(
        db_session, 2, active=True, source=StyleProfileSource.EDITS
    )
    login(api)

    page = api.get("/panel/style")

    assert page.status_code == 200
    assert "cercano y sarcástico" in page.text  # active profile rendered
    assert "v2" in page.text  # active version on display
    assert "edits" in page.text  # history keeps every version's source
    assert "Revertir" in page.text
    assert 'id="profile-json"' in page.text  # editor textarea
    assert 'id="char-count"' in page.text  # character counter (§10.4)
    assert 'id="profile-preview"' in page.text  # live preview (§10.4)
    assert "Guardar como versión nueva" in page.text
    assert "Forzar recálculo" in page.text
    assert "Recalcular si hay ediciones nuevas" in page.text
    assert SESSION_SECRET not in page.text
    assert settings.session_secret not in page.text


def test_style_page_without_a_profile_offers_guidance(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    login(api)

    page = api.get("/panel/style")

    assert page.status_code == 200
    assert "style-bootstrap" in page.text
    assert 'id="profile-json"' not in page.text  # no editor without a profile
    assert versions(db_session) == []


def test_style_urls_never_mutate_on_get(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    """Simulates a scanner sweeping every style URL of the panel (§11.5)."""
    add_profile(db_session, 1, active=False)
    add_profile(db_session, 2, active=True)
    login(api)
    before = style_snapshot(db_session)

    for url in ("/panel/style", *POST_URLS):
        response = api.get(url, follow_redirects=False)
        assert response.status_code in (200, 405)

    assert style_snapshot(db_session) == before


def test_panel_home_links_to_the_style_page(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    add_profile(db_session, 1, active=True)
    login(api)

    page = api.get("/panel")

    assert page.status_code == 200
    assert 'href="/panel/style"' in page.text


def test_notices_render_fixed_messages_and_never_reflect_the_query(
    api: TestClient, db_session: Session, channel: Channel
) -> None:
    add_profile(db_session, 1, active=True)
    login(api)

    ok = api.get("/panel/style?notice=no_edits")
    attack = api.get("/panel/style?notice=%3Cscript%3Ealert(1)%3C/script%3E")

    assert ok.status_code == 200
    assert "no se gastó ninguna llamada" in ok.text
    assert attack.status_code == 200
    # whitelisted notices only: the payload marker must never be echoed (§11.1)
    assert "alert(1)" not in attack.text


# --- Editor JSON: versiones inmutables (§8.4) --------------------------------


def test_manual_edit_creates_a_new_version_and_keeps_the_old(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    add_profile(db_session, 1, active=False)
    add_profile(db_session, 2, active=True, source=StyleProfileSource.EDITS)
    login(api)
    edited = dict(PROFILE_JSON, tone="nuevo tono del canal")

    response = api.post(
        "/panel/style/edit",
        data={"csrf": csrf(api, settings), "profile": json.dumps(edited)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/style?notice=saved"
    rows = {row.version: row for row in versions(db_session)}
    assert set(rows) == {1, 2, 3}
    assert rows[3].active is True
    assert rows[3].source is StyleProfileSource.MANUAL
    assert rows[3].profile_json["tone"] == "nuevo tono del canal"
    assert rows[1].active is False and rows[2].active is False  # history intact
    assert audit_actions(db_session) == ["style_edit"]


def test_manual_edit_with_invalid_json_stores_nothing(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    add_profile(db_session, 1, active=True)
    login(api)
    before = style_snapshot(db_session)

    response = api.post(
        "/panel/style/edit",
        data={"csrf": csrf(api, settings), "profile": "{esto no es json"},
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert style_snapshot(db_session) == before
    assert audit_actions(db_session) == []


def test_manual_edit_with_a_schema_violation_stores_nothing(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    add_profile(db_session, 1, active=True)
    login(api)
    before = style_snapshot(db_session)

    response = api.post(
        "/panel/style/edit",
        data={"csrf": csrf(api, settings), "profile": json.dumps({"tone": "x"})},
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert style_snapshot(db_session) == before
    assert audit_actions(db_session) == []


def test_manual_edit_that_changes_nothing_is_rejected(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    """An unchanged save would create a version that learns nothing (2026-12-26)."""
    add_profile(db_session, 1, active=True)
    login(api)
    before = style_snapshot(db_session)

    response = api.post(
        "/panel/style/edit",
        data={"csrf": csrf(api, settings), "profile": json.dumps(PROFILE_JSON)},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert "idéntico" in response.text
    assert style_snapshot(db_session) == before
    assert audit_actions(db_session) == []


# --- Revert desde el panel (§8.4, B1) ----------------------------------------


def test_revert_from_the_panel_restores_the_previous_version(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    add_profile(db_session, 1, active=False)
    add_profile(db_session, 2, active=True)
    login(api)

    response = api.post(
        "/panel/style/revert",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/style?notice=reverted"
    rows = {row.version: row.active for row in versions(db_session)}
    assert rows == {1: True, 2: False}
    assert audit_actions(db_session) == ["style_revert"]


def test_revert_without_a_previous_version_is_blocked(
    api: TestClient, db_session: Session, channel: Channel, settings: Settings
) -> None:
    add_profile(db_session, 1, active=True)
    login(api)
    before = style_snapshot(db_session)

    response = api.post(
        "/panel/style/revert",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert style_snapshot(db_session) == before
    assert audit_actions(db_session) == []


# --- Botones de recálculo con IA (§8.4, §13) ---------------------------------


def test_refresh_with_no_new_edits_spends_no_call(
    api: TestClient,
    db_session: Session,
    channel: Channel,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(db_session, 1, active=True)
    backend = FakeBackend()
    patch_backend(monkeypatch, backend)
    login(api)

    response = api.post(
        "/panel/style/refresh",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/style?notice=no_edits"
    assert backend.calls == []  # zero spend when there is nothing to learn
    assert len(versions(db_session)) == 1
    assert db_session.scalar(select(func.count()).select_from(Run)) == 0


def test_force_refresh_creates_a_version_with_one_budgeted_call(
    api: TestClient,
    db_session: Session,
    channel: Channel,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(db_session, 1, active=True)
    add_examples(db_session, 10)
    backend = FakeBackend(GenerationResult(text=json.dumps(PROFILE_JSON)))
    patch_backend(monkeypatch, backend)
    login(api)

    response = api.post(
        "/panel/style/force-refresh",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/panel/style?notice=recalculated"
    assert len(backend.calls) == 1  # exactly one budgeted call
    rows = {row.version: row for row in versions(db_session)}
    assert set(rows) == {1, 2}
    assert rows[2].active is True
    assert rows[2].source is StyleProfileSource.MANUAL
    assert db_session.scalar(select(func.count()).select_from(Run)) == 1
    assert audit_actions(db_session) == ["style_recalculate"]


def test_force_refresh_without_enough_examples_is_rejected(
    api: TestClient,
    db_session: Session,
    channel: Channel,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(db_session, 1, active=True)
    backend = FakeBackend()
    patch_backend(monkeypatch, backend)
    login(api)

    response = api.post(
        "/panel/style/force-refresh",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert "style examples" in response.text
    assert backend.calls == []
    assert len(versions(db_session)) == 1
    assert db_session.scalar(select(func.count()).select_from(Run)) == 0


def test_ai_failure_creates_no_version_and_hides_upstream_detail(
    api: TestClient,
    db_session: Session,
    channel: Channel,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(db_session, 1, active=True)
    add_examples(db_session, 10)
    backend = FakeBackend(
        GeneratorError("upstream detail with internals", status_code=503)
    )
    patch_backend(monkeypatch, backend)
    login(api)

    response = api.post(
        "/panel/style/force-refresh",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 502
    assert "upstream detail with internals" not in response.text  # no leak (§11.1)
    assert "Gemini no respondió" in response.text
    assert len(versions(db_session)) == 1  # no version on failure
    assert audit_actions(db_session) == []
    # the failed attempt still consumed budget: never under-count spend (§13)
    run = db_session.scalar(select(Run))
    assert run is not None and run.ai_calls == 1


def test_daily_cap_blocks_the_recalculation_before_any_call(
    api: TestClient,
    db_session: Session,
    channel: Channel,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(db_session, 1, active=True)
    add_examples(db_session, 10)
    backend = FakeBackend()
    patch_backend(monkeypatch, backend)
    app.dependency_overrides[settings_dependency] = lambda: make_settings(
        ai_max_calls_per_day=0
    )
    login(api)

    response = api.post(
        "/panel/style/force-refresh",
        data={"csrf": csrf(api, settings)},
        follow_redirects=False,
    )

    assert response.status_code == 503
    assert backend.calls == []  # refused before any model call
    assert len(versions(db_session)) == 1  # no version when the cap refuses
    assert audit_actions(db_session) == []
    # the run exists but no attempt was ever registered
    run = db_session.scalar(select(Run))
    assert run is not None and run.ai_calls == 0
