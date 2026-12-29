"""Remote control: a phone's screen and its keys, for the config page's Remote Control page.

Who may control which phone:
- PRC's admins (the config page's login), every phone; each key they press and each
  number they dial is logged with their user ID;
- a phone is sent a request only if it is a desk phone of CUCM (cucm/phones.py), one of the
  remote control account's Controlled Devices, and registered with an IP address: CUCM said
  so 15 minutes ago at most (cucm/common.py). Its address comes only from CUCM. All this is
  looked at again when the request's turn has come (may_send): it may have waited, and the
  account, the CUCM or the phone may be another one since.

The remote control account's password (the phones check it with CUCM) counts toward the
account's lockout each time CUCM refuses it. CUCM locks an account after 5 failed logons in 30
minutes, for 30 minutes, with its Default Credential Policy, and after 3 in 15 minutes, until an
administrator unlocks it, with its Enhanced Security Credential Policy. PRC causes at most
LIMIT (2) of them in a streak, a margin under both (refusals add up until QUIET_SECONDS pass
without one), whatever sends the password: the phones, or "Test Account" on System > Remote
Control Settings, or "voice-prc screenshot". One count per account (FailureBook), kept in the
database: neither a restart nor a new password resets it (only CUCM accepting the account, or the
end of the streak), and the service and the command line read each other's refusals (at most
SYNC_SECONDS late; a request still on its way is in no count, so the command, run while the
service sends a password that has just changed, can add one refusal to the two):
- while the count is LIMIT, nothing is sent, neither to a phone nor to CUCM's authentication
  service, until the streak ends;
- requests to the phones go one at a time until a phone has accepted the account (at the
  start, and after any refusal), then MAX_PARALLEL (2) at most, never more than the count
  leaves room for (a test of the account takes a turn too);
- a phone that refuses the account pauses every phone for AUTH_RETRY_SECONDS (35 minutes,
  longer than CUCM's 30-minute lockout), then one request tries again, as soap.AuthGuard does
  for PRC's own account. Unless CUCM, read again at once (AXL, no password sent), says the
  account no longer controls that phone: then only that phone is refused (still_controls).
A phone accepting the account ends the streak.

Each phone gets one screenshot at a time and one key at a time (a phone's web server is slow:
an older one takes a few seconds per screenshot); a screenshot taken less than REUSE_SECONDS
ago is shared (two admins watching the same phone cost it one), unless a key was sent since.
A request waits at most WAIT_SECONDS for its turn; after that it is refused with nothing sent
(so a key is never sent long after its page gave up).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from voiceprc.cucm.soap import AUTH_RETRY_SECONDS
from voiceprc.inuse import InUse
from voiceprc.phone import image
from voiceprc.phone.client import ItemResult, PhoneClient, PhoneError, PhoneRefused

if TYPE_CHECKING:
    from voiceprc.store import Store

log = logging.getLogger(__name__)

REUSE_SECONDS = 1.0
LIMIT = 2  # refusals of the remote control account in a streak: under CUCM's 5 failed logons (Enhanced Security: 3)
QUIET_SECONDS = 30 * 60  # a streak ends after this without a refusal (CUCM: "Reset Failed Logon Attempts Every")
MAX_PARALLEL = 2  # requests to the phones at once, once a phone accepted the account (never above LIMIT)
WAIT_SECONDS = 10.0  # a request waits at most this for its turn, then is refused with nothing sent
SETTLE_SECONDS = 0.6  # after a key, the phone redraws its screen within this (the screenshot that follows)
STILL_CONTROLS_SECONDS = 8.0  # after a refusal: how long CUCM may take to say whether the phone is still controlled
SYNC_SECONDS = 1.0  # the count is read again from the database at most this often (another process's refusals)

NOT_SET_UP = ("Remote control is not set up: no remote control account or no password (System > Remote Control "
              "Settings).")
BUSY = "The phones are busy with other requests: nothing was sent. Try again in a moment."
CHANGED = "The remote control account was changed meanwhile: nothing was sent to {phone}. Try again."
NOT_ANY_MORE = ("{phone} is no longer controlled by the remote control account, or no longer at the same address: nothing "
                "was sent to it. Try again.")
REPLACED = "The remote control account was changed while {phone} answered: try again."
NO_LONGER_CONTROLLED = ("{phone} refused the remote control account {user}: CUCM says the account no longer controls "
                        "it (its Controlled Devices). Nothing more is sent to it.")


class RemoteError(Exception):
    """A request that cannot be or was not done: `str(exc)` is what the page says."""

    def __init__(self, text: str, *, status: int = 502) -> None:
        super().__init__(text)
        self.status = status  # the HTTP status of the live view's answer


@dataclass(frozen=True)
class Screen:
    picture: image.Picture
    taken_at: str  # ISO, UTC
    ip: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class FailureBook:
    """The refusals of each remote control account, by user ID: the current streak (count, last
    refusal as time.time()), in memory and in the database (Store.record_refusal). Shared by the
    phones (Remote) and the settings page's test."""

    def __init__(self, store: Store | None = None, *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._clock = clock
        self._streaks: dict[str, tuple[int, float]] = {}
        self._synced_at = -float("inf")
        if store is not None:
            self._merge(self._read())

    def _read(self) -> dict[str, tuple[int, float]]:
        """The streaks stored in the database (by any process), less those that ended."""
        now = self._clock()
        try:
            rows = self._store.refusals(now - QUIET_SECONDS)
        except sqlite3.Error as exc:
            log.warning("remote control: could not read the remote control accounts' refusals: %s", exc)
            return {}
        return {key: (int(count), min(last_at, now)) for key, count, last_at in rows if count > 0}

    def _merge(self, stored: dict[str, tuple[int, float]]) -> None:
        for key, (count, last_at) in stored.items():
            mine = self._streaks.get(key)
            if mine is None or count > mine[0]:
                self._streaks[key] = (count, max(last_at, mine[1]) if mine else last_at)

    async def sync(self) -> None:
        """Read again the refusals stored by another process (the command line, the service), at
        most every SYNC_SECONDS."""
        if self._store is None or self._clock() - self._synced_at < SYNC_SECONDS:
            return
        self._synced_at = self._clock()
        self._merge(await asyncio.to_thread(self._read))

    def _streak(self, user: str) -> tuple[int, float] | None:
        entry = self._streaks.get(user.casefold())
        if entry is None or self._clock() - entry[1] >= QUIET_SECONDS:
            return None
        return entry

    def count(self, user: str) -> int:
        """Refusals in the account's current streak (0: none)."""
        entry = self._streak(user)
        return 0 if entry is None else entry[0]

    def ends_in(self, user: str) -> float:
        """Seconds before the account's streak ends (0: it has none)."""
        entry = self._streak(user)
        return 0.0 if entry is None else max(0.0, entry[1] + QUIET_SECONDS - self._clock())

    def wait(self, user: str) -> float:
        """Seconds before the account may be tried again (0: it may)."""
        entry = self._streak(user)
        if entry is None or entry[0] < LIMIT:
            return 0.0
        return max(0.0, entry[1] + QUIET_SECONDS - self._clock())

    async def refused(self, user: str) -> int:
        """CUCM refused the account (a phone, or the authentication service): the new count."""
        self._synced_at = -float("inf")
        await self.sync()
        key = user.casefold()
        now = self._clock()
        count = self.count(user) + 1
        self._streaks[key] = (count, now)
        await self._save(key, count, now)
        return count

    async def accepted(self, user: str) -> None:
        """CUCM accepted the account: its streak ends."""
        key = user.casefold()
        if self._streaks.pop(key, None) is not None:
            await self._save(key, None, None)

    async def _save(self, key: str, count: int | None, last_at: float | None) -> None:
        if self._store is None:
            return
        try:
            if count is None:
                await asyncio.to_thread(self._store.clear_refusals, key)
            else:
                await asyncio.to_thread(self._store.record_refusal, key, count, last_at)
        except sqlite3.Error as exc:
            log.warning("remote control: could not store the refusals of %s: %s", key, exc)


class Remote:
    """The phones' screens and keys, through one PhoneClient (the remote control account), which use() replaces."""

    def __init__(self, client: PhoneClient | None, *, why: str = NOT_SET_UP, book: FailureBook | None = None,
                 retry_seconds: float = AUTH_RETRY_SECONDS, wait_seconds: float = WAIT_SECONDS,
                 clock: Callable[[], float] = time.monotonic,
                 still_controls: Callable[[str], Awaitable[bool | None]] | None = None,
                 may_send: Callable[[str, str, str], bool] | None = None) -> None:
        # None: no remote control account, no password... (`why`): nothing is ever sent.
        self._phones: InUse[PhoneClient] | None = None if client is None else InUse(client)
        self.why = why
        self.book = book if book is not None else FailureBook()
        # After a phone refused the account: why (the phone's words), and until when nothing is sent.
        self.refused: str | None = None
        self._paused_until = 0.0
        self.accepted = False  # a phone accepted the account since the start or the last refusal
        # Whether the account still controls a phone that refused it (CUCM itself asked again, no
        # password sent): set by server.State. None: not asked, the refusal pauses every phone.
        self.still_controls = still_controls
        # Just before a request goes to (phone, ip, with this account): may it, still? Set by server.State.
        self.may_send = may_send
        self._retry_seconds = retry_seconds
        self._wait_seconds = wait_seconds
        self._clock = clock
        self._sending = 0  # requests that may carry the password now (phones, and this account's test)
        self._changed_event = asyncio.Event()  # set (and replaced) when a turn ends
        # One more at each refusal and at each new account: an answer to a request sent before it decides nothing.
        self._epoch = 0
        self._shot_locks: dict[str, asyncio.Lock] = {}
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._key_gen: dict[str, int] = {}  # by phone: one more around each key (a screenshot then is not kept)
        self._shots: dict[str, tuple[float, int, Screen]] = {}

    @property
    def client(self) -> PhoneClient | None:
        return None if self._phones is None else self._phones.thing

    @property
    def user(self) -> str:
        return "" if self._phones is None else self._phones.thing.user

    async def use(self, client: PhoneClient | None, why: str = NOT_SET_UP) -> None:
        """Another account, or another password (saved on System > Remote Control Settings), at once. The pause was
        the old one's; the refusals already counted stay (self.book, by account). A request in progress ends with the
        old client, which is closed after the last one."""
        old, self._phones = self._phones, None if client is None else InUse(client)
        self.why = why
        self.refused = None
        self._paused_until = 0.0
        self.accepted = False
        self._epoch += 1
        self._changed()
        if old is not None:
            await old.retire()

    def lift_pause(self) -> None:
        """CUCM accepted the account after a phone refused it: the next request tries again, one at a time."""
        if self.refused is not None:
            log.warning("remote control: CUCM accepts the account %s again", self.user)
            self.refused = None
            self._paused_until = 0.0
            self._changed()

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    # ----- the account's budget --------------------------------------------------------------

    def retry_in(self) -> float | None:
        """While nothing may be sent to the phones: the seconds left. None otherwise."""
        left = max(self._paused_until - self._clock(), self.book.wait(self.user) if self.user else 0.0)
        return left if left > 0 else None

    def paused_text(self, left: float) -> str:
        minutes = max(1, round(left / 60))
        if self.refused is not None and self._paused_until > self._clock():
            return (f"A phone refused the remote control account {self.user} ({self.refused}): its password is no "
                    "longer the one CUCM has, or the account is locked. PRC sends nothing to the phones for "
                    f"{minutes} more minute(s), so that CUCM does not lock it. If the password changed in CUCM, save "
                    "the new one on System > Remote Control Settings: PRC uses it at once.")
        return (f"CUCM refused the remote control account {self.user} {self.book.count(self.user)} times in a row "
                "(by the phones, or “Test Account” on System > Remote Control Settings): PRC sends nothing with "
                f"it for {minutes} more minute(s), so that CUCM does not lock it.")

    def _slots(self) -> int:
        """How many requests to the phones may carry the password at once now."""
        count = self.book.count(self.user)
        if count >= LIMIT:
            return 0
        if count or not self.accepted:
            return 1
        return min(MAX_PARALLEL, LIMIT - count)

    def _changed(self) -> None:
        self._changed_event.set()
        self._changed_event = asyncio.Event()

    async def _take(self, deadline: float, *, test: bool = False) -> int:
        """Wait for a turn to send (at most until `deadline`, loop time); returns the epoch. A
        test of the account ignores the phones' pause (it is how a new password gets in), never
        the count."""
        loop = asyncio.get_running_loop()
        while True:
            await self.book.sync()
            if test:
                count = self.book.count(self.user)
                if count >= LIMIT:
                    raise RemoteError(self.paused_text(self.book.wait(self.user)), status=503)
                free = self._sending + count < LIMIT
            else:
                left = self.retry_in()
                if left:
                    raise RemoteError(self.paused_text(left), status=503)
                free = self._sending < self._slots()
            if free:
                self._sending += 1
                return self._epoch
            changed = self._changed_event
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RemoteError(BUSY, status=503)
            try:
                await asyncio.wait_for(changed.wait(), remaining)
            except TimeoutError:
                raise RemoteError(BUSY, status=503) from None

    def _done(self) -> None:
        self._sending -= 1
        self._changed()

    @asynccontextmanager
    async def test_turn(self, user: str) -> AsyncIterator[None]:
        """For the settings page's test of `user`: when it is this Remote's account, the test takes
        one of its turns (CUCM may refuse it as it refuses a phone). Another account has no phone
        traffic: nothing to wait for."""
        if not self.user or user.casefold() != self.user.casefold():
            yield
            return
        await self._take(asyncio.get_running_loop().time() + self._wait_seconds, test=True)
        try:
            yield
        finally:
            self._done()

    async def _guarded(self, phone: str, ip: str, work, deadline: float, user: str):
        """Run one request to a phone, work(client), in its turn (the account's count, its pause). `user`: the
        account when the request was made. Another one since then may not control this phone, which would refuse it:
        nothing is sent. The same one with a new password goes on, if the phone may still have it (may_send)."""
        epoch = await self._take(deadline)
        phones = self._phones  # nothing is awaited from here until the request goes
        if phones is None or phones.thing.user.casefold() != user.casefold():
            self._done()
            raise RemoteError(self.why if phones is None else CHANGED.format(phone=phone), status=503)
        if self.may_send is not None and not self.may_send(phone, ip, user):
            self._done()
            raise RemoteError(NOT_ANY_MORE.format(phone=phone), status=409)
        try:
            async with phones.use() as client:
                result = await work(client)
        except PhoneRefused as exc:
            await self._phone_refused(phone, exc, epoch, phones)  # releases the turn, raises RemoteError
            raise  # not reached
        except PhoneError as exc:
            self._done()
            raise RemoteError(f"{phone}: {exc}.") from None
        except BaseException:
            self._done()
            raise
        try:
            await self._phone_accepted(epoch)
        finally:
            self._done()
        return result

    async def _phone_accepted(self, epoch: int) -> None:
        if epoch != self._epoch:  # sent before a refusal: it says nothing about the password now
            return
        if self.refused is not None:
            log.warning("remote control: the phones accept the account %s again", self.user)
            self.refused = None
            self._paused_until = 0.0
        self.accepted = True
        await self.book.accepted(self.user)

    async def _phone_refused(self, phone: str, exc: PhoneRefused, epoch: int, phones: InUse[PhoneClient]) -> None:
        """A phone refused the account: count it, then pause every phone, unless CUCM says the
        account no longer controls that phone, or the account (or its password) was replaced
        meanwhile. Keeps the request's turn until decided. Raises."""
        user = phones.thing.user
        try:
            if phones is self._phones:
                if epoch == self._epoch:
                    self._epoch += 1
                self.accepted = False
            count = await self.book.refused(user)
            controlled = None
            if phones is self._phones and self.still_controls is not None:
                try:
                    controlled = await asyncio.wait_for(self.still_controls(phone), STILL_CONTROLS_SECONDS)
                except Exception as error:  # noqa: BLE001 - then the refusal pauses every phone
                    log.warning("remote control: could not read again whether %s controls %s: %s", user,
                                phone, error)
            if phones is not self._phones:
                log.warning("remote control: %s refused the account %s with the password used until now (refusal %d "
                            "of %d in a row)", phone, user, count, LIMIT)
                raise RemoteError(REPLACED.format(phone=phone), status=503)
            if controlled is False:
                log.warning("remote control: %s refused the account %s, which no longer controls it in CUCM "
                            "(refusal %d of %d in a row)", phone, user, count, LIMIT)
                raise RemoteError(NO_LONGER_CONTROLLED.format(phone=phone, user=user), status=409)
            if self.refused is None:
                log.error("remote control: %s refused the account %s (%s): nothing is sent to the phones for "
                          "%d minutes (refusal %d of %d in a row)", phone, user, exc,
                          self._retry_seconds // 60, count, LIMIT)
            self.refused = str(exc)
            self._paused_until = self._clock() + self._retry_seconds
            raise RemoteError(self.paused_text(self._retry_seconds), status=503) from None
        finally:
            self._done()

    # ----- screens and keys --------------------------------------------------------------------

    @staticmethod
    async def _lock(lock: asyncio.Lock, deadline: float) -> None:
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        try:
            await asyncio.wait_for(lock.acquire(), remaining)
        except TimeoutError:
            raise RemoteError(BUSY, status=503) from None

    async def screenshot(self, phone: str, ip: str) -> Screen:
        """The phone's screen now (or less than REUSE_SECONDS ago, no key since), as a PNG."""
        if self.client is None:
            raise RemoteError(self.why, status=503)
        user = self.user
        key = phone.upper()
        deadline = asyncio.get_running_loop().time() + self._wait_seconds
        lock = self._shot_locks.setdefault(key, asyncio.Lock())
        await self._lock(lock, deadline)
        try:
            gen = self._key_gen.get(key, 0)
            kept = self._shots.get(key)
            if kept is not None and self._clock() - kept[0] < REUSE_SECONDS and kept[1] == gen and kept[2].ip == ip:
                return kept[2]

            async def take(client: PhoneClient):
                data, _kind = await client.screenshot(ip)
                try:
                    return await asyncio.to_thread(image.to_png, data)
                except image.ImageError as exc:
                    raise RemoteError(f"{phone}: {exc}.") from None

            picture = await self._guarded(phone, ip, take, deadline, user)
            screen = Screen(picture, _now(), ip)
            if self._key_gen.get(key, 0) == gen:  # no key meanwhile: the screen is current
                self._shots[key] = (self._clock(), gen, screen)
            return screen
        finally:
            lock.release()

    async def execute(self, phone: str, ip: str, uris: list[str], *, who: str) -> list[ItemResult]:
        """Send these URIs (phone/keys.py: keys, a number to dial) to the phone, logged with `who`.
        Refused with nothing sent if its turn does not come within WAIT_SECONDS."""
        if self.client is None:
            raise RemoteError(self.why, status=503)
        user = self.user
        key = phone.upper()
        sent = ", ".join(uris)
        deadline = asyncio.get_running_loop().time() + self._wait_seconds
        lock = self._key_locks.setdefault(key, asyncio.Lock())
        try:
            await self._lock(lock, deadline)
        except RemoteError as exc:
            log.warning("remote control: %s sent %s to %s: not done: %s", who, sent, phone, exc)
            raise
        try:
            self._key_gen[key] = self._key_gen.get(key, 0) + 1
            self._shots.pop(key, None)
            try:
                results = await self._guarded(phone, ip, lambda client: client.execute(ip, uris), deadline, user)
            except RemoteError as exc:
                log.warning("remote control: %s sent %s to %s: not done: %s", who, sent, phone, exc)
                raise
            finally:
                self._key_gen[key] += 1  # a screenshot that overlapped the key is not kept
                self._shots.pop(key, None)
            log.info("remote control: %s sent %s to %s (%s): %s", who, sent, phone, ip,
                     ", ".join(f"{r.uri or '?'} {'done' if r.done else f'status {r.status} {r.data}'}"
                               for r in results))
            return results
        finally:
            lock.release()


def not_done(results: list[ItemResult]) -> str | None:
    """What the phone said for the URIs it did not do (the page's text), None when it did them all."""
    failed = [r for r in results if not r.done]
    if not failed:
        return None
    return "; ".join(f"{r.uri or 'the request'}: {r.data or f'status {r.status}'}" for r in failed)
