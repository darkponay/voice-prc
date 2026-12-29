"""Command line.

    voice-prc settings                   every setting the config page sets: its value, and where it comes from (the
                                         config page or the default); the remote control account's password: where only
    voice-prc check                      test the host's common login (voice-apps), the remote control account in CUCM,
                                         the phones as voice-apps gives them, and the database. --login: without CUCM
    voice-prc phones [TEXT]              the desk phones (all, or those whose name, description or number holds
                                         TEXT): their registration and whether the remote control account controls
                                         them
    voice-prc screenshot SEP... FILE.png the phone's screen, saved as a PNG (as the Remote Control page shows it)
    voice-prc serve                      the service

Every setting but the bootstrap file's (/etc/voice-prc/config.toml) is set on the config page: no command changes one.
The login, the administrators, CUCM's settings and the time zone are voice-apps' ("voice-apps check" tests them).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

import httpx
from voiceapps_client import Refused, Settings, Unavailable, VoiceApps

from voiceprc import config as config_mod
from voiceprc.config import (
    BOOTSTRAP,
    PAGE_SETTINGS,
    REMOTE_MENU,
    SETTING_MENUS,
    Config,
    ConfigError,
    setting_menu,
)
from voiceprc.cucm.clients import BAD_CERTIFICATE, CucmClients, CucmNotSet, missing
from voiceprc.cucm.common import CommonPhones
from voiceprc.cucm.explain import ACCOUNT, COMMAND_SENDS, CONNECTION, explain
from voiceprc.cucm.phones import KINDS, Account, Inventory, Registration, account_problem, read_account
from voiceprc.cucm.soap import AuthGuard, CucmError
from voiceprc.phone.client import PhoneClient
from voiceprc.remote import FailureBook, Remote, RemoteError
from voiceprc.server import (
    ADDRESS_AGE,
    APP,
    NEW_AGE,
    NOT_GIVEN,
    REMOTE_PASSWORD,
    State,
    account_off,
    create_app,
    kept_settings,
    remote_account,
    saved_settings,
)
from voiceprc.store import Store, StoreError

log = logging.getLogger("voiceprc")

READ_SECONDS = 15.0  # a command waits this long for one answer of voice-apps about the phones
FIRST_READ_SECONDS = 45.0  # and this long in all, when voice-apps never read them


# ----- the config page's settings ------------------------------------------


def remote_password_text(store: Store) -> str:
    """Where the remote control account's password comes from, for voice-prc settings: never its value."""
    info = store.secret_info(REMOTE_PASSWORD)
    if info is None:
        return "not set"
    at, by = info
    return f"set on the config page {at}" + (f" by {by}" if by else "")


def origin_text(cfg: Config, key: str, info: Mapping[str, tuple[str, str | None]]) -> str:
    """Where a PAGE_SETTINGS value comes from: database (when, by whom) or default."""
    origin = cfg.origins.get(key, "default")
    if origin == "database" and key in info:
        at, by = info[key]
        return f"database (set on the config page {at}" + (f" by {by})" if by else ")")
    return origin


def _printable(text: str) -> str:
    """A value for the terminal: control characters as escapes, never sent as they are."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def setting_text(cfg: Config, key: str) -> str:
    """A setting's effective value, in TOML syntax."""
    section, name = key.split(".", 1)
    value = getattr(getattr(cfg, section), name)

    def toml(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, (tuple, list)):
            return "[" + ", ".join(toml(v) for v in value) + "]"
        if isinstance(value, (set, frozenset)):
            return "[" + ", ".join(toml(v) for v in sorted(value, key=str)) + "]"
        return json.dumps("" if value is None else str(value), ensure_ascii=False)

    return _printable(toml(value))


def settings_summary(cfg: Config) -> str:
    """One line for voice-prc check: where the settings come from."""
    counts = Counter(cfg.origins.get(key, "default") for key in PAGE_SETTINGS)
    return f"{counts['database']} set on the config page, {counts['default']} default (see \"voice-prc settings\")"


def refuse_root(database: Path) -> None:
    """As root, refuse to open a database that belongs to another user (the voice-prc user):
    files root would leave next to it (its -wal and -shm) could stop the service. Run the
    command line as that user: sudo -u voice-prc voice-prc ..."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    try:
        owner = database.parent.stat().st_uid
    except OSError:
        return  # not there yet: nothing of the service's to spoil
    if owner != 0:
        raise ConfigError(f"run voice-prc as the owner of {database.parent} (sudo -u voice-prc voice-prc ...), not as "
                          "root")


def effective_config(path: str | Path | None) -> Config:
    """The bootstrap file and the settings set on the config page (kept in the database). A
    new install has no database yet: the bootstrap file and the defaults."""
    cfg = config_mod.load(path)
    database = cfg.database.path
    refuse_root(database)
    if not database.exists():
        return cfg
    store = Store(database)
    try:
        overrides = store.settings()
    finally:
        store.close()
    return config_mod.load(path, overrides) if overrides else cfg


class CucmProblem(Exception):
    """CUCM did not do what a command asked: the text says why, and what to do."""


class Context:
    """The storage, voice-apps and the clients, opened only when a command needs them."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._apps: VoiceApps | None = None
        self._cucm: CucmClients | None = None
        self._store: Store | None = None
        self._shared: Settings | None = None
        self._common: CommonPhones | None = None
        self.warnings: list[str] = []  # what voice-apps could not read again in CUCM: what is shown is older
        self.login_problem = ""  # voice-apps did not answer: why (once shared() was called)

    @property
    def apps(self) -> VoiceApps:
        if self._apps is None:
            self._apps = VoiceApps(APP)
        return self._apps

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.cfg.database.path)
        return self._store

    async def shared(self) -> Settings:
        """voice-apps' settings now; if it does not answer, the ones it last gave to the service."""
        if self._shared is None:
            try:
                self._shared = await self.apps.settings()
            except Unavailable:
                self.login_problem = (f"voice-apps does not answer on {self.apps.socket}: nobody can log in (systemctl "
                                      "status voice-apps)")
                self._shared = kept_settings(self.store)
        return self._shared

    async def cucm(self) -> CucmClients:
        """PRC's own client of CUCM, with voice-apps' account. Raises CucmNotSet."""
        if self._cucm is None:
            shared = await self.shared()
            why = missing(shared)
            if why:
                raise CucmNotSet(why)
            try:
                self._cucm = CucmClients(shared, AuthGuard())
            except (OSError, ValueError) as exc:
                raise CucmNotSet(BAD_CERTIFICATE.format(reason=exc)) from None
        return self._cucm

    async def account(self) -> Account:
        """What CUCM itself says of the remote control account."""
        cucm = await self.cucm()
        with _said(cucm, ACCOUNT):
            return await read_account(cucm.axl, self.cfg.phones.control_user, cucm.publisher)

    async def inventory(self) -> Inventory:
        """The desk phones and what the remote control account controls, as voice-apps reads them in CUCM. A warning says
        it when they could not be read again just now."""
        shared = await self.shared()
        if not shared.publisher:
            raise CucmNotSet(missing(shared))
        if self._common is None:
            self._common = CommonPhones(self.apps)
        give_up = time.monotonic() + FIRST_READ_SECONDS
        while True:
            with _given():
                problem = await self._common.read(NEW_AGE, wait=READ_SECONDS)
            inventory = self._common.inventory(shared.publisher, self.cfg.phones.control_user, None)
            over, age = time.monotonic() >= give_up, self._common.age() or 0.0
            late = age > NEW_AGE + READ_SECONDS  # CUCM did not answer yet: the next answer has them, or says why not
            if inventory is not None and (problem or over or not late):
                if problem:
                    self.warnings.append(f"the phones could not be read again in CUCM: {problem}")
                elif late:
                    self.warnings.append("CUCM did not answer in time: the phones are as they were read "
                                         f"{round(age / 60)} minute(s) ago")
                return inventory
            if problem or over:
                raise CucmProblem(f"voice-apps has not read the phones in CUCM yet: {problem or 'try again in a moment'}")
            await asyncio.sleep(1)

    async def registrations(self, names: list[str]) -> dict[str, Registration]:
        """Where these phones are registered, by name (status "": CUCM knows of no registration). Without the ones that CUCM
        said nothing of, which a warning counts: they may be registered. After inventory()."""
        publisher, give_up = (await self.shared()).publisher, time.monotonic() + FIRST_READ_SECONDS
        while True:
            started = time.monotonic()
            with _given():
                problem = await self._common.locate(names, ADDRESS_AGE, wait=READ_SECONDS)
            known = {name: reg for name in names if (reg := self._common.registration(name, publisher)) is not None}
            in_vain = time.monotonic() - started >= READ_SECONDS  # CUCM did not answer yet: the next answer says why
            if known or problem or not in_vain or time.monotonic() >= give_up:
                break
        oldest = max((self._common.address_age(name) for name in known), default=0.0)
        if problem:
            self.warnings.append(f"where the phones are registered: {problem}")
        elif in_vain and oldest > ADDRESS_AGE + READ_SECONDS:
            self.warnings.append("CUCM did not answer in time: where the phones are registered is as it was "
                                 f"{round(oldest / 60)} minute(s) ago")
        elif len(known) < len(names):
            self.warnings.append(f"CUCM did not say where {len(names) - len(known)} of these phones are registered: try again "
                                 "in a minute (a phone may stay so when it was not connected since CUCM started, or when its "
                                 "CUCM server does not answer)")
        return known

    async def aclose(self) -> None:
        for client in (self._apps, self._cucm):
            if client is not None:
                await client.aclose()
        if self._store is not None:
            self._store.close()


@contextmanager
def _said(cucm: CucmClients, doing: str) -> Iterator[None]:
    """A failure of CUCM, as the pages say it."""
    try:
        yield
    except (CucmError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise CucmProblem(explain(exc, doing, host=cucm.publisher, user=cucm.user, version=cucm.version,
                                  again=COMMAND_SENDS)) from exc


@contextmanager
def _given() -> Iterator[None]:
    """A refusal of voice-apps to give CUCM's phones, as the pages say it."""
    try:
        yield
    except Unavailable as exc:
        raise CucmProblem(str(exc)) from exc
    except Refused as exc:
        raise CucmProblem(NOT_GIVEN.format(reason=exc)) from exc


def _warn(ctx: Context, indent: str = "", file: TextIO | None = None) -> None:
    for warning in ctx.warnings:
        print(f"{indent}WARNING: {warning}", file=file)
    ctx.warnings.clear()


# ----- the commands ---------------------------------------------------------


async def cmd_settings(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Every setting the config page sets, its value and where it comes from; the remote control
    account's password: only where it comes from, never what it is. Nothing is asked of CUCM, and
    nothing is changed: settings are changed on the config page only."""
    info = ctx.store.setting_info()
    print(f"Configuration file  {cfg.path}")
    for note in cfg.notes:
        print(f"WARNING: {note}")
    print("Origins: database = set on the config page; default = PRC's own")
    print()
    print("In config.toml only (PRC needs them before its database and pages exist; the installer writes them):")
    for key in BOOTSTRAP:
        print(f"  {key:<38} {setting_text(cfg, key)}")
    for menu in SETTING_MENUS:
        print()
        print(menu)
        for key in PAGE_SETTINGS:
            if setting_menu(key) == menu:
                print(f"  {key:<38} {setting_text(cfg, key):<32} {origin_text(cfg, key, info)}")
        if menu == REMOTE_MENU:
            print(f"  {'Remote control account password':<38} {remote_password_text(ctx.store)}")
    print()
    print("The administrators, CUCM's settings and the time zone: voice-apps (Navigation > Voice Apps Administration).")
    return 0


async def cmd_check(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Test the host's common login (voice-apps), CUCM as PRC uses it, and the database; 1 when something
    does not work. --login: not CUCM. The installer asks that several times in a row, and each time the account's
    password would be sent."""
    print(f"Configuration  {cfg.path}")
    for note in cfg.notes:
        print(f"               WARNING: {note}")
    print(f"Settings       {settings_summary(cfg)}")
    shared = await ctx.shared()
    if ctx.login_problem:
        print(f"Login          {ctx.login_problem}")
    else:
        zone = shared.timezone or "the server's"
        print(f"Login          voice-apps answers on {ctx.apps.socket}: CUCM publisher "
              f"{shared.publisher or 'not set up yet'}, time zone {zone}")
    works = not ctx.login_problem
    if not args.login:
        if ctx.login_problem and shared.version:
            print("CUCM           with the settings that voice-apps gave last:")
        # PRC's own questions to CUCM, then what it gets from voice-apps: one may work without the other.
        steps = [("CUCM", _check_account)] + ([("Phones", _check_phones)] if shared.publisher and works else [])
        for name, step in steps:
            try:
                await step(cfg, ctx)
            except (CucmNotSet, CucmProblem) as exc:
                print(f"{name:<14} {exc}")
                works = False
    # Opened by the settings above, or here.
    print(f"Database       {ctx.store.path}: OK")
    return 0 if works else 1


async def _check_account(cfg: Config, ctx: Context) -> None:
    """voice-prc check: PRC's own questions to CUCM (AXL), about the remote control account."""
    cucm = await ctx.cucm()
    with _said(cucm, CONNECTION):
        version = await cucm.axl.ccm_version()
    print(f"AXL            {cucm.axl.url}  OK as {cucm.user}, CUCM {version}")
    account = await ctx.account()
    if account.usable:
        print(f"Account        {account.user} ({REMOTE_MENU}): {KINDS[account.kind]}, {len(account.controlled)} desk phone(s) "
              "among its Controlled Devices")
    else:
        print(f"Account        {account.user or 'none'} ({REMOTE_MENU})")
    problem = account_off(remote_account(cfg, ctx.store.secret(REMOTE_PASSWORD), await ctx.shared())[2], account)
    if problem:
        print(f"               WARNING: {problem}")


async def _check_phones(cfg: Config, ctx: Context) -> None:
    """voice-prc check: the phones, as voice-apps gives them."""
    inventory = await ctx.inventory()
    print(f"Phones         {len(inventory.phones)} desk phone(s) in CUCM, {inventory.controlled_phones} controlled by the "
          "remote control account, as voice-apps reads them")
    if inventory.phones:
        found = await ctx.registrations([phone.name for phone in inventory.phones.values()])
        if not found:  # no phone can be reached
            raise CucmProblem("; ".join(ctx.warnings))
        print(f"Addresses      {sum(1 for reg in found.values() if reg.registered)} of the {len(inventory.phones)} desk phones "
              "registered")
    _warn(ctx, " " * 15)


async def cmd_phones(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """The desk phones, as the Remote Control pages list them: registration, IP address, and
    whether the remote control account controls them. Read-only."""
    inventory = await ctx.inventory()
    text = (args.text or "").casefold()
    phones = [phone for phone in sorted(inventory.phones.values(), key=lambda p: p.key)
              if not text or text in phone.name.casefold() or text in phone.description.casefold()
              or any(text in line.dn.casefold() for line in phone.lines)]
    found = await ctx.registrations([phone.name for phone in phones]) if phones else {}
    for phone in phones:
        reg = found.get(phone.name)
        where = ("not known now" if reg is None else "no registration known" if not reg.status
                 else f"{reg.status} {', '.join(reg.ips) or '-'}")
        control = "controlled" if inventory.controls(phone.name) else "NOT controlled"
        print(f"{phone.name:<16} {phone.model:<24} {where:<34} {control:<15} {phone.numbers or '-'}  {phone.description}")
    print(f"{len(phones)} of {len(inventory.phones)} desk phone(s); remote control account: "
          f"{cfg.phones.control_user or '(none)'}")
    problem = account_problem(inventory)
    if problem:
        print(f"WARNING: {problem}")
    _warn(ctx)
    return 0


async def cmd_screenshot(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """The phone's screen, saved as a PNG: what the Remote Control page shows, through the same checks (a desk phone,
    registered, that the remote control account controls). CUCM itself is asked about the account each time: this command
    knows nothing of what it said to the service."""
    phone = (await ctx.inventory()).get(args.device)
    if phone is None:
        _warn(ctx, file=sys.stderr)
        print(f"error: {args.device} is not a desk phone of CUCM", file=sys.stderr)
        return 1
    shared = await ctx.shared()
    why = remote_account(cfg, ctx.store.secret(REMOTE_PASSWORD), shared)[2]
    if why:
        print(f"error: {why}", file=sys.stderr)
        return 1
    # CUCM has just refused the account of Voice Apps, which waits before it sends its password again: so does PRC.
    if any("HTTP 401" in warning for warning in ctx.warnings):
        print(f"error: {'; '.join(ctx.warnings).rstrip('.')}. CUCM is not asked again, so that it does not lock the account",
              file=sys.stderr)
        return 1
    ctx.warnings.clear()  # who controls the phone is asked of CUCM now
    account = await ctx.account()
    if not account.controls(phone.name):
        print(f"error: {account_problem(account) or f'the remote control account does not control {phone.name}'}",
              file=sys.stderr)
        return 1
    reg = (await ctx.registrations([phone.name])).get(phone.name)
    if reg is None:
        print(f"error: PRC does not know where {phone.name} is registered: nothing is sent to it "
              f"({'; '.join(ctx.warnings)})", file=sys.stderr)
        return 1
    if not reg.registered or not reg.ips:
        print(f"error: {phone.name} is {'registered without an IP address' if reg.registered else 'not registered with CUCM'}",
              file=sys.stderr)
        return 1
    # As saved now: CUCM took its time, and another password, or another account, may have been saved meanwhile.
    user, password, why = saved_settings(cfg, ctx.store, shared)[1]
    if why or user.casefold() != account.user.casefold():
        print(f"error: {why or 'the remote control account was changed meanwhile: nothing was sent. Try again'}",
              file=sys.stderr)
        return 1
    remote = Remote(PhoneClient(user, password), book=FailureBook(ctx.store))  # counted with the service's refusals
    try:
        refusals = remote.book.count(user)
        if refusals:  # the service pauses after a refusal: this command does not send more meanwhile
            minutes = max(1, math.ceil(remote.book.ends_in(user) / 60))
            print(f"error: CUCM refused the remote control account {user} {refusals} time(s) in a row (the phones, a "
                  f"test of the account, or this command): nothing is sent with it for {minutes} more minute(s), so "
                  "that CUCM does not lock it. Check its password in CUCM meanwhile.", file=sys.stderr)
            return 1
        screen = await remote.screenshot(phone.name, reg.ips[0])
    except RemoteError as exc:
        if remote.refused is not None:
            print(f"error: {phone.name} refused the remote control account {user} ({remote.refused}): its password "
                  "is not the one CUCM has, or the account is locked. Counted with the service's refusals: nothing "
                  "more is sent with it for 30 minutes.", file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        await remote.aclose()
    Path(args.file).write_bytes(screen.picture.png)
    print(f"{phone.name} ({reg.ips[0]}): {screen.picture.width}x{screen.picture.height}, sent as "
          f"{screen.picture.source}, saved in {args.file}")
    return 0


# ----- serve ----------------------------------------------------------------


def serve(cfg: Config) -> int:
    import uvicorn  # noqa: PLC0415 - not needed by the other commands

    from voiceprc.web.views import AdminViews  # noqa: PLC0415

    for note in cfg.notes:
        log.warning("%s", note)
    state = State(cfg, store=Store(cfg.database.path), apps=VoiceApps(APP))
    if state.cucm is None:
        log.warning("%s", state.cucm_missing)
    if state.remote.client is None:
        log.warning("remote control is off: %s", state.remote.why)
    admin = None
    if cfg.web.admin_base_url:
        admin = AdminViews(state)
        log.info("config page enabled at %s", cfg.web.admin_base_url)
    where = (
        {"uds": cfg.web.listen_socket}
        if cfg.web.listen_socket
        else {"host": cfg.web.listen_host, "port": cfg.web.listen_port}
    )
    uvicorn.Server(
        uvicorn.Config(
            create_app(state, admin=admin),
            **where,
            proxy_headers=False,  # nothing here uses the client's address
            server_header=False,
            timeout_keep_alive=75,
            timeout_graceful_shutdown=25,  # a request in progress finishes within the unit's TimeoutStopSec=30
            access_log=False,  # Apache logs requests; PRC logs refusals and errors
            log_config=None,
        )
    ).run()
    return 0


# ----- argument parsing -----------------------------------------------------

COMMAND = "voice-prc"


class _HelpFormatter(argparse.HelpFormatter):
    """argparse's own, except that wrapping a help text never cuts "voice-prc" (the command,
    its user, its paths) at its hyphen: it is wrapped as one word, with a non-breaking hyphen."""

    HELD = COMMAND.replace("-", "‑")

    def _split_lines(self, text: str, width: int) -> list[str]:
        lines = super()._split_lines(text.replace(COMMAND, self.HELD), width)
        return [line.replace(self.HELD, COMMAND) for line in lines]

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        return super()._fill_text(text.replace(COMMAND, self.HELD), width, indent).replace(self.HELD, COMMAND)


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser with _HelpFormatter; add_subparsers makes the subcommands' parsers
    of this class too."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _HelpFormatter)
        super().__init__(*args, **kwargs)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="voice-prc", description="PRC (Phone Remote Control)")
    parser.add_argument("-c", "--config", help="the bootstrap file (default: $VOICE_PRC_CONFIG or /etc/voice-prc/config.toml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show progress messages")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "settings", help="every setting the config page sets: its value and where it comes from (never a password)"
    ).set_defaults(func=cmd_settings)
    p = sub.add_parser("check", help="test the common login (voice-apps), CUCM, the phones and the database")
    p.add_argument("--login", action="store_true",
                   help="only the login and the database: nothing is sent to CUCM (the installer uses it)")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("phones", help="the desk phones: registration, and whether the remote control account controls "
                                      "them")
    p.add_argument("text", nargs="?", help="only the phones whose name, description or number holds this text")
    p.set_defaults(func=cmd_phones)
    p = sub.add_parser("screenshot", help="save a phone's screen as a PNG (as the Remote Control page shows it)")
    p.add_argument("device", help="the phone's device name (SEP...)")
    p.add_argument("file", help="the PNG file to write")
    p.set_defaults(func=cmd_screenshot)

    sub.add_parser("serve", help="run the service").set_defaults(func=None)
    return parser


async def _run(cfg: Config, args: argparse.Namespace) -> int:
    ctx = Context(cfg)
    try:
        return await args.func(cfg, args, ctx)
    finally:
        await ctx.aclose()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose or args.command == "serve" else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s" if args.command == "serve" else "%(levelname)s %(message)s",
    )
    # httpx logs every request URL at INFO; keep that out of normal output.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = effective_config(args.config)
        if args.command == "serve":
            return serve(cfg)
        return asyncio.run(_run(cfg, args))
    except (ConfigError, StoreError, CucmNotSet, CucmProblem) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"error: database {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
