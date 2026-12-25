"""CUCM's names: the two kinds of users, and what a user ID and a password may hold.

The only text Cisco PRC puts into SQL is the remote control account's user ID: lower-cased and
quoted by sql_names(), which refuses quotes and control characters.
"""

from __future__ import annotations

from collections.abc import Iterable

APPLICATION = "application"
END = "end"

MAX_NAME = 128  # CUCM's limit for user IDs
MAX_FIELD = 256  # longer than any CUCM user ID or password: refused before anything is sent


def name_problem(value: str) -> str | None:
    """Why a user ID cannot be used in the configuration, or None."""
    if not value:
        return "empty"
    if len(value) > MAX_NAME:
        return f"longer than {MAX_NAME} characters"
    if any(c in "'\"\\" or ord(c) < 32 or ord(c) == 127 for c in value):
        return "quotes, backslashes and control characters are not allowed"
    return None


def sql_names(values: Iterable[str]) -> str:
    """Lower-cased SQL string literals for an IN (...) list. The values come from
    the configuration, already checked by name_problem(); checked again here."""
    out = []
    for value in values:
        problem = name_problem(value)
        if problem is not None:
            raise ValueError(f"{value!r}: {problem}")
        out.append("'" + value.lower().replace("'", "''") + "'")
    if not out:
        raise ValueError("no names")
    return ", ".join(out)


def valid_userid(userid: str) -> bool:
    """A user ID that a password can be checked for: no "/" nor "\\", no ":" (it would split the
    Basic credentials), no control characters, not too long."""
    return (
        0 < len(userid) <= MAX_FIELD
        and not any(c in "/:\\" or ord(c) < 32 or ord(c) == 127 for c in userid)
    )


def valid_password(password: str) -> bool:
    """A password that CUCM can take: no control characters, not too long."""
    return 0 < len(password) <= MAX_FIELD and not any(ord(c) < 32 or ord(c) == 127 for c in password)
