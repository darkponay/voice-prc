"""The phones PRC can show and control, and the remote control account, as PRC sees them.

The phones, their lines, where they are registered and who controls them come from Voice Apps, which reads CUCM once for
every application of the host: cucm/common.py.

What the account itself is, is asked of CUCM (AXL) only at three moments: when somebody saves or tests it, when a phone
refused it, and, while CUCM says that it cannot be used, until it can. The answer is an Account. A phone obeys PRC's
requests only when CUCM tells it that this account controls it (the phone checks the account's user ID and password with
CUCM's Authentication URL, which also checks the association). PRC sends nothing to a phone that is not one of its
Controlled Devices (see remote.py): a refusal could only count as a failed logon.

Desk phones only: their names start with "SEP". Jabber (CSF, BOT, TCT, TAB), CTI ports and the other devices have no
screen to read nor keys to press over HTTP, and a Jabber client's address is somebody's computer, which must never be
sent the account's password.

The only text put into SQL is the remote control account's user ID, lower-cased and quoted by names.sql_names(), which
refuses quotes and control characters. Every query is paged (sql_all) and ordered by a unique key.

Device names are compared in upper case (CUCM device names are case-insensitive): Phone.key.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from voiceprc.cucm.names import APPLICATION, END, sql_names

if TYPE_CHECKING:
    from voiceprc.cucm.axl import AxlClient

DESK_PHONE = "SEP"  # how a desk phone's device name starts

# The remote control account, by its kind ({names}: its user ID, quoted by sql_names()).
# "{paging}" becomes "SKIP n FIRST m" (see AxlClient.sql_all); ORDER BY keeps pages stable.
ACCOUNT_APP_SQL = """
SELECT {paging} au.pkid AS pk, au.name AS userid
FROM applicationuser au
WHERE LOWER(au.name) IN ({names})
ORDER BY au.pkid
"""
ACCOUNT_END_SQL = """
SELECT {paging} eu.pkid AS pk, eu.userid AS userid, eu.status AS status
FROM enduser eu
WHERE LOWER(eu.userid) IN ({names})
ORDER BY eu.pkid
"""

# Its Controlled Devices that are desk phones: an application user's (Application User Configuration > Device
# Information), or an end user's. The same conditions as Voice Apps' lists, so that both say the same:
# - tkuserassociation 1 = "Controlled Device";
# - tkclass 1 = phone; tkmodel 72 = CTI Port, 645 = Universal Device Template (not real phones).
CONTROLLED_APP_SQL = """
SELECT {paging} m.pkid AS mapid, d.name AS devicename
FROM applicationuserdevicemap m
INNER JOIN applicationuser au ON au.pkid = m.fkapplicationuser
INNER JOIN device d ON d.pkid = m.fkdevice
WHERE LOWER(au.name) IN ({names}) AND m.tkuserassociation = 1 AND d.tkclass = 1 AND d.tkmodel NOT IN (72, 645)
      AND UPPER(d.name) LIKE 'SEP%'
ORDER BY m.pkid
"""
CONTROLLED_END_SQL = """
SELECT {paging} m.pkid AS mapid, d.name AS devicename
FROM enduserdevicemap m
INNER JOIN enduser eu ON eu.pkid = m.fkenduser
INNER JOIN device d ON d.pkid = m.fkdevice
WHERE LOWER(eu.userid) IN ({names}) AND m.tkuserassociation = 1 AND d.tkclass = 1 AND d.tkmodel NOT IN (72, 645)
      AND UPPER(d.name) LIKE 'SEP%'
ORDER BY m.pkid
"""

# The access control groups it belongs to: the remote control account needs none (its password
# goes to the phones in clear), so the settings page warns about each.
GROUPS_APP_SQL = """
SELECT {paging} m.pkid AS mapid, g.name AS groupname
FROM applicationuserdirgroupmap m
INNER JOIN applicationuser au ON au.pkid = m.fkapplicationuser
INNER JOIN dirgroup g ON g.pkid = m.fkdirgroup
WHERE LOWER(au.name) IN ({names})
ORDER BY m.pkid
"""
GROUPS_END_SQL = """
SELECT {paging} m.pkid AS mapid, g.name AS groupname
FROM enduserdirgroupmap m
INNER JOIN enduser eu ON eu.pkid = m.fkenduser
INNER JOIN dirgroup g ON g.pkid = m.fkdirgroup
WHERE LOWER(eu.userid) IN ({names})
ORDER BY m.pkid
"""

# What the account is, as the pages and the log say it: APPLICATION, END (it may be used), or:
NO_ACCOUNT = "none"  # phones.control_user is empty: remote control is off
MISSING = "missing"  # no such CUCM user
BOTH = "both"  # an application user and an end user of the same ID: left out
INACTIVE = "inactive"  # an end user that is not active (an LDAP user gone from the directory)
NOT_LISTED = "not listed"  # Voice Apps' lists do not name it: it controls no phone, or it does not exist
KINDS = {APPLICATION: "an application user", END: "an end user"}


@dataclass(frozen=True)
class Line:
    index: int  # the line's button, 1 for the first line
    dn: str
    partition: str = ""
    label: str = ""  # the line's Line Text Label in CUCM, "" when none

    @property
    def shown(self) -> str:
        """The line as the pages show it: its label and number, or the number alone."""
        return f"{self.label} ({self.dn})" if self.label and self.label != self.dn else self.dn


@dataclass(frozen=True)
class Phone:
    name: str  # CUCM's spelling, e.g. SEP0011223344AA
    description: str = ""
    model: str = ""  # e.g. "Cisco 8845"
    pool: str = ""  # the device pool
    owner: str = ""  # the Owner User ID, "" when none
    lines: tuple[Line, ...] = ()

    @property
    def key(self) -> str:
        return self.name.upper()

    @property
    def numbers(self) -> str:
        """The phone's directory numbers, as the list shows them."""
        return ", ".join(line.dn for line in self.lines)


@dataclass(frozen=True)
class Registration:
    """Where a phone is registered, as CUCM last said."""

    status: str  # Registered, PartiallyRegistered, UnRegistered, Rejected, Unknown; "": CUCM knows of no registration
    ips: tuple[str, ...] = ()
    node: str = ""  # the CUCM server

    @property
    def registered(self) -> bool:
        """A PartiallyRegistered phone (some lines failed, e.g. more numbers than buttons) still works."""
        return self.status in ("Registered", "PartiallyRegistered")


@dataclass(frozen=True)
class Account:
    """The remote control account, as CUCM itself said when PRC asked."""

    user: str
    publisher: str  # the CUCM that was asked
    kind: str
    controlled: frozenset[str] = frozenset()  # the Phone.key of its Controlled Devices
    read_at: float = field(default_factory=time.monotonic)  # when CUCM had answered

    @property
    def usable(self) -> bool:
        return self.kind in (APPLICATION, END)

    def controls(self, name: str) -> bool:
        return self.usable and name.upper() in self.controlled


@dataclass(frozen=True)
class Inventory:
    phones: dict[str, Phone] = field(default_factory=dict)  # by Phone.key
    account: str = ""  # phones.control_user as configured ("" = remote control off)
    kind: str = NO_ACCOUNT  # APPLICATION, END, or NO_ACCOUNT, MISSING, BOTH, INACTIVE, NOT_LISTED
    controlled: frozenset[str] = frozenset()  # the Phone.key of the account's Controlled Devices

    def get(self, name: str) -> Phone | None:
        return self.phones.get(name.upper())

    def controls(self, name: str) -> bool:
        """Does the remote control account control this phone in CUCM?"""
        return self.kind in (APPLICATION, END) and name.upper() in self.controlled

    @property
    def controlled_phones(self) -> int:
        """How many of the listed phones the account controls."""
        return sum(1 for key in self.phones if key in self.controlled)


def is_desk_phone(name: str) -> bool:
    return name.upper().startswith(DESK_PHONE)


def _text(value: str | None) -> str:
    return (value or "").strip()


async def account_kind(axl: AxlClient, user: str) -> str:
    """What the remote control account is in CUCM: APPLICATION, END, MISSING, BOTH or INACTIVE."""
    if not user:
        return NO_ACCOUNT
    names = sql_names([user])
    apps = await axl.sql_all(ACCOUNT_APP_SQL.replace("{names}", names))
    ends = await axl.sql_all(ACCOUNT_END_SQL.replace("{names}", names))
    if apps and ends:
        return BOTH
    if apps:
        return APPLICATION
    if ends:
        return END if any(_text(row.get("status")) in ("1", "") for row in ends) else INACTIVE
    return MISSING


async def read_account(axl: AxlClient, user: str, publisher: str) -> Account:
    """What the account is now, and which desk phones it controls (none when it cannot be used). No password of the
    account is sent."""
    kind = await account_kind(axl, user)
    controlled: frozenset[str] = frozenset()
    if kind in (APPLICATION, END):
        query = CONTROLLED_APP_SQL if kind == APPLICATION else CONTROLLED_END_SQL
        rows = await axl.sql_all(query.replace("{names}", sql_names([user])))
        controlled = frozenset(name.upper() for name in (_text(row.get("devicename")) for row in rows)
                               if is_desk_phone(name))
    return Account(user, publisher, kind, controlled)


async def account_groups(axl: AxlClient, user: str, kind: str) -> list[str]:
    """The access control groups of the account (none for an account that is not usable)."""
    if kind not in (APPLICATION, END):
        return []
    query = GROUPS_APP_SQL if kind == APPLICATION else GROUPS_END_SQL
    rows = await axl.sql_all(query.replace("{names}", sql_names([user])))
    return sorted({_text(row.get("groupname")) for row in rows if _text(row.get("groupname"))}, key=str.casefold)


def account_problem(found: Inventory | Account) -> str | None:
    """Why the remote control account controls no phone at all (the pages' text), or None."""
    user = found.account if isinstance(found, Inventory) else found.user
    if found.kind == NO_ACCOUNT:
        return ("No remote control account is set: set one on System > Remote Control Settings (see the "
                "documentation, “CUCM setup”).")
    if found.kind == MISSING:
        return f"The remote control account {user} is not a CUCM user: create it, or correct it on System > Remote " \
               "Control Settings."
    if found.kind == BOTH:
        return f"{user} is both an application user and an end user in CUCM: PRC does not know which one the " \
               "phones would check. Use an account of one kind only."
    if found.kind == INACTIVE:
        return f"The remote control account {user} is an inactive end user in CUCM (gone from LDAP?)."
    if found.kind == NOT_LISTED:
        return f"The remote control account {user} controls no phone in CUCM, or is not a CUCM user: add the phones to " \
               "its Controlled Devices (see the documentation, “CUCM setup”). “Test Account”, on System > Remote " \
               "Control Settings, says which."
    if not found.controlled:
        return f"The remote control account {user} controls no phone in CUCM: add the phones to its Controlled " \
               "Devices (see the documentation, “CUCM setup”)."
    return None
