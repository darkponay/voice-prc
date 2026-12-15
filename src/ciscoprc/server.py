"""The running service: data kept in memory, refreshed in the background, served over HTTP.

Background jobs (each keeps the last good data if a refresh fails; if CUCM refuses
its password, the jobs pause and soap.AuthGuard tries one request again every
35 minutes, so the account is never locked by Cisco PRC):
- admins:        who may use the config page, from CUCM's access control groups
                 (web.admin_refresh_seconds; only when the config page is on)
- phones:        the desk phones and the remote control account's Controlled Devices, by AXL
                 (cucm/phones.py, every PHONES_REFRESH_SECONDS; sooner on demand, see
                 reload_phones)
- registrations: where each phone is registered and its IP address, by RisPort70 (one query
                 for all the phones, every REGISTRATIONS_SECONDS, once the phones are read)

A job whose server cannot serve now (conditions.Unavailable) waits and tries again; a job
that keeps failing is logged when it starts failing, when the failure changes, and then
once an hour (LOG_REPEAT_SECONDS), never at every try.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from typing import TYPE_CHECKING

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ciscoprc.conditions import Unavailable
from ciscoprc.config import Config
from ciscoprc.cucm.admins import ADMIN_MAX_AGE, STALE, Admin, Admins, Stale, changes, load_admins
from ciscoprc.cucm.axl import AxlClient
from ciscoprc.cucm.phones import (
    APPLICATION,
    END,
    PHONES_REFRESH_SECONDS,
    RELOAD_SECONDS,
    Inventory,
    account_kind,
    controlled_devices,
    load_inventory,
)
from ciscoprc.cucm.risport import Registration, RisClient
from ciscoprc.cucm.soap import CucmAuthError
from ciscoprc.remote import FailureBook, Remote
from ciscoprc.secrets import SecretRefused
from ciscoprc.store import Store

if TYPE_CHECKING:
    from ciscoprc.web.views import AdminViews

log = logging.getLogger(__name__)

RESTART_EXIT = 75  # the exit status of a restart asked for by the config page (systemd restarts it)
RETRY_SECONDS = 30
ADMIN_RELOAD_SECONDS = 10  # at most one on-demand read of the admin list this often
MANY_ADMINS = 20  # more than this many admins is worth a warning (wrong group configured?)
LOG_REPEAT_SECONDS = 3600  # a job failing the same way all along: logged again this often
REGISTRATIONS_SECONDS = 60  # RisPort70: 15 queries a minute for the whole cluster; Cisco PRC uses 1
# A registration older than this is not used to reach a phone (the phone may have moved since).
REGISTRATION_MAX_AGE = 15 * 60


def refused_by(exc: SecretRefused) -> str | None:
    """Which server refused Cisco PRC's password, for the job's status and /health: "cucm"
    (None: another). By class, so that cucm/soap.py stays as Cisco PDM has it."""
    if isinstance(exc, CucmAuthError):
        return "cucm"
    return None


class State:
    def __init__(
        self,
        cfg: Config,
        *,
        store: Store,
        axl: AxlClient | None = None,
        ris: RisClient | None = None,
        remote: Remote | None = None,
        setup_mode: bool = False,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.axl = axl
        self.ris = ris
        self.remote = remote or Remote(None, book=FailureBook(store))  # no client: nothing is ever sent to a phone
        if axl is not None:  # a phone refusing the account: CUCM is asked whether it still controls it
            self.remote.still_controls = self.still_controls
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
        self.admins: Admins | None = None
        self._admins_lock = asyncio.Lock()
        self._admins_tried_at = -float("inf")  # end of the last read attempt, job or on demand (monotonic)
        # Setup mode: CUCM is not set up yet (no address, account or password anywhere): no job
        # runs, the config page opens the setup wizard.
        self.setup_mode = setup_mode
        # A restart asked for by the config page (settings changed): serve() then exits with
        # RESTART_EXIT, and systemd starts the service again with the new settings.
        self.restart_requested = False
        self.on_restart: Callable[[], None] | None = None  # set by serve(): stops the HTTP server
        self._group: asyncio.TaskGroup | None = None

    # ----- loaders ------------------------------------------------------

    async def load_admins(self) -> None:
        """Read who may use the config page (one read at a time)."""
        web = self.cfg.web
        async with self._admins_lock:
            try:
                admins = await load_admins(self.axl, web.admin_groups, web.admin_users)
            finally:
                self._admins_tried_at = time.monotonic()
            self._set_admins(admins)

    def _set_admins(self, admins: Admins) -> None:
        old = self.admins
        if old is None:
            names = ", ".join(f"{a.userid} ({a.kind})" for a in admins) or "nobody"
            log.info("admins: %d account(s) may use the config page: %s", len(admins), names)
        else:
            change = changes(old, admins)
            if change:
                log.info("admins: %s", change)
        for note in admins.notes:
            if old is None or note not in old.notes:
                log.warning("admins: %s", note)
        if len(admins) > MANY_ADMINS and (old is None or len(old) <= MANY_ADMINS):
            log.warning("admins: %d accounts may use the config page: is web.admin_groups right?", len(admins))
        self.admins = admins

    def admin(self, userid: str, kind: str | None = None) -> Admin | Stale | None:
        """The admin with this user ID (and kind), None if the account is not one,
        or STALE when the list was never read or is older than ADMIN_MAX_AGE."""
        admins = self.admins
        if admins is None or time.monotonic() - admins.loaded_at > ADMIN_MAX_AGE:
            return STALE
        admin = admins.get(userid)
        if admin is None or (kind is not None and admin.kind != kind):
            return None
        return admin

    def find_admin(self, typed: str) -> Admin | Stale | None:
        """The admin a login name designates (its full CUCM user ID, see Admins.get), None
        if it is not one, or STALE when the list was never read or is older than ADMIN_MAX_AGE."""
        admins = self.admins
        if admins is None or time.monotonic() - admins.loaded_at > ADMIN_MAX_AGE:
            return STALE
        return admins.get(typed)

    def cucm_retry_at(self) -> float | None:
        """While CUCM refuses Cisco PRC's own password: when one request will try
        again (time.time() scale). None when CUCM accepts it."""
        retry_in = getattr(self.axl, "auth_retry_in", lambda: None)()
        return None if retry_in is None else time.time() + retry_in

    def admins_age(self) -> float | None:
        """Seconds since the admin list was read, None if never."""
        return None if self.admins is None else time.monotonic() - self.admins.loaded_at

    async def reload_admins(self) -> None:
        """Read the admin list again now, e.g. for a login name that is not in it,
        so that someone just added in CUCM need not wait for the next read.
        A read already running (this one's or the job's) is waited for and its
        result used, even if it failed; a read attempted less than
        ADMIN_RELOAD_SECONDS ago is not repeated. Errors keep the old list."""
        if self.axl is None:
            return
        web = self.cfg.web
        arrived = time.monotonic()
        async with self._admins_lock:  # callers that arrive together wait for one read
            if self._admins_tried_at >= arrived:  # a read ended while this caller waited
                return
            if time.monotonic() - self._admins_tried_at < ADMIN_RELOAD_SECONDS:
                return
            try:
                admins = await load_admins(self.axl, web.admin_groups, web.admin_users)
            except Exception as exc:
                log.warning("admins: reading the list again failed: %s", exc)
                return
            finally:
                self._admins_tried_at = time.monotonic()
            self._set_admins(admins)

    # ----- the phones ------------------------------------------------------

    async def load_phones(self) -> None:
        """Read the desk phones and the remote control account's Controlled Devices (one read at a time)."""
        async with self._inventory_lock:
            try:
                inventory = await load_inventory(self.axl, self.cfg.phones.control_user)
            finally:
                self._inventory_tried_at = time.monotonic()
            self._set_inventory(inventory)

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
        if self.axl is None:
            return
        arrived = time.monotonic()
        async with self._inventory_lock:
            if self._inventory_tried_at >= arrived or time.monotonic() - self._inventory_tried_at < RELOAD_SECONDS:
                return
            try:
                inventory = await load_inventory(self.axl, self.cfg.phones.control_user)
            except Exception as exc:
                log.warning("phones: reading them again failed: %s", exc)
                return
            finally:
                self._inventory_tried_at = time.monotonic()
            self._set_inventory(inventory)

    async def load_registrations(self) -> None:
        """Where every phone of the inventory is registered, in one RisPort70 query (per 2000 phones).
        A phone missing from a partial answer (a node did not answer) keeps its older registration,
        until it is REGISTRATION_MAX_AGE old; an older record never replaces a newer one."""
        await self._inventory_read.wait()
        inventory = self.inventory
        if inventory is None or self.ris is None:
            return
        names = [phone.name for phone in inventory.phones.values()]
        started = time.monotonic()
        if not names:
            self.registrations, self.registrations_at = {}, started
            return
        selection = await self.ris.select(names)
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
        CUCM? Read now (AXL, Cisco PRC's own account: no password of the remote control account
        is sent); the inventory follows. None: AXL could not say."""
        user = self.cfg.phones.control_user
        if self.axl is None or not user:
            return None
        kind = await account_kind(self.axl, user)
        controlled = frozenset(await controlled_devices(self.axl, user, kind)) if kind in (APPLICATION, END) \
            else frozenset()
        inventory = self.inventory
        if inventory is not None and (inventory.kind != kind or inventory.controlled != controlled):
            self._set_inventory(replace(inventory, kind=kind, controlled=controlled))
        return kind in (APPLICATION, END) and phone.upper() in controlled

    def registrations_age(self) -> float | None:
        return None if self.registrations_at is None else time.monotonic() - self.registrations_at

    def phones_age(self) -> float | None:
        return None if self.inventory is None else time.monotonic() - self.inventory.loaded_at

    # ----- background jobs ----------------------------------------------

    def request_restart(self) -> bool:
        """Restart the service (settings saved on the config page): it stops serving and exits
        with RESTART_EXIT; systemd starts it again. False when nothing can restart it here."""
        if self.on_restart is None:
            return False
        self.restart_requested = True
        log.warning("restarting: settings were changed on the config page")
        self.on_restart()
        return True

    async def run(self) -> None:
        """Run the refresh jobs until cancelled. In setup mode, none (each of them needs CUCM)."""
        if self.setup_mode:
            return
        async with asyncio.TaskGroup() as group:
            self._group = group
            if self.axl is not None and self.cfg.web.admin_base_url:
                group.create_task(self._every("admins", self.cfg.web.admin_refresh_seconds, self.load_admins))
            if self.axl is not None:
                group.create_task(self._every("phones", PHONES_REFRESH_SECONDS, self.load_phones))
            if self.ris is not None:
                group.create_task(self._every("registrations", REGISTRATIONS_SECONDS, self.load_registrations))

    def _job_info(self, name: str, *drop: str) -> dict[str, object]:
        """A job's status as it is, less the marks of another outcome (`drop`)."""
        return {k: v for k, v in self.jobs.get(name, {}).items() if k not in drop}

    async def _every(
        self, name: str, seconds: float, job: Callable[[], Awaitable[None]], wake: asyncio.Event | None = None,
        wake_paused: bool = False,
    ) -> None:
        """Run `job` every `seconds` (sooner when `wake` is set). `wake_paused`: also during a
        pause after a refused password, or while a server cannot serve."""
        while True:
            started = time.monotonic()
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except SecretRefused as exc:
                self._failing.pop(name, None)
                info = self._job_info(name, "waiting", "reason", "failures")
                retry_in = getattr(exc, "retry_in", None)
                if retry_in is None:  # no safe time to try again: retrying would only lock the account
                    log.error("%s refresh stopped until the service restarts: %s", name, exc)
                    self.jobs[name] = {
                        **info, "error": str(exc), "failed_at": time.time(), "stopped": True,
                        "refused_by": refused_by(exc),
                    }
                    return
                # CUCM: soap.AuthGuard sends one request again after its pause.
                if not info.get("paused"):
                    log.error("%s refresh paused: %s", name, exc)
                self.jobs[name] = {
                    **info, "error": str(exc), "failed_at": time.time(), "paused": True, "refused_by": refused_by(exc)
                }
                if wake is not None and wake_paused:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), max(retry_in, 1.0))
                    wake.clear()
                else:
                    await asyncio.sleep(max(retry_in, 1.0))
                continue
            except Unavailable as exc:  # the server cannot serve now: nothing is wrong with this job
                self._failing.pop(name, None)
                old = self.jobs.get(name, {})
                if not old.get("waiting") or old.get("reason") != exc.reason:
                    log.warning("%s refresh waiting: %s", name, exc.reason)
                info = self._job_info(name, "paused", "refused_by", "error", "failures")
                self.jobs[name] = {**info, "waiting": True, "reason": exc.reason, "failed_at": time.time()}
                if wake is not None and wake_paused:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), max(exc.retry_in, 1.0))
                    wake.clear()
                else:
                    await asyncio.sleep(max(exc.retry_in, 1.0))
                continue
            except Exception as exc:  # keep the last good data and try again
                # Not a refused password (any more), not waiting: neither "paused" nor "waiting".
                info = self._job_info(name, "paused", "refused_by", "waiting", "reason")
                failures = int(info.get("failures", 0)) + 1
                # The same failure is told by its class and status, not its text: texts carry
                # numbers that change at every try (timings, retry delays).
                key = (type(exc).__name__, getattr(exc, "status", None))
                logged = self._failing.get(name)
                now = time.monotonic()
                if logged is None or logged[0] != key:
                    log.warning("%s refresh failed: %s", name, exc)
                    self._failing[name] = (key, now)
                elif now - logged[1] >= LOG_REPEAT_SECONDS:
                    log.warning("%s refresh still failing (%d times): %s", name, failures, exc)
                    self._failing[name] = (key, now)
                self.jobs[name] = {**info, "error": str(exc), "failed_at": time.time(), "failures": failures}
                await asyncio.sleep(min(seconds, RETRY_SECONDS))
                continue
            if self.jobs.get(name, {}).get("waiting"):
                log.info("%s refresh works again", name)
            self._failing.pop(name, None)
            self.jobs[name] = {"ok_at": time.time(), "seconds": round(time.monotonic() - started, 2)}
            if wake is None:
                await asyncio.sleep(seconds)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), seconds)
                wake.clear()

    async def aclose(self) -> None:
        for client in (self.axl, self.ris, self.remote):
            if client is not None:
                await client.aclose()
        await asyncio.to_thread(self.store.close)

    def health(self) -> dict[str, object]:
        now = time.time()
        jobs = {
            name: {k: (round(now - v) if k.endswith("_at") else v) for k, v in info.items()}
            for name, info in self.jobs.items()
        }
        # Listed by who refused the password (refused_by) and by "waiting", not by the jobs' names.
        stopped = sorted(name for name, info in self.jobs.items() if info.get("stopped"))
        paused = {name: info.get("refused_by") for name, info in self.jobs.items() if info.get("paused")}
        waiting = sorted(name for name, info in self.jobs.items() if info.get("waiting"))
        ready = (
            not self.setup_mode
            and not stopped
            and not paused
            and not waiting
            and (self.axl is None or self.inventory is not None)  # the phones were read
            and (self.ris is None or not (self.inventory and self.inventory.phones)
                 or self.registrations_at is not None)  # and where they are registered
        )
        return {
            "ready": ready,
            "setup_mode": self.setup_mode,
            "stopped (password refused, restart needed)": stopped,
            "paused (CUCM refused the password, retried every 35 minutes)": sorted(
                name for name, by in paused.items() if by == "cucm"),
            "admins": None if self.admins is None else len(self.admins),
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
