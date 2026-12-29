"""CUCM's phones as Voice Apps reads them, once for every application of the host (voiceapps_client.phones), and what PRC
makes of them: the desk phones, which ones the remote control account controls, and where each one is registered.

Rules of PRC's own, because it sends the remote control account's password, in clear, to the address of a phone:
- **the CUCM they are about** must be the one of PRC's settings (about()): after a change of CUCM on Voice Apps
  Administration, the settings and the lists do not arrive together, and an address of the other CUCM may be anybody's
  here. It is compared each time, never remembered;
- **an address** counts for ADDRESS_MAX_AGE after CUCM was asked, though the library goes on with it for an hour;
- **what CUCM itself said of the account** (phones.Account) counts more than lists that were asked for before it: else a
  phone that has just refused the account would get its password again, until the next reading.

Nothing is kept on disk: without Voice Apps nobody can log in to PRC anyway, and Voice Apps gives its last lists at once.
"""

from __future__ import annotations

import time
from collections.abc import Iterable

from voiceapps_client import VoiceApps
from voiceapps_client import phones as library

from voiceprc.cucm.names import APPLICATION, END
from voiceprc.cucm.phones import (
    BOTH,
    INACTIVE,
    NO_ACCOUNT,
    NOT_LISTED,
    Account,
    Inventory,
    Line,
    Phone,
    Registration,
    is_desk_phone,
)

# "users", "app_users": the Controlled Devices of both kinds of users. "people": the active end users; an account that is
# not one of them any more, or that is an application user too, must not be used.
LISTS = ("phones", "lines", "users", "app_users", "people")
ADDRESS_MAX_AGE = 15 * 60  # seconds: an older address is not used, the phone may have moved since
NAMES_PER_QUESTION = 1000  # what one question of Voice Apps to CUCM names at most
MOST_NAMES = 3600  # what Voice Apps takes in one request
WAIT_SECONDS = 4.0  # a page waits for CUCM this long at most, then shows what is known


class CommonPhones:
    def __init__(self, apps: VoiceApps) -> None:
        self.lists = library.Phones(apps, lists=LISTS)

    def about(self, publisher: str) -> bool:
        """Is what is known here about this CUCM?"""
        return bool(publisher) and self.lists.publisher == publisher.casefold()

    # ----- the lists -----------------------------------------------------------------

    async def read(self, max_age: float, wait: float = WAIT_SECONDS) -> str:
        """The lists, read again in CUCM first when they are older than `max_age` seconds. Returns why CUCM does not give
        them now, "" when it does. Raises Unavailable or Refused (voiceapps_client): Voice Apps gives nothing."""
        await self.lists.read(max_age, wait=wait)
        return "; ".join(dict.fromkeys(self.lists.problems[name] for name in LISTS if name in self.lists.problems))

    def _asked(self) -> float | None:
        """When CUCM was asked for the oldest list (time.monotonic()); None: not all were read yet."""
        asked = [self.lists.asked_at(name) for name in LISTS]
        return None if None in asked else min(asked)

    def age(self) -> float | None:
        """How old the oldest list is, in seconds; None: not all were read yet."""
        asked = self._asked()
        return None if asked is None else time.monotonic() - asked

    def younger_than(self, account: Account) -> bool:
        """Was CUCM asked for every list after it said this?"""
        asked = self._asked()
        return asked is not None and asked > account.read_at

    def inventory(self, publisher: str, user: str, said: Account | None) -> Inventory | None:
        """The desk phones and what the account `user` controls; None: not read yet, or about another CUCM. `said`: what
        CUCM itself said of the account."""
        if not self.about(publisher) or not self.lists.ready:
            return None
        phones = {key: _phone(phone) for key, phone in self.lists.phones.items() if is_desk_phone(key)}
        kind, controlled = (said.kind, said.controlled) if said is not None else self._account(user)
        return Inventory(phones=phones, account=user, kind=kind, controlled=controlled)

    def _account(self, user: str) -> tuple[str, frozenset[str]]:
        if not user:
            return NO_ACCOUNT, frozenset()
        app, end = self.lists.of_app_user(user), self.lists.of_user(user)
        active = user.casefold() in self.lists.people
        if app:
            kind, devices = (BOTH, ()) if end or active else (APPLICATION, app)
        elif active:
            kind, devices = END, end
        else:
            kind, devices = INACTIVE if end else NOT_LISTED, ()
        return kind, frozenset(phone.name.upper() for phone in devices if is_desk_phone(phone.name))

    # ----- where the phones are ------------------------------------------------------

    async def locate(self, names: Iterable[str], max_age: float, wait: float = WAIT_SECONDS) -> str:
        """Where these phones are registered, asked of CUCM first when it is known for longer than `max_age` seconds.
        Returns the problem, as read(). Raises Unavailable or Refused. Always by their names: without them, Voice Apps
        would ask about every device of CUCM, and Jabber would use up the few questions that it may ask."""
        names, until, problems = list(names), time.monotonic() + wait, []
        for first in range(0, len(names), MOST_NAMES):
            left = max(0.0, until - time.monotonic()) if first else wait
            await self.lists.addresses(names[first:first + MOST_NAMES], max_age, wait=left)
            problems.append(self.lists.problems.get("addresses", ""))
        return "; ".join(dict.fromkeys(filter(None, problems)))

    def address_age(self, name: str) -> float | None:
        """Seconds since CUCM was asked where this phone is; None: never."""
        address = self.lists.address(name)
        return None if address is None else time.monotonic() - address.asked_at

    def registration(self, name: str, publisher: str) -> Registration | None:
        """Where this CUCM said that the phone is (status "": nowhere), if that is not too old. None: not known."""
        address, age = self.lists.address(name), self.address_age(name)
        if not self.about(publisher) or address is None or age > ADDRESS_MAX_AGE:
            return None
        return Registration(address.status, address.ips, address.node)


def _phone(phone: library.Phone) -> Phone:
    lines: dict[int, Line] = {}
    for line in phone.lines:
        if line.number:
            lines.setdefault(line.index, Line(line.index, line.number, line.partition, line.label or line.display))
    return Phone(phone.name, phone.description, phone.model, phone.pool, phone.owner,
                 tuple(lines[index] for index in sorted(lines)))
