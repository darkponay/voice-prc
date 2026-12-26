"""Device > Phone: the columns of the list, what sorts it and what is searched in it. How every list works (the conditions,
the pages, "Rows per Page", the memory of the session) is tested with the library, in cisco-apps."""

from __future__ import annotations

import time

from ciscoapps_client.reading import read

from ciscoprc.cucm.phones import APPLICATION, NO_ACCOUNT, Inventory, Line, Phone
from ciscoprc.cucm.risport import Registration
from tests.test_web import BASE, login, show, web  # noqa: F401 (the fixture)


def phones(state, *names, model="Cisco 7975", owner="", pool="DP-Paris"):
    """Phones with these descriptions, their device names (SEP...00, 01, 02...) and numbers in this order."""
    known = {} if state.inventory is None else dict(state.inventory.phones)
    for i, name in enumerate(names, len(known)):
        phone = Phone(f"SEP00AA000000{i:02}", name, model, pool, owner, (Line(1, f"10{i:02}"),))
        known[phone.key] = phone
    state.inventory = Inventory(phones=known, kind=NO_ACCOUNT, loaded_at=time.monotonic())


def registered(state, number, status="Registered", ip=""):
    name = f"SEP00AA000000{number:02}"
    state.registrations[name] = (Registration(name, status, (ip,) if ip else (), "n1" if ip else None, 1794900000),
                                 time.monotonic())


def shown(page):
    """The descriptions in the list, from top to bottom."""
    return [row[1] for row in page.rows]


def test_the_columns(web):  # noqa: F811
    client, state, *_ = web
    phones(state, "Lobby")
    registered(state, 0, ip="192.0.2.50")
    login(client)
    page = show(client, "/phones")
    assert page.title == "Find and List Phones" and page.toolbar == page.bottom == []  # nothing to add nor to select
    assert page.headings == ["Device Name(Line)", "Description", "Device Type", "Device Pool", "Directory Numbers", "Status",
                             "IPv4 Address", "Remote Control"]
    assert page.rows == [["SEP00AA00000000", "Lobby", "Cisco 7975", "DP-Paris", "1000", "Registered with n1", "192.0.2.50",
                          "Not controlled"]]
    assert page.link("SEP00AA00000000") == f"{BASE}/phones/SEP00AA00000000"


def test_the_phones_sort_by_every_column(web):  # noqa: F811
    client, state, *_ = web
    phones(state, "Bravo", "alpha")
    phones(state, "Charlie", model="Cisco 8845", pool="DP-Rome")
    registered(state, 0, "UnRegistered")
    registered(state, 1, ip="192.0.2.51")
    registered(state, 2, ip="192.0.2.50")
    login(client)
    assert shown(show(client, "/phones")) == ["Bravo", "alpha", "Charlie"]  # by device name
    for column, up in (("name", ["Bravo", "alpha", "Charlie"]), ("description", ["alpha", "Bravo", "Charlie"]),
                       ("numbers", ["Bravo", "alpha", "Charlie"])):
        assert shown(show(client, "/phones", sort=column, dir="asc")) == up, column
        assert shown(show(client, "/phones", sort=column, dir="desc")) == up[::-1], column
    assert shown(show(client, "/phones", sort="model", dir="desc"))[0] == "Charlie"
    assert shown(show(client, "/phones", sort="pool", dir="desc"))[0] == "Charlie"
    assert shown(show(client, "/phones", sort="status", dir="asc"))[-1] == "Bravo"  # the registered ones first
    assert shown(show(client, "/phones", sort="ip", dir="asc"))[:2] == ["Charlie", "alpha"]
    assert len(shown(show(client, "/phones", sort="control", dir="asc"))) == 3


def test_the_controlled_phones_come_first_when_sorted_so(web):  # noqa: F811
    client, state, *_ = web
    phones(state, "a", "b", "c")
    state.inventory = Inventory(phones=state.inventory.phones, account="u", kind=APPLICATION,
                                controlled=frozenset({"SEP00AA00000001"}))
    login(client)
    page = show(client, "/phones", sort="control", dir="asc")
    assert [row[-1] for row in page.rows] == ["Controlled", "Not controlled", "Not controlled"] and shown(page)[0] == "b"


def test_the_phones_can_be_searched(web):  # noqa: F811
    client, state, *_ = web
    phones(state, "Lobby", "Lab", "")
    phones(state, "Office", model="Cisco 7841", owner="jdupont")
    registered(state, 3, ip="192.0.2.77")
    login(client)

    def found(**params):
        return shown(show(client, "/phones", **params))

    assert found() == ["Lobby", "Lab", "", "Office"]
    page = show(client, "/phones")
    fields = next(menu for menu in page.root.all("select") if any(o.text == "Owner User ID" for o in menu.all("option")))
    assert [o.text for o in fields.all("option")] == [
        "Device Name", "Description", "Directory Number", "Device Type", "Device Pool", "Owner User ID", "IP Address"]
    names = {o.text: o.attrs["value"] for o in fields.all("option")}
    for word, condition, typed, expected in (
        ("Description", "begins", "L", ["Lobby", "Lab"]),
        ("Device Name", "ends", "01", ["Lab"]),
        ("Directory Number", "exact", "1003", ["Office"]),
        ("Device Type", "contains", "7841", ["Office"]),
        ("Owner User ID", "exact", "jdupont", ["Office"]),
        ("IP Address", "begins", "192.0.2.7", ["Office"]),
        ("Device Pool", "contains", "Rome", []),
        ("Description", "empty", "", [""]),
    ):
        assert found(field=names[word], op=condition, q=typed) == expected, word
    none = show(client, "/phones", field="name", op="begins", q="zzz")
    assert none.rows == [] and none.empty.startswith("No record matches the search.")
    assert ("info", "0 records found") in none.status


def test_the_list_opens_again_as_it_was_last_seen(web):  # noqa: F811
    """"Back To Find/List", on the page of a phone, leads to the same search and the same order."""
    client, state, *_ = web
    phones(state, "Bravo", "alpha", "Charlie")
    login(client)
    assert shown(show(client, "/phones", sort="description", dir="desc")) == ["Charlie", "Bravo", "alpha"]
    back = client.get("/ui/go", params={"to": "phones"})
    assert back.status_code == 303 and back.headers["location"] == f"{BASE}/phones"
    assert shown(read(client.get("/ui/phones"))) == ["Charlie", "Bravo", "alpha"]
