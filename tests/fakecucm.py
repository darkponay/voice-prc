"""CUCM for the tests: what it answers through AXL and RisPort70 (cucm.clients.CucmClients, without a network), and
Cisco PRC's state when cisco-apps has already given its settings."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

from ciscoapps_client.testing import FakeCiscoApps

from ciscoprc import config
from ciscoprc.cucm.risport import Selection
from ciscoprc.server import State
from ciscoprc.store import Store

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
SITE = "https://testserver"
BASE = f"{SITE}/ui"
API_USER, API_PASSWORD = "cisco-apps-api", "Axl-Pa55word!"  # FakeCiscoApps' (password=True)
CONTROL_USER, CONTROL_PASSWORD = "cisco-prc-remote", "Remote-Secret-42!"


class Axl:
    """sql_all answers by what the query reads; `fail`: the exception it raises instead."""

    def __init__(self, rows=(), apps=(), ends=(), app_devices=(), end_devices=(), groups=()):
        self.answers = {"FROM device d": list(rows), "FROM applicationuser au": list(apps),
                        "FROM enduser eu": list(ends), "FROM applicationuserdevicemap": list(app_devices),
                        "FROM enduserdevicemap": list(end_devices), "dirgroupmap": list(groups)}
        self.queries: list[str] = []
        self.version = "15.0.1.12900(234)"
        self.fail: Exception | None = None
        self.gate: asyncio.Event | None = None  # the answers wait for it

    async def _answer(self):
        if self.gate is not None:
            await self.gate.wait()
        if self.fail is not None:
            raise self.fail

    async def ccm_version(self):
        await self._answer()
        return self.version

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        assert "{paging}" in query and "{names}" not in query
        await self._answer()
        for marker in ("applicationuserdevicemap", "enduserdevicemap", "dirgroupmap"):
            if marker in query:
                return self.answers[f"FROM {marker}" if "devicemap" in marker else marker]
        for marker in ("FROM applicationuser au", "FROM enduser eu", "FROM device d"):
            if marker in query:
                return self.answers[marker]
        raise AssertionError(query)


class Ris:
    """RisPort70: each query takes the next of `answers`, then nothing is registered."""

    def __init__(self):
        self.answers: list[Selection | Exception] = []
        self.asked: list[list[str]] = []

    async def select(self, names):
        self.asked.append(list(names))
        answer = self.answers.pop(0) if self.answers else Selection({})
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeCucm:
    """What makes the clients (State's `clients`): `made` holds each one, `closed` says which were closed since. Every
    publisher has the same `axl` and `ris`, unless `by_host` gives it its own."""

    def __init__(self, axl=None, ris=None):
        self.axl, self.ris = axl or Axl(), ris or Ris()
        self.by_host: dict[str, tuple[Axl, Ris]] = {}
        self.made: list[FakeClients] = []
        self.fail: Exception | None = None  # e.g. a certificate that cannot be loaded

    def __call__(self, settings, guard):
        if self.fail is not None:
            raise self.fail
        self.made.append(FakeClients(self, settings, guard))
        return self.made[-1]

    @property
    def closed(self):
        return [clients.closed for clients in self.made]


class FakeClients:
    def __init__(self, cucm, settings, guard):
        self.publisher, self.user, self.password = settings.publisher, settings.api_user, settings.password
        self.version, self.ca_pem, self.guard, self.tls = settings.axl_version, settings.ca_pem, guard, True
        self.axl, self.ris = cucm.by_host.get(settings.publisher, (cucm.axl, cucm.ris))
        self.closed = False

    async def aclose(self):
        assert not self.closed
        self.closed = True


def settings_of(fake):
    """cisco-apps' settings now, as Cisco PRC gets them."""
    return asyncio.run(fake.client().settings())


def make_state(tmp_path, *, socket=True, fake=None, cucm=None, told=True, settings=None, password=None, **more):
    """Cisco PRC's state, from the example file: its database in `tmp_path`, listening on the socket (Apache's way in) or
    on TCP; its config page at BASE. `told`: cisco-apps' settings are known, as after a first run. `settings` and
    `password`: what the config page saved, and the remote control account's password. (`cucm`: a FakeCucm.)"""
    fake = fake or FakeCiscoApps("cisco-prc", password=True)
    store = Store(tmp_path / "db")
    if told:
        store.keep_shared_settings(settings_of(fake).dump())
    if settings or password:
        store.set_settings(settings or {}, by="axluser", secrets={"remote_password": password} if password else None)
    cfg = config.load(EXAMPLE, settings)
    cfg = dataclasses.replace(cfg, web=dataclasses.replace(
        cfg.web, listen_socket="/run/cisco-prc/http.sock" if socket else "", admin_base_url=BASE))
    return State(cfg, store=store, apps=fake.client(), clients=cucm or FakeCucm(), **more)
