"""cucm/phones.py: what CUCM says of the remote control account; cucm/common.py: the phones and the account as Voice Apps
gives them; and cucm/authurl.py: the account checked as the phones check it."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs

import httpx
import pytest
from voiceapps_client.testing import PUBLISHER, FakeVoiceApps

from voiceprc.cucm import authurl, phones
from voiceprc.cucm.common import ADDRESS_MAX_AGE, LISTS, CommonPhones
from voiceprc.cucm.phones import Account, Inventory, Line, account_problem, read_account
from tests.fakecucm import CONTROL_USER, Axl, Clock

PHONE, OTHER = "SEP00AA00000001", "SEP00AA00000002"


# ----- the account, as CUCM itself says ------------------------------------------------------------


@pytest.mark.parametrize("axl, kind, controlled", [
    (Axl(apps=[{"pk": "1", "userid": CONTROL_USER}], app_devices=[{"devicename": "sep00aa00000001"},
                                                                 {"devicename": "SEP00AA00000009"}]),
     phones.APPLICATION, {"SEP00AA00000001", "SEP00AA00000009"}),
    (Axl(ends=[{"pk": "1", "userid": CONTROL_USER, "status": "1"}], end_devices=[{"devicename": "SEP00AA00000001"}]),
     phones.END, {"SEP00AA00000001"}),
    (Axl(ends=[{"pk": "1", "userid": CONTROL_USER, "status": "2"}], end_devices=[{"devicename": "SEP1"}]),
     phones.INACTIVE, set()),
    (Axl(apps=[{"pk": "1"}], ends=[{"pk": "2", "status": "1"}]), phones.BOTH, set()),
    (Axl(), phones.MISSING, set()),
    (Axl(apps=[{"pk": "1"}], app_devices=[{"devicename": "CSFJDUPONT"}, {"devicename": PHONE}]),
     phones.APPLICATION, {PHONE}),  # a Jabber client: somebody's computer
])
def test_the_account_and_its_controlled_devices(axl, kind, controlled):
    account = asyncio.run(read_account(axl, "Voice-PRC-Remote", PUBLISHER))
    assert account.kind == kind and account.controlled == controlled and account.publisher == PUBLISHER
    assert account.usable is (kind in (phones.APPLICATION, phones.END))
    assert axl.queries and all("'voice-prc-remote'" in q for q in axl.queries)


def test_no_account_asks_nothing():
    axl = Axl()
    account = asyncio.run(read_account(axl, "", PUBLISHER))
    assert account.kind == phones.NO_ACCOUNT and axl.queries == [] and not account.controls(PHONE)
    assert "No remote control account is set" in account_problem(account)


@pytest.mark.parametrize("kind, controlled, text", [
    (phones.MISSING, frozenset(), "is not a CUCM user"),
    (phones.BOTH, frozenset(), "both an application user and an end user"),
    (phones.INACTIVE, frozenset(), "inactive end user"),
    (phones.APPLICATION, frozenset(), "controls no phone in CUCM"),
    (phones.NOT_LISTED, frozenset(), "controls no phone in CUCM, or is not a CUCM user"),
])
def test_why_no_phone_can_be_controlled(kind, controlled, text):
    assert text in account_problem(Inventory(account=CONTROL_USER, kind=kind, controlled=controlled))
    assert text in account_problem(Account(CONTROL_USER, PUBLISHER, kind, controlled))


def test_the_accounts_groups_are_listed_for_the_warning():
    axl = Axl(groups=[{"groupname": "Standard CCM End Users"}, {"groupname": "a group"},
                      {"groupname": "Standard CCM End Users"}])
    assert asyncio.run(phones.account_groups(axl, "voice-prc-remote", phones.END)) == ["a group",
                                                                                        "Standard CCM End Users"]
    assert "enduserdirgroupmap" in axl.queries[0]
    assert asyncio.run(phones.account_groups(axl, "x", phones.MISSING)) == [] and len(axl.queries) == 1


def test_controlled_devices_are_desk_phones_only():
    """Jabber clients (CSF, BOT, TCT, TAB) and CTI ports are not phones PRC can control."""
    for sql in (phones.CONTROLLED_APP_SQL, phones.CONTROLLED_END_SQL):
        assert "d.tkclass = 1" in sql and "NOT IN (72, 645)" in sql and "LIKE 'SEP%'" in sql
        assert "m.tkuserassociation = 1" in sql  # "Controlled Device", not the other associations


# ----- the phones, as Voice Apps gives them ----------------------------------------------------------


@pytest.fixture
def fake():
    return FakeVoiceApps("voice-prc", password=True, phones=True)


def given(fake, user=CONTROL_USER, said=None, publisher=PUBLISHER):
    common = CommonPhones(fake.client())
    assert asyncio.run(common.read(0)) == ""
    return common.inventory(publisher, user, said)


def test_the_phones_with_their_lines_in_button_order(fake):
    fake.add_phone(PHONE, description="Reception", model="Cisco 8845", pool="DP-Paris", owner="jdupont")
    fake.add_phone("sep00aa00000002")  # no line
    line = {"phone": PHONE, "partition": "PT-Internal", "mask": "", "label": "", "display": ""}
    fake.lists["lines"] += [{**line, "index": 2, "number": "1002", "label": "Sales", "display": "Jeanne Dupont"},
                            {**line, "index": 1, "number": "1001", "display": "Jeanne Dupont"},
                            {**line, "index": 1, "number": "1001"},  # the same line again: once
                            {**line, "index": 3, "number": ""}]  # an intercom line
    found = given(fake)
    assert list(found.phones) == [PHONE, OTHER]
    first = found.get(PHONE.lower())
    assert first.lines == (Line(1, "1001", "PT-Internal", "Jeanne Dupont"), Line(2, "1002", "PT-Internal", "Sales"))
    assert (first.model, first.pool, first.description, first.owner) == ("Cisco 8845", "DP-Paris", "Reception", "jdupont")
    assert found.get(OTHER).name == "sep00aa00000002" and found.get(OTHER).lines == ()


def test_a_jabber_client_is_never_a_phone_to_control(fake):
    """Its address is somebody's computer: the account's password must not go there."""
    fake.add_phone(PHONE, "192.0.2.50", app_users=(CONTROL_USER,))
    fake.add_phone("CSFJDUPONT", "192.0.2.77", app_users=(CONTROL_USER,), model="Cisco Unified Client Services Framework")
    found = given(fake)
    assert set(found.phones) == {PHONE} and found.controlled == {PHONE} and not found.controls("CSFJDUPONT")


def test_what_the_account_is_from_the_lists(fake):
    fake.add_phone(PHONE, app_users=("app", "twice", "both"), users=("End", "gone", "both"))
    for person in ("end", "nophone", "twice", "both"):
        fake.add_person(person)
    for user, kind, controlled in (
        ("APP", phones.APPLICATION, {PHONE}),
        ("end", phones.END, {PHONE}),
        ("nophone", phones.END, set()),
        ("gone", phones.INACTIVE, set()),  # its Controlled Devices are still there, but it is not an active user
        ("twice", phones.BOTH, set()),  # an end user of the same ID, without a phone
        ("both", phones.BOTH, set()),
        ("nobody", phones.NOT_LISTED, set()),
        ("", phones.NO_ACCOUNT, set()),
    ):
        found = given(fake, user)
        assert (found.kind, found.controlled, found.account) == (kind, controlled, user), user
        assert found.controls(PHONE) is bool(controlled) and found.controlled_phones == len(controlled)


def test_what_cucm_said_of_the_account_counts_more_than_the_lists(fake):
    fake.add_phone(PHONE, app_users=(CONTROL_USER,))
    fake.add_phone(OTHER)
    said = Account(CONTROL_USER, PUBLISHER, phones.APPLICATION, frozenset({OTHER, "SEPGONE"}))
    found = given(fake, said=said)
    assert found.controls(OTHER) and not found.controls(PHONE) and found.controlled_phones == 1


def test_nothing_is_known_of_another_cucm(fake):
    fake.add_phone(PHONE, "192.0.2.50", app_users=(CONTROL_USER,))
    common = CommonPhones(fake.client())
    assert not common.about("") and not common.about(PUBLISHER)  # nothing was read yet
    asyncio.run(common.read(0))
    asyncio.run(common.locate([PHONE], 60))
    assert common.about(PUBLISHER.upper()) and common.registration(PHONE, PUBLISHER.upper()).registered
    for publisher in ("other-pub.example.test", ""):
        assert common.inventory(publisher, CONTROL_USER, None) is None and common.registration(PHONE, publisher) is None
    fake.set_cucm(publisher="other-pub.example.test")  # Voice Apps knows it first
    asyncio.run(common.locate([PHONE], 60))
    assert common.registration(PHONE, PUBLISHER) is None and common.inventory(PUBLISHER, CONTROL_USER, None) is None
    fake.set_cucm(publisher="")  # and gives nothing when it is not set up
    empty = CommonPhones(fake.client())
    assert "not set up" in asyncio.run(empty.read(0)) and not empty.about("")


def test_an_address_counts_for_fifteen_minutes(fake, monkeypatch):
    clock = Clock(monkeypatch)
    fake.add_phone(PHONE, "192.0.2.50")
    fake.add_phone(OTHER)
    common = CommonPhones(fake.client())
    assert common.registration(PHONE, PUBLISHER) is None and common.address_age(PHONE) is None and common.age() is None
    asyncio.run(common.read(0))
    asyncio.run(common.locate([PHONE], 60))
    assert common.registration(PHONE, PUBLISHER) == phones.Registration("Registered", ("192.0.2.50",), PUBLISHER)
    assert common.registration(OTHER, PUBLISHER).registered is False
    clock.ahead += ADDRESS_MAX_AGE - 5
    assert common.registration(PHONE, PUBLISHER) is not None
    clock.ahead += 10
    assert common.registration(PHONE, PUBLISHER) is None and common.age() > ADDRESS_MAX_AGE


def test_what_is_asked_of_voice_apps(fake):
    fake.add_phone(PHONE)
    common = CommonPhones(fake.client())
    asyncio.run(common.read(300, wait=4))
    asyncio.run(common.locate([PHONE], 60, wait=4))
    many = [f"SEP{n:012X}" for n in range(4000)]  # more than it takes in one request
    asyncio.run(common.locate(many, 240, wait=4))
    (path, lists), (_, one), (_, first), (_, second) = fake.questions
    assert path == "/phones" and set(lists["lists"]) == set(LISTS) and (lists["max_age"], lists["wait"]) == (300, 4)
    assert one["names"] == [PHONE] and one["max_age"] == 60
    # Never "every phone" (None): Voice Apps would spend its few questions on Jabber and the CTI ports.
    assert first["names"] + second["names"] == many and len(first["names"]) == 3600
    assert first["max_age"] == second["max_age"] == 240 and first["wait"] == 4 and second["wait"] < 4  # 4 s in all


def test_the_reasons_of_voice_apps_are_given_once(fake):
    fake.list_problems = {"phones": "HTTP 403", "lines": "HTTP 403", "locales": "not asked for", "addresses": "HTTP 404"}
    common = CommonPhones(fake.client())
    assert asyncio.run(common.read(0)) == "HTTP 403" and asyncio.run(common.locate([PHONE], 60)) == "HTTP 404"
    assert common.inventory(PUBLISHER, CONTROL_USER, None) is None


# ----- the Authentication URL (cucm/authurl.py) ---------------------------------------------------


def ask(answer, *, userid="voice-prc-remote", password="Remote-Secret!", device="SEP00AA00000001"):
    sent = []

    def handler(request):
        sent.append(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], text=answer[1])

    result = asyncio.run(authurl.check("cucm.example.test", userid, password, device,
                                       transport=httpx.MockTransport(handler)))
    return result, sent


@pytest.mark.parametrize("text, result", [
    ("AUTHORIZED", authurl.AUTHORIZED),
    ("  authorized\r\n", authurl.AUTHORIZED),
    ("UN-AUTHORIZED", authurl.UNAUTHORIZED),
    ("ERROR", authurl.ERROR),
    ("<html>Login</html>", authurl.ERROR),
])
def test_cucms_answers(text, result):
    got, (request,) = ask((200, text))
    assert got == result
    assert str(request.url) == "https://cucm.example.test:8443/ccmcip/authenticate.jsp" and request.method == "POST"
    assert parse_qs(request.content.decode()) == {"UserID": ["voice-prc-remote"], "Password": ["Remote-Secret!"],
                                                  "devicename": ["SEP00AA00000001"]}
    assert "Remote-Secret" not in str(request.url) and "cookie" not in request.headers


def test_what_cucm_cannot_take_is_not_sent():
    for kwargs in ({"userid": "bad user\n"}, {"password": ""}, {"device": ""}):
        got, sent = ask((200, "AUTHORIZED"), **kwargs)
        assert got == authurl.INVALID and sent == []


def test_no_clear_answer_is_an_error():
    with pytest.raises(authurl.AuthUrlError, match="HTTP 404"):
        ask((404, ""))
    with pytest.raises(authurl.AuthUrlError, match="HTTP 302"):
        ask((302, ""))
    with pytest.raises(authurl.AuthUrlError) as caught:
        ask(httpx.ConnectError("refused"))
    assert not caught.value.delivered
    with pytest.raises(authurl.AuthUrlError) as caught:
        ask(httpx.ReadTimeout("slow"))
    assert caught.value.delivered


def test_a_connection_that_never_opened_is_not_counted():
    """A connect timeout: the password never left (as a refused connection)."""
    with pytest.raises(authurl.AuthUrlError) as caught:
        ask(httpx.ConnectTimeout("no answer"))
    assert not caught.value.delivered and "no answer" in str(caught.value)


def test_an_ipv6_publisher_is_written_in_brackets():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, text="AUTHORIZED")

    asyncio.run(authurl.check("2001:db8::10", "voice-prc-remote", "Remote-Secret!", "SEP00AA00000001",
                              transport=httpx.MockTransport(handler)))
    assert str(sent[0].url) == "https://[2001:db8::10]:8443/ccmcip/authenticate.jsp"
