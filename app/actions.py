"""The decision state machine shared by the action links and the panel
(plan §10.3, §11.5).

Both front doors — the signed email link (``app/routes/review.py``) and the
authenticated panel (``app/routes/panel.py``) — validate *who* is asking
(token or session+CSRF) and then land here: this module owns *what* may
happen. Every path re-checks the comment state right before writing, records
the decision and its audit in one transaction, and never touches YouTube
(option A 2026-12-23: ``publish`` only records the approval until Phase 4).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import tokens
from app.clock import utcnow
from app.config import Settings
from app.enums import Action, CommentStatus
from app.models import ApprovalToken, AuditLog, Comment, Decision, Draft
from app.style import EditError, record_edit


class ActionError(Exception):
    """The action cannot run: ``reason`` is user-facing, ``status_code`` maps it."""

    def __init__(self, reason: str, *, status_code: int = 409) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


@dataclass(frozen=True)
class ActionResult:
    """Outcome of one executed action; ``undo_token`` exists only for publish."""

    undo_token: str | None = None


def execute_action(
    session: Session,
    *,
    draft: Draft,
    comment: Comment,
    action: Action,
    settings: Settings,
    actor: str,
    consume: ApprovalToken | None = None,
    text: str | None = None,
    now: datetime | None = None,
) -> ActionResult:
    """Run ``action`` or raise ``ActionError`` — writing nothing on failure.

    ``consume`` is the action token being redeemed (email links); it is only
    marked used together with the successful decision, never on a rejection.
    """
    now = now or utcnow()

    # Validation before any write: a blank edit changes nothing at all, not
    # even the token (the action never happened).
    if action is Action.EDIT and not (text or "").strip():
        raise ActionError("El texto no puede estar vacío.", status_code=422)

    reason = _state_error(action, draft, comment, session)
    if reason is not None:
        # Re-check the state right before consuming: the comment may have
        # been resolved from another email between the two requests (§11.5).
        session.add(
            AuditLog(
                channel_id=draft.channel_id,
                actor=actor,
                action="action_rejected",
                entity="draft",
                entity_id=str(draft.id),
                meta={"action": action, "reason": reason},
            )
        )
        session.commit()
        raise ActionError(f"Acción no permitida: {reason}.")

    if consume is not None:
        consume.used_at = now

    undo_token: str | None = None
    try:
        if action is Action.EDIT:
            # Commits the edit itself (style feedback loop, plan §8.4).
            record_edit(session, draft, text or "")
    except EditError as exc:
        session.rollback()  # releases the consumed token staged above
        raise ActionError(f"Edición no válida: {exc}.", status_code=422) from exc

    session.add(
        Decision(
            draft_id=draft.id,
            channel_id=draft.channel_id,
            action=action,
            decided_at=now,
        )
    )
    if action is Action.PUBLISH:
        # Option A (2026-12-23): the approval is recorded; Phase 4 plugs in
        # the real YouTube publish behind the same decision.
        session.add(
            AuditLog(
                channel_id=draft.channel_id,
                actor=actor,
                action="publish",
                entity="draft",
                entity_id=str(draft.id),
                meta={"comment_id": draft.comment_id},
            )
        )
        undo_token = _mint_undo(session, draft=draft, settings=settings, now=now)
    else:
        if action is Action.RESOLVE:
            comment.status = CommentStatus.RESOLVED
        elif action is Action.REJECT:
            comment.status = CommentStatus.REJECTED
        if action in (Action.RESOLVE, Action.REJECT, Action.UNDO):
            # publish has its own audit above and edit is audited by
            # record_edit, so the remaining actions are logged here.
            session.add(
                AuditLog(
                    channel_id=draft.channel_id,
                    actor=actor,
                    action=action,
                    entity="draft",
                    entity_id=str(draft.id),
                    meta={"comment_id": draft.comment_id},
                )
            )
    session.commit()
    return ActionResult(undo_token=undo_token)


def _state_error(
    action: Action, draft: Draft, comment: Comment, session: Session
) -> str | None:
    """Why ``action`` cannot run right now, or ``None`` when it can."""
    if action is Action.UNDO:
        if _approval_is_open(session, draft.id):
            return None
        return "no hay una aprobación abierta para deshacer"
    if comment.status is not CommentStatus.DRAFTED:
        # Re-verifying at execution time: the state may have changed since
        # the email was sent (§11.5, plan §10.3).
        return "el comentario ya no está en estado borrador"
    if action is Action.PUBLISH and _approval_is_open(session, draft.id):
        return "ya hay una aprobación abierta para este borrador"
    return None


def _approval_is_open(session: Session, draft_id: int) -> bool:
    """True when the latest publish decision has not been undone."""
    latest = session.scalar(
        select(Decision)
        .where(
            Decision.draft_id == draft_id,
            Decision.action.in_([Action.PUBLISH, Action.UNDO]),
        )
        .order_by(Decision.id.desc())
        .limit(1)
    )
    return latest is not None and latest.action is Action.PUBLISH


def _mint_undo(
    session: Session, *, draft: Draft, settings: Settings, now: datetime
) -> str:
    """Sign the undo link the publish result page offers (plan §10.3).

    Only the hash reaches the database: the usable link exists solely in the
    redirect the human just asked for.
    """
    ttl = timedelta(minutes=settings.undo_window_minutes)
    raw = tokens.sign_action(
        draft_id=draft.id,
        action=Action.UNDO,
        channel_id=draft.channel_id,
        secret=settings.hmac_secret,
        now=now,
        ttl=ttl,
    )
    session.add(
        ApprovalToken(
            draft_id=draft.id,
            channel_id=draft.channel_id,
            action=Action.UNDO,
            token_hash=tokens.hash_token(raw),
            expires_at=now + ttl,
            created_at=now,
        )
    )
    return raw
