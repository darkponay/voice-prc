"""The phones Cisco PRC can show and control, as read from CUCM through AXL.

Two SQL queries, read again every PHONES_REFRESH_SECONDS (server.py, the "phones" job) and
kept in memory, so that no page waits for AXL:
- every desk phone (a device of class Phone whose name starts with "SEP"): its description,
  model, device pool, owner and lines. Jabber (CSF, BOT, TCT, TAB), CTI ports and the other
  devices have no screen to read nor keys to press over HTTP: they are left out;
- the Controlled Devices of the remote control account (phones.control_user), an application
  user or an end user: a phone obeys Cisco PRC's requests only when CUCM tells it that this
  account controls it (the phone checks the account's user ID and password with CUCM's
  Authentication URL, which also checks the association). Cisco PRC sends nothing to a phone
  that is not one of them (see remote.py): a refusal could only count as a failed logon.

The only text put into SQL is the remote control account's user ID, lower-cased and quoted
by names.sql_names(), which refuses quotes and control characters. Every query is paged
(sql_all) and ordered by a unique key.

Device names are compared in upper case (CUCM device names are case-insensitive): Phone.key.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ciscoprc.cucm.names import APPLICATION, END, sql_names

if TYPE_CHECKING:
    from ciscoprc.cucm.axl import AxlClient

PHONES_REFRESH_SECONDS = 300  # the phones and the account's Controlled Devices, read again this often
RELOAD_SECONDS = 30  # at most one read on demand this often (a phone associated a moment ago)

# One row per line appearance (or one row for a phone without lines).
# - tkclass 1 = phone; tkmodel 72 = CTI Port, 645 = Universal Device Template (not real phones);
#   desk phones only: their names start with SEP (Jabber's with CSF, BOT, TCT, TAB).
# - tkpatternusage 2 = directory number (intercom lines, 13, are left out).
# - aliases avoid Informix keywords such as "partition".
# - "{paging}" becomes "SKIP n FIRST m" (see AxlClient.sql_all); ORDER BY keeps pages stable.
PHONES_SQL = """
SELECT {paging} d.name AS devicename, d.description AS devdesc, tm.name AS modelname, dp.name AS poolname,
       eu.userid AS ownerid, dnpm.numplanindex AS lineindex, n.dnorpattern AS dnpattern, rp.name AS partname,
       dnpm.label AS linelabel, dnpm.display AS linedisplay
FROM device d
LEFT OUTER JOIN typemodel tm ON tm.enum = d.tkmodel
LEFT OUTER JOIN devicepool dp ON dp.pkid = d.fkdevicepool
LEFT OUTER JOIN enduser eu ON eu.pkid = d.fkenduser
LEFT OUTER JOIN devicenumplanmap dnpm ON dnpm.fkdevice = d.pkid
LEFT OUTER JOIN numplan n ON n.pkid = dnpm.fknumplan AND n.tkpatternusage = 2
LEFT OUTER JOIN routepartition rp ON rp.pkid = n.fkroutepartition
WHERE d.tkclass = 1 AND d.tkmodel NOT IN (72, 645) AND UPPER(d.name) LIKE 'SEP%'
ORDER BY d.name, dnpm.numplanindex
"""

# The remote control account, by its kind ({names}: its user ID, quoted by sql_names()).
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

# Its Controlled Devices that are desk phones (as PHONES_SQL: Jabber clients and CTI ports are
# left out): an application user's (Application User Configuration > Device Information), or an
# end user's (tkuserassociation 1 = "Controlled Device").
CONTROLLED_APP_SQL = """
SELECT {paging} m.pkid AS mapid, d.name AS devicename
FROM applicationuserdevicemap m
INNER JOIN applicationuser au ON au.pkid = m.fkapplicationuser
INNER JOIN device d ON d.pkid = m.fkdevice
WHERE LOWER(au.name) IN ({names}) AND d.tkclass = 1 AND d.tkmodel NOT IN (72, 645) AND UPPER(d.name) LIKE 'SEP%'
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

# What the account is, as the pages and the log say it.
NO_ACCOUNT = "none"  # phones.control_user is empty: remote control is off
MISSING = "missing"  # no such CUCM user
BOTH = "both"  # an application user and an end user of the same ID: left out
INACTIVE = "inactive"  # an end user that is not active (an LDAP user gone from the directory)
NOT_READ = "not read yet"  # the account was just changed on the settings page: CUCM is being asked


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


@dataclass
class Inventory:
    phones: dict[str, Phone] = field(default_factory=dict)  # by Phone.key
    account: str = ""  # phones.control_user as configured ("" = remote control off)
    kind: str = NO_ACCOUNT  # APPLICATION, END, or NO_ACCOUNT, MISSING, BOTH, INACTIVE, NOT_READ
    controlled: frozenset[str] = frozenset()  # the Phone.key of the account's Controlled Devices
    loaded_at: float = field(default_factory=time.monotonic)

    def get(self, name: str) -> Phone | None:
        return self.phones.get(name.upper())

    def controls(self, name: str) -> bool:
        """Does the remote control account control this phone in CUCM?"""
        return self.kind in (APPLICATION, END) and name.upper() in self.controlled

    @property
    def controlled_phones(self) -> int:
        """How many of the listed phones the account controls."""
        return sum(1 for key in self.phones if key in self.controlled)


def _text(value: str | None) -> str:
    return (value or "").strip()


def _index(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def phones_from_rows(rows: Iterable[Mapping[str, str | None]]) -> dict[str, Phone]:
    """The phones of PHONES_SQL's rows (one row per line appearance)."""
    found: dict[str, dict] = {}
    lines: dict[str, list[Line]] = defaultdict(list)
    for row in rows:
        name = _text(row.get("devicename"))
        if not name:
            continue
        key = name.upper()
        if key not in found:
            found[key] = {
                "name": name,
                "description": _text(row.get("devdesc")),
                "model": _text(row.get("modelname")),
                "pool": _text(row.get("poolname")),
                "owner": _text(row.get("ownerid")),
            }
        dn, index = _text(row.get("dnpattern")), _index(row.get("lineindex"))
        if dn and index is not None and all(line.index != index for line in lines[key]):
            lines[key].append(Line(index, dn, _text(row.get("partname")),
                                   _text(row.get("linelabel")) or _text(row.get("linedisplay"))))
    return {key: Phone(**fields, lines=tuple(sorted(lines[key], key=lambda line: line.index)))
            for key, fields in found.items()}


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


async def controlled_devices(axl: AxlClient, user: str, kind: str) -> frozenset[str]:
    """The keys of the account's Controlled Devices (none for an account that is not usable)."""
    if kind not in (APPLICATION, END):
        return frozenset()
    query = CONTROLLED_APP_SQL if kind == APPLICATION else CONTROLLED_END_SQL
    rows = await axl.sql_all(query.replace("{names}", sql_names([user])))
    return frozenset(_text(row.get("devicename")).upper() for row in rows if _text(row.get("devicename")))


async def account_groups(axl: AxlClient, user: str, kind: str) -> list[str]:
    """The access control groups of the account (none for an account that is not usable)."""
    if kind not in (APPLICATION, END):
        return []
    query = GROUPS_APP_SQL if kind == APPLICATION else GROUPS_END_SQL
    rows = await axl.sql_all(query.replace("{names}", sql_names([user])))
    return sorted({_text(row.get("groupname")) for row in rows if _text(row.get("groupname"))}, key=str.casefold)


async def load_inventory(axl: AxlClient, control_user: str) -> Inventory:
    """Read the desk phones and the remote control account's Controlled Devices. Any error fails
    the whole read (the caller keeps the last good inventory)."""
    phones = phones_from_rows(await axl.sql_all(PHONES_SQL))
    kind = await account_kind(axl, control_user)
    controlled = await controlled_devices(axl, control_user, kind)
    return Inventory(phones=phones, account=control_user, kind=kind, controlled=controlled)


def account_problem(inventory: Inventory) -> str | None:
    """Why the remote control account controls no phone at all (the pages' text), or None."""
    user = inventory.account
    if inventory.kind == NO_ACCOUNT:
        return ("No remote control account is set: set one on System > Remote Control Settings (see the "
                "documentation, “CUCM setup”).")
    if inventory.kind == NOT_READ:
        return f"Cisco PRC is reading in CUCM which phones the remote control account {user} controls: refresh the " \
               "page in a moment."
    if inventory.kind == MISSING:
        return f"The remote control account {user} is not a CUCM user: create it, or correct it on System > Remote " \
               "Control Settings."
    if inventory.kind == BOTH:
        return f"{user} is both an application user and an end user in CUCM: Cisco PRC does not know which one the " \
               "phones would check. Use an account of one kind only."
    if inventory.kind == INACTIVE:
        return f"The remote control account {user} is an inactive end user in CUCM (gone from LDAP?)."
    if not inventory.controlled:
        return f"The remote control account {user} controls no phone in CUCM: add the phones to its Controlled " \
               "Devices (see the documentation, “CUCM setup”)."
    return None
