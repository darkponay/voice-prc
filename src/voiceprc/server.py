"""The running service: data kept in memory, refreshed in the background, served over HTTP.

The phones, who controls them and where they are registered come from Voice Apps, which reads CUCM once for every
application of the host (cucm/common.py). PRC keeps the last good data if a reading fails, and asks for a younger one:
- the lists, every REST_AGE while nobody uses PRC (keep_phones), and when a page needs them younger than PAGE_AGE;
- where the phones are registered, only when a page shows it (locate), and before anything is sent to a phone.

PRC asks CUCM itself (AXL) only about the remote control account (ask_account): when it is saved or tested
(web/settings.py), after a phone refused it, and while CUCM says that it cannot be used. What CUCM says then counts more
than older lists (_build). If CUCM refuses the password of voice-apps' account, soap.AuthGuard lets one request try again
every 35 minutes, so that PRC never locks it.

voice-apps' settings (CUCM's address and certificate, the CUCM account, the time zone) are taken when they change. The last
ones are kept in the database, for a start without voice-apps.

Nothing needs a restart. When voice-apps' settings change (take_settings), a new CUCM client replaces the old one, which is
closed at the end of the reads that use it (inuse.InUse), and the phones are asked for again at once. The settings saved on
the config page (apply_settings) do the same with the client that talks to the phones (remote.Remote.use).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from typing import TYPE_CHECKING

from voiceapps_client import Refused, Settings, Unavailable, VoiceApps
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from voiceprc.config import Config
from voiceprc.config import parse as parse_settings
from voiceprc.cucm.clients import BAD_CERTIFICATE, CucmClients, CucmNotSet, Guards, connection, digest, missing
from voiceprc.cucm.common import NAMES_PER_QUESTION, WAIT_SECONDS, CommonPhones
from voiceprc.cucm.explain import explain
from voiceprc.cucm.phones import Account, Inventory, Registration, account_problem, read_account
from voiceprc.inuse import InUse
from voiceprc.phone.client import PhoneClient
from voiceprc.remote import NOT_SET_UP, FailureBook, Remote
from voiceprc.store import Store

if TYPE_CHECKING:
    from voiceprc.web.views import AdminViews

log = logging.getLogger(__name__)

APP = "voice-prc"  # its name for voice-apps: its product file, system user and service
REMOTE_PASSWORD = "remote_password"  # the secret: the remote control account's password (phones.control_user)
# How old, in seconds, what Voice Apps read in CUCM may be, before it is asked to read again.
REST_AGE = 15 * 60  # the lists, while nobody uses PRC
PAGE_AGE = 5 * 60  # the lists, when a page shows them or a request goes to a phone
NEW_AGE = 60  # the lists, for a phone that is not in them, or not controlled: Voice Apps reads them once a minute at most
ADDRESS_AGE = 60  # where a phone is registered (for the whole list: per NAMES_PER_QUESTION phones)

RETRY_SECONDS = 30  # keep_phones, after a reading that failed
ASK_AGAIN_SECONDS = 10  # the pages do not wait for CUCM again so soon after it gave nothing younger

NOT_GIVEN = ("Voice Apps does not give PRC the phones of CUCM ({reason}): on the server, Voice Apps must be at level 10 or "
             "later, and cucm_phones must be true in /etc/voice-apps.d/voice-prc.toml.")

# Why nothing is sent to the phones, whatever the phone (Remote.why).
NO_PASSWORD = ("The remote control account's password is not set (System > Remote Control Settings): the screens and "
               "keys cannot be used.")
SAME_ACCOUNT = ("The remote control account, {user}, is also the CUCM account of this server's applications (Voice Apps "
                "Administration): PRC sends nothing with it, because the phones receive its password in clear. "
                "Set an account with no roles on System > Remote Control Settings.")
UNKNOWN_ACCOUNT = ("PRC does not know the CUCM account of this server's applications (Voice Apps Administration), and cannot "
                   "tell whether the remote control account is another one: it sends nothing to the phones.")


def kept_settings(store: Store) -> Settings:
    """What voice-apps last gave; before its first answer, or not readable any more: nothing."""
    text = store.shared_settings()
    try:
        return Settings.load(text) if text else Settings()
    except (ValueError, TypeError, AttributeError) as exc:
        log.warning("voice-apps' settings kept in the database are not readable (%s): asked again", exc)
        return Settings()


def remote_account(cfg: Config, store: Store, shared: Settings) -> tuple[str, str, str]:
    """The remote control account and its password, or ("", "", why nothing may be sent to the phones)."""
    user = cfg.phones.control_user
    if not user:
        return "", "", NOT_SET_UP
    if not shared.api_user:
        return "", "", UNKNOWN_ACCOUNT
    if user.casefold() == shared.api_user.casefold():
        return "", "", SAME_ACCOUNT.format(user=user)
    password = store.secret(REMOTE_PASSWORD)
    return (user, password, "") if password else ("", "", NO_PASSWORD)


def account_off(why: str, found: Inventory | Account | None) -> str | None:
    """Why no phone at all can be controlled: `why` nothing is sent (Remote.why, "" when it may be), or what is wrong
    with the account in CUCM. None: nothing."""
    problem = account_problem(found) if found is not None else None
    if why in (NOT_SET_UP, NO_PASSWORD):  # what CUCM says of the account comes first, except for one never to be used
        return problem or why
    return why or problem


class State:
    def __init__(
        self,
        cfg: Config,
        *,
        store: Store,
        apps: VoiceApps,
        clients: Callable[..., CucmClients] = CucmClients,
        phones: Callable[[str, str], PhoneClient] = PhoneClient,
    ) -> None:
        """`clients`, `phones`: what makes the clients of CUCM and of the phones (for tests)."""
        self.cfg = cfg  # its page settings as saved now: see apply_settings
        self.store = store
        self.apps = apps
        self.shared = kept_settings(store)
        self._make_clients = clients
        self._make_phones = phones
        self._changing = asyncio.Lock()  # one change of settings at a time
        # CUCM's client; None: `cucm_missing` says why.
        self._guards = Guards()
        self.cucm, self.cucm_missing = self._new_clients()
        self._connection = connection(self.shared) if self.shared.version else None  # what it is made of
        user, password, why = remote_account(cfg, store, self.shared)
        self._remote_key = digest(user, password)
        self.remote = Remote(self._make_phones(user, password) if user else None, why=why, book=FailureBook(store),
                             still_controls=self.still_controls)
        self.common = CommonPhones(apps)  # what Voice Apps reads in CUCM
        self.inventory: Inventory | None = None  # made of it (_build); None: not read yet
        self._said: dict[str, Account] = {}  # what CUCM itself said of a remote control account, by its user ID
        self.trouble: dict[str, str] = {}  # "phones", "addresses" -> why they are not read now ("": they are)
        self._reading = asyncio.Lock()  # one reading of the lists at a time
        self._wake = asyncio.Event()  # keep_phones: the settings changed
        # By phone ("": all of them; None: the lists), when asking gave nothing younger (time.monotonic()).
        self._missed: dict[str | None, float] = {}
        self._rechecked_at = -float("inf")  # recheck_account's last question (time.monotonic())

    # ----- the settings, applied at once ----------------------------------

    def _new_clients(self) -> tuple[InUse[CucmClients] | None, str]:
        """CUCM's client with voice-apps' settings as they are now, or (None, why there is none)."""
        why = missing(self.shared)
        if not why:
            try:
                return InUse(self._make_clients(self.shared, self._guards.of(self.shared))), ""
            except (OSError, ValueError) as exc:  # ssl.SSLError is an OSError; voice-apps checked it: not expected
                why = BAD_CERTIFICATE.format(reason=exc)
        return None, why

    async def take_settings(self, settings: Settings) -> None:
        """voice-apps' settings, at the start and each time they change. It is called again after an error: the
        same settings a second time change nothing."""
        async with self._changing:
            old, self.shared = self.shared, settings
            if settings.publisher.casefold() != old.publisher.casefold():  # nothing of it is true of another CUCM
                self._said.clear()
                self.trouble.clear()
            self._missed.clear()
            self._build()
            self._wake.set()
            if connection(settings) != self._connection:
                await self._replace_clients()
            # voice-apps' account may be the remote control account now, or no longer.
            await self._replace_remote()
            await asyncio.to_thread(self.store.keep_shared_settings, settings.dump())
        log.info("voice-apps' settings: CUCM publisher %s, account %s, time zone %s", settings.publisher or "not set yet",
                 settings.api_user or "none", settings.timezone or "the server's")

    async def _replace_clients(self) -> None:
        """A new client of CUCM, in one step for all who use it; the reads in progress end with the old one."""
        old, (self.cucm, self.cucm_missing) = self.cucm, self._new_clients()
        self._connection = connection(self.shared)
        if old is not None:
            await old.retire()

    async def apply_settings(self) -> None:
        """The settings saved on the config page, at once. Raises ConfigError, StoreError or sqlite3.Error: the
        ones before then stay."""
        async with self._changing:
            fresh = parse_settings({}, self.cfg.path, await asyncio.to_thread(self.store.settings))
            self.cfg = replace(self.cfg, phones=fresh.phones, origins=fresh.origins)
            self._build()  # which phones this account controls: the page has just asked CUCM (told)
            await self._replace_remote()

    async def _replace_remote(self) -> None:
        """The phones' client, with the remote control account and its password as saved now."""
        user, password, why = await asyncio.to_thread(remote_account, self.cfg, self.store, self.shared)
        key = digest(user, password)
        if key == self._remote_key and why == self.remote.why:
            return
        await self.remote.use(self._make_phones(user, password) if user else None, why)
        self._remote_key = key
        if why:
            log.warning("remote control is off: %s", why)
        else:
            log.info("remote control: the account %s is in use", user)

    def remote_accepted(self, user: str, password: str) -> None:
        """CUCM has just accepted this account in a test (“Test Account”): if it is the one in use, its pause ends."""
        if digest(user, password) == self._remote_key:
            self.remote.lift_pause()

    @asynccontextmanager
    async def cucm_in_use(self) -> AsyncIterator[CucmClients]:
        """CUCM's client for one read, from its start to its end: it is not closed meanwhile. Raises CucmNotSet."""
        if self.cucm is None:
            raise CucmNotSet(self.cucm_missing)
        async with self.cucm.use() as cucm:
            yield cucm

    @property
    def cucm_known(self) -> bool:
        """Is there a CUCM whose phones Voice Apps may give?"""
        return bool(self.shared.publisher)

    def cucm_retry_at(self) -> float | None:
        """While PRC does not send the password of voice-apps' account, because CUCM refused it: until when
        (time.time() scale). None otherwise: the next question to CUCM tells."""
        retry_in = None if self.cucm is None else self.cucm.thing.guard.retry_in()
        return time.time() + retry_in if retry_in else None

    def explain(self, exc: Exception, doing: str) -> str:
        """What a failed read of CUCM means, for the pages (cucm/explain.py)."""
        return explain(exc, doing, host=self.shared.publisher, user=self.shared.api_user, version=self.shared.axl_version)

    # ----- the phones ------------------------------------------------------

    def _build(self) -> None:
        """The inventory, of the lists as they are now, for the account and the CUCM set now. What CUCM itself said of the
        account counts until every list was asked for after it; and until CUCM says otherwise (recheck_account) when the
        account cannot be used, which the lists do not always show."""
        user, publisher = self.cfg.phones.control_user, self.shared.publisher
        said = self._said.get(user.casefold())
        if said is not None and said.usable and self.common.about(publisher) and self.common.younger_than(said):
            del self._said[user.casefold()]
            said = None
        old, new = self.inventory, self.common.inventory(publisher, user, said)
        if new is not None and (old is None or len(old.phones) != len(new.phones)
                                or (old.account, old.kind, old.controlled) != (new.account, new.kind, new.controlled)):
            log.info("phones: %d desk phone(s) in CUCM, %d controlled by the remote control account %s (%s)",
                     len(new.phones), new.controlled_phones, new.account or "(none)", new.kind)
        self.inventory = new

    def told(self, said: Account) -> None:
        """CUCM itself has just said what this account is, and which phones it controls."""
        if said.publisher == self.shared.publisher:
            self._said[said.user.casefold()] = said
            self._build()

    async def ask_account(self) -> Account | None:
        """What CUCM says now of the remote control account (AXL, voice-apps' account: no password of the remote control
        account is sent). None: there is none, CUCM cannot be asked, or the settings changed meanwhile."""
        user, publisher = self.cfg.phones.control_user, self.shared.publisher
        if self.cucm is None or not user:
            return None
        async with self.cucm_in_use() as cucm:
            said = await read_account(cucm.axl, user, publisher)
        if (user, publisher) != (self.cfg.phones.control_user, self.shared.publisher):
            return None
        self.told(said)
        return said

    async def still_controls(self, phone: str) -> bool | None:
        """After a phone refused the remote control account: does the account still control it in CUCM? None: CUCM could
        not say."""
        said = await self.ask_account()
        return None if said is None else said.controls(phone)

    async def recheck_account(self) -> None:
        """An account that CUCM said cannot be used: is it so still? Asked once per PAGE_AGE at most, whatever CUCM
        answers."""
        said, now = self._said.get(self.cfg.phones.control_user.casefold()), time.monotonic()
        if said is None or said.usable or now - max(said.read_at, self._rechecked_at) <= PAGE_AGE:
            return
        self._rechecked_at = now
        try:
            await self.ask_account()
        except Exception as exc:  # noqa: BLE001 - what it said before counts
            log.warning("remote control: CUCM could not be asked about the account %s again: %s", said.user, exc)

    async def reload_phones(self, max_age: float) -> None:
        """The lists, no older than `max_age` seconds if CUCM answers in time. Errors keep the old ones."""
        async with self._reading:
            age, publisher = self.phones_age(), self.shared.publisher
            if not publisher or (age is not None and age <= max_age) or self._missed_lately(None):
                return
            try:
                problem = await self.common.read(max_age)
            except Unavailable as exc:
                problem = str(exc)
            except Refused as exc:
                problem = NOT_GIVEN.format(reason=exc)
            self._build()
            if publisher == self.shared.publisher:  # else it is about the CUCM before
                self._tell("phones", problem)
                age = self.phones_age()
                self._miss(None, age is None or age > max_age)

    async def locate(self, name: str = "") -> None:
        """Where this phone is registered ("": where every phone is), asked again when it is not known since a moment."""
        inventory, publisher = self.inventory, self.shared.publisher
        names = [name] if name else [phone.name for phone in inventory.phones.values()] if inventory is not None else []
        max_age = ADDRESS_AGE * math.ceil(len(names) / NAMES_PER_QUESTION)

        def old() -> bool:
            return any(age is None or age > max_age for age in map(self.common.address_age, names))

        key = name.upper()
        if not old() or self._missed_lately(key):
            return
        started = time.monotonic()
        try:
            problem = await self.common.locate(names, max_age)
        except (Unavailable, Refused) as exc:
            problem = NOT_GIVEN.format(reason=exc) if isinstance(exc, Refused) else str(exc)
        if publisher == self.shared.publisher:
            self._tell("addresses", problem)
            # CUCM may know nothing of some phones of the list: only a problem, or a wait in vain, is a miss for all.
            self._miss(key, old() if name else bool(problem) or time.monotonic() - started >= WAIT_SECONDS)

    async def refresh(self, max_age: float = PAGE_AGE) -> None:
        """Before a page shows the phones."""
        await self.recheck_account()
        await self.reload_phones(max_age)

    async def look_up_all(self) -> None:
        """Before a page shows every phone, and where each one is registered."""
        if self.inventory is None:  # no names to ask about yet
            await self.refresh()
            await self.locate()
        else:
            await asyncio.gather(self.refresh(), self.locate())

    async def look_up(self, name: str) -> None:
        """Before a page shows this phone, or something is sent to it. It may have been added to CUCM, or to the account's
        Controlled Devices, a moment ago."""
        await self.refresh()
        if self.inventory is not None and not self.inventory.controls(name):
            await self.reload_phones(NEW_AGE)
        phone = None if self.inventory is None else self.inventory.get(name)
        if phone is not None:
            await self.locate(phone.name)

    def _missed_lately(self, key: str | None) -> bool:
        return time.monotonic() - self._missed.get(key, -float("inf")) < ASK_AGAIN_SECONDS

    def _miss(self, key: str | None, missed: bool) -> None:
        if missed:
            self._missed[key] = time.monotonic()
        else:
            self._missed.pop(key, None)

    def _tell(self, what: str, problem: str) -> None:
        """Why "phones" or "addresses" cannot be read now ("": they can), for the pages. Logged when it changes."""
        def kind(text: str) -> str:  # the texts carry numbers that change at every try
            return "".join(c for c in text if not c.isdigit())

        before, self.trouble[what] = self.trouble.get(what, ""), problem
        if kind(problem) != kind(before):
            if problem:
                log.warning("%s: not read in CUCM: %s", what, problem)
            else:
                log.info("%s: read in CUCM again", what)

    def registration(self, name: str) -> Registration | None:
        """Where the phone is registered, if this CUCM said it not too long ago."""
        return self.common.registration(name, self.shared.publisher)

    def phones_age(self) -> float | None:
        """How old the phones on the pages are, in seconds; None: not read yet."""
        return None if self.inventory is None else self.common.age()

    # ----- background jobs ----------------------------------------------

    async def run(self) -> None:
        """Run the jobs until cancelled."""
        async with asyncio.TaskGroup() as group:
            group.create_task(self.apps.watch(self.take_settings, self.shared if self.shared.version else None))
            group.create_task(self.keep_phones())

    async def keep_phones(self) -> None:
        """The phones, ready for the first page that is opened: read again every REST_AGE, and at once when the settings
        changed."""
        while True:
            self._wake.clear()
            try:
                await self.refresh(REST_AGE)
            except Exception:
                log.exception("phones: reading them failed")
            age = self.phones_age()
            wait = RETRY_SECONDS if age is None or self.trouble.get("phones") else max(REST_AGE - age, RETRY_SECONDS)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)

    async def aclose(self) -> None:
        if self.cucm is not None:
            await self.cucm.thing.aclose()
        await self.remote.aclose()
        await self.apps.aclose()
        await asyncio.to_thread(self.store.close)

    def health(self) -> dict[str, object]:
        """Ready: the pages can be opened, and the phones shown."""
        answering = self.apps.answering
        retry_in = None if self.cucm is None else self.cucm.thing.guard.retry_in()
        paused = self.remote.retry_in()

        def minutes(left: float | None) -> int | None:
            return max(1, round(left / 60)) if left else None

        return {
            "ready": answering is True and self.cucm is not None and self.inventory is not None,
            "login (voice-apps)": "not asked yet" if answering is None else "answers" if answering else "does not answer",
            "CUCM": self.cucm_missing or "set up",
            "CUCM refused voice-apps' account (minutes before PRC tries again)": minutes(retry_in),
            "phones": None if self.inventory is None else len(self.inventory.phones),
            "phones controlled": None if self.inventory is None else self.inventory.controlled_phones,
            "remote control paused (CUCM refused the account, minutes left)": minutes(paused),
            "read by voice-apps": self.common.lists.health(),
            "problems": {what: problem for what, problem in self.trouble.items() if problem},
        }


def create_app(state: State, *, run_jobs: bool = True, admin: AdminViews | None = None) -> Starlette:
    """/health and, when `admin` is given, the config page (/ui/)."""
    admin_routes = admin.routes() if admin is not None else []

    async def health(request: Request) -> JSONResponse:
        info = state.health()
        return JSONResponse(info, status_code=200 if info["ready"] else 503)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        task = asyncio.create_task(state.run()) if run_jobs else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await state.aclose()

    # Starlette's own answers (404, 405, ...), and those to an error of the program: a page of the config page, with its
    # security headers.
    errors = {HTTPException: admin.http_error, Exception: admin.server_error} if admin is not None else None
    app = Starlette(routes=[*admin_routes, Route("/health", health)], lifespan=lifespan, exception_handlers=errors)
    # No "add/remove the trailing slash" redirects: behind Apache they would point
    # browsers to the backend's own address (http://voice-prc/..., Apache's name for it).
    app.router.redirect_slashes = False
    return app
