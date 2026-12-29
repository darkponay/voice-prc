"""System > Remote Control Settings: every setting of config.PAGE_SETTINGS, and the remote control account's password.

    GET  /ui/settings/remote
    POST /ui/settings/remote/save    its buttons Save, Set to Default and Test Account

CUCM's settings, the administrators and the time zone are the same for every application of the host: they are set on
Voice Apps Administration, not here.

The database keeps only the values that are not the default. “Save” checks them as PRC checks its configuration at
start, and tests LIVE the remote control account when it or its password changes, as the phones will check it
(_remote_check). A page saved over settings that another administrator changed since it was shown is refused (409), with
the current values.

Saved settings apply at once (server.State.apply_settings), without a restart. The password is never shown, logged or put
in a page: the page says when and by whom it was set.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from voiceapps_client import forms, texts
from voiceapps_client.forms import Field, Group, Row
from voiceapps_client.pages import SAVE, SET_TO_DEFAULT, Button
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from voiceprc import config as config_mod
from voiceprc.config import MAX_LIVE_VIEW_SECONDS, MIN_LIVE_VIEW_SECONDS, Config, ConfigError, PhonesConfig
from voiceprc.cucm import authurl
from voiceprc.cucm.clients import CucmClients, CucmNotSet
from voiceprc.cucm.explain import ACCOUNT as READING_ACCOUNT
from voiceprc.cucm.names import MAX_NAME, valid_password, valid_userid
from voiceprc.cucm.phones import account_groups, account_problem, read_account
from voiceprc.remote import BUSY, LIMIT, RemoteError
from voiceprc.server import REMOTE_PASSWORD
from voiceprc.store import StoreError

if TYPE_CHECKING:
    from voiceapps_client import Session

    from voiceprc.server import State

log = logging.getLogger(__name__)

SETTINGS_PATH = "/settings/remote"
TITLE = "Remote Control Settings"
SETTINGS_BODY = 32 * 1024
TEST_ACCOUNT = Button("Test Account", "test", action="test")

USER, LIVE_SECONDS = "phones.control_user", "phones.live_view_seconds"
DEFAULTS = {USER: PhonesConfig.control_user, LIVE_SECONDS: PhonesConfig.live_view_seconds}
assert sorted(DEFAULTS) == sorted(config_mod.PAGE_SETTINGS), "the page has every setting"

# The account has no suggested value: Set to Default leaves it as it is.
ACCOUNT = Field(USER, "Remote Control Account", size=30, longest=MAX_NAME,
                note="Use an account with no roles: the phones receive its password in clear.",
                error="Type the user ID of a CUCM user, without quotation marks, slashes, “:” or control characters.",
                help="The user ID of that account. Empty: remote control is off (the phones are still listed).")
PASSWORD = Field("password", "Remote Control Account Password", "password", size=30, longest=200,
                 help="Its password, typed twice. Leave both fields empty to keep the saved one. A new password is tested in "
                      "CUCM before it is saved, and it is never shown again. For another account, type its password.")
LIVE = Field(LIVE_SECONDS, "Live View Refresh", "int", required=True, size=6, low=MIN_LIVE_VIEW_SECONDS,
             high=MAX_LIVE_VIEW_SECONDS, default=DEFAULTS[LIVE_SECONDS], unit="seconds",
             help="How often the live view reads a phone's screen again. An older phone takes a few seconds per screenshot: "
                  "it is never asked for the next one before it has sent the last.")
FIELDS = (ACCOUNT, PASSWORD, LIVE)

# What the page says.
SAVE_FAILED = "Update failed."  # CUCM's, before the reason
NOT_WRITTEN = "The database could not be written."
NOT_APPLIED = ("Saved, but PRC could not take these settings at once ({reason}): restart its service (systemctl "
               "restart voice-prc) to use them.")
NO_PASSWORD_YET = "No password is set."
PASSWORD_AGAIN = ("For another remote control account, type its password: PRC never sends a saved password for "
                  "another account.")
PASSWORD_NEEDED = "No password is set for the remote control account: type it."
PASSWORD_UNUSABLE = "This password contains characters that CUCM does not accept (or it is too long)."
CHECK_BUSY = "A check with this account is already in progress. Try again in a few seconds."
CHECK_SLOW = "CUCM is not answering yet: the test goes on. Try again in a moment."
NO_REMOTE_ACCOUNT = "Type the remote control account first: the password is its own."
SAME_ACCOUNT = ("The remote control account cannot be the CUCM account of this server's applications (Voice Apps "
                "Administration): the phones receive its password in clear. Use an account with no roles.")
REMOTE_READ_FAILED = "PRC could not read the account {user} in CUCM. {reason}"
REMOTE_OK = ("CUCM accepts the remote control account {user} and its password for {device}, as the phones will check "
             "it: the account controls {count}.")
REMOTE_REFUSED = ("CUCM refuses the remote control account {user} for {device}, one of its Controlled Devices: its "
                  "password is wrong, or the account is locked or expired. Refusal {count} of {limit}: after {limit} "
                  "refusals in a row (by this test or by the phones), PRC sends nothing with this account for "
                  "30 minutes, so that CUCM does not lock it.")
REMOTE_THROTTLED = ("CUCM refused the remote control account {user} {count} times in a row (by this test or by the "
                    "phones): PRC sends nothing with it for {minutes} more minute(s), so that CUCM does not lock "
                    "it. Check its password in CUCM meanwhile (User Management).")
REMOTE_ERROR = ("CUCM's authentication service did not say whether {user} may control {device} (it answered "
                "“ERROR”): is {device} a phone of this cluster?")
REMOTE_NO_SERVICE = ("PRC cannot ask CUCM's authentication service ({reason}): it checks the account as the "
                     "phones do (https://{host}:8443/ccmcip/authenticate.jsp).")
REMOTE_GROUPS = ("The remote control account {user} belongs to {groups}. The phones receive its password in clear: an "
                 "account with no roles is safer (see the documentation, “CUCM setup”).")


@dataclass
class CheckResult:
    """How the live test of the remote control account ended."""

    ok: bool
    text: str  # what the page says
    field: str | None = None  # the key of the field to correct
    status: int = 400  # the page's HTTP status, when not ok
    detail: str = ""  # for the log
    refused: bool = False  # CUCM refused the password, or may have: counted (remote.FailureBook)
    authenticated: bool = False  # CUCM accepted it: the count ends
    warnings: list[str] = dataclasses.field(default_factory=list)


@dataclass
class Saved:
    """The settings as saved now."""

    cfg: Config  # the bootstrap file, with the database's settings
    settings: dict[str, Any]  # what the database holds
    password: tuple[str, str | None] | None  # when and by whom the account's password was set; None: not set
    problem: str = ""  # why the saved settings could not be read (the running ones are shown)

    @property
    def values(self) -> dict[str, Any]:
        """Every setting, with the defaults."""
        return {USER: self.cfg.phones.control_user, LIVE_SECONDS: self.cfg.phones.live_view_seconds}

    @property
    def digest(self) -> str:
        return _digest(self.settings, self.password)


def _digest(settings: Mapping[str, Any], password: object) -> str:
    """A page saved over settings (or a password) changed since it was shown is refused."""
    return forms.digest({key: settings.get(key) for key in DEFAULTS}, password)


def _whole(cfg: Config, settings: Mapping[str, Any]) -> Config:
    """The configuration that the file and these settings give, checked as at start (ConfigError)."""
    return config_mod.load(cfg.path, {key: value for key, value in settings.items() if value is not None})


def load_saved(state: State) -> Saved:
    """The saved settings (in a worker thread: it reads the database and the file)."""
    store, settings, cfg, problem = state.store, {}, state.cfg, ""
    password = store.secret_info(REMOTE_PASSWORD)
    try:
        settings = store.settings()
        cfg = _whole(state.cfg, settings)
    except StoreError as exc:
        problem = f"The database's settings are not readable ({exc})."
    except ConfigError as exc:
        problem = f"The saved settings do not give a valid configuration ({exc}): the page shows the ones in service."
    return Saved(cfg, settings, password, problem)


class SettingsPages:
    """(a part of AdminViews)"""

    def settings_routes(self) -> list[Route]:
        return [Route(f"/ui{SETTINGS_PATH}", self.settings),
                Route(f"/ui{SETTINGS_PATH}/save", self.save_settings, methods=["POST"], max_body_size=SETTINGS_BODY)]

    async def settings(self, request: Request) -> Response:
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        return self._settings_page(session, await asyncio.to_thread(load_saved, self.state))

    def _settings_page(self, session: Session, saved: Saved, status: int = 200, *, shown: Mapping[str, Any] | None = None,
                       errors: Mapping[str, str] | None = None, messages: Iterable[tuple[str, str]] = (),
                       typed: bool = False, digest: str = "") -> Response:
        """`shown`: what the fields hold instead of the saved values; `errors`: what is wrong with it; `typed`: a password
        was typed, and this page does not have it; `digest`: of the page that was sent, when it is shown again."""
        shown, errors = shown or {}, errors or {}

        def row(f: Field) -> Row:
            return Row(f, shown.get(f.key, forms.as_text(f, saved.values[f.key])), errors.get(f.key, ""))

        when, by = saved.password or ("", None)
        password = Row(PASSWORD, error=errors.get(PASSWORD.key, ""),
                       set_info=f"set on {self.when(when)}{f' by {by}' if by else ''}" if when else "",
                       note=texts.NOT_KEPT if typed else "" if when else NO_PASSWORD_YET)
        return self.page(
            "voiceapps/form.html", session, status, title=TITLE, topic="remote-settings", related=[("phones", "Phones")],
            buttons=[SAVE, SET_TO_DEFAULT, TEST_ACCOUNT],
            messages=[*messages, *([("warning", saved.problem)] if saved.problem else [])],
            groups=[Group("Remote Control Account Information", [row(ACCOUNT), password]),
                    Group("Live View Information", [row(LIVE)], parameters=True),
                    *(forms.unusable([ACCOUNT, LIVE], saved.settings, saved.values) if saved.problem else [])],
            save=f"{SETTINGS_PATH}/save", digest=digest or saved.digest)

    async def save_settings(self, request: Request) -> Response:
        """The three buttons. Only Save writes; a password is sent to CUCM only when everything else is right."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self.read_form(request, session, back=SETTINGS_PATH, max_size=SETTINGS_BODY, max_part_size=4096)
        if refused is not None:
            return refused
        action = form.get("action")
        saved = await asyncio.to_thread(load_saved, self.state)
        given = forms.read(FIELDS, form, check=self._why_not)
        if given.absent:
            return self.refusal(request, 400, "The form is not complete.")
        password = str(form.get(PASSWORD.name) or "")
        digest = str(form.get("digest") or "")
        testing = action == TEST_ACCOUNT.action
        if action not in (TEST_ACCOUNT.action, SET_TO_DEFAULT.action) and digest != saved.digest:
            return self._settings_changed(session, saved, typed=bool(password))

        def again(status: int, errors: Mapping[str, str] | None = None, said: str = "", *,
                  messages: Iterable[tuple[str, str]] = (), shown: Mapping[str, Any] = given.texts) -> Response:
            """The page as it was typed, without the password. `said`: instead of the mistakes in the Status box."""
            if errors or said:
                line = f"{SAVE_FAILED} {said}" if said else forms.refused(errors, FIELDS)
                messages = [("error", line.removeprefix(f"{SAVE_FAILED} ") if testing else line)]
            return self._settings_page(session, saved, status, shown=shown, errors=errors, messages=messages,
                                       typed=bool(password), digest=digest)

        if action == SET_TO_DEFAULT.action:  # nothing is saved
            suggested = {f.key: forms.as_text(f, f.default) for f in FIELDS if f.has_default}
            return again(200, messages=[("warning", texts.SUGGESTED)], shown={**given.texts, **suggested})
        if given.errors:
            return again(400, given.errors)
        changes = forms.to_write({key: given.values[key] for key in DEFAULTS}, saved.settings, DEFAULTS)
        if not testing and not changes and not password:
            session.flash.append(("info", texts.NO_CHANGE))
            return self._redirect(SETTINGS_PATH)
        try:
            candidate = _whole(self.state.cfg, {**saved.settings, **changes})
        except ConfigError as exc:
            return again(400, said=f"The complete configuration is refused ({exc}).")

        user = candidate.phones.control_user
        if password or testing or USER in changes:
            if user and user.casefold() == self.state.shared.api_user.casefold():
                return again(400, {USER: SAME_ACCOUNT})
            if not user and (password or testing):
                return again(400, {USER: NO_REMOTE_ACCOUNT})
        warnings: list[tuple[str, str]] = []
        if user and (password or testing or USER in changes):
            sent = password
            if not sent:
                if saved.password and user.casefold() != str(saved.settings.get(USER) or "").casefold():
                    return again(400, {PASSWORD.key: PASSWORD_AGAIN})
                sent = await self._stored_password() if saved.password else None
                if not sent:
                    return again(400, {PASSWORD.key: PASSWORD_NEEDED})
            result = await self._remote_check(session, user, sent)
            del sent
            if not result.ok:
                return again(result.status, {result.field: result.text} if result.field else None, result.text)
            warnings = [("warning", warning) for warning in result.warnings]
            if testing:
                return again(200, messages=[*warnings, ("info", result.text), ("info", texts.NOTHING_SAVED)])

        written = await asyncio.to_thread(self._write_settings, digest, changes, password, session.userid)
        if written is None:
            return again(500, said=NOT_WRITTEN)
        if not written:
            return self._settings_changed(session, await asyncio.to_thread(load_saved, self.state), typed=bool(password))
        log.info("%s saved “%s”: %s", session.userid, TITLE, "; ".join([
            *(f"{key} back to its default" if value is None else f"{key} = {value!r}" for key, value in changes.items()),
            *([f"a new {PASSWORD.label}"] if password else [])]))
        session.flash += [("info", texts.UPDATED), *warnings]
        try:
            await self.state.apply_settings()
        except (ConfigError, StoreError, sqlite3.Error) as exc:
            log.exception("the settings saved could not be applied")
            session.flash.append(("error", NOT_APPLIED.format(reason=exc)))
        return self._redirect(SETTINGS_PATH)

    def _settings_changed(self, session: Session, saved: Saved, *, typed: bool) -> Response:
        """Somebody else saved the settings while the page was open: the page again, with their values. No name is said: a
        value put back to its default leaves nothing in the database that tells who did it."""
        log.warning("%s saved “%s” over settings changed meanwhile: refused", session.userid, TITLE)
        return self._settings_page(session, saved, 409, typed=typed,
                                   messages=[("error", texts.changed_meanwhile("This configuration"))])

    def _why_not(self, f: Field, value: Any) -> str | None:
        """What config.py refuses in one setting. (A number has its limits; the password has its own checks.)"""
        if f is ACCOUNT:
            try:
                config_mod.parse({}, self.state.cfg.path, {f.key: value})
            except ConfigError:
                return f.error
            return None if valid_userid(value) else f.error
        return None

    def _write_settings(self, shown_digest: str, changes: dict[str, Any], password: str, by: str) -> bool | None:
        """Write, unless the settings changed since the check (False), in one worker thread right after reading them again.
        None: the database refused."""
        store = self.state.store
        try:
            if _digest(store.settings(), store.secret_info(REMOTE_PASSWORD)) != shown_digest:
                return False
            store.set_settings(changes, by, {REMOTE_PASSWORD: password} if password else None)
        except (StoreError, sqlite3.Error) as exc:
            log.error("%s: saving “%s” failed: %s", by, TITLE, exc)
            return None
        return True

    async def _stored_password(self) -> str | None:
        """The saved password (for the account it was saved for), None if none."""
        try:
            return await asyncio.to_thread(self.state.store.secret, REMOTE_PASSWORD)
        except sqlite3.Error:  # not readable now: it must be typed
            return None

    async def _remote_check(self, session: Session, user: str, password: str) -> CheckResult:
        """The remote control account, tested as the phones will check it: what it is in CUCM and
        which phones it controls (AXL, with voice-apps' account), then its password with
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
                               field=PASSWORD.key, status=429)
        if not valid_password(password):
            return CheckResult(False, PASSWORD_UNUSABLE, field=PASSWORD.key)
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
                            result.text = result.text.replace("{count}", str(count)).replace("{limit}", str(LIMIT))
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
                        field=PASSWORD.key, status=429, detail="throttled")
            finally:
                self._testing.discard(flight)
            log.info("remote control account test by %s: account %s: %s", who, user, result.detail)
            return result

        result = await self.bounded(session, work())
        return CheckResult(False, CHECK_SLOW, status=503) if result is None else result

    async def _remote_check_now(self, cucm: CucmClients, user: str, password: str) -> CheckResult:
        try:
            account = await read_account(cucm.axl, user, cucm.publisher)
            groups = await account_groups(cucm.axl, user, account.kind)
        except Exception as exc:  # noqa: BLE001 - said on the page
            return CheckResult(False, REMOTE_READ_FAILED.format(user=user, reason=self.state.explain(exc, READING_ACCOUNT)),
                               detail=f"axl: {exc}")
        self.state.told(account)  # the pages then say the same, before Voice Apps reads the lists again
        kind, controlled = account.kind, account.controlled
        problem = account_problem(account)
        if problem:
            return CheckResult(False, problem, field=USER, detail=f"account: {kind}, "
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
            return CheckResult(False, PASSWORD_UNUSABLE, field=PASSWORD.key, detail="unusable (not sent)")
        if outcome == authurl.UNAUTHORIZED:
            return CheckResult(False, REMOTE_REFUSED.replace("{user}", user).replace("{device}", device),
                               field=PASSWORD.key, refused=True, detail=f"refused for {device}")
        if outcome == authurl.ERROR:
            return CheckResult(False, REMOTE_ERROR.format(user=user, device=device), detail=f"ERROR for {device}")
        count = texts.plural("{count} device", "{count} devices", len(controlled)).format(count=len(controlled))
        result = CheckResult(True, REMOTE_OK.format(user=user, device=device, count=count), authenticated=True,
                             detail=f"ok ({kind}, {len(controlled)} controlled, {len(groups)} group(s))")
        if groups:
            result.warnings.append(REMOTE_GROUPS.format(user=user, groups=", ".join(f"“{g}”" for g in groups)))
        return result
