"""The settings the config page sets (config.PAGE_SETTINGS), as its pages show and read them.

Each setting has a label, a kind of field, what the page says when a value is refused (its
placeholders filled where shown: filled(), field_text()), and three conversions that agree
with each other:
    shown(cfg, key)      the value a Config holds, as stored in the database (JSON)
    as_text(field, v)    that value as the form shows it
    parse(field, text)   what was typed, as it would be stored (FieldProblem if it cannot be)
so that parse(as_text(shown(...))) gives the same value back: a setting the admin did not
touch is never seen as changed. check() then validates a value as config.py does (with the
page's own message), and whole() the complete configuration it would give.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ciscoprc import config as config_mod
from ciscoprc.config import Config, ConfigError
from ciscoprc.cucm.names import MAX_NAME
from ciscoprc.plural import plural

TEXT_MAX = 255
LIMITS = {"max_name": MAX_NAME, "min_live": config_mod.MIN_LIVE_VIEW_SECONDS,
          "max_live": config_mod.MAX_LIVE_VIEW_SECONDS}  # the placeholders of the fields' texts


def refused(count: int) -> str:
    """What a page says when `count` values are refused."""
    return plural("{count} value to correct (marked under the fields).",
                  "{count} values to correct (marked under the fields).", count).format(count=count)


class FieldProblem(Exception):
    """A value typed on a page cannot be used: `message` says why."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key
        self.message = message


@dataclass(frozen=True)
class Field:
    key: str  # "section.name", as config.PAGE_SETTINGS
    label: str
    kind: str  # "text" or "int"
    note: str  # under the field: what it is ({max_name}...: LIMITS)
    error: str  # when a value is refused (as the note)
    required: bool = False
    size: int = 40
    placeholder: str = ""

    @property
    def name(self) -> str:
        """The form field's name ("phones.control_user" -> "phones-control-user")."""
        return self.key.replace(".", "-").replace("_", "-")


FIELDS: dict[str, Field] = {f.key: f for f in (
    Field("phones.control_user", "Remote Control Account", "text",
          "The CUCM account (an application user or an end user, with no roles) whose Controlled Devices are the "
          "phones Cisco PRC may show and control (see the documentation, “CUCM setup”). The phones receive its "
          "password in clear: never an administrator's account, nor the CUCM account set on Cisco Apps Administration. "
          "Empty: remote control is off.",
          "Type the user ID of a CUCM user ({max_name} characters at most, without quotation marks, backslashes, “:” "
          "or control characters), or nothing.",
          size=30, placeholder="cisco-prc-remote"),
    Field("phones.live_view_seconds", "Live View Refresh (seconds)", "int",
          "How often the live view reads a phone's screen again ({min_live} to {max_live}). An older phone takes a "
          "few seconds per screenshot: it is never asked for the next one before it has sent the last.",
          "A number of seconds from {min_live} to {max_live}.", size=6),
)}
assert set(FIELDS) == set(config_mod.PAGE_SETTINGS), "every page setting has a field"


def field_text(message: str) -> str:
    """One of a field's texts (its note or error), LIMITS filled in."""
    return message.format(**LIMITS) if message else message


def filled(field: Field) -> Field:
    """`field` as a page shows it: its texts with LIMITS filled in."""
    return dataclasses.replace(field, note=field_text(field.note), error=field_text(field.error))


def shown(cfg: Config, key: str) -> Any:
    """The value `cfg` holds for this setting, as the database would keep it."""
    section, name = key.split(".", 1)
    return getattr(getattr(cfg, section), name)


def as_text(field: Field, value: Any) -> str:
    """A stored value as its form field shows it."""
    return "" if value is None else str(value)


def parse(field: Field, text: str) -> Any:
    """What was typed in a field, as it would be stored. FieldProblem if it cannot be."""
    value = _clean(text)
    if len(value) > TEXT_MAX:
        raise FieldProblem(field.key, "{max} characters at most.".format(max=TEXT_MAX))
    if field.kind == "int":
        if not re.fullmatch(r"[0-9]{1,8}", value):
            raise FieldProblem(field.key, field_text(field.error))
        return int(value)
    return value


def parse_lenient(field: Field, text: str) -> Any:
    """What was typed in a refused field, to show it again as typed (not stored)."""
    return _clean(text)[:TEXT_MAX]


def _clean(text: str) -> str:
    """One value as typed: no control characters, white space at its ends dropped."""
    return "".join(c for c in text if ord(c) >= 32 and ord(c) != 127).strip()


def check(field: Field, value: Any, path: Path) -> None:
    """Validate one value as config.py does, with the page's own message (FieldProblem)."""
    if field.required and value in ("", None):
        raise FieldProblem(field.key, field_text(field.error))
    try:
        config_mod.parse({}, path, {field.key: value})
    except ConfigError:
        raise FieldProblem(field.key, field_text(field.error)) from None


def problems(values: Mapping[str, Any], path: Path) -> dict[str, str]:
    """{key: the page's message} for the values that cannot be used, each checked on its own."""
    out = {}
    for key, value in values.items():
        try:
            check(FIELDS[key], value, path)
        except FieldProblem as problem:
            out[key] = problem.message
    return out


def whole(path: Path, overrides: Mapping[str, Any]) -> Config:
    """The configuration the file and these settings give, validated as at start (ConfigError)."""
    return config_mod.load(path, {k: v for k, v in overrides.items() if v is not None})


def digest(settings: Mapping[str, Any], keys: Iterable[str], extra: object = None) -> str:
    """A short digest of the settings a page shows (and of `extra`, e.g. when the password
    was set): a page saved over settings changed since it was shown is refused."""
    shown_now = {k: settings.get(k) for k in sorted(keys)}
    text = json.dumps([shown_now, extra], sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:20]
