"""server.State: what PRC asks of Voice Apps and when, what CUCM itself says of the remote control account, and what PRC
goes on with when one of them does not answer."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3

import pytest
from voiceapps_client.testing import PUBLISHER, FakeVoiceApps

from voiceprc import server
from voiceprc.cucm import common, phones, soap
from voiceprc.cucm.phones import Account
from voiceprc.phone.client import PhoneRefused
from voiceprc.remote import RemoteError
from voiceprc.server import SAME_ACCOUNT, UNKNOWN_ACCOUNT, remote_account
from tests.fakecucm import API_USER, CONTROL_PASSWORD, CONTROL_USER, Clock, FakeCucm, controlling, fill, make_state
from tests.test_remote import FakePhones

PHONE, OTHER, NEW = "SEP00AA00000001", "SEP00AA00000002", "SEP00AA00000003"
OTHER_PUBLISHER = "other-pub.example.test"


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def fake():
    return fill(FakeVoiceApps("voice-prc", password=True, phones=True), PHONE, OTHER, controlled=[PHONE])


@pytest.fixture
def cucm():
    return FakeCucm(controlling(PHONE))


@pytest.fixture
def state(tmp_path, fake, cucm):
    made = make_state(tmp_path, fake=fake, cucm=cucm, settings={"phones.control_user": CONTROL_USER},
                      password=CONTROL_PASSWORD, phones=lambda user, password: named(FakePhones(), user))
    yield made
    with contextlib.suppress(sqlite3.Error):
        made.store.close()


def named(client, user):
    client.user = user
    return client


def asked(fake, path):
    return [body for p, body in fake.questions if p == path]


def said(kind=phones.APPLICATION, *controlled, user=CONTROL_USER, publisher=PUBLISHER):
    return Account(user, publisher, kind, frozenset(controlled))


# ----- when Voice Apps is asked ------------------------------------------------------------------


def test_a_page_asks_for_lists_of_five_minutes_and_not_more_often(state, fake, clock):
    asyncio.run(state.refresh())
    assert state.inventory.controls(PHONE) and not state.inventory.controls(OTHER) and state.phones_age() < 5
    asyncio.run(state.refresh())
    assert len(asked(fake, "/phones")) == 1 and asked(fake, "/phones")[0]["max_age"] == server.PAGE_AGE
    clock.ahead += server.PAGE_AGE + 1
    fake.add_phone(NEW, "192.0.2.53", app_users=(CONTROL_USER,))
    asyncio.run(state.refresh())
    assert len(asked(fake, "/phones")) == 2 and state.inventory.controls(NEW)


def test_a_phone_that_is_not_known_or_not_controlled_is_looked_for_again_after_a_minute(state, fake, clock):
    asyncio.run(state.look_up(PHONE))
    asyncio.run(state.look_up(NEW))  # the lists are a moment old: Voice Apps would not read them again either
    assert len(asked(fake, "/phones")) == 1
    clock.ahead += server.NEW_AGE + 1
    fake.add_phone(NEW, "192.0.2.53")
    fake.lists["app_users"][CONTROL_USER].append(OTHER)
    asyncio.run(state.look_up(PHONE))  # known and controlled: nothing to look for
    assert len(asked(fake, "/phones")) == 1
    asyncio.run(state.look_up(OTHER))
    assert len(asked(fake, "/phones")) == 2 and state.inventory.controls(OTHER) and state.inventory.get(NEW)
    assert state.registration(OTHER).registered


def test_the_address_of_a_phone_is_asked_again_after_a_minute(state, fake, clock):
    asyncio.run(state.look_up(PHONE))
    asyncio.run(state.look_up(PHONE.lower()))
    assert [body["names"] for body in asked(fake, "/addresses")] == [[PHONE]]
    assert state.registration(PHONE).ips == ("192.0.2.50",)
    clock.ahead += server.ADDRESS_AGE + 1
    fake.register(PHONE, "192.0.2.60")
    asyncio.run(state.look_up(PHONE))
    assert len(asked(fake, "/addresses")) == 2 and state.registration(PHONE).ips == ("192.0.2.60",)


def test_the_list_asks_where_every_phone_is_once(state, fake, clock, monkeypatch):
    asyncio.run(state.look_up_all())  # the first time, it needs the names
    asyncio.run(state.look_up_all())
    (every,) = asked(fake, "/addresses")
    assert every["names"] == [PHONE, OTHER] and every["max_age"] == server.ADDRESS_AGE
    monkeypatch.setattr(server, "NAMES_PER_QUESTION", 1)  # two questions of CUCM: twice the age
    clock.ahead += server.ADDRESS_AGE + 1
    asyncio.run(state.locate())
    assert len(asked(fake, "/addresses")) == 1
    clock.ahead += server.ADDRESS_AGE
    asyncio.run(state.locate())
    assert [body["max_age"] for body in asked(fake, "/addresses")] == [server.ADDRESS_AGE, 2 * server.ADDRESS_AGE]


def test_after_a_try_in_vain_the_pages_do_not_wait_again_at_once(state, fake, clock):
    asyncio.run(state.look_up(PHONE))
    clock.ahead += server.PAGE_AGE + 1
    fake.list_problems = {"phones": "HTTP 503", "addresses": "HTTP 503"}
    for _ in range(3):
        asyncio.run(state.look_up(PHONE))
    assert len(asked(fake, "/phones")) == 2 and len(asked(fake, "/addresses")) == 2
    assert state.trouble == {"phones": "HTTP 503", "addresses": "HTTP 503"}
    assert state.inventory.controls(PHONE) and state.registration(PHONE).registered  # what was known still counts
    clock.ahead += server.ASK_AGAIN_SECONDS
    fake.list_problems = {}
    asyncio.run(state.look_up(PHONE))
    assert state.trouble == {"phones": "", "addresses": ""} and state.phones_age() < 5


def test_an_address_that_cucm_does_not_give_again_is_used_for_fifteen_minutes(state, fake, clock):
    asyncio.run(state.look_up(PHONE))
    fake.list_problems = {"addresses": "HTTP 503"}
    clock.ahead += 14 * 60
    asyncio.run(state.look_up(PHONE))
    assert state.registration(PHONE).registered
    clock.ahead += 2 * 60
    asyncio.run(state.look_up(PHONE))
    assert state.registration(PHONE) is None


def test_voice_apps_that_does_not_give_the_phones_is_said(state, fake, caplog):
    fake.gives_phones = False
    for _ in range(3):
        state._missed.clear()
        asyncio.run(state.refresh())
    assert state.inventory is None and "cucm_phones must be true" in state.trouble["phones"]
    assert state.health()["ready"] is False and "cucm_phones" in state.health()["problems"]["phones"]
    assert len([r for r in caplog.records if "cucm_phones" in r.getMessage()]) == 1  # logged once
    fake.gives_phones, fake.down = True, True
    state._missed.clear()
    asyncio.run(state.refresh())
    assert "does not answer" in state.trouble["phones"]


def test_health(state, fake):
    assert state.health()["ready"] is False  # the phones were never read
    asyncio.run(state.look_up(PHONE))
    assert state.health()["ready"] is True  # Voice Apps answered: the pages can be opened
    health = state.health()
    assert (health["phones"], health["phones controlled"], health["problems"]) == (2, 1, {})
    assert health["read by voice-apps"]["phones"] == 2 and "SEP" not in str(health)


def test_health_forgets_a_problem_of_the_addresses_that_nobody_asked_about_since(state, fake, clock):
    asyncio.run(state.look_up_all())
    clock.ahead += server.ADDRESS_AGE + 1
    fake.list_problems = {"addresses": "HTTP 503"}
    asyncio.run(state.look_up_all())
    assert state.health()["problems"] == {"addresses": "HTTP 503"} and "problems" not in state.health()["read by voice-apps"]
    clock.ahead += 16 * 60  # no page since: PRC does not know whether it lasts
    asyncio.run(state.refresh())
    assert "HTTP 503" not in str(state.health())


def test_a_key_does_not_wait_for_what_another_page_reads(state, fake, clock, monkeypatch):
    async def go():
        await state.look_up(PHONE)
        clock.ahead += server.NEW_AGE + 1
        await state.locate(PHONE)
        reading, answer = asyncio.Event(), asyncio.Event()

        async def read(max_age, wait=4.0):
            reading.set()
            await answer.wait()
            return ""

        monkeypatch.setattr(state.common, "read", read)
        page = asyncio.create_task(state.look_up(OTHER))  # not controlled: the lists are asked for again
        await reading.wait()
        async with asyncio.timeout(2):
            await state.look_up(PHONE)  # its lists are young enough
        answer.set()
        await page

    asyncio.run(go())


def test_the_list_never_waits_for_an_address_to_be_too_old_to_ask_again(state, fake, monkeypatch):
    asyncio.run(state.refresh())
    monkeypatch.setattr(server, "NAMES_PER_QUESTION", 0.1)  # as with 20000 phones: 20 questions, one a minute
    asyncio.run(state.locate())
    assert asked(fake, "/addresses")[0]["max_age"] == common.ADDRESS_MAX_AGE / 2


# ----- the job ---------------------------------------------------------------------------------------


def test_the_job_keeps_the_phones_and_reads_them_at_once_when_the_settings_change(state, fake, clock):
    async def work():
        job = asyncio.create_task(state.keep_phones())
        try:
            async with asyncio.timeout(10):
                while state.inventory is None:
                    await asyncio.sleep(0.005)
            await asyncio.sleep(0.02)
            assert len(asked(fake, "/phones")) == 1 and asked(fake, "/phones")[0]["max_age"] == server.REST_AGE
            assert asked(fake, "/addresses") == []  # nobody looks at them
            fake.set_cucm(publisher=OTHER_PUBLISHER)
            await state.take_settings(await state.apps.settings())
            async with asyncio.timeout(10):
                while len(asked(fake, "/phones")) == 1 or state.inventory is None:
                    await asyncio.sleep(0.005)
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    asyncio.run(work())


def test_the_job_asks_again_soon_after_a_failure_that_a_page_met(state, fake, clock, monkeypatch):
    """The page asked for younger lists than the job does: without it, the page would go on saying that CUCM fails."""
    monkeypatch.setattr(server, "RETRY_SECONDS", 0.01)

    async def work():
        job = asyncio.create_task(state.keep_phones())
        try:
            async with asyncio.timeout(10):
                while state.inventory is None:
                    await asyncio.sleep(0.005)
            await asyncio.sleep(0.05)
            assert len(asked(fake, "/phones")) == 1  # it sleeps for 15 minutes
            clock.ahead += server.NEW_AGE + 1
            fake.list_problems = {"app_users": "HTTP 503"}
            await state.look_up(OTHER)
            assert state.trouble["phones"] == "HTTP 503" == state.health()["problems"]["phones"]
            fake.list_problems = {}
            clock.ahead += server.ASK_AGAIN_SECONDS
            async with asyncio.timeout(10):
                while state.trouble["phones"]:
                    await asyncio.sleep(0.005)
            assert state.phones_age() < 5 and state.health()["problems"] == {}
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    asyncio.run(work())


def test_the_job_does_not_have_every_list_read_again_for_the_one_that_fails(state, clock, monkeypatch):
    """max_age holds for all of them: with a minute, the good ones would be read each minute for as long as it lasts."""
    ages = []

    async def refresh(max_age):
        ages.append(max_age)
        raise asyncio.CancelledError

    asyncio.run(state.refresh())
    monkeypatch.setattr(state, "refresh", refresh)
    state.trouble["phones"] = "HTTP 503"
    for ahead in (0, 200, 5000):
        clock.ahead += ahead
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(state.keep_phones())
    young, oldest, rest = ages
    assert young == server.NEW_AGE and 198 < oldest < state.phones_age() - 5000 and rest == server.REST_AGE


def test_an_error_does_not_end_the_job(state, monkeypatch, caplog):
    monkeypatch.setattr(server, "RETRY_SECONDS", 0.01)
    real, calls = state.refresh, []

    async def refresh(max_age):
        calls.append(max_age)
        if len(calls) == 1:
            raise RuntimeError("a mistake of the program")
        await real(max_age)

    monkeypatch.setattr(state, "refresh", refresh)

    async def work():
        job = asyncio.create_task(state.keep_phones())
        async with asyncio.timeout(10):
            while state.inventory is None:
                await asyncio.sleep(0.005)
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)

    asyncio.run(work())
    assert "phones: reading them failed" in caplog.text


# ----- what CUCM itself says of the account --------------------------------------------------------------


def test_what_cucm_said_wins_until_every_list_was_asked_for_after_it(state, fake, clock):
    asyncio.run(state.refresh())
    clock.ahead += 1
    state.told(said(phones.APPLICATION, OTHER))
    assert state.inventory.controlled == {OTHER}
    asyncio.run(state.refresh())  # the lists are still the ones from before
    assert state.inventory.controlled == {OTHER}
    clock.ahead += server.PAGE_AGE + 1
    fake.list_problems = {"app_users": "HTTP 503"}  # one of them cannot be read again
    asyncio.run(state.refresh())
    assert state.inventory.controlled == {OTHER}
    clock.ahead += server.PAGE_AGE + 1
    fake.list_problems = {}
    asyncio.run(state.refresh())
    assert state.inventory.controlled == {PHONE} and state._said == {}


def test_what_is_said_of_another_account_or_another_cucm_changes_nothing(state):
    asyncio.run(state.refresh())
    state.told(said(phones.APPLICATION, OTHER, user="another"))
    state.told(said(phones.APPLICATION, OTHER, publisher=OTHER_PUBLISHER))
    assert state.inventory.controlled == {PHONE}


def test_an_account_that_cannot_be_used_is_asked_about_again(state, fake, cucm, clock):
    """The lists do not say it: an account deleted a moment ago, or an end user of the same ID."""
    asyncio.run(state.refresh())
    clock.ahead += 1
    state.told(said(phones.BOTH))
    clock.ahead += server.PAGE_AGE - 5
    asyncio.run(state.refresh(0))  # the lists are younger, and say the opposite
    assert state.inventory.kind == phones.BOTH and not state.inventory.controls(PHONE) and cucm.axl.queries == []
    clock.ahead += 10
    cucm.axl.fail = soap.CucmFault("not now")
    for _ in range(3):
        asyncio.run(state.refresh())
    assert state.inventory.kind == phones.BOTH and len(cucm.axl.queries) == 1  # asked once, whatever CUCM answers
    clock.ahead += server.PAGE_AGE + 1
    cucm.axl.fail = None
    asyncio.run(state.refresh())
    assert state.inventory.controls(PHONE)


def test_a_phone_that_refused_the_account_does_not_get_it_again(state, fake, cucm, clock):
    """The lists still say that the account controls the phone; CUCM itself says that it no longer does. Were the lists
    believed, the password would go out again at each page, and CUCM would lock the account."""
    asyncio.run(state.look_up(PHONE))
    cucm.axl.answers["FROM applicationuserdevicemap"] = [{"devicename": OTHER}]
    state.remote.client.answer = PhoneRefused("HTTP 401")
    with pytest.raises(RemoteError, match="no longer controls it"):
        asyncio.run(state.remote.screenshot(PHONE, "192.0.2.50"))
    assert state.inventory.controlled == {OTHER} and state.remote.retry_in() is None
    fake.list_problems = {"app_users": "HTTP 503"}
    for _ in range(10):
        clock.ahead += 61
        asyncio.run(state.look_up(PHONE))
        assert not state.inventory.controls(PHONE)
    assert len(state.remote.client.sent) == 1


def test_after_a_refusal_cucm_that_cannot_say_leaves_the_account_paused(state, cucm):
    asyncio.run(state.look_up(PHONE))
    cucm.axl.fail = soap.CucmFault("not now")
    state.remote.client.answer = PhoneRefused("HTTP 401")
    with pytest.raises(RemoteError, match="sends nothing to the phones"):
        asyncio.run(state.remote.screenshot(PHONE, "192.0.2.50"))
    assert state.remote.retry_in() > 2000


def test_a_request_that_waited_does_not_go_to_a_phone_that_cucm_no_longer_gives_to_the_account(state, fake, cucm):
    """Two pages show the same phone. The first one is refused: the second one would be too, and every phone would pause."""
    async def go():
        await state.look_up(PHONE)
        phones_ = state.remote.client
        cucm.axl.answers["FROM applicationuserdevicemap"] = [{"devicename": OTHER}]
        phones_.answer, phones_.gate = PhoneRefused("HTTP 401"), asyncio.Event()
        both = [asyncio.create_task(state.remote.screenshot(PHONE, "192.0.2.50")) for _ in range(2)]
        await asyncio.sleep(0.02)
        phones_.gate.set()
        first, second = await asyncio.gather(*both, return_exceptions=True)
        assert "no longer controls it" in str(first) and "nothing was sent to it" in str(second)
        assert len(phones_.sent) == 1 and state.remote.book.count(CONTROL_USER) == 1 and state.remote.retry_in() is None
        phones_.answer = None
        await state.look_up(OTHER)
        await state.remote.screenshot(OTHER, "192.0.2.50")  # the others go on

    asyncio.run(go())


def test_an_answer_about_the_account_before_is_not_kept(state, cucm):
    async def go():
        await state.refresh()
        cucm.axl.gate = asyncio.Event()
        asking = asyncio.create_task(state.still_controls(PHONE))
        await asyncio.sleep(0.01)
        state.store.set_settings({"phones.control_user": "another"}, secrets={"remote_password": "Another-1!"})
        await state.apply_settings()
        cucm.axl.gate.set()
        assert await asking is None and state._said == {} and state.inventory.account == "another"

    asyncio.run(go())


# ----- which CUCM, which account -------------------------------------------------------------------------


def test_nothing_goes_to_an_address_of_another_cucm(state, fake):
    """The settings and the phones of another CUCM do not reach PRC together, in either order."""
    asyncio.run(state.look_up(PHONE))
    fake.set_cucm(publisher=OTHER_PUBLISHER)
    asyncio.run(state.common.locate([PHONE], 0))  # the phones first
    assert state.registration(PHONE) is None
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    asyncio.run(state.look_up(PHONE))
    assert state.registration(PHONE).registered and state.inventory.controls(PHONE)

    async def settings_first():
        fake.set_cucm(publisher=PUBLISHER)
        await state.take_settings(await state.apps.settings())

    asyncio.run(settings_first())
    assert state.inventory is None and state.registration(PHONE) is None and state.phones_age() is None


def test_a_request_that_waited_does_not_go_to_an_address_of_the_cucm_before(state, fake):
    async def go():
        for name in (PHONE, OTHER):
            fake.lists["app_users"][CONTROL_USER] = [PHONE, OTHER]
            await state.look_up(name)
        phones_ = state.remote.client
        phones_.gate = asyncio.Event()
        shot = asyncio.create_task(state.remote.screenshot(PHONE, "192.0.2.50"))
        await asyncio.sleep(0.02)
        key = asyncio.create_task(state.remote.execute(OTHER, "192.0.2.50", ["Key:Soft1"], who="bjones"))
        await asyncio.sleep(0.02)
        fake.set_cucm(publisher=OTHER_PUBLISHER)
        await state.take_settings(await state.apps.settings())
        assert state.remote.client is phones_  # the same account, the same password
        phones_.gate.set()
        with pytest.raises(RemoteError, match="nothing was sent to it"):
            await key
        await shot
        assert len(phones_.sent) == 1

    asyncio.run(go())


def test_a_request_goes_only_where_cucm_says_that_the_phone_is(state, fake, clock):
    asyncio.run(state.look_up(PHONE))
    asyncio.run(state.common.locate([OTHER], 60))
    assert state.may_send(PHONE, "192.0.2.50", CONTROL_USER) and state.may_send(PHONE, "192.0.2.50", CONTROL_USER.upper())
    assert not state.may_send(PHONE, "192.0.2.60", CONTROL_USER)  # it has moved
    assert not state.may_send(PHONE, "192.0.2.50", "another")
    assert not state.may_send(OTHER, "192.0.2.50", CONTROL_USER)  # not controlled
    clock.ahead += 16 * 60
    assert not state.may_send(PHONE, "192.0.2.50", CONTROL_USER)  # said too long ago
    fake.register(PHONE)
    asyncio.run(state.look_up(PHONE))
    assert not state.may_send(PHONE, "192.0.2.50", CONTROL_USER)  # no longer registered


def slow_database(state, monkeypatch, seen):
    """The database takes its time to give the settings: what the pages would find meanwhile."""
    real = state.store.settings_and_secret

    def settings_and_secret(name):
        seen.append((state.remote.user, state.shared.api_user, state.shared.publisher, state.inventory))
        return real(name)

    monkeypatch.setattr(state.store, "settings_and_secret", settings_and_secret)


def broken_database(state, monkeypatch):
    def settings_and_secret(name):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(state.store, "settings_and_secret", settings_and_secret)


@pytest.fixture
def pairs(tmp_path, fake, cucm):
    """PRC's state, and each (user, password) that the phones' client was made with."""
    made = []

    def phones_client(user, password):
        made.append((user, password))
        return named(FakePhones(), user)

    state = make_state(tmp_path, fake=fake, cucm=cucm, settings={"phones.control_user": CONTROL_USER},
                       password=CONTROL_PASSWORD, phones=phones_client)
    yield state, made
    state.store.close()


def test_the_password_of_an_account_never_goes_with_another_account(pairs, fake, monkeypatch):
    """The new account is saved, but could not be taken at once; then the settings of Voice Apps change."""
    state, made = pairs
    state.store.set_settings({"phones.control_user": "another"}, secrets={"remote_password": "Another-1!"})
    with monkeypatch.context() as broken:
        broken_database(state, broken)
        with pytest.raises(sqlite3.Error):
            asyncio.run(state.apply_settings())
    fake.set_cucm(api_user="")  # and back: the client is made again
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    fake.set_cucm(api_user=API_USER)
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert made == [(CONTROL_USER, CONTROL_PASSWORD), ("another", "Another-1!")]
    assert state.cfg.phones.control_user == "another" == state.remote.user


def test_settings_broken_by_hand_do_not_stop_a_change_of_voice_apps(pairs, fake):
    state, made = pairs
    state.store.set_settings({"phones.live_view_seconds": -5})
    fake.set_cucm(publisher=OTHER_PUBLISHER)
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert state.shared.publisher == OTHER_PUBLISHER and state.remote.user == CONTROL_USER and len(made) == 1
    state.store.set_settings({"phones.control_user": "another"}, secrets={"remote_password": "Another-1!"})
    fake.set_cucm(publisher=PUBLISHER)
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert state.shared.publisher == PUBLISHER and state.remote.client is None and len(made) == 1  # not its password


def test_another_account_and_its_phones_are_there_together(state, monkeypatch):
    """Else a phone that only the new account controls would receive the password of the old one."""
    asyncio.run(state.refresh())
    before = state.inventory
    state.told(said(phones.APPLICATION, OTHER, user="another"))  # the page has just asked CUCM
    state.store.set_settings({"phones.control_user": "another"}, secrets={"remote_password": "Another-1!"})
    seen = []
    slow_database(state, monkeypatch, seen)
    asyncio.run(state.apply_settings())
    ((user, _, _, inventory),) = seen
    assert user == CONTROL_USER and inventory.controlled == before.controlled == {PHONE} and inventory.account == CONTROL_USER
    assert state.remote.user == "another" == state.inventory.account and state.inventory.controlled == {OTHER}


def test_settings_that_cannot_be_read_change_nothing(state, fake, monkeypatch):
    asyncio.run(state.refresh())
    client, inventory, cucm = state.remote.client, state.inventory, state.cucm
    state.store.set_settings({"phones.control_user": "another"}, secrets={"remote_password": "Another-1!"})
    broken_database(state, monkeypatch)
    with pytest.raises(sqlite3.Error):
        asyncio.run(state.apply_settings())
    assert state.cfg.phones.control_user == CONTROL_USER
    fake.set_cucm(publisher=OTHER_PUBLISHER)
    with pytest.raises(sqlite3.Error):
        asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert state.shared.publisher == PUBLISHER
    assert state.remote.client is client and state.inventory is inventory and state.cucm is cucm


def test_the_settings_of_voice_apps_change_in_one_step(state, fake, cucm, monkeypatch):
    """The account of Voice Apps becomes the remote control account: nothing goes out while the old clients are closed."""
    asyncio.run(state.refresh())
    closed = []
    old = state.cucm
    real = old.thing.aclose

    async def aclose():
        closed.append((state.remote.client, state.cucm is old))
        await real()

    monkeypatch.setattr(old.thing, "aclose", aclose)
    fake.set_cucm(api_user=CONTROL_USER)
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert closed == [(None, False)] and state.remote.why == SAME_ACCOUNT.format(user=CONTROL_USER)


def test_a_reading_that_ends_after_another_cucm_was_set_says_nothing(state, fake, monkeypatch):
    async def go():
        async def read(max_age, wait=4.0):
            fake.set_cucm(publisher=OTHER_PUBLISHER)
            await state.take_settings(await state.apps.settings())
            return "HTTP 503"

        monkeypatch.setattr(state.common, "read", read)
        await state.reload_phones(0)
        assert state.trouble == {} and state._missed == {} and state.inventory is None

    asyncio.run(go())


def test_nothing_is_sent_while_the_account_of_voice_apps_is_not_known(state, fake):
    """It could be the same one: the phones would receive its password in clear."""
    def why():
        return remote_account(state.cfg, CONTROL_PASSWORD, state.shared)[2]

    assert why() == ""
    fake.set_cucm(api_user="", password="")
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert why() == UNKNOWN_ACCOUNT == state.remote.why and state.remote.client is None
    fake.set_cucm(api_user=CONTROL_USER.upper(), password="x")
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert why() == SAME_ACCOUNT.format(user=CONTROL_USER) and state.remote.client is None
    fake.set_cucm(api_user=API_USER)
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert why() == "" and state.remote.user == CONTROL_USER


def test_the_log_says_only_what_changed(state, caplog):
    caplog.set_level(logging.INFO)
    asyncio.run(state.refresh())
    asyncio.run(state.reload_phones(0))
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("phones: ")] == [
        f"phones: 2 desk phone(s) in CUCM, 1 controlled by the remote control account {CONTROL_USER} ({phones.APPLICATION})"]
