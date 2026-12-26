"""The settings page (System menu): every setting of config.PAGE_SETTINGS, set from the page.

    GET  /ui/settings/remote, POST .../save    “Remote Control Settings” (and the remote control account's
                                               password, write-only)

CUCM's settings, the administrators and the time zone are the same for every application of the host: they are set on
Cisco Apps Administration, not here.

Each field shows its value and where it comes from: “database” (set on this page, kept in the
database) or “default” (these settings are never read from config.toml). “Save” writes only the
settings changed on the page (“Revert to the Default Value” unsets one), after checking
them as Cisco PRC checks its configuration at start, and after testing LIVE the remote control account when it
or its password changes, as the phones will check it (_remote_check). A page saved over settings another
admin changed since it was shown is refused (409) with the current values.

Saved settings apply at once (server.State.apply_settings), without a restart. The password is never
shown, logged or put in a page: the page says when and by whom it was set.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import Response

from ciscoprc import config as config_mod
from ciscoprc.config import Config, ConfigError
from ciscoprc.cucm import authurl
from ciscoprc.cucm.clients import CucmClients, CucmNotSet
from ciscoprc.cucm.explain import PHONES
from ciscoprc.cucm.names import valid_password
from ciscoprc.cucm.phones import Inventory, account_groups, account_kind, account_problem, controlled_devices
from ciscoprc.plural import plural
from ciscoprc.remote import BUSY, LIMIT, RemoteError
from ciscoprc.server import REMOTE_PASSWORD
from ciscoprc.store import StoreError
from ciscoprc.web import fields
from ciscoprc.web.fields import FIELDS
from ciscoprc.web.status import UPDATE, succeeded

if TYPE_CHECKING:
    from ciscoapps_client import Session

    from ciscoprc.server import State

log = logging.getLogger(__name__)

SETTINGS_BODY = 32 * 1024


@dataclass(frozen=True)
class Page:
    name: str
    path: str
    title: str
    legend: str
    keys: tuple[str, ...]
    password: str = ""  # the secret's name (server.REMOTE_PASSWORD); "" = no password field
    password_label: str = ""  # e.g. "Remote Control Account Password"
    account_key: str = ""  # the setting naming the password's account: the password field comes right under it


PAGES = {p.name: p for p in (
    Page("remote", "/settings/remote", "Remote Control Settings", "Remote Control",
         ("phones.control_user", "phones.live_view_seconds"),
         password=REMOTE_PASSWORD, password_label="Remote Control Account Password",
         account_key="phones.control_user"),
)}
assert sorted(k for p in PAGES.values() for k in p.keys) == sorted(config_mod.PAGE_SETTINGS), "one page per setting"
PASSWORDS = tuple(p.password for p in PAGES.values() if p.password)  # the pages' secrets

# What the pages say.
NOTHING_CHANGED = "Nothing changed."  # after CUCM's "Update successful" (web/status.py)
NOT_SAVED = "Nothing was saved."
CHANGED_MEANWHILE = ("These settings were changed meanwhile by {by}: nothing was saved. The page shows their "
                     "current values: make your changes again, then “Save”.")
SAVED = "Settings saved ({count}): Cisco PRC uses them now."
PASSWORD_SAVED = "New remote control account password saved (it will never be shown)."
NOT_APPLIED = ("Saved, but Cisco PRC could not take these settings at once ({reason}): restart its service (systemctl "
               "restart cisco-prc) to use them.")
PASSWORD_AGAIN = ("For another remote control account, type its password: Cisco PRC never sends a saved password for "
                  "another account.")
PASSWORD_NEEDED = "No password is set for the remote control account: type it."
PASSWORD_UNUSABLE = "This password contains characters that CUCM does not accept (or it is too long)."
PASSWORD_NOT_KEPT = "The password typed was not kept (it is never shown again): type it again."
CHECK_BUSY = "A check with this account is already in progress. Try again in a few seconds."
CHECK_SLOW = "CUCM is not answering yet: the test goes on. Try again in a moment."
NO_REMOTE_ACCOUNT = "Type the remote control account first: the password is its own."
SAME_ACCOUNT = ("The remote control account cannot be the CUCM account of this server's applications (Cisco Apps "
                "Administration): the phones receive its password in clear. Use an account with no roles.")
REMOTE_READ_FAILED = "Cisco PRC could not read the account {user} in CUCM. {reason}"
REMOTE_OK = ("CUCM accepts the remote control account {user} and its password for {device}, as the phones will check "
             "it: the account controls {count}.")
REMOTE_REFUSED = ("CUCM refuses the remote control account {user} for {device}, one of its Controlled Devices: its "
                  "password is wrong, or the account is locked or expired. Refusal {count} of {limit}: after {limit} "
                  "refusals in a row (by this test or by the phones), Cisco PRC sends nothing with this account for "
                  "30 minutes, so that CUCM does not lock it.")
REMOTE_THROTTLED = ("CUCM refused the remote control account {user} {count} times in a row (by this test or by the "
                    "phones): Cisco PRC sends nothing with it for {minutes} more minute(s), so that CUCM does not lock "
                    "it. Check its password in CUCM meanwhile (User Management).")
REMOTE_ERROR = ("CUCM's authentication service did not say whether {user} may control {device} (it answered "
                "“ERROR”): is {device} a phone of this cluster?")
REMOTE_NO_SERVICE = ("Cisco PRC cannot ask CUCM's authentication service ({reason}): it checks the account as the "
                     "phones do (https://{host}:8443/ccmcip/authenticate.jsp).")
REMOTE_GROUPS = ("Warning: the remote control account {user} belongs to {groups}. The phones receive its password in "
                 "clear: an account with no roles is safer (see the documentation, “CUCM setup”).")
# Under the page's fields: what is tested live, before anything is saved.
CONNECTION_NOTE = ("A change of the account or of its password is tested in CUCM before being saved, as the phones will "
                   "check it (CUCM's authentication service, with one of the account's Controlled Devices): nothing is "
                   "saved if it does not work. See also Device > Phone (the phones it controls).")


@dataclass
class CheckResult:
    """How the live test of the remote control account ended."""

    ok: bool
    text: str  # what the page says
    field: str | None = None  # the setting to correct ("password": the password field)
    status: int = 400  # the page's HTTP status, when not ok
    detail: str = ""  # for the log
    refused: bool = False  # CUCM refused the password, or may have: counted (remote.FailureBook)
    authenticated: bool = False  # CUCM accepted it: the count ends
    warnings: list[str] = dataclasses.field(default_factory=list)


@dataclass
class Saved:
    """The settings as saved now."""

    cfg: Config  # the bootstrap file, with the database's settings
    settings: dict[str, Any]  # store.settings()
    info: dict[str, tuple[str, str | None]]  # store.setting_info()
    default_cfg: Config | None  # without the database's settings: the defaults (“Revert to the Default Value”)
    # When and by whom each page's password (PASSWORDS) was set in the database; None: not set.
    passwords: dict[str, tuple[str, str | None] | None]
    problem: str | None = None  # why the saved settings could not be read (the running ones are shown)

    def password_info(self, name: str) -> tuple[str, str | None] | None:
        """When and by whom the secret `name` (Page.password) was set in the database."""
        return self.passwords.get(name)


def load_saved(state: State) -> Saved:
    """The saved settings (in a worker thread: it reads the database and the file)."""
    store = state.store
    problem = None
    try:
        settings = store.settings()
    except StoreError as exc:
        settings, problem = {}, "The database's settings are not readable ({reason}).".format(reason=exc)
    info = store.setting_info()
    try:
        cfg = fields.whole(state.cfg.path, settings)
    except ConfigError as exc:
        cfg = state.cfg
        problem = ("The saved settings do not give a valid configuration ({reason}): the page shows the ones in "
                   "service.").format(reason=exc)
    try:
        default_cfg = config_mod.load(state.cfg.path)
    except ConfigError:
        default_cfg = None
    passwords = {name: store.secret_info(name) for name in PASSWORDS}
    return Saved(cfg, settings, info, default_cfg, passwords, problem)


def _log_value(key: str, value: Any) -> str:
    if value is None:
        return f"{key} back to its default"
    return f"{key} = {value!r}"


def _changed_by(page: Page, saved: Saved) -> str:
    """Who last set one of the page's settings (or its password): who changed them meanwhile."""
    changed = [saved.info[k] for k in page.keys if k in saved.info]
    if page.password and saved.password_info(page.password) is not None:
        changed.append(saved.password_info(page.password))
    by = max(changed)[1] if changed else None  # (set_at, set_by): the latest
    return by or "another admin"


class SettingsPages:
    """The System menu's settings (a mixin of AdminViews)."""

    def _page_of(self, request: Request) -> Page:
        return PAGES[request.url.path.split("/")[3]]

    def _digest(self, page: Page, saved: Saved) -> str:
        return fields.digest(saved.settings, page.keys, saved.password_info(page.password) if page.password else None)

    def _rows(self, page: Page, saved: Saved, values: dict[str, Any] | None, reverts: set[str]) -> list[dict]:
        rows = []
        for key in page.keys:
            spec = FIELDS[key]
            value = fields.shown(saved.cfg, key) if values is None or key not in values else values[key]
            default_cfg = saved.default_cfg
            rows.append({
                "field": fields.filled(spec),
                "text": fields.as_text(spec, value),
                "origin": saved.cfg.origins.get(key, "default"),
                "info": saved.info.get(key),
                "default_text": fields.as_text(spec, fields.shown(default_cfg, key)) if default_cfg is not None
                else None,
                "revert": key in reverts,
            })
        return rows

    def _settings_page(
        self, session: Session, page: Page, saved: Saved, status: int = 200, *, values: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None, error: str | None = None, typed: bool = False,
        reverts: set[str] | None = None, digest: str | None = None,
    ) -> Response:
        if saved.problem:
            session.flash.append(("warning", saved.problem))
        return self._render(
            "settings.html",
            session,
            status,
            title=page.title,
            page=page,
            pages=PAGES,
            rows=self._rows(page, saved, values, reverts or set()),
            errors=errors or {},
            error=error,
            typed=typed,
            typed_note=PASSWORD_NOT_KEPT,
            password_info=saved.password_info(page.password) if page.password else None,
            connection_note=CONNECTION_NOTE,
            digest=digest or self._digest(page, saved),
        )

    async def settings_view(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        page = self._page_of(request)
        saved = await asyncio.to_thread(load_saved, self.state)
        return self._settings_page(session, page, saved)

    async def settings_save(self, request: Request) -> Response:
        """“Save” (action=save) and “Test Account” (test) of the settings page."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        page = self._page_of(request)
        form, refused = await self._form(request, session, max_files=0, max_fields=60, back=page.path)
        if refused is not None:
            return refused
        action = "test" if form.get("action") == "test" else "save"
        saved = await asyncio.to_thread(load_saved, self.state)
        typed = str(form.get("password") or "") if page.password else ""
        reverts = {k for k in form.getlist("revert") if k in page.keys and saved.cfg.origins.get(k) == "database"}
        if action == "save" and str(form.get("digest") or "") != self._digest(page, saved):
            log.warning("%s saved “%s” over settings changed meanwhile: refused", session.userid, page.title)
            return self._settings_page(session, page, saved, 409, error=CHANGED_MEANWHILE.format(
                by=_changed_by(page, saved)), typed=bool(typed))

        # What was typed, as it would be stored; the fields the form does not have keep their value.
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for key in page.keys:
            spec = FIELDS[key]
            raw = form.get(spec.name)
            if raw is None or key in reverts:
                values[key] = fields.shown(saved.cfg, key)
                continue
            try:
                values[key] = fields.parse(spec, str(raw))
            except fields.FieldProblem as problem:
                errors[key] = problem.message
                values[key] = fields.parse_lenient(spec, str(raw))

        def again(status: int, **context) -> Response:
            context.setdefault("values", values)
            context.setdefault("errors", errors)
            context.setdefault("typed", bool(typed))
            context.setdefault("reverts", reverts)
            return self._settings_page(session, page, saved, status, digest=str(form.get("digest") or ""), **context)

        changes = {k: v for k, v in values.items() if k not in reverts and k not in errors
                   and v != fields.shown(saved.cfg, k)}
        changes.update({k: None for k in reverts})
        errors.update(fields.problems({k: v for k, v in changes.items() if v is not None}, self.state.cfg.path))
        if errors:
            return again(400, error=fields.refused(len(errors)) + " " + NOT_SAVED)
        if action == "save" and not changes and not typed:
            succeeded(session.flash, UPDATE, NOTHING_CHANGED, kind="info")
            return self._redirect(page.path)
        merged = {k: v for k, v in {**saved.settings, **changes}.items() if v is not None}
        try:
            candidate = fields.whole(self.state.cfg.path, merged)
        except ConfigError as exc:
            return again(400, error=f"The complete configuration is refused ({exc}). {NOT_SAVED}")

        user = candidate.phones.control_user
        if typed or action == "test" or "phones.control_user" in changes:
            if user and user.casefold() == self.state.shared.api_user.casefold():
                return again(400, errors={"phones.control_user": SAME_ACCOUNT}, error=f"{SAME_ACCOUNT} {NOT_SAVED}")
            if not user and (typed or action == "test"):
                return again(400, errors={"phones.control_user": NO_REMOTE_ACCOUNT},
                             error=f"{NO_REMOTE_ACCOUNT} {NOT_SAVED}")
        if user and (typed or action == "test" or "phones.control_user" in changes):
            password = typed
            if not password:
                info = saved.password_info(page.password)
                if info and user.casefold() != saved.cfg.phones.control_user.casefold():
                    return again(400, errors={"password": PASSWORD_AGAIN}, error=f"{PASSWORD_AGAIN} {NOT_SAVED}")
                password = await self._stored_password(page) if info else None
                if not password:
                    return again(400, errors={"password": PASSWORD_NEEDED}, error=f"{PASSWORD_NEEDED} {NOT_SAVED}")
            result = await self._remote_check(session, user, password)
            del password
            if not result.ok:
                where = {result.field: result.text} if result.field in (*page.keys, "password") else {}
                return again(result.status, errors=where, error=f"{result.text} {NOT_SAVED}")
            session.flash.extend(("warning", note) for note in result.warnings)
            if action == "test":
                session.flash.insert(0, ("ok", f"{result.text} {NOT_SAVED}"))
                return again(200, errors={})

        secrets = {page.password: typed} if typed else None
        written = await asyncio.to_thread(self._write_settings, page, str(form.get("digest") or ""), changes, secrets,
                                          session.userid)
        if written is None:
            return again(500, error="The settings could not be saved (database)." + " " + NOT_SAVED)
        if not written:
            fresh = await asyncio.to_thread(load_saved, self.state)
            return self._settings_page(session, page, fresh, 409, typed=bool(typed),
                                       error=CHANGED_MEANWHILE.format(by=_changed_by(page, fresh)))
        log.info("%s saved “%s”: %s", session.userid, page.title,
                 "; ".join([*(_log_value(k, v) for k, v in changes.items()),
                            *([f"a new {page.password_label}"] if typed else [])]))
        if changes:
            succeeded(session.flash, UPDATE, SAVED.format(count=len(changes)))
        if typed:
            succeeded(session.flash, UPDATE, PASSWORD_SAVED)
        try:
            await self.state.apply_settings()
        except (ConfigError, StoreError, sqlite3.Error) as exc:
            log.exception("the settings saved could not be applied")
            session.flash.append(("error", NOT_APPLIED.format(reason=exc)))
        return self._redirect(page.path)

    def _write_settings(self, page: Page, shown_digest: str, changes: dict[str, Any], secrets: dict | None,
                        by: str) -> bool | None:
        """Write, unless the page's settings changed since the check (False), in one worker
        thread right after reading them again. None: the database refused."""
        store = self.state.store
        try:
            current = fields.digest(store.settings(), page.keys,
                                    store.secret_info(page.password) if page.password else None)
            if current != shown_digest:
                return False
            store.set_settings(changes, by, secrets)
        except (StoreError, sqlite3.Error) as exc:
            log.error("%s: saving “%s” failed: %s", by, page.title, exc)
            return None
        return True

    async def _stored_password(self, page: Page) -> str | None:
        """The page's saved password (for the account it was saved for), None if none."""
        try:
            return await asyncio.to_thread(self.state.store.secret, page.password)
        except sqlite3.Error:  # not readable now: it must be typed
            return None

    async def _remote_check(self, session: Session, user: str, password: str) -> CheckResult:
        """The remote control account, tested as the phones will check it: what it is in CUCM and
        which phones it controls (AXL, with cisco-apps' account), then its password with
        CUCM's authentication service and one of its Controlled Devices (cucm/authurl.py).
        Counted with the phones' refusals of the same account (remote.FailureBook): refused without
        sending once CUCM refused it remote.LIMIT times in a row, and it takes its turn among the
        requests to the phones. One test at a time per account."""
        who = session.userid
        remote = self.state.remote
        book = remote.book
        await book.sync()
        left = book.wait(user)
        if left > 0:
            log.warning("remote control account test of %s by %s refused: refused %d times in a row (nothing sent)",
                        user, who, book.count(user))
            return CheckResult(False, REMOTE_THROTTLED.format(user=user, count=book.count(user),
                                                              minutes=math.ceil(left / 60)),
                               field="password", status=429)
        if not valid_password(password):
            return CheckResult(False, PASSWORD_UNUSABLE, field="password")
        flight = user.casefold()
        if flight in self._testing:
            return CheckResult(False, CHECK_BUSY, status=503)
        self._testing.add(flight)

        async def work() -> CheckResult:
            try:
                async with self.state.cucm_in_use() as cucm, remote.test_turn(user):
                    result = await self._remote_check_now(cucm, user, password)
                    if result.refused:
                        count = await book.refused(user)
                        if result.field == "password":
                            result.text = result.text.format(count=count, limit=LIMIT)
                    elif result.authenticated:
                        await book.accepted(user)
                        self.state.remote_accepted(user, password)
            except CucmNotSet as exc:
                result = CheckResult(False, str(exc), status=503, detail="CUCM cannot be asked")
            except RemoteError as exc:  # its turn did not come, or the count is reached: nothing was sent
                if str(exc) == BUSY:
                    result = CheckResult(False, BUSY, status=503, detail="busy")
                else:
                    result = CheckResult(False, REMOTE_THROTTLED.format(
                        user=user, count=book.count(user), minutes=max(1, math.ceil(book.wait(user) / 60))),
                        field="password", status=429, detail="throttled")
            finally:
                self._testing.discard(flight)
            log.info("remote control account test by %s: account %s: %s", who, user, result.detail)
            return result

        result = await self._bounded(session, work(), busy=None, wait=math.inf)
        return CheckResult(False, CHECK_SLOW, status=503) if result is None else result

    async def _remote_check_now(self, cucm: CucmClients, user: str, password: str) -> CheckResult:
        try:
            kind = await account_kind(cucm.axl, user)
            controlled = await controlled_devices(cucm.axl, user, kind)
            groups = await account_groups(cucm.axl, user, kind)
        except Exception as exc:  # noqa: BLE001 - said on the page
            return CheckResult(False, REMOTE_READ_FAILED.format(user=user, reason=self.state.explain(exc, PHONES)),
                               detail=f"axl: {exc}")
        problem = account_problem(Inventory(account=user, kind=kind, controlled=controlled))
        if problem:
            return CheckResult(False, problem, field="phones.control_user", detail=f"account: {kind}, "
                               f"{len(controlled)} controlled")
        device = sorted(controlled)[0]
        try:
            outcome = await authurl.check(cucm.publisher, user, password, device, verify=cucm.tls)
        except authurl.AuthUrlError as exc:
            reason = (str(exc) or type(exc).__name__)[:300]
            text = REMOTE_NO_SERVICE.format(reason=reason, host=cucm.publisher)
            if exc.delivered:  # sent, and no answer: CUCM may have counted it, so it is counted
                text += " The password may have reached CUCM: this test counts as a refusal."
            return CheckResult(False, text, detail=f"authenticate.jsp: {reason}", refused=exc.delivered)
        if outcome == authurl.INVALID:
            return CheckResult(False, PASSWORD_UNUSABLE, field="password", detail="unusable (not sent)")
        if outcome == authurl.UNAUTHORIZED:
            return CheckResult(False, REMOTE_REFUSED.replace("{user}", user).replace("{device}", device),
                               field="password", refused=True, detail=f"refused for {device}")
        if outcome == authurl.ERROR:
            return CheckResult(False, REMOTE_ERROR.format(user=user, device=device), detail=f"ERROR for {device}")
        count = plural("{count} device", "{count} devices", len(controlled)).format(count=len(controlled))
        result = CheckResult(True, REMOTE_OK.format(user=user, device=device, count=count), authenticated=True,
                             detail=f"ok ({kind}, {len(controlled)} controlled, {len(groups)} group(s))")
        if groups:
            result.warnings.append(REMOTE_GROUPS.format(user=user, groups=", ".join(f"“{g}”" for g in groups)))
        return result
