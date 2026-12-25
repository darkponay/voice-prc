"""The running service: data kept in memory, refreshed in the background, served over HTTP.

Background jobs (the ones that read CUCM keep the last good data if a refresh fails; if CUCM
refuses the account's password, they pause and soap.AuthGuard tries one request again every
35 minutes, so the account is never locked by Cisco PRC):
- settings:      what cisco-apps shares with the applications of this host: CUCM's address and
                 certificate, the CUCM account Cisco PRC reads it with, the time zone. The last
                 ones are kept in the database, for a start without cisco-apps
- phones:        the desk phones and the remote control account's Controlled Devices, by AXL
                 (cucm/phones.py, every PHONES_REFRESH_SECONDS; sooner on demand, see
                 reload_phones)
- registrations: where each phone is registered and its IP address, by RisPort70 (one query
                 for all the phones, every REGISTRATIONS_SECONDS, once the phones are read)

Nothing needs a restart. When cisco-apps' settings change (take_settings), new CUCM clients
replace the old ones, which are closed at the end of the reads that use them (inuse.InUse), and
the two jobs that read CUCM start again at once. The settings saved on the config page
(apply_settings) do the same with the client that talks to the phones (remote.Remote.use).

Until CUCM is set up on Cisco Apps Administration, the two jobs that read it wait
(cucm.clients.CucmNotSet) and the pages say why. A job that keeps failing is logged when it starts
failing, when the failure changes, and then once an hour (LOG_REPEAT_SECONDS), never at every try.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from typing import TYPE_CHECKING

from ciscoapps_client import CiscoApps, Settings
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ciscoprc.config import Config
from ciscoprc.config import parse as parse_settings
from ciscoprc.cucm.clients import BAD_CERTIFICATE, CucmClients, CucmNotSet, Guards, connection, digest, missing
from ciscoprc.cucm.explain import explain
from ciscoprc.cucm.names import APPLICATION, END
from ciscoprc.cucm.phones import (
    NO_ACCOUNT,
    NOT_READ,
    PHONES_REFRESH_SECONDS,
    RELOAD_SECONDS,
    Inventory,
    account_kind,
    account_problem,
    controlled_devices,
    load_inventory,
)
from ciscoprc.cucm.risport import Registration
from ciscoprc.cucm.soap import AUTH_RETRY_SECONDS
from ciscoprc.inuse import InUse
from ciscoprc.phone.client import PhoneClient
from ciscoprc.remote import NOT_SET_UP, FailureBook, Remote
from ciscoprc.secrets import SecretRefused
from ciscoprc.store import Store

if TYPE_CHECKING:
    from ciscoprc.web.views import AdminViews

log = logging.getLogger(__name__)

APP = "cisco-prc"  # its name for cisco-apps: its product file, system user and service
REMOTE_PASSWORD = "remote_password"  # the secret: the remote control account's password (phones.control_user)
RETRY_SECONDS = 30
LOG_REPEAT_SECONDS = 3600  # a job failing the same way all along: logged again this often
REGISTRATIONS_SECONDS = 60  # RisPort70: 15 queries a minute for the whole cluster; Cisco PRC uses 1
# A registration older than this is not used to reach a phone (the phone may have moved since).
REGISTRATION_MAX_AGE = 15 * 60

# Why nothing is sent to the phones, whatever the phone (Remote.why).
NO_PASSWORD = ("The remote control account's password is not set (System > Remote Control Settings): the screens and "
               "keys cannot be used.")
SAME_ACCOUNT = ("The remote control account, {user}, is also the CUCM account of this server's applications (Cisco Apps "
                "Administration): Cisco PRC sends nothing with it, because the phones receive its password in clear. "
                "Set an account with no roles on System > Remote Control Settings.")


def kept_settings(store: Store) -> Settings:
    """What cisco-apps last gave; before its first answer, or not readable any more: nothing."""
    text = store.shared_settings()
    try:
        return Settings.load(text) if text else Settings()
    except (ValueError, TypeError, AttributeError) as exc:
        log.warning("cisco-apps' settings kept in the database are not readable (%s): asked again", exc)
        return Settings()


def remote_account(cfg: Config, store: Store, shared: Settings) -> tuple[str, str, str]:
    """The remote control account and its password, or ("", "", why nothing may be sent to the phones)."""
    user = cfg.phones.control_user
    if not user:
        return "", "", NOT_SET_UP
    if user.casefold() == shared.api_user.casefold():
        return "", "", SAME_ACCOUNT.format(user=user)
    password = store.secret(REMOTE_PASSWORD)
    return (user, password, "") if password else ("", "", NO_PASSWORD)


def account_off(why: str, inventory: Inventory | None) -> str | None:
    """Why no phone at all can be controlled: `why` nothing is sent (Remote.why, "" when it may be), or what is wrong
    with the account in CUCM. None: nothing."""
    problem = account_problem(inventory) if inventory is not None else None
    if why in (NOT_SET_UP, NO_PASSWORD):  # what CUCM says of the account comes first, except for one never to be used
        return problem or why
    return why or problem


class State:
    def __init__(
        self,
        cfg: Config,
        *,
        store: Store,
        apps: CiscoApps,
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
        # The jobs that read CUCM, woken when the settings change: also during a pause.
        self._wake = {"phones": asyncio.Event(), "registrations": asyncio.Event()}
        # CUCM's clients; None: `cucm_missing` says why.
        self._guards = Guards()
        self.cucm, self.cucm_missing = self._new_clients()
        self._connection = connection(self.shared) if self.shared.version else None  # what they are made of
        user, password, why = remote_account(cfg, store, self.shared)
        self._remote_key = digest(user, password)
        self.remote = Remote(self._make_phones(user, password) if user else None, why=why, book=FailureBook(store),
                             still_controls=self.still_controls)
        # The phones (cucm/phones.py) and their registrations (RisPort70), as last read; None:
        # never read yet. registrations: by phone, with when it was read (time.monotonic());
        # registrations_at: when RisPort70 last answered.
        self.inventory: Inventory | None = None
        self._inventory_lock = asyncio.Lock()
        self._inventory_tried_at = -float("inf")
        self._inventory_read = asyncio.Event()  # set once the phones were read: the registrations follow
        self.registrations: dict[str, tuple[Registration, float]] = {}
        self.registrations_at: float | None = None
        self._registration_problems: tuple[str, ...] = ()  # those of the last partial answer, logged once
        self.jobs: dict[str, dict[str, object]] = {}
        # A job failing (not a refused password, not a server that cannot serve): what it failed
        # with, as (exception class, status), and when that was last logged (monotonic).
        self._failing: dict[str, tuple[tuple[str, object], float]] = {}

    # ----- the settings, applied at once ----------------------------------

    def _new_clients(self) -> tuple[InUse[CucmClients] | None, str]:
        """CUCM's clients with cisco-apps' settings as they are now, or (None, why there are none)."""
        why = missing(self.shared)
        if not why:
            try:
                return InUse(self._make_clients(self.shared, self._guards.of(self.shared))), ""
            except (OSError, ValueError) as exc:  # ssl.SSLError is an OSError; cisco-apps checked it: not expected
                why = BAD_CERTIFICATE.format(reason=exc)
        return None, why

    async def take_settings(self, settings: Settings) -> None:
        """cisco-apps' settings, at the start and each time they change. It is called again after an error: the
        same settings a second time change nothing."""
        async with self._changing:
            old, self.shared = self.shared, settings
            if connection(settings) != self._connection:
                await self._replace_clients(settings.publisher.casefold() != old.publisher.casefold())
            # cisco-apps' account may be the remote control account now, or no longer.
            await self._replace_remote()
            await asyncio.to_thread(self.store.keep_shared_settings, settings.dump())
        log.info("cisco-apps' settings: CUCM publisher %s, account %s, time zone %s", settings.publisher or "not set yet",
                 settings.api_user or "none", settings.timezone or "the server's")

    async def _replace_clients(self, other_cucm: bool) -> None:
        """New clients of CUCM, in one step for the pages and the jobs; the reads in progress end with the old ones."""
        old, (self.cucm, self.cucm_missing) = self.cucm, self._new_clients()
        self._connection = connection(self.shared)
        if other_cucm:  # nothing goes to an address that another CUCM gave
            self.inventory = None
            self._inventory_read.clear()
            self.registrations, self.registrations_at = {}, None
            self.jobs.clear()
        self._wake_jobs()
        if old is not None:
            await old.retire()

    async def apply_settings(self) -> None:
        """The settings saved on the config page, at once. Raises ConfigError, StoreError or sqlite3.Error: the
        ones before then stay."""
        async with self._changing:
            fresh = parse_settings({}, self.cfg.path, await asyncio.to_thread(self.store.settings))
            before = self.cfg.phones.control_user
            self.cfg = replace(self.cfg, phones=fresh.phones, origins=fresh.origins)
            user = fresh.phones.control_user
            if user != before and self.inventory is not None:
                # Which phones it controls is read again; until then, none.
                self.inventory = replace(self.inventory, account=user, kind=NOT_READ if user else NO_ACCOUNT,
                                         controlled=frozenset())
                self._wake_jobs("phones")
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

    def _wake_jobs(self, *names: str) -> None:
        for name in names or self._wake:
            self._wake[name].set()

    @asynccontextmanager
    async def cucm_in_use(self) -> AsyncIterator[CucmClients]:
        """CUCM's clients for one read, from its start to its end: they are not closed meanwhile. Raises CucmNotSet."""
        if self.cucm is None:
            raise CucmNotSet(self.cucm_missing)
        async with self.cucm.use() as cucm:
            yield cucm

    def cucm_retry_at(self) -> float | None:
        """While CUCM refuses the password of cisco-apps' account: when one request will try
        again (time.time() scale). None when CUCM accepts it."""
        retry_in = None if self.cucm is None else self.cucm.thing.guard.retry_in()
        return None if retry_in is None else time.time() + retry_in

    def explain(self, exc: Exception, doing: str) -> str:
        """What a failed read of CUCM means, for the pages (cucm/explain.py)."""
        return explain(exc, doing, host=self.shared.publisher, user=self.shared.api_user, version=self.shared.axl_version)

    # ----- the phones ------------------------------------------------------

    async def load_phones(self) -> None:
        """Read the desk phones and the remote control account's Controlled Devices (one read at a time)."""
        async with self._inventory_lock:
            self._wake["phones"].clear()  # it reads with the settings as they are now
            await self._read_phones()

    async def _read_phones(self) -> None:
        user, publisher = self.cfg.phones.control_user, self.shared.publisher
        try:
            async with self.cucm_in_use() as cucm:
                inventory = await load_inventory(cucm.axl, user)
        finally:
            self._inventory_tried_at = time.monotonic()
        if (user, publisher) == (self.cfg.phones.control_user, self.shared.publisher):
            self._set_inventory(inventory)
        else:  # another account or another CUCM meanwhile: the job, woken by the change, reads again
            log.info("phones: what was just read is dropped, the settings changed meanwhile")

    def _set_inventory(self, inventory: Inventory) -> None:
        old = self.inventory
        if old is None or len(old.phones) != len(inventory.phones) or old.kind != inventory.kind \
                or old.controlled != inventory.controlled:
            log.info("phones: %d desk phone(s) in CUCM, %d controlled by the remote control account %s (%s)",
                     len(inventory.phones), inventory.controlled_phones, inventory.account or "(none)", inventory.kind)
        self.inventory = inventory
        self._inventory_read.set()

    async def reload_phones(self) -> None:
        """Read the phones again now (a phone just added, or just associated with the remote control
        account), at most once every RELOAD_SECONDS. A read already running is waited for. Errors
        keep the old list."""
        if self.cucm is None:
            return
        arrived = time.monotonic()
        async with self._inventory_lock:
            if self._inventory_tried_at >= arrived or time.monotonic() - self._inventory_tried_at < RELOAD_SECONDS:
                return
            try:
                await self._read_phones()
            except Exception as exc:
                log.warning("phones: reading them again failed: %s", exc)

    async def load_registrations(self) -> None:
        """Where every phone of the inventory is registered, in one RisPort70 query (per 2000 phones).
        A phone missing from a partial answer (a node did not answer) keeps its older registration,
        until it is REGISTRATION_MAX_AGE old; an older record never replaces a newer one."""
        await self._inventory_read.wait()
        self._wake["registrations"].clear()  # it reads with the settings as they are now
        inventory, publisher = self.inventory, self.shared.publisher
        if inventory is None:
            return
        names = [phone.name for phone in inventory.phones.values()]
        started = time.monotonic()
        if not names:
            self.registrations, self.registrations_at = {}, started
            return
        async with self.cucm_in_use() as cucm:
            selection = await cucm.ris.select(names)
        if publisher != self.shared.publisher:
            return  # the phones of another CUCM: the job was woken by the change
        problems = tuple(selection.problems)
        if problems != self._registration_problems:  # logged when they change, not every minute
            for problem in problems:
                log.warning("registrations: %s", problem)
            self._registration_problems = problems
        if selection.complete:
            merged = {key: (reg, started) for key, reg in selection.devices.items()}
        else:
            merged = {key: entry for key, entry in self.registrations.items()
                      if started - entry[1] <= REGISTRATION_MAX_AGE}
            for key, reg in selection.devices.items():
                kept = merged.get(key)
                if kept is None or reg.timestamp >= kept[0].timestamp:
                    merged[key] = (reg, started)
        self.registrations = {key: entry for key, entry in merged.items() if key in inventory.phones}
        self.registrations_at = started

    def registration(self, name: str) -> Registration | None:
        """The phone's registration as RisPort70 last gave it, if not older than REGISTRATION_MAX_AGE."""
        entry = self.registrations.get(name.upper())
        if entry is None or time.monotonic() - entry[1] > REGISTRATION_MAX_AGE:
            return None
        return entry[0]

    async def still_controls(self, phone: str) -> bool | None:
        """After a phone refused the remote control account: does the account still control it in
        CUCM? Read now (AXL, cisco-apps' account: no password of the remote control account
        is sent); the inventory follows. None: AXL could not say."""
        user, publisher = self.cfg.phones.control_user, self.shared.publisher
        if self.cucm is None or not user:
            return None
        async with self.cucm_in_use() as cucm:
            kind = await account_kind(cucm.axl, user)
            controlled = frozenset(await controlled_devices(cucm.axl, user, kind)) if kind in (APPLICATION, END) \
                else frozenset()
        if (user, publisher) != (self.cfg.phones.control_user, self.shared.publisher):
            return None  # the answer is about the settings before
        inventory = self.inventory
        if inventory is not None and (inventory.kind != kind or inventory.controlled != controlled):
            self._set_inventory(replace(inventory, kind=kind, controlled=controlled))
        return kind in (APPLICATION, END) and phone.upper() in controlled

    def registrations_age(self) -> float | None:
        return None if self.registrations_at is None else time.monotonic() - self.registrations_at

    def phones_age(self) -> float | None:
        return None if self.inventory is None else time.monotonic() - self.inventory.loaded_at

    # ----- background jobs ----------------------------------------------

    async def run(self) -> None:
        """Run the jobs until cancelled."""
        async with asyncio.TaskGroup() as group:
            group.create_task(self.apps.watch(self.take_settings, self.shared if self.shared.version else None))
            group.create_task(self._every("phones", PHONES_REFRESH_SECONDS, self.load_phones))
            group.create_task(self._every("registrations", REGISTRATIONS_SECONDS, self.load_registrations))

    async def _every(self, name: str, seconds: float, job: Callable[[], Awaitable[None]]) -> None:
        """Run `job` every `seconds`; at once when the settings changed (_wake_jobs), whatever it was waiting for."""
        wake = self._wake.setdefault(name, asyncio.Event())
        while True:
            wake.clear()  # before the job: a change while it runs makes it run again
            wait = await self._once(name, seconds, job)
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), wait)

    async def _once(self, name: str, seconds: float, job: Callable[[], Awaitable[None]]) -> float | None:
        """Run `job` and keep its status (self.jobs[name]). Returns the seconds before the next run, None: only once
        the settings changed."""
        started = time.monotonic()
        problem: Exception | None = None
        try:
            await job()
        except Exception as exc:
            problem = exc
        if self._wake[name].is_set():  # the settings changed while it ran: how it ended says nothing about the new ones
            return 0
        old = self.jobs.get(name, {})
        if problem is None:
            if old.get("waiting"):
                log.info("%s refresh works again", name)
            self._failing.pop(name, None)
            self.jobs[name] = {"ok_at": time.time(), "seconds": round(time.monotonic() - started, 2)}
            return seconds
        if isinstance(problem, CucmNotSet):  # nothing is wrong with this job
            self._failing.pop(name, None)
            if old.get("reason") != str(problem):
                log.warning("%s refresh waiting: %s", name, problem)
            self.jobs[name] = {"waiting": True, "reason": str(problem)}
            return None
        status = {**self._last_good(old), "error": str(problem), "text": self.explain(problem, name),
                  "failed_at": time.time()}
        if isinstance(problem, SecretRefused):  # soap.AuthGuard lets one request try again after its pause
            self._failing.pop(name, None)
            if not old.get("paused"):
                log.error("%s refresh paused: %s", name, problem)
            self.jobs[name] = {**status, "paused": True}
            retry_in = getattr(problem, "retry_in", None)
            return max(AUTH_RETRY_SECONDS if retry_in is None else retry_in, 1.0)
        # Anything else: keep the last good data and try again soon.
        failures = int(old.get("failures", 0)) + 1
        self.jobs[name] = {**status, "failures": failures}
        # The same failure is told by its class and status, not its text: texts carry
        # numbers that change at every try (timings, retry delays).
        key = (type(problem).__name__, getattr(problem, "status", None))
        logged = self._failing.get(name)
        now = time.monotonic()
        if logged is None or logged[0] != key:
            log.warning("%s refresh failed: %s", name, problem)
            self._failing[name] = (key, now)
        elif now - logged[1] >= LOG_REPEAT_SECONDS:
            log.warning("%s refresh still failing (%d times): %s", name, failures, problem)
            self._failing[name] = (key, now)
        return min(seconds, RETRY_SECONDS)

    @staticmethod
    def _last_good(status: dict[str, object]) -> dict[str, object]:
        """When the job last worked, for its status after a failure."""
        return {k: v for k, v in status.items() if k in ("ok_at", "seconds")}

    async def aclose(self) -> None:
        if self.cucm is not None:
            await self.cucm.thing.aclose()
        await self.remote.aclose()
        await self.apps.aclose()
        await asyncio.to_thread(self.store.close)

    def health(self) -> dict[str, object]:
        """Ready: the pages can be opened, and the phones shown."""
        now = time.time()
        jobs = {
            name: {k: (round(now - v) if k.endswith("_at") else v) for k, v in info.items() if k != "text"}
            for name, info in self.jobs.items()
        }
        paused = sorted(name for name, info in self.jobs.items() if info.get("paused"))
        answering = self.apps.answering
        ready = (
            answering is True
            and self.cucm is not None
            and not paused
            and self.inventory is not None  # the phones were read
            and (not self.inventory.phones or self.registrations_at is not None)  # and where they are registered
        )
        return {
            "ready": ready,
            "login (cisco-apps)": "not asked yet" if answering is None else "answers" if answering else "does not answer",
            "CUCM": self.cucm_missing or "set up",
            "paused (CUCM refused the password, retried every 35 minutes)": paused,
            "phones": None if self.inventory is None else len(self.inventory.phones),
            "phones controlled": None if self.inventory is None else self.inventory.controlled_phones,
            "remote control paused (CUCM refused the account, minutes left)": (
                None if self.remote.retry_in() is None else max(1, round(self.remote.retry_in() / 60))),
            "jobs (seconds ago)": jobs,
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

    # Starlette's own answers (404, 405, ...) carry the config page's security headers too.
    errors = {HTTPException: admin.http_error} if admin is not None else None
    app = Starlette(routes=[*admin_routes, Route("/health", health)], lifespan=lifespan, exception_handlers=errors)
    # No "add/remove the trailing slash" redirects: behind Apache they would point
    # browsers to the backend's own address (http://cisco-prc/..., Apache's name for it).
    app.router.redirect_slashes = False
    return app
