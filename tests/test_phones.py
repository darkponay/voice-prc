"""cucm/phones.py: the desk phones and the remote control account, as read from CUCM; and
cucm/authurl.py: the account checked as the phones check it."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from ciscoprc.cucm import authurl, phones
from ciscoprc.cucm.phones import Inventory, Line, account_problem, load_inventory, phones_from_rows


def row(name, index=None, dn=None, **extra):
    return {"devicename": name, "devdesc": extra.get("desc", f"{name} desk"), "modelname": "Cisco 8845",
            "poolname": "DP-Paris", "ownerid": extra.get("owner"), "lineindex": None if index is None else str(index),
            "dnpattern": dn, "partname": extra.get("partition", "PT-Internal"), "linelabel": extra.get("label"),
            "linedisplay": extra.get("display")}


class Axl:
    """sql_all answers by what the query reads."""

    def __init__(self, rows=(), apps=(), ends=(), app_devices=(), end_devices=(), groups=()):
        self.answers = {"FROM device d": list(rows), "FROM applicationuser au": list(apps),
                        "FROM enduser eu": list(ends), "FROM applicationuserdevicemap": list(app_devices),
                        "FROM enduserdevicemap": list(end_devices), "dirgroupmap": list(groups)}
        self.queries: list[str] = []

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        assert "{paging}" in query and "{names}" not in query
        for marker in ("applicationuserdevicemap", "enduserdevicemap", "dirgroupmap"):
            if marker in query:
                return self.answers[f"FROM {marker}" if "devicemap" in marker else marker]
        for marker in ("FROM applicationuser au", "FROM enduser eu", "FROM device d"):
            if marker in query:
                return self.answers[marker]
        raise AssertionError(query)


def test_rows_become_phones_with_their_lines_in_button_order():
    found = phones_from_rows([
        row("SEP00AA00000001", 2, "1002", label="Sales"),
        row("SEP00AA00000001", 1, "1001", display="Jeanne Dupont"),
        row("SEP00AA00000001", 1, "1001"),  # the same line again (a second join row): once
        row("SEP00AA00000001", 3, None),  # an intercom line: no DN from the query
        row("sep00aa00000002", owner="jdupont"),  # no line
        row("", 1, "9999"),
    ])
    assert list(found) == ["SEP00AA00000001", "SEP00AA00000002"]
    first = found["SEP00AA00000001"]
    assert first.lines == (Line(1, "1001", "PT-Internal", "Jeanne Dupont"), Line(2, "1002", "PT-Internal", "Sales"))
    assert (first.model, first.pool, first.description) == ("Cisco 8845", "DP-Paris", "SEP00AA00000001 desk")
    second = found["SEP00AA00000002"]
    assert second.name == "sep00aa00000002" and second.owner == "jdupont" and second.lines == ()


def test_the_phones_query_reads_desk_phones_only():
    sql = phones.PHONES_SQL
    assert "d.tkclass = 1" in sql and "NOT IN (72, 645)" in sql and "LIKE 'SEP%'" in sql
    assert "tkpatternusage = 2" in sql and "ORDER BY d.name, dnpm.numplanindex" in sql


@pytest.mark.parametrize("axl, kind, controlled", [
    (Axl(apps=[{"pk": "1", "userid": "cisco-prc-remote"}],
         app_devices=[{"devicename": "SEP00AA00000001"}, {"devicename": "sep00aa00000009"}]),
     phones.APPLICATION, {"SEP00AA00000001", "SEP00AA00000009"}),
    (Axl(ends=[{"pk": "1", "userid": "cisco-prc-remote", "status": "1"}], end_devices=[{"devicename": "SEP00AA00000001"}]),
     phones.END, {"SEP00AA00000001"}),
    (Axl(ends=[{"pk": "1", "userid": "cisco-prc-remote", "status": "2"}], end_devices=[{"devicename": "SEP1"}]),
     phones.INACTIVE, set()),
    (Axl(apps=[{"pk": "1"}], ends=[{"pk": "2", "status": "1"}]), phones.BOTH, set()),
    (Axl(), phones.MISSING, set()),
])
def test_the_account_and_its_controlled_devices(axl, kind, controlled):
    inventory = asyncio.run(load_inventory(axl, "Cisco-PRC-Remote"))
    assert inventory.kind == kind and inventory.controlled == controlled
    assert all("'cisco-prc-remote'" in q for q in axl.queries if "{names}" not in q and "LOWER(" in q)


def test_no_account_reads_only_the_phones():
    axl = Axl(rows=[row("SEP00AA00000001", 1, "1001")])
    inventory = asyncio.run(load_inventory(axl, ""))
    assert inventory.kind == phones.NO_ACCOUNT and len(axl.queries) == 1 and not inventory.controls("SEP00AA00000001")
    assert "No remote control account is set" in account_problem(inventory)


def test_what_the_account_controls():
    axl = Axl(rows=[row("SEP00AA00000001", 1, "1001"), row("SEP00AA00000002", 1, "1002")],
              apps=[{"pk": "1"}], app_devices=[{"devicename": "SEP00AA00000001"}, {"devicename": "SEPGONE"}])
    inventory = asyncio.run(load_inventory(axl, "cisco-prc-remote"))
    assert inventory.controls("sep00aa00000001") and not inventory.controls("SEP00AA00000002")
    assert inventory.controlled_phones == 1 and account_problem(inventory) is None


@pytest.mark.parametrize("kind, controlled, text", [
    (phones.MISSING, frozenset(), "is not a CUCM user"),
    (phones.BOTH, frozenset(), "both an application user and an end user"),
    (phones.INACTIVE, frozenset(), "inactive end user"),
    (phones.APPLICATION, frozenset(), "controls no phone in CUCM"),
])
def test_why_no_phone_can_be_controlled(kind, controlled, text):
    assert text in account_problem(Inventory(account="cisco-prc-remote", kind=kind, controlled=controlled))


def test_the_accounts_groups_are_listed_for_the_warning():
    axl = Axl(groups=[{"groupname": "Standard CCM End Users"}, {"groupname": "a group"},
                      {"groupname": "Standard CCM End Users"}])
    assert asyncio.run(phones.account_groups(axl, "cisco-prc-remote", phones.END)) == ["a group",
                                                                                        "Standard CCM End Users"]
    assert "enduserdirgroupmap" in axl.queries[0]
    assert asyncio.run(phones.account_groups(axl, "x", phones.MISSING)) == [] and len(axl.queries) == 1


# ----- the Authentication URL (cucm/authurl.py) ---------------------------------------------------


def ask(answer, *, userid="cisco-prc-remote", password="Remote-Secret!", device="SEP00AA00000001"):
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
    assert parse_qs(request.content.decode()) == {"UserID": ["cisco-prc-remote"], "Password": ["Remote-Secret!"],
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

    asyncio.run(authurl.check("2001:db8::10", "cisco-prc-remote", "Remote-Secret!", "SEP00AA00000001",
                              transport=httpx.MockTransport(handler)))
    assert str(sent[0].url) == "https://[2001:db8::10]:8443/ccmcip/authenticate.jsp"


def test_controlled_devices_are_desk_phones_only():
    """Jabber clients (CSF, BOT, TCT, TAB) and CTI ports are not phones Cisco PRC can control."""
    for sql in (phones.CONTROLLED_APP_SQL, phones.CONTROLLED_END_SQL):
        assert "d.tkclass = 1" in sql and "NOT IN (72, 645)" in sql and "LIKE 'SEP%'" in sql


# ----- the service's copy (server.State) ------------------------------------------------------------


def _state(tmp_path, axl=None, ris=None):
    import dataclasses

    from ciscoprc import config
    from ciscoprc.server import State
    from ciscoprc.store import Store
    from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS

    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, phones=dataclasses.replace(cfg.phones, control_user="cisco-prc-remote"))
    return State(cfg, store=Store(tmp_path / "db"), axl=axl, ris=ris)


class Ris:
    def __init__(self):
        self.answers = []

    async def select(self, names):
        return self.answers.pop(0)


def test_a_phone_missing_from_partial_answers_ages_out(tmp_path, monkeypatch):
    """A node that does not answer: the phones it holds keep their last registration for
    REGISTRATION_MAX_AGE, not longer; an older record never replaces a newer one."""
    from ciscoprc import server
    from ciscoprc.cucm.risport import Registration, Selection

    now = [5000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    ris = Ris()
    state = _state(tmp_path, ris=ris)
    state.inventory = Inventory(phones={key: phones.Phone(key, "", "Cisco 8845", "", "", ()) for key in ("SEPA", "SEPB")})
    state._inventory_read.set()

    def reg(name, status="Registered", stamp=100):
        return Registration(name, status, ("192.0.2.1",) if status == "Registered" else (), "n1", stamp)

    ris.answers.append(Selection({"SEPA": reg("SEPA"), "SEPB": reg("SEPB")}))
    asyncio.run(state.load_registrations())
    # Then only partial answers, without SEPB, and an older record of SEPA from another node.
    for _ in range(16):
        now[0] += 60
        ris.answers.append(Selection({"SEPA": reg("SEPA", "UnRegistered", 50)}, complete=False, problems=["n2 down"]))
        asyncio.run(state.load_registrations())
        if now[0] - 5000 <= server.REGISTRATION_MAX_AGE:
            assert state.registration("SEPB") is not None
            assert state.registration("SEPA").status == "Registered"  # the older record does not replace it
    assert state.registration("SEPB") is None  # 16 minutes old: no longer trusted
    # SEPA's newer record aged out too: the only one RisPort70 still gives is taken.
    assert state.registration("SEPA").status == "UnRegistered"


def test_health_waits_for_the_phones(tmp_path):
    from ciscoprc.cucm.risport import Selection

    ris = Ris()
    state = _state(tmp_path, axl=Axl(), ris=ris)
    assert state.health()["ready"] is False  # the phones were never read
    state.inventory = Inventory(phones={"SEPA": phones.Phone("SEPA", "", "Cisco 8845", "", "", ())})
    state._inventory_read.set()
    assert state.health()["ready"] is False  # nor where they are registered
    ris.answers.append(Selection({}))
    asyncio.run(state.load_registrations())
    assert state.health()["ready"] is True


def test_a_refusal_reads_again_whether_the_account_controls_the_phone(tmp_path):
    axl = Axl(apps=[{"pk": "1", "userid": "cisco-prc-remote"}], app_devices=[{"devicename": "SEP00AA00000002"}])
    state = _state(tmp_path, axl=axl)
    state.inventory = Inventory(phones={}, account="cisco-prc-remote", kind=phones.APPLICATION,
                                controlled=frozenset({"SEP00AA00000001", "SEP00AA00000002"}))
    assert state.remote.still_controls == state.still_controls
    assert asyncio.run(state.still_controls("SEP00AA00000001")) is False
    assert state.inventory.controlled == {"SEP00AA00000002"}  # the page no longer offers it
    assert asyncio.run(state.still_controls("sep00aa00000002")) is True
