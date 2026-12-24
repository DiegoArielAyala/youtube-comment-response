"""HMAC-signed action links (plan §10.2; roadmap steps 3.1 and 3.2).

The signature covers the whole payload (draft, action, channel, expiry,
nonce), so a token cannot be reinterpreted for another draft or action; the
suite never needs the network or a database for any of this.
"""

from datetime import datetime, timedelta

import pytest

from app import tokens
from app.enums import Action

SECRET = "hmac-secret-for-tests"
NOW = datetime(2026, 12, 23, 15, 0, 0)  # naive UTC (app/clock convention)


def sign(**overrides: object) -> str:
    values: dict[str, object] = {
        "draft_id": 7,
        "action": Action.PUBLISH,
        "channel_id": "UC_TEST",
        "secret": SECRET,
        "now": NOW,
        "ttl": timedelta(hours=72),
    }
    values.update(overrides)
    return tokens.sign_action(**values)  # type: ignore[arg-type]


def test_sign_and_verify_round_trip() -> None:
    payload = tokens.verify_action(sign(), secret=SECRET, now=NOW)

    assert payload.draft_id == 7
    assert payload.action is Action.PUBLISH
    assert payload.channel_id == "UC_TEST"
    assert payload.expires_at == NOW + timedelta(hours=72)
    assert payload.nonce


def test_token_is_url_safe() -> None:
    head, dot, tail = sign().partition(".")

    assert dot == "."
    assert head and tail
    assert all(char.isalnum() or char in "-_" for char in head + tail)


def test_nonce_makes_identical_signings_unique() -> None:
    assert sign() != sign()


def test_tampered_payload_is_rejected() -> None:
    head, sig = sign().split(".")
    flipped = ("A" if head[0] != "A" else "B") + head[1:]

    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify_action(f"{flipped}.{sig}", secret=SECRET, now=NOW)


def test_tampered_signature_is_rejected() -> None:
    head, sig = sign().split(".")
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]

    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify_action(f"{head}.{flipped}", secret=SECRET, now=NOW)


def test_wrong_secret_is_rejected() -> None:
    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify_action(sign(), secret="another-secret", now=NOW)


def test_expired_token_is_rejected() -> None:
    token = sign(ttl=timedelta(hours=1))

    with pytest.raises(tokens.TokenError, match="expired"):
        tokens.verify_action(token, secret=SECRET, now=NOW + timedelta(hours=1, seconds=1))


def test_token_is_valid_right_up_to_its_expiry() -> None:
    token = sign(ttl=timedelta(hours=1))

    payload = tokens.verify_action(token, secret=SECRET, now=NOW + timedelta(hours=1))

    assert payload.expires_at == NOW + timedelta(hours=1)


def test_action_binding_survives_the_round_trip() -> None:
    token = sign(draft_id=9, action=Action.RESOLVE)

    payload = tokens.verify_action(token, secret=SECRET, now=NOW)

    assert payload.draft_id == 9
    assert payload.action is Action.RESOLVE


@pytest.mark.parametrize(
    "broken",
    ["", "abc", "a.b.c", "..", "!!!.???", "only-one-part"],
)
def test_malformed_tokens_are_rejected(broken: str) -> None:
    with pytest.raises(tokens.TokenError):
        tokens.verify_action(broken, secret=SECRET, now=NOW)


def test_hash_token_is_a_stable_sha256_hex() -> None:
    token = sign()

    stored = tokens.hash_token(token)

    assert stored == tokens.hash_token(token)
    assert stored != token  # the DB never holds the usable link (plan §10.2)
    assert len(stored) == 64
    assert all(char in "0123456789abcdef" for char in stored)
