from enum import StrEnum


class CommentStatus(StrEnum):
    NEW = "new"
    DRAFTED = "drafted"
    PUBLISHED = "published"
    REJECTED = "rejected"
    RESOLVED = "resolved"
    FAILED = "failed"
    IGNORED = "ignored"


class DraftCategory(StrEnum):
    NORMAL = "normal"
    QUESTION = "question"
    SPAM = "spam"
    EMOJI_ONLY = "emoji_only"


class DraftLength(StrEnum):
    SHORT = "short"
    MEDIUM = "medium"
    LONG = "long"


class Action(StrEnum):
    PUBLISH = "publish"
    EDIT = "edit"
    REJECT = "reject"
    RESOLVE = "resolve"
    UNDO = "undo"


class StyleProfileSource(StrEnum):
    BOOTSTRAP = "bootstrap"
    EDITS = "edits"
    MANUAL = "manual"
    REVERT = "revert"


class StyleExampleSource(StrEnum):
    HISTORY = "history"
    EDITED = "edited"
    MANUAL = "manual"
