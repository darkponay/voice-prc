"""cisco-apps' settings, taken while the service runs: CUCM's clients replaced without a restart, the reads in progress, the
memory of a refused password, a start without cisco-apps, a CUCM that is not set up; and the remote control account, applied
as soon as it is saved (inuse.py, cucm/clients.py, server.State)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import sqlite3

import httpx
import pytest
from ciscoapps_client import Settings
from ciscoapps_client.testing import PUBLISHER, FakeCiscoApps

from ciscoprc import server as server_module
from ciscoprc.cucm import clients as clients_module
from ciscoprc.cucm import phones
from ciscoprc.cucm.axl import AxlClient
from ciscoprc.cucm.clients import CucmClients, CucmNotSet, Guards, connection, missing
from ciscoprc.cucm.risport import RisClient, Selection
from ciscoprc.cucm.soap import AUTH_RETRY_SECONDS
from ciscoprc.inuse import InUse
from ciscoprc.server import NO_PASSWORD, State, kept_settings
from tests.fakecucm import (
    API_PASSWORD,
    API_USER,
    CONTROL_PASSWORD,
    CONTROL_USER,
    Axl,
    FakeCucm,
    Ris,
    make_state,
    settings_of,
)
from tests.test_phone_web import registration
from tests.test_phones import row
from tests.test_remote import FakePhones

PHONE, OTHER = "SEP00AA00000001", "SEP00AA00000002"
OTHER_PUBLISHER = "other-pub.example.test"
CONTROL = {"phones.control_user": CONTROL_USER}


def cluster(*names, controlled=()):
    """A CUCM with these phones, all registered."""
    axl = Axl(rows=[row(n, 1, "1001") for n in names], apps=[{"pk": "1", "userid": CONTROL_USER}],
              app_devices=[{"devicename": n} for n in controlled])
    ris = Ris()
    ris.answers = [Selection({n: registration(n) for n in names})] * 20
    return axl, ris


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.005)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def running(state, work):
    """`work`, an async function, while the service's jobs run."""
    async def go():
        jobs = asyncio.create_task(state.run())
        try:
            await work()
        finally:
            jobs.cancel()
            await asyncio.gather(jobs, return_exceptions=True)

    asyncio.run(go())


async def saved(state, fake, **values):
    """Somebody saves CUCM's settings on Cisco Apps Administration, and a page of Cisco PRC is opened: seen at once."""
    fake.set_cucm(**values)
    await state.apps.session(fake.log_in())
    await until(lambda: state.shared.version == fake.version and not state._changing.locked())


@pytest.fixture
def fake():
    return FakeCiscoApps("cisco-prc", password=True, timezone="Europe/Paris")


@pytest.fixture
def make(tmp_path, fake):
    """make_state in tmp_path, with `fake`; closed at the end."""
    made = []

    def make(cucm=None, **more):
        made.append(make_state(tmp_path, fake=fake, cucm=cucm or FakeCucm(*cluster(PHONE, controlled=[PHONE])), **more))
        return made[-1]

    yield make
    for state in made:
        with contextlib.suppress(sqlite3.Error):
            state.store.close()


# ----- what is replaced while in use ------------------------------------------------------------


class Thing:
    closed = 0

    async def aclose(self):
        self.closed += 1


def test_a_client_replaced_is_closed_at_the_end_of_its_last_use():
    async def go():
        idle = InUse(Thing())
        await idle.retire()
        assert idle.thing.closed == 1
        busy = InUse(Thing())
        async with busy.use() as first:
            async with busy.use():
                await busy.retire()
            assert first.closed == 0
        assert first.closed == 1
        failing = InUse(Thing())
        with pytest.raises(ValueError):
            async with failing.use():
                await failing.retire()
                raise ValueError
        assert failing.thing.closed == 1

    asyncio.run(go())


# ----- the clients ------------------------------------------------------------------------------


def test_the_clients_are_made_of_cisco_apps_settings(fake):
    settings = settings_of(fake)
    clients = CucmClients(settings, Guards().of(settings))
    assert clients.axl.url == f"https://{PUBLISHER}:8443/axl/" and clients.axl.version == "15.0"
    assert clients.ris.nodes == (PUBLISHER,) and clients.axl._guard is clients.ris._guard is clients.guard
    basic = clients.axl._http.headers.get("Authorization") or ""
    assert not basic or base64.b64decode(basic[6:]).decode() == f"{API_USER}:{API_PASSWORD}"
    asyncio.run(clients.aclose())


def test_what_the_clients_are_made_of():
    base = Settings(version=3, publisher=PUBLISHER, api_user=API_USER, password=API_PASSWORD, timezone="UTC")
    same = Settings(version=4, publisher=PUBLISHER, api_user=API_USER, password=API_PASSWORD, timezone="Asia/Tokyo")
    assert connection(base) == connection(same)
    assert API_PASSWORD not in repr(connection(base))
    for changed in ({"publisher": OTHER_PUBLISHER}, {"password": "x"}, {"api_user": "x"}, {"axl_version": "14.0"},
                    {"ca_pem": "pem"}, {"renewed_pem": "pem"}):
        other = Settings(**{**{k: getattr(base, k) for k in ("version", "publisher", "api_user", "password")}, **changed})
        assert connection(other) != connection(base), changed


@pytest.mark.parametrize("settings, text", [
    (Settings(), clients_module.NOT_TOLD),
    (Settings(version=1), clients_module.NOT_SET_UP),
    (Settings(version=1, publisher=PUBLISHER), clients_module.NO_ACCOUNT),  # cucm_password is not true for Cisco PRC
    (Settings(version=1, publisher=PUBLISHER, api_user=API_USER), clients_module.NO_ACCOUNT),
    (Settings(version=1, publisher=PUBLISHER, api_user=API_USER, password="x"), ""),
])
def test_what_is_missing_to_read_cucm(settings, text):
    assert missing(settings) == text


def test_a_refused_password_is_remembered_whatever_the_clients():
    def settings(**changes):
        return Settings(**{"version": 1, "publisher": PUBLISHER, "api_user": API_USER, "password": "old", **changes})

    guards = Guards()
    refused = guards.of(settings())
    refused.refused, refused._refused_at = "HTTP 401", refused._clock()
    assert guards.of(settings(ca_pem="new certificate")) is refused
    assert guards.of(settings(api_user=API_USER.upper(), publisher=PUBLISHER.upper())) is refused  # the same account
    corrected = guards.of(settings(password="new"))
    assert corrected is not refused and corrected.retry_in() is None
    assert guards.of(settings()) is refused  # the old one typed again
    guards.of(settings(password="new"))
    refused._refused_at -= AUTH_RETRY_SECONDS
    assert not guards.of(settings()).retry_in()  # its pause is over: one request tries again
    assert len(guards._guards) <= 2


# ----- the settings change while the service runs -----------------------------------------------


def test_the_first_start_reads_cucm_as_soon_as_cisco_apps_gives_its_settings(make, fake, caplog):
    caplog.set_level(logging.INFO)
    fake.down = True
    state = make(told=False)
    assert state.cucm is None and state.cucm_missing == clients_module.NOT_TOLD
    assert state.health()["ready"] is False and state.health()["CUCM"] == clients_module.NOT_TOLD

    async def work():
        await until(lambda: "waiting" in state.jobs.get("phones", {}))
        assert "failures" not in state.jobs["phones"]
        fake.down = False
        await state.take_settings(await state.apps.settings())  # what the watch does at its next try
        await until(lambda: state.registrations_at is not None)
        assert state.health()["ready"] is True and state.health()["phones"] == 1
        assert state.health()["CUCM"] == "set up"

    running(state, work)
    assert Settings.load(state.store.shared_settings()) == settings_of(fake)
    assert "account cisco-apps-api, time zone Europe/Paris" in caplog.text and API_PASSWORD not in caplog.text


def test_a_start_without_cisco_apps_reads_cucm_with_the_settings_it_last_gave(make, fake):
    state = make()
    fake.down = True

    async def work():
        await until(lambda: state.registrations_at is not None)
        assert state.inventory.phones and state.cucm.thing.publisher == PUBLISHER
        assert state.health()["login (cisco-apps)"] == "does not answer" and state.health()["ready"] is False
        fake.down = False
        fake.set_cucm()  # it answers again, with the same settings of CUCM: the watch's next question
        await state.take_settings(await state.apps.settings())
        assert state._make_clients.closed == [False] and state.health()["ready"] is True

    running(state, work)


def test_settings_kept_that_cannot_be_read_are_asked_again(make, caplog):
    state = make()
    state.store.keep_shared_settings("{not json")  # changed by hand: no failed start
    assert kept_settings(state.store) == Settings() and "are not readable" in caplog.text


def test_a_new_password_replaces_the_clients_and_the_read_in_progress_ends_with_the_old_ones(make, fake):
    cucm = FakeCucm(*cluster(PHONE, controlled=[PHONE]))
    state = make(cucm)

    async def work():
        await until(lambda: state.registrations_at is not None)
        cucm.axl.gate = asyncio.Event()
        reading = asyncio.create_task(state.load_phones())
        await settle()
        read_at = state.inventory.loaded_at
        await saved(state, fake, password="New-Pa55word!")
        old, new = cucm.made
        assert (old.password, new.password) == (API_PASSWORD, "New-Pa55word!")
        assert state.cucm.thing is new and not old.closed  # its read is not cut
        assert state.inventory.phones  # and the pages keep the phones meanwhile
        cucm.axl.gate.set()
        await reading
        assert old.closed and not new.closed
        await until(lambda: state.inventory.loaded_at > read_at and "ok_at" in state.jobs["phones"])

    running(state, work)


def test_the_jobs_read_again_at_once_when_the_settings_change(make, fake):
    cucm = FakeCucm(*cluster(PHONE, controlled=[PHONE]))
    state = make(cucm)

    async def work():
        await until(lambda: state.registrations_at is not None)
        await asyncio.sleep(0.05)
        queries, asked = len(cucm.axl.queries), len(cucm.ris.asked)
        await saved(state, fake, axl_version="14.0")
        await until(lambda: len(cucm.axl.queries) > queries and len(cucm.ris.asked) > asked)  # not in 5 minutes
        assert state.cucm.thing.version == "14.0" and cucm.closed == [True, False]

    running(state, work)


def test_the_time_zone_alone_keeps_the_clients(make, fake):
    cucm = FakeCucm(*cluster(PHONE))
    state = make(cucm)

    async def work():
        await until(lambda: state.registrations_at is not None)
        queries = len(cucm.axl.queries)
        fake.timezone = "Asia/Tokyo"
        await saved(state, fake)
        assert state.shared.timezone == "Asia/Tokyo"
        await asyncio.sleep(0.05)
        assert cucm.closed == [False] and len(cucm.axl.queries) == queries

    running(state, work)


def test_another_publisher_empties_the_list_until_its_phones_are_read(make, fake):
    """Nothing may go to an address that another CUCM gave, nor to a phone the account controls there only."""
    cucm = FakeCucm(*cluster(PHONE, controlled=[PHONE]))
    axl, ris = cucm.by_host[OTHER_PUBLISHER] = cluster(OTHER, controlled=[OTHER])
    state = make(cucm, settings=CONTROL, password=CONTROL_PASSWORD, phones=lambda user, password: FakePhones())

    async def work():
        await until(lambda: state.registrations_at is not None)
        assert state.registration(PHONE) is not None
        axl.gate = asyncio.Event()
        cucm.axl.gate = asyncio.Event()
        late = asyncio.create_task(state.load_phones())  # of the first CUCM: it will answer after the change
        await settle()
        await saved(state, fake, publisher=OTHER_PUBLISHER)
        assert state.inventory is None and state.registrations == {} and state.registrations_at is None
        assert state.health()["ready"] is False
        cucm.axl.gate.set()
        await late
        assert state.inventory is None  # what the first CUCM answered meanwhile is dropped
        axl.gate.set()
        await until(lambda: state.registrations_at is not None)
        assert set(state.inventory.phones) == {OTHER} and state.registration(OTHER) is not None
        assert state.registration(PHONE) is None and cucm.closed == [True, False]

    running(state, work)


def test_registrations_read_in_the_cucm_before_are_dropped(make, fake):
    cucm = FakeCucm(*cluster(PHONE))
    state = make(cucm)
    gate = asyncio.Event()

    async def go():
        await state.load_phones()

        async def slow(names):
            await gate.wait()
            return Selection({PHONE: registration(PHONE)})

        cucm.ris.select = slow
        reading = asyncio.create_task(state.load_registrations())
        await settle()
        fake.set_cucm(publisher=OTHER_PUBLISHER)
        await state.take_settings(await state.apps.settings())
        gate.set()
        await reading
        assert state.registrations == {} and state.registrations_at is None

    asyncio.run(go())


def test_cisco_apps_not_set_up_any_more_changes_nothing(make, fake, monkeypatch, caplog):
    """Installed again, its wizard not done yet: the settings it gave before stay in use."""
    monkeypatch.setattr("ciscoapps_client.WATCH_SECONDS", 0.02)
    cucm = FakeCucm(*cluster(PHONE))
    state = make(cucm)

    async def work():
        await until(lambda: state.registrations_at is not None)
        fake.set_cucm(publisher="", api_user="", password="")
        await until(lambda: "CUCM is no longer set up in cisco-apps" in caplog.text)
        await asyncio.sleep(0.1)
        assert state.cucm is not None and state.shared.publisher == PUBLISHER and cucm.closed == [False]

    running(state, work)


def test_cucms_account_taken_away_stops_the_reads_until_it_is_given_again(make, fake, caplog):
    cucm = FakeCucm(*cluster(PHONE))
    state = make(cucm)

    async def work():
        await until(lambda: state.registrations_at is not None)
        account = {key: fake.cucm[key] for key in ("api_user", "password")}
        await saved(state, fake, api_user="", password="")  # cucm_password no longer in the product file
        assert state.cucm is None and state.cucm_missing == clients_module.NO_ACCOUNT and cucm.closed == [True]
        await until(lambda: state.jobs.get("phones", {}).get("waiting"))
        with pytest.raises(CucmNotSet, match="gives Cisco PRC no CUCM account"):
            async with state.cucm_in_use():
                pass
        assert await state.still_controls(PHONE) is None and state.cucm_retry_at() is None
        await state.reload_phones()  # a page asks for the phones: nothing to ask, no error
        await saved(state, fake, **account)
        await until(lambda: "phones refresh works again" in caplog.text)
        assert set(state.inventory.phones) == {PHONE}

    caplog.set_level(logging.INFO)
    running(state, work)
    assert "phones refresh waiting: cisco-apps gives Cisco PRC no CUCM account" in caplog.text


def test_a_certificate_that_cannot_be_loaded_is_said_and_corrected_live(make, fake):
    cucm = FakeCucm(*cluster(PHONE))
    state = make(cucm)

    async def go():
        cucm.fail = ValueError("no PEM")
        fake.set_cucm(ca_pem="broken")
        await state.take_settings(await state.apps.settings())
        assert state.cucm is None and "cannot be loaded (no PEM)" in state.cucm_missing
        cucm.fail = None
        fake.set_cucm(ca_pem="")
        await state.take_settings(await state.apps.settings())
        assert state.cucm.thing.ca_pem == "" and state.cucm_missing == ""

    asyncio.run(go())


def test_an_error_while_taking_the_settings_leaves_them_to_be_taken_again(make, fake, monkeypatch):
    """The watch calls take_settings again after an error: a second call finishes the first one."""
    state = make()
    real = state.store.keep_shared_settings

    def fails(text):
        raise sqlite3.OperationalError("disk full")

    async def go():
        fake.set_cucm(password="New-Pa55word!")
        settings = await state.apps.settings()
        monkeypatch.setattr(state.store, "keep_shared_settings", fails)
        with pytest.raises(sqlite3.OperationalError):
            await state.take_settings(settings)
        monkeypatch.setattr(state.store, "keep_shared_settings", real)
        await state.take_settings(settings)
        assert state.cucm.thing.password == "New-Pa55word!" and state._make_clients.closed == [True, False]
        assert kept_settings(state.store).password == "New-Pa55word!"

    asyncio.run(go())


# ----- a password that CUCM refuses -------------------------------------------------------------


class Network:
    """CUCM's HTTP: the password `good` is accepted. `sent`: (host, service, password) of each request."""

    def __init__(self, good=API_PASSWORD):
        self.good = good
        self.sent = []

    def __call__(self, request):
        user, password = base64.b64decode(request.headers["Authorization"][6:]).decode().split(":", 1)
        assert user == API_USER
        self.sent.append((request.url.host, "axl" if "/axl/" in request.url.path else "ris", password))
        if password != self.good:
            return httpx.Response(401)
        return httpx.Response(200, text='<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body><r><return>'
                                        "</return></r></e:Body></e:Envelope>")

    def clients(self, settings, guard):
        made = CucmClients(settings, guard)
        login = (settings.api_user, settings.password)
        transport = httpx.MockTransport(self)
        made.axl = AxlClient(settings.publisher, *login, guard=guard, transport=transport)
        made.ris = RisClient((settings.publisher,), *login, guard=guard, transport=transport)
        return made


def test_a_refused_password_is_sent_once_and_a_corrected_one_at_once(make, fake, caplog):
    net = Network(good="New-Pa55word!")  # changed in CUCM, not in cisco-apps yet
    state = make(net.clients)

    async def work():
        await until(lambda: state.jobs.get("phones", {}).get("paused"))
        await state.reload_phones()  # the pages ask too: not sent
        assert [password for *_, password in net.sent] == [API_PASSWORD]
        assert state.cucm_retry_at() is not None and state.health()["ready"] is False

        # The certificate is changed, then the same password is saved again: still not sent.
        await saved(state, fake, axl_version="14.0")
        await asyncio.sleep(0.05)
        await saved(state, fake, password=API_PASSWORD)
        await asyncio.sleep(0.05)
        assert len(net.sent) == 1 and state.jobs["phones"]["paused"]

        # The right one: used at once, though the job's pause is not over.
        await saved(state, fake, password="New-Pa55word!")
        await until(lambda: state.inventory is not None)
        assert {password for *_, password in net.sent[1:]} == {"New-Pa55word!"} and state.cucm_retry_at() is None
        assert "paused" not in state.jobs["phones"]

        # The old one again by mistake: Cisco PRC remembers that CUCM refused it.
        count = len(net.sent)
        await saved(state, fake, password=API_PASSWORD)
        await until(lambda: state.jobs.get("phones", {}).get("paused"))
        assert len(net.sent) == count and state.inventory is not None  # the phones stay on the pages

    running(state, work)
    assert API_PASSWORD not in caplog.text and "New-Pa55word!" not in caplog.text


def test_one_request_tries_again_after_the_pause(make):
    net = Network(good="another")
    state = make(net.clients)

    async def go():
        for name in ("phones", "registrations"):
            state._inventory_read.set()
            state.inventory = phones.Inventory(phones={PHONE: phones.Phone(PHONE)})
            await state._once(name, 60, state.load_phones if name == "phones" else state.load_registrations)
        assert len(net.sent) == 1  # RisPort70 did not send what AXL was refused
        assert state.jobs["registrations"]["paused"] and state.jobs["phones"]["paused"]
        state.cucm.thing.guard._refused_at -= AUTH_RETRY_SECONDS  # 35 minutes later
        net.good = API_PASSWORD  # unlocked meanwhile
        await state._once("phones", 60, state.load_phones)
        assert len(net.sent) > 1 and "ok_at" in state.jobs["phones"] and state.cucm_retry_at() is None

    asyncio.run(go())


# ----- the remote control account -----------------------------------------------------------------


def remote_state(make, **more):
    """Cisco PRC with its remote control account; `made`: the phones' clients, (user, password, FakePhones)."""
    made = []

    def phones_client(user, password):
        client = FakePhones()
        client.user = user
        made.append((user, password, client))
        return client

    more.setdefault("settings", CONTROL)
    more.setdefault("password", CONTROL_PASSWORD)
    return make(phones=phones_client, **more), made


def test_the_remote_control_account_is_never_the_account_of_cisco_apps(make, fake):
    """The phones receive its password in clear, and cisco-apps' account reads the whole of CUCM."""
    state, made = remote_state(make)
    assert [m[:2] for m in made] == [(CONTROL_USER, CONTROL_PASSWORD)] and state.remote.user == CONTROL_USER

    async def go():
        fake.set_cucm(api_user=CONTROL_USER.upper())  # set there later
        await state.take_settings(await state.apps.settings())
        assert state.remote.client is None and "is also the CUCM account" in state.remote.why and len(made) == 1
        fake.set_cucm(api_user=API_USER)
        await state.take_settings(await state.apps.settings())
        assert state.remote.user == CONTROL_USER and state.remote.why == "" and len(made) == 2

    asyncio.run(go())


def test_another_account_saved_is_used_at_once_and_its_phones_are_read_again(make):
    cucm = FakeCucm(*cluster(PHONE, OTHER, controlled=[PHONE]))
    state, made = remote_state(make, cucm=cucm)

    async def work():
        await until(lambda: state.registrations_at is not None)
        assert state.inventory.controls(PHONE)
        cucm.axl.gate = asyncio.Event()
        state.store.set_settings({"phones.control_user": "another-remote", "phones.live_view_seconds": 9},
                                 secrets={"remote_password": "Another-1!"})
        await state.apply_settings()
        assert [m[:2] for m in made[1:]] == [("another-remote", "Another-1!")]
        assert state.cfg.phones.live_view_seconds == 9 and state.cfg.origins["phones.live_view_seconds"] == "database"
        # Until CUCM says what it controls, no phone at all.
        assert state.inventory.kind == phones.NOT_READ and not state.inventory.controls(PHONE)
        cucm.axl.answers["FROM applicationuserdevicemap"] = [{"devicename": OTHER}]
        cucm.axl.gate.set()
        await until(lambda: state.inventory.kind == phones.APPLICATION)
        assert state.inventory.account == "another-remote" and state.inventory.controlled == {OTHER}

        state.store.set_settings({"phones.control_user": None})
        await state.apply_settings()
        assert state.remote.client is None and state.inventory.kind == phones.NO_ACCOUNT and len(made) == 2

    running(state, work)


def test_only_what_changed_is_replaced(make):
    state, made = remote_state(make)

    async def go():
        state.store.set_settings({"phones.live_view_seconds": 9})
        await state.apply_settings()
        assert len(made) == 1 and state.cfg.phones.live_view_seconds == 9
        state.store.set_secret("remote_password", "Another-1!")
        await state.apply_settings()
        assert [m[1] for m in made] == [CONTROL_PASSWORD, "Another-1!"]

    asyncio.run(go())


def test_an_accepted_test_ends_the_pause_of_the_same_account_and_password_only(make):
    state, _ = remote_state(make)
    remote = state.remote
    remote.refused, remote._paused_until = "HTTP 401", remote._clock() + 1000
    state.remote_accepted(CONTROL_USER, "another password")  # tested, not saved: not the one in use
    state.remote_accepted("another", CONTROL_PASSWORD)
    assert remote.retry_in() > 900
    state.remote_accepted(CONTROL_USER, CONTROL_PASSWORD)
    assert remote.retry_in() is None and remote.refused is None


def test_without_its_password_nothing_is_sent(make):
    state, made = remote_state(make, password=None)
    assert state.remote.client is None and state.remote.why == NO_PASSWORD and made == []


def test_everything_is_closed_at_the_end(make):
    cucm = FakeCucm()
    state = make(cucm)
    asyncio.run(state.aclose())
    assert cucm.closed == [True]
    with pytest.raises(sqlite3.ProgrammingError):
        state.store.settings()


def test_the_service_is_the_one_cisco_apps_knows():
    assert server_module.APP == "cisco-prc" and State.__init__.__kwdefaults__["clients"] is CucmClients
