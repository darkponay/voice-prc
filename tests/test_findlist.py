"""CUCM's Find and List pages on every list of the config page (web/findlist.py): header links that
sort, "Rows per Page" and the pages, the search row, and the session's
memory of each list's search, sort and rows per page, used again by “Back To Find/List”.
And CUCM's Status box after an action (web/status.py): “Add successful”, “Update successful”,
“Delete successful” first, the details after; the toolbar's icons; the required-field note
only where a field is required."""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest

from ciscoprc.cucm.phones import NO_ACCOUNT, Inventory, Line, Phone
from ciscoprc.web import findlist
from ciscoprc.web.status import DELETE, UPDATE, succeeded
from tests.test_web import BASE, ORIGIN, csrf_of, login, session_of, web  # noqa: F401

TEMPLATES = Path(__file__).resolve().parents[1] / "src" / "ciscoprc" / "web" / "templates"
CSS = Path(__file__).resolve().parents[1] / "src" / "ciscoprc" / "web" / "static" / "cisco-prc.css"
# Each list, with the column it is first sorted by.
LISTS = [("/ui/phones", "/phones", "name")]


def text(client, path, **params):
    return html.unescape(client.get(path, params=params).text)


def grid(page):
    """The list's table, from its header row."""
    start = page.index('<table class="grid">')
    return page[start:page.index("</table>", start)]


def status_lines(page):
    """The Status box's lines, in order: (icon, text)."""
    box = page[page.index('<fieldset class="status">'):]
    box = box[:box.index("</fieldset>")]
    return re.findall(r'<span class="ci24 ci-(\w+)"></span></td><td>(.*?)</td></tr>', box, re.S)


def phones(state, *names, model="Cisco 7975"):
    """Phones with these descriptions, their device names (SEP...00, 01, 02...) and numbers in this order."""
    known = {} if state.inventory is None else dict(state.inventory.phones)
    for i, name in enumerate(names, len(known)):
        phone = Phone(f"SEP00AA000000{i:02}", name, model, "DP-Paris", "", (Line(1, f"10{i:02}"),))
        known[phone.key] = phone
    state.inventory = Inventory(phones=known, kind=NO_ACCOUNT)


def shown(page):
    """The descriptions in the list, from top to bottom."""
    return re.findall(r'<tr class="row-(?:even|odd)">\s*<td><a href="[^"]*">[^<]+</a></td>\s*<td>([^<]*)</td>', grid(page))


# ----- every list ---------------------------------------------------------------------


@pytest.mark.parametrize("path, list_path, first", LISTS)
def test_every_list_has_the_search_row_sort_links_and_rows_per_page(web, path, list_path, first):
    client, *_ = web
    login(client)
    page = text(client, path)
    assert f'<form method="get" action="{BASE}{list_path}" class="filterarea" id="findform">' in page
    assert '<input name="q" type="text" value=""' in page and ">Find</button>" in page
    assert ">Clear Filter</a>" in page
    # "Rows per Page": CUCM's choices, 50 first, joined to the search row's form (no script).
    rows = page[page.index('<select id="rows" name="rows" form="findform">'):]
    rows = rows[:rows.index("</select>")]
    assert re.findall(r'<option value="(\d+)"', rows) == ["25", "50", "100", "150", "200", "250"]
    assert '<option value="50" selected>' in rows and "Rows per Page" in page
    assert '<button type="submit" form="findform">Go</button>' in page
    # The first column is sorted, with CUCM's arrow; its link sorts it the other way.
    assert re.search(rf'<th class="sorted" aria-sort="ascending"><a href="{re.escape(BASE + list_path)}\?'
                     rf'sort={first}&amp;dir=desc">[^<]+</a><span class="sort-asc"></span></th>', client.get(path).text)
    others = re.findall(r'<th><a href="[^"]*\?sort=(\w+)&amp;dir=asc">', client.get(path).text)
    assert others and first not in others  # every other column sorts, ascending first


def test_a_header_sorts_up_then_down(web):
    client, state, *_ = web
    phones(state, "Bravo", "alpha", "Charlie")
    login(client)
    assert shown(text(client, "/ui/phones", sort="description")) == ["alpha", "Bravo", "Charlie"]  # without case
    down = text(client, "/ui/phones", sort="description", dir="desc")
    assert shown(down) == ["Charlie", "Bravo", "alpha"]
    assert '<span class="sort-desc"></span>' in down and 'aria-sort="descending"' in down
    assert f'href="{BASE}/phones?sort=description&dir=asc"' in down  # the sorted column's link: the other way
    assert shown(text(client, "/ui/phones", sort="name")) == ["Bravo", "alpha", "Charlie"]  # SEP...00, 01, 02
    assert shown(text(client, "/ui/phones", sort="name", dir="desc")) == ["Charlie", "alpha", "Bravo"]
    odd = text(client, "/ui/phones", sort="nope", dir="sideways")  # unknown: the first sort
    assert shown(odd) == ["Bravo", "alpha", "Charlie"] and '<span class="sort-asc"></span>' in odd
    # The search row keeps the sort, and a header keeps the search.
    found = text(client, "/ui/phones", field="description", op="contains", q="a", sort="description", dir="desc")
    assert '<input type="hidden" name="sort" value="description">' in found
    assert '<input type="hidden" name="dir" value="desc">' in found
    assert f'href="{BASE}/phones?field=description&op=contains&q=a&sort=model&dir=asc"' in found


def test_the_phones_sort_by_any_column(web):
    client, state, *_ = web
    phones(state, "one", "two")
    login(client)
    for column in ("name", "description", "model", "pool", "numbers", "status", "ip", "control"):
        page = text(client, "/ui/phones", sort=column)
        assert page.count('class="sort-asc"') == 1 and len(shown(page)) == 2, column


def test_rows_per_page_and_the_pages(web):
    client, state, *_ = web
    phones(state, *(f"phone{i:02}" for i in range(32)))
    login(client)
    first = text(client, "/ui/phones")
    assert "(1 - 32 of 32)" in first and "Page 1 of" not in first  # 50 a page
    page1 = text(client, "/ui/phones", rows="25")
    assert "(1 - 25 of 32)" in page1 and "Page 1 of 2" in page1 and '<option value="25" selected>' in page1
    assert f'href="{BASE}/phones?rows=25&p=2"' in page1  # the pages keep the rows per page
    page2 = text(client, "/ui/phones", rows="25", p="2")
    assert "(26 - 32 of 32)" in page2 and "Page 2 of 2" in page2 and "Previous Page" in page2
    assert "(1 - 32 of 32)" in text(client, "/ui/phones", rows="7")  # not one of CUCM's choices: 50
    assert "(1 - 32 of 32)" in text(client, "/ui/phones", rows="²5")


def test_the_phones_can_be_searched(web):
    client, state, *_ = web
    phones(state, "Lobby", "Lab", "")
    phones(state, "Office", model="Cisco 7841")
    login(client)

    def found(**params):
        return shown(text(client, "/ui/phones", **params))

    assert found() == ["Lobby", "Lab", "", "Office"]
    assert found(field="description", op="begins", q="L") == ["Lobby", "Lab"]
    assert found(field="name", op="ends", q="01") == ["Lab"]
    assert found(field="number", op="exact", q="1003") == ["Office"]
    assert found(field="model", op="contains", q="7841") == ["Office"]
    assert found(field="description", op="empty") == [""]
    assert found(field="description", op="notempty", sort="description", dir="desc") == ["Office", "Lobby", "Lab"]
    none = text(client, "/ui/phones", field="name", op="begins", q="zzz")
    assert "No phone matches the search." in none
    assert "4 desk phones, read in CUCM on" in none  # the status still counts the whole list


# ----- the session keeps each list's search, sort and rows per page -------------------------


def test_the_last_search_is_kept_for_the_session(web):
    client, state, _, admin = web
    phones(state, "Bravo", "alpha", "Charlie")
    login(client)
    searched = text(client, "/ui/phones", field="description", op="contains", q="a", sort="description", dir="desc",
                    rows="25")
    assert shown(searched) == ["Charlie", "Bravo", "alpha"]
    client.get("/ui/phones", params={"field": "description", "op": "begins", "q": "b", "sort": "description", "dir": "desc",
                                     "rows": "25"})
    # Opened again from the menu: as last seen.
    again = text(client, "/ui/phones")
    assert shown(again) == ["Bravo"] and 'value="b"' in again
    assert '<option value="25" selected>' in again and '<span class="sort-desc"></span>' in again
    # "Back To Find/List" leads there too.
    back = client.get("/ui/go", params={"to": "phones"})
    assert back.status_code == 303 and back.headers["location"] == f"{BASE}/phones"
    assert shown(text(client, "/ui/phones")) == ["Bravo"]
    # “Clear Filter”: the whole list, in the same sort and rows per page; kept so.
    assert f'href="{BASE}/phones?q=&sort=description&dir=desc&rows=25">Clear Filter</a>' in again
    cleared = text(client, "/ui/phones", q="", sort="description", dir="desc", rows="25")
    assert shown(cleared) == ["Charlie", "Bravo", "alpha"]
    assert shown(text(client, "/ui/phones")) == ["Charlie", "Bravo", "alpha"]
    # A new session starts afresh.
    client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    login(client)
    fresh = text(client, "/ui/phones")
    assert shown(fresh) == ["Bravo", "alpha", "Charlie"] and '<option value="50" selected>' in fresh


def test_a_listing_reads_only_its_own_values():
    memory = {}
    state = findlist.listing({"field": "x", "op": "y", "q": " a\x00b ", "sort": "z", "dir": "up", "rows": "99"},
                             memory, "l", path="/l", fields=("f",), default_field="f", sorts=("s",), default_sort="s")
    assert (state.field, state.op, state.sort, state.dir, state.rows) == ("f", "begins", "s", "asc", 50)
    assert memory["l"]["q"] == state.query and "\x00" not in state.query
    kept = findlist.listing({}, memory, "l", path="/l", fields=("f",), default_field="f", sorts=("s",),
                            default_sort="s")
    assert kept.query == state.query and kept.searched and kept.page == 1
    huge = findlist.listing({"rows": "9" * 5000, "p": "9" * 5000}, {}, "l", path="/l", fields=("f",),
                            default_field="f", sorts=("s",), default_sort="s")
    assert huge.rows == 50 and huge.page == 1


def test_the_search_operators_are_cucms():
    assert list(findlist.SEARCH_OPS) == ["begins", "contains", "ends", "exact", "empty", "notempty"]
    assert findlist.matches(["Bob Jones"], "begins", "bo") and not findlist.matches(["x"], "ends", "y")
    assert findlist.matches(["", "b"], "notempty", "ignored") and findlist.matches([""], "empty", "ignored")
    assert findlist.matches(["Abc"], "exact", "ABC") and findlist.matches(["anything"], "contains", "")
    assert findlist.page_number("²") == 1 and findlist.page_number("3") == 3
    assert findlist.page_of(list(range(5)), 9, 2) == ([4], 3, 3)


# ----- CUCM's Status box after an action --------------------------------------------------


def test_the_status_box_opens_with_cucms_line(web):
    client, state, _, admin = web
    login(client)
    session = session_of(admin)
    # One action of two parts: CUCM's line once, then each.
    succeeded(session.flash, UPDATE, "First part saved.")
    succeeded(session.flash, UPDATE, "Second part saved.")
    assert [t for _, t in status_lines(text(client, "/ui/about"))] == ["Update successful", "First part saved.",
                                                                       "Second part saved."]
    succeeded(session.flash, UPDATE, "Nothing changed.", kind="info")
    assert status_lines(text(client, "/ui/about")) == [("ok", "Update successful"), ("info", "Nothing changed.")]
    # A system notice (CUCM refusing the password of cisco-apps' account) comes right after CUCM's line.
    guard = state.cucm.thing.guard
    guard.refused, guard._refused_at = "HTTP 401", guard._clock()
    succeeded(session.flash, DELETE, "Something deleted.")
    lines = status_lines(text(client, "/ui/about"))
    assert [k for k, _ in lines] == ["ok", "warning", "ok"] and lines[0][1] == "Delete successful"
    assert lines[1][1].startswith("CUCM refuses the password of the account cisco-apps-api")
    assert lines[2][1] == "Something deleted."
    # A page with nothing done says CUCM's ready line.
    assert status_lines(admin._env.get_template("_status.html").render(flash=[])) == [("info", "Status: Ready")]


# ----- the toolbar's icons, the required-field note ----------------------------------------


def test_every_toolbar_item_has_an_icon():
    items = []
    for path in TEMPLATES.glob("*.html"):
        for match in re.finditer(r'class="tb-item">(.*?)</(?:a|button)>', path.read_text(encoding="utf-8")):
            items.append((path.name, match.group(1)))
    assert items
    missing = [(name, item) for name, item in items if not item.startswith('<span class="ci24 ci-')]
    assert not missing, missing
    css = CSS.read_text(encoding="utf-8")
    for name in ("next", "test", "refresh"):
        assert re.search(rf"\.ci-{name} \{{\s*background-image: url\(", css), name
    assert 'url("cucm/Back24.gif"); transform: scaleX(-1)' in css  # CUCM's own arrow, forward


def test_the_required_note_only_where_a_field_is_required(web):
    client, *_ = web
    login(client)
    note = "- indicates required item."
    for path in ("/ui/settings/remote", "/ui/phones", "/ui/about"):  # nothing that must be typed
        assert note not in text(client, path), path
