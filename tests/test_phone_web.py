"""Device > Phone (web/phones.py): the list of phones, a phone's Remote Control page, its live
view and its keys."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re

import pytest
from voiceapps_client import MAX_FORMS, texts
from voiceapps_client.reading import read
from voiceapps_client.testing import PUBLISHER

from voiceprc.phone.client import ItemResult, PhoneFailed, PhoneRefused
from voiceprc.remote import Remote
from voiceprc.server import NO_PASSWORD
from voiceprc.web import phones as phone_pages
from tests.fakecucm import CONTROL_USER, Clock
from tests.test_remote import FakePhones
from tests.test_web import BASE, LOGIN, ORIGIN, PERSON, csrf_of, login, session_of, show, web  # noqa: F401 - web: the fixture

CONTROLLED, OTHER, DOWN, NO_IP = "SEP00AA00000001", "SEP00AA00000002", "SEP00AA00000003", "SEP00AA00000004"
IP = "192.0.2.50"
SCREEN_AND_KEYS = "Phone Screen and Keys"
JSON = {**ORIGIN, "Accept": "application/json"}


@pytest.fixture
def site(web, monkeypatch):  # noqa: F811
    """The config page, logged in, with four phones in CUCM: the account controls three."""
    client, state, fake, admin = web
    more = {"model": "Cisco 8845", "pool": "DP-Paris"}
    fake.add_phone(CONTROLLED, IP, app_users=(CONTROL_USER,), lines=("1001", "1002"), owner="bjones", **more)
    fake.add_phone(OTHER, "192.0.2.51", lines=("1003",), **more)
    fake.add_phone(DOWN, app_users=(CONTROL_USER,), lines=("1004",), **more)
    fake.add_phone(NO_IP, "192.0.2.53", app_users=(CONTROL_USER,), lines=("1005",), **{**more, "model": "Cisco 7841"})
    fake.addresses[NO_IP]["ips"] = []
    monkeypatch.setattr(phone_pages, "SETTLE_SECONDS", 0)
    state.store.set_settings({"phones.control_user": CONTROL_USER})
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, control_user=CONTROL_USER))
    to_phones = FakePhones()
    state.remote = Remote(to_phones)
    assert login(client).status_code == 200
    return client, state, admin, to_phones


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def post(client, admin, path, headers=ORIGIN, **form):
    """A form of a phone's page, with the tokens of a page that was just opened."""
    tokens = {"csrf": csrf_of(admin), "form": session_of(admin).new_form()}
    return client.post(f"/ui/phones/{path}", data={**tokens, **form}, headers=headers)


def press(client, page, button, **typed):
    """A button of a phone's page: the page that comes in the end."""
    answer = page.press(client, button, headers=ORIGIN, **typed)
    return show(client, f"/phones/{CONTROLLED}") if answer.status_code == 303 else answer


def said(page):
    """The Status box, as one text."""
    return " ".join(text for _, text in page.status)


def keys_of(page):
    """The keys that the page offers, as their buttons send them."""
    return [key.attrs["value"] for key in page.root.all("button", form="keyform")]


def told(answer):
    """What an answer tells remote.js, as one text."""
    return " ".join(text for _, text in answer.json()["status"])


def script_lines(page):
    """The Status box as remote.js finds it in the page: {"done", "trouble", "notices"}, each a list of lines."""
    return {what: [tuple(line) for line in lines]
            for what, lines in json.loads(page.root.first(id="remote").attrs["data-said"]).items()}


def test_the_list_shows_every_desk_phone_its_registration_and_control(site):
    client, *_ = site
    page = show(client, "/phones")
    assert page.status_code == 200
    assert [(row[0], row[5], row[6], row[7]) for row in page.rows] == [
        (CONTROLLED, f"Registered with {PUBLISHER}", IP, "Controlled"),
        (OTHER, f"Registered with {PUBLISHER}", "192.0.2.51", "Not controlled"),
        (DOWN, "UnRegistered", "", "Controlled"),
        (NO_IP, f"Registered with {PUBLISHER}", "", "Controlled")]
    assert page.rows[0][4] == "1001 1002" and page.link(CONTROLLED) == f"{BASE}/phones/{CONTROLLED}"
    assert [kind for kind, _ in page.status] == ["info"]
    assert re.fullmatch(r"Phones read in CUCM on \d{4}-\d\d-\d\d \d\d:\d\d \S+", said(page))
    assert [row[0] for row in show(client, "/phones", field="number", op="begins", q="1003").rows] == [OTHER]


def test_the_list_says_why_no_phone_can_be_controlled(site, clock):
    client, state, *_ = site
    fake = client.fake
    fake.lists["app_users"] = {}
    assert "controls no phone in CUCM" in said(show(client, "/phones"))
    fake.lists["app_users"] = {CONTROL_USER: [CONTROLLED]}
    clock.ahead += 301
    state.remote = Remote(None, why=NO_PASSWORD)
    assert "password is not set" in said(show(client, "/phones"))
    fake.set_cucm(api_user=CONTROL_USER)  # voice-apps' account is given this one meanwhile
    take(state)
    assert "is also the CUCM account of this server's applications" in said(show(client, "/phones"))


def test_a_controlled_phone_shows_its_screen_and_its_keys(site):
    client, _, _, fake = site
    page = client.get(f"/ui/phones/{CONTROLLED.lower()}")
    assert page.status_code == 200 and fake.sent == [("screenshot", IP)]
    seen = read(page)
    assert seen.title == "Remote Control" and seen.status == [("info", "Status: Ready")]
    assert list(seen.groups) == ["Phone Information", SCREEN_AND_KEYS, "Dial"]  # the first group is what the page is about
    picture = seen.root.first("img", id="screen").attrs
    assert re.fullmatch(r"data:image/png;base64,[A-Za-z0-9+/=]+", picture["src"])
    assert (picture["width"], picture["height"]) == ("2", "1")
    assert re.search(r"Taken at \d\d:\d\d:\d\d \S+\.", seen.groups[SCREEN_AND_KEYS].text)
    assert {"Soft1", "Soft5", "NavSelect", "KeyPad0", "Line2", "Messages", "Speaker"} <= set(keys_of(seen))
    assert "Line3" not in keys_of(seen) and seen.root.all(disabled=True) == []
    rows = {row.all("td")[0].text: [b.text for b in row.all("button")] for row in seen.groups[SCREEN_AND_KEYS].all("tr")}
    assert list(rows) == ["Softkeys", "Navigation", "Keypad", "Lines", "Features", "Call", "Audio"]
    assert rows["Navigation"] == ["Up", "Left", "Select", "Right", "Down", "Back"] and rows["Lines"] == ["1: 1001", "2: 1002"]
    assert {("FixedFeature1", "Transfer"), ("FixedFeature2", "Conference"), ("FixedFeature3", "Hold"), ("Release", "Release"),
            ("VolDwn", "Volume Down"), ("VolUp", "Volume Up"), ("NavUp", "Up"), ("NavDwn", "Down"), ("NavLeft", "Left"),
            ("NavRight", "Right")} <= {(b.attrs["value"], b.text) for b in seen.root.all("button", form="keyform")}
    assert all(key.has("class", "cuesButton") for key in seen.root.all("button", form="keyform"))  # the kit's buttons
    assert phone_pages.REAL_CALL in seen.root.first("fieldset", class_="content-buttonbar").text  # a note, at the bottom
    assert seen.values["Device Name"] == CONTROLLED and seen.values["Owner User ID"] == "bjones"
    assert seen.values["Status"] == f"Registered with {PUBLISHER}" and seen.values["IP Address"] == IP
    assert seen.values["Remote Control Account"] == f"voice-prc-remote (controls {CONTROLLED})"
    # Refresh takes the screen again. The live view needs the script: without it, voice-prc.css hides its two buttons.
    assert seen.toolbar == seen.bottom == ["Refresh", "Start Live View"]
    assert [b.text for b in seen.root.all("a", data_do="live-view")] == ["Start Live View"] * 2
    assert seen.link("Refresh") == f"{BASE}/phones/{CONTROLLED}"
    assert seen.related == [("phones", "Back To Find/List"), ("settings_remote", "Remote Control Settings")]
    assert re.search(rf'<script src="{re.escape(BASE)}/static/remote\.js\?v=\w+" defer>', page.text)
    csp = page.headers["content-security-policy"]
    assert re.search(rf"script-src [^;]*{re.escape(BASE)}/static/remote\.js[ ;]", csp)
    assert re.search(rf"connect-src [^;]*{re.escape(BASE)}/phones/($|[ ;])", csp)
    script = client.get("/ui/static/remote.js")
    assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")


@pytest.mark.parametrize("name, text", [
    (OTHER, "does not control SEP00AA00000002"),
    (DOWN, "is not registered with CUCM (UnRegistered)"),
    (NO_IP, "CUCM gives no IP address"),
])
def test_a_phone_that_cannot_be_reached_gets_nothing(site, name, text):
    client, _, admin, fake = site
    page = show(client, f"/phones/{name}")
    assert page.status_code == 200 and page.status[0][0] == "error" and text in said(page)
    # Nothing that would do nothing: no key, no number to dial, no live view.
    assert list(page.groups) == ["Phone Information"] and keys_of(page) == []
    assert page.toolbar == page.bottom == ["Refresh"] and "remote.js" not in page.html
    assert page.root.first("form", id="pageform") is None and phone_pages.REAL_CALL not in page.html
    key = post(client, admin, f"{name}/key", action="Soft1")
    assert key.status_code == 303 and text in said(read(client.get(key.headers["location"])))
    screen = client.get(f"/ui/phones/{name}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    assert screen.status_code == 409 and text in told(screen)
    assert fake.sent == []


def test_a_phone_without_a_screen_to_show_keeps_its_keys(site):
    """Reachable, but its screen did not come: the Status box says why, and the keys still work."""
    client, _, admin, fake = site
    fake.answer = PhoneFailed("the phone's Web Access refused CGI/Screenshot (HTTP 404)")
    page = show(client, f"/phones/{CONTROLLED}")
    assert page.status == [("error", f"{CONTROLLED}: the phone's Web Access refused CGI/Screenshot (HTTP 404).")]
    assert list(page.groups) == ["Phone Information", SCREEN_AND_KEYS, "Dial"] and "Soft1" in keys_of(page)
    assert page.root.first("img", id="screen") is None or "src" not in page.root.first("img", id="screen").attrs
    assert "No screen to show." in page.groups[SCREEN_AND_KEYS].text and "Start Live View" in page.toolbar
    fake.answer = None
    assert post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1").json()["ok"] is True


def test_a_phone_that_cucm_knows_nothing_of_is_not_registered(site):
    client, _, admin, fake = site
    client.fake.addresses[CONTROLLED] = {"status": "", "ips": [], "node": "", "since": 0}
    assert show(client, "/phones").rows[0][5] == "Unknown"
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    assert screen.status_code == 409 and "is not registered with CUCM (no registration known)" in told(screen)
    assert fake.sent == []


def test_registrations_too_old_are_not_trusted(site, clock):
    client, _, admin, fake = site
    token = {"X-CSRF-Token": csrf_of(admin)}
    assert client.get(f"/ui/phones/{CONTROLLED}/screen", headers=token).status_code == 200
    client.fake.list_problems = {"addresses": "HTTP 503"}
    clock.ahead += 14 * 60
    assert client.get(f"/ui/phones/{CONTROLLED}/screen", headers=token).status_code == 200
    clock.ahead += 2 * 60
    fake.sent.clear()
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers=token)
    assert screen.status_code == 503
    assert told(screen) == f"PRC does not know where {CONTROLLED} is registered: nothing is sent to it. HTTP 503."
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1")
    assert key.status_code == 503 and fake.sent == []


def test_a_phone_that_moved_gets_its_requests_at_its_new_address(site, clock):
    client, _, admin, fake = site
    show(client, f"/phones/{CONTROLLED}")
    client.fake.register(CONTROLLED, "192.0.2.99")
    clock.ahead += 61
    post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1")
    assert fake.sent == [("screenshot", IP), ("execute", "192.0.2.99", ("Key:Soft1",))]


def test_a_phone_just_given_to_the_account_works_after_a_minute(site, clock):
    client, _, _, fake = site
    assert "a change shows after a minute at most" in said(show(client, f"/phones/{OTHER}"))
    client.fake.lists["app_users"][CONTROL_USER].append(OTHER)
    clock.ahead += 61
    assert show(client, f"/phones/{OTHER}").status == [("info", "Status: Ready")] and len(fake.sent) == 1


def test_nothing_is_sent_when_cucm_could_not_be_asked_after_a_refusal(site):
    client, state, admin, fake = site
    client.fake.set_cucm(password="")  # voice-apps no longer gives PRC its account's password
    take(state)
    state.remote = Remote(fake)
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1")
    assert key.status_code == 503 and "gives PRC no CUCM account" in told(key) and fake.sent == []
    # Every page says it, as a warning: here it is why nothing is sent, and it is said once, as an error.
    why = ("error", state.cucm_missing)
    assert show(client, "/phones").status[-1] == ("warning", state.cucm_missing)
    assert show(client, f"/phones/{CONTROLLED}").status == [why]
    assert post(client, admin, f"{CONTROLLED}/key", action="Soft1").status_code == 303
    assert show(client, f"/phones/{CONTROLLED}").status == [why]
    settings_page = show(client, "/settings/remote")
    tested = settings_page.press(client, "Test Account", headers=ORIGIN, password="x", password_confirm="x")
    assert tested.status_code == 503 and tested.status == [why]


def test_a_phone_not_in_cucm_is_not_found(site):
    client, _, admin, fake = site
    page = show(client, "/phones/SEP0000DEADBEEF")
    assert page.status_code == 404 and page.title == "Remote Control" and page.toolbar == [] and page.groups == {}
    assert page.status == [("error", texts.gone("SEP0000DEADBEEF"))]
    assert page.related == [("phones", "Back To Find/List")] and page.link("This Page") == f"{BASE}/help/remote-control"
    for name in ("CSFJDUPONT", "9" * 30, "SEP" + "9" * 300, "%00", "%C3%A9"):
        assert client.get(f"/ui/phones/{name}").status_code == 404, name
    assert post(client, admin, "SEP0000DEADBEEF/key", headers=JSON, action="Soft1").status_code == 404
    assert fake.sent == []


def test_a_key_is_sent_once_logged_and_back_to_the_page(site, caplog):
    client, _, admin, fake = site
    caplog.set_level(logging.INFO, logger="voiceprc.remote")
    sent = post(client, admin, f"{CONTROLLED}/key", action="NavSelect")
    assert sent.status_code == 303 and sent.headers["location"] == f"{BASE}/phones/{CONTROLLED}"
    assert fake.sent == [("execute", IP, ("Key:NavSelect",))]
    assert read(client.get(sent.headers["location"])).status == [("info", "“Select” sent to SEP00AA00000001.")]
    assert any("bjones sent Key:NavSelect to SEP00AA00000001" in r.getMessage() for r in caplog.records)
    # The same key twice from the same page: two presses.
    page = show(client, f"/phones/{CONTROLLED}")
    fake.sent.clear()
    for _ in range(2):
        assert press(client, page, "Select").status == [("info", "“Select” sent to SEP00AA00000001.")]
    assert [s for s in fake.sent if s[0] == "execute"] == [("execute", IP, ("Key:NavSelect",))] * 2


def test_a_number_is_dialed_once_from_a_page(site):
    client, _, _, fake = site
    page = show(client, f"/phones/{CONTROLLED}")
    done = press(client, page, "Dial", number="+33 1 99 00 01 01")
    assert done.status == [("info", f"Dial +33199000101 sent to {CONTROLLED}.")] and done.values["Number"] == ""
    again = press(client, page, "Dial", number="+33 1 99 00 01 01")  # a double click
    assert again.status == [("warning", texts.FORM_USED)]
    assert [s for s in fake.sent if s[0] == "execute"] == [("execute", IP, ("Dial:+33199000101",))]


@pytest.mark.parametrize("typed, why", [
    ("12a", texts.not_valid("Number", phone_pages.NUMBER.error)),
    ("", texts.required("Number")),
    ("€" * 64, texts.not_valid("Number", phone_pages.NUMBER.error)),  # the longest that the field takes, as sent
])
def test_a_wrong_number_is_shown_again_with_what_is_wrong(site, typed, why):
    client, _, _, fake = site
    page = press(client, show(client, f"/phones/{CONTROLLED}"), "Dial", number=typed)
    assert page.status_code == 400 and page.status == [("error", why)] and page.problems == {"number": why}
    assert page.values["Number"] == typed and page.focus == "number" and "Soft1" in keys_of(page)
    assert [s for s in fake.sent if s[0] == "execute"] == []
    assert press(client, page, "Dial", number="1002").status[0][0] == "info"


def test_keys_for_the_script_answer_json(site):
    client, _, admin, fake = site
    answer = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft2")
    assert answer.status_code == 200 and answer.json() == {
        "ok": True, "status": [["info", "“Softkey 2” sent to SEP00AA00000001."]], "notices": []}
    fake.answer = PhoneRefused("the phone refused the remote control account (HTTP 401)")
    refused = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft2")
    assert refused.status_code == 503 and "sends nothing to the phones" in told(refused)
    again = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft2")
    assert again.status_code == 503 and len(fake.sent) == 2  # paused: not sent
    assert refused.json()["ok"] is again.json()["ok"] is False


def test_the_script_is_told_what_the_phone_did_not_do(site, monkeypatch):
    """"ok" is false: it then sends none of the keys that wait, and leaves the number in its field."""
    client, _, admin, fake = site

    async def execute(ip, uris):
        return [ItemResult(uri, 6, "URI not found") for uri in uris]

    monkeypatch.setattr(fake, "execute", execute)
    for path, form in (("key", {"action": "Soft1"}), ("dial", {"number": "1002"})):
        answer = post(client, admin, f"{CONTROLLED}/{path}", headers=JSON, **form)
        assert answer.status_code == 200 and answer.json()["ok"] is False, path
        [(kind, text)] = answer.json()["status"]
        assert kind == "warning" and text.startswith(f"{CONTROLLED} did not do it: "), path


def test_the_page_tells_the_script_where_and_how_often_to_read_the_screen(site):
    client, state, *_ = site
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones, live_view_seconds=7))
    data = show(client, f"/phones/{CONTROLLED}").root.first(id="remote").attrs
    assert data["data-seconds"] == "7"
    screen = client.get("/ui" + data["data-screen"].removeprefix(BASE), headers={"X-CSRF-Token": data["data-csrf"]})
    assert screen.status_code == 200 and screen.json()["image"]


def test_only_known_keys_and_numbers_are_sent(site):
    client, _, admin, fake = site
    assert post(client, admin, f"{CONTROLLED}/key", action="Init:Services").text == "This key does not exist."
    person = read(post(client, admin, f"{CONTROLLED}/key", headers={**ORIGIN, **PERSON}, action="Init:Services"))
    assert person.status_code == 400 and "This key does not exist." in person.root.text
    bad = post(client, admin, f"{CONTROLLED}/dial", headers=JSON, number="Key:Soft1")
    assert bad.status_code == 400 and told(bad) == texts.not_valid("Number", phone_pages.NUMBER.error)
    assert bad.json()["refused"] is True and bad.json()["ok"] is False  # the script puts the cursor back in the field
    assert post(client, admin, f"{CONTROLLED}/dial").status_code == 400  # not the page's form
    assert [s for s in fake.sent if s[0] == "execute"] == []
    fake.sent.clear()
    dialled = post(client, admin, f"{CONTROLLED}/dial", headers=JSON, number="+33 1 99 00 01 01")
    assert dialled.status_code == 200 and fake.sent == [("execute", IP, ("Dial:+33199000101",))]


def test_keys_need_the_csrf_token_and_the_origin(site):
    client, _, admin, fake = site
    no_token = client.post(f"/ui/phones/{CONTROLLED}/key", data={"key": "Soft1"}, headers=ORIGIN)
    assert no_token.status_code == 403
    wrong = client.post(f"/ui/phones/{CONTROLLED}/key", data={"csrf": "x" * 40, "key": "Soft1"}, headers=ORIGIN)
    assert wrong.status_code == 403
    script = client.post(f"/ui/phones/{CONTROLLED}/key", data={"csrf": "x" * 40, "key": "Soft1"}, headers=JSON)
    assert script.status_code == 409 and script.json() == {"stale": True}  # as the live view: the page is loaded again
    assert show(client, f"/phones/{CONTROLLED}").status == [("warning", texts.FORM_USED)]
    other_site = post(client, admin, f"{CONTROLLED}/key", headers={"Origin": "https://evil.example"}, action="Soft1")
    assert other_site.status_code == 403 and not [s for s in fake.sent if s[0] == "execute"]
    assert client.get(f"/ui/phones/{CONTROLLED}/key").status_code == 405


def test_the_script_sends_from_the_same_page_until_its_token_is_too_old(site):
    """remote.js's page stays: its token serves again, for a number too. 50 pages later, the page is loaded again."""
    client, _, admin, fake = site
    form = {"csrf": csrf_of(admin), "form": session_of(admin).new_form()}
    for path, more in (("dial", {"number": "1002"}), ("dial", {"number": "1002"}), ("key", {"action": "Soft1"})):
        assert client.post(f"/ui/phones/{CONTROLLED}/{path}", data={**form, **more}, headers=JSON).status_code == 200
    assert len(fake.sent) == 3
    for _ in range(MAX_FORMS):
        session_of(admin).new_form()
    old = client.post(f"/ui/phones/{CONTROLLED}/key", data={**form, "action": "Soft1"}, headers=JSON)
    assert old.status_code == 409 and old.json() == {"stale": True} and len(fake.sent) == 3
    assert show(client, f"/phones/{CONTROLLED}").status == [("warning", texts.FORM_USED)]


def test_what_every_page_says_stays_in_the_status_box(site):
    """The script writes the lines of the box: the page and each answer tell it what every page says while it lasts."""
    client, state, admin, _ = site
    guard = state.cucm.thing.guard
    guard.refused, guard._refused_at = "HTTP 401", guard._clock()
    page = show(client, f"/phones/{CONTROLLED}")
    assert page.status[0] == ("info", texts.READY) and page.status[1][0] == "warning"
    assert script_lines(page) == {"done": [], "trouble": [], "notices": page.status[1:]}
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)}).json()
    assert screen["status"] == [] and [tuple(line) for line in screen["notices"]] == page.status[1:]
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1").json()
    assert [kind for kind, _ in key["status"]] == ["info"] and key["notices"] == screen["notices"]
    guard.refused = None  # CUCM accepts it again: the next screen ends the line
    assert client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)}).json()["notices"] == []


def test_the_script_knows_what_each_line_of_the_page_is_about(site):
    """A screen that comes ends the line that says why there was none, and leaves what the last key did."""
    client, _, admin, fake = site
    assert post(client, admin, f"{CONTROLLED}/key", action="NavUp").status_code == 303
    fake.answer = PhoneFailed("the phone's “<b>” & 'web' (HTTP 404)")
    page = show(client, f"/phones/{CONTROLLED}")
    sent, trouble = ("info", f"“Up” sent to {CONTROLLED}."), ("error", f"{CONTROLLED}: the phone's “<b>” & 'web' (HTTP 404).")
    assert page.status == [trouble, sent]
    assert script_lines(page) == {"done": [sent], "trouble": [trouble], "notices": []}


def test_the_live_view_answers_json_with_the_token_in_its_header(site):
    client, _, admin, fake = site
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    assert screen.status_code == 200
    data = screen.json()
    assert data["image"].startswith("data:image/png;base64,") and (data["width"], data["height"]) == (2, 1)
    assert data["status"] == data["notices"] == []  # an earlier error of the screen ends
    assert data["taken_at"] and screen.headers["cache-control"].startswith("no-store")
    stale = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": "x" * 40})
    assert stale.status_code == 409 and stale.json() == {"stale": True}
    other_site = client.get(f"/ui/phones/{CONTROLLED}/screen",
                            headers={"X-CSRF-Token": csrf_of(admin), "Sec-Fetch-Site": "cross-site"})
    assert other_site.status_code == 403 and len(fake.sent) == 1


def test_the_live_view_does_not_keep_the_session_alive(site):
    client, _, admin, _ = site
    (session,) = client.fake.logins.values()
    session.idle_left, uses = 100, session.uses
    assert client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)}).status_code == 200
    assert (session.idle_left, session.uses) == (100, uses)
    client.get("/ui/phones")
    assert (session.idle_left, session.uses) == (1800, uses + 1)


def test_the_live_view_after_logout_says_where_to_log_in(site):
    client, _, admin, fake = site
    token = csrf_of(admin)
    client.fake.logins.clear()  # in another application, or idle too long
    gone = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": token})
    assert gone.status_code == 401 and gone.json() == {"login": f"{LOGIN}&expired=1"}
    key = client.post(f"/ui/phones/{CONTROLLED}/key", data={"csrf": token, "key": "Soft1"}, headers=JSON)
    assert key.status_code == 401 and key.json()["login"].startswith(LOGIN)
    form = client.post(f"/ui/phones/{CONTROLLED}/key", data={"csrf": token, "key": "Soft1"}, headers=ORIGIN)
    assert form.status_code == 303 and form.headers["location"].startswith(LOGIN) and fake.sent == []


def test_the_live_view_says_when_voice_apps_does_not_answer(site):
    """The script goes on showing the page: the login may answer again in a moment."""
    client, _, admin, fake = site
    token = csrf_of(admin)
    client.fake.down = True
    for answer in (client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": token}),
                   client.post(f"/ui/phones/{CONTROLLED}/key", data={"csrf": token, "key": "Soft1"}, headers=JSON)):
        assert answer.status_code == 503 and "common login of this server does not answer" in told(answer)
    assert fake.sent == []


def test_the_pages_work_before_the_phones_are_read(site, monkeypatch):
    client, state, admin, fake = site

    async def nothing(*args, **kwargs):  # CUCM has not answered voice-apps yet
        return ""

    monkeypatch.setattr(state.common, "read", nothing)
    listing = client.get("/ui/phones")
    assert listing.status_code == 200
    assert read(listing).status == [
        ("warning", "The phones have not been read in CUCM yet: refresh the page in a moment.")]
    page = client.get(f"/ui/phones/{CONTROLLED}")
    assert page.status_code == 303 and page.headers["location"] == f"{BASE}/phones"  # the list says why
    # A page open since before a restart of PRC (the session outlives it) says the same, not "not in CUCM".
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1")
    for answer in (screen, key):
        assert answer.status_code == 503 and "not been read in CUCM yet" in told(answer)
    assert post(client, admin, f"{CONTROLLED}/key", action="Soft1").headers["location"] == f"{BASE}/phones"
    assert fake.sent == []


def test_the_script_handles_every_answer_of_the_server():
    """static/remote.js: what it reads from the server, and that it sends what the forms send."""
    from importlib import resources
    script = resources.files("voiceprc.web").joinpath("static/remote.js").read_text(encoding="utf-8")
    for needed in ("X-CSRF-Token", "application/json", "visibilitychange", "body.login", "body.stale", "body.status",
                   "body.refused", "body.ok", "body.image", "body.taken_at", "body.notices", "data.seconds", "data.said",
                   "live-view", '"problems"', f'"{texts.READY}"'):
        assert needed in script, needed
    assert "innerHTML" not in script and "eval(" not in script


def test_the_list_says_that_the_registrations_are_not_read_yet(site, monkeypatch):
    client, state, _, _ = site
    real = state.common.locate

    async def nothing(*args, **kwargs):
        return ""

    monkeypatch.setattr(state.common, "locate", nothing)
    page = read(client.get("/ui/phones"))
    assert ("warning", phone_pages.NOT_REGISTERED_YET) in page.status and page.rows[0][5] == "Unknown"
    monkeypatch.setattr(state.common, "locate", real)
    assert phone_pages.NOT_REGISTERED_YET not in said(read(client.get("/ui/phones")))


def test_the_list_says_so_too_when_what_it_knew_is_too_old(site, monkeypatch, clock):
    client, state, _, _ = site
    assert show(client, "/phones").rows[0][5].startswith("Registered")
    clock.ahead += 3600

    async def nothing(*args, **kwargs):  # CUCM is slow
        return ""

    monkeypatch.setattr(state.common, "locate", nothing)
    page = show(client, "/phones")
    assert ("warning", phone_pages.NOT_REGISTERED_YET) in page.status and {row[5] for row in page.rows} == {"Unknown"}


def test_a_phone_page_says_why_a_change_in_cucm_does_not_show(site, clock):
    """Somebody adds the phone to the Controlled Devices, or a new phone to CUCM, while CUCM cannot be read."""
    client, state, admin, _ = site
    text = said(show(client, f"/phones/{OTHER}"))
    assert "does not control" in text and "a change shows after a minute at most" in text
    clock.ahead += 90
    client.fake.list_problems = {"app_users": "HTTP 401"}
    why = "The phones and who controls them cannot be read in CUCM now. HTTP 401. Voice Apps, which reads them, tries again."
    text = said(show(client, f"/phones/{OTHER}"))
    assert f"did not control {OTHER} when the phones were last read. {why}" in text and "a minute at most" not in text
    assert why in client.get("/ui/phones/SEP00AA0000FFFF").text
    key = post(client, admin, "SEP00AA0000FFFF/key", headers=JSON, action="Soft1")
    assert key.status_code == 404 and told(key) == f"{texts.gone('SEP00AA0000FFFF')} {why}"
    assert show(client, "/phones/SEP00AA0000FFFF").status == [("error", texts.gone("SEP00AA0000FFFF")), ("error", why)]


def test_a_phone_that_cucm_never_speaks_of_may_be_unplugged(site):
    client, _, _, fake = site
    del client.fake.addresses[DOWN]
    text = said(show(client, f"/phones/{DOWN}"))
    assert "PRC does not know where" in text and "may not have been connected since CUCM started, or its CUCM server" in text
    assert fake.sent == []


def test_an_empty_list_says_whether_the_phones_were_read(site):
    client, state, _, _ = site
    client.fake.list_problems = {"phones": "HTTP 503"}
    assert phone_pages.NO_PHONE_YET in client.get("/ui/phones").text
    client.fake.list_problems, client.fake.lists["phones"] = {}, []
    state._missed.clear()
    assert phone_pages.NO_PHONE in client.get("/ui/phones").text


def test_the_list_says_why_the_phones_were_never_read(site):
    client, _, admin, _ = site
    client.fake.list_problems = {"phones": "CUCM accepts the account, but not its reading"}
    page = show(client, "/phones")
    assert page.status == [("error", "The phones and who controls them cannot be read in CUCM now. CUCM accepts the "
                                     "account, but not its reading. Voice Apps, which reads them, tries again.")]
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1")
    assert key.status_code == 503 and told(key) == "CUCM accepts the account, but not its reading."


def test_the_list_says_why_the_phones_are_not_read_again(site, clock):
    client, *_ = site
    show(client, "/phones")
    clock.ahead += 301
    client.fake.list_problems = {"people": "HTTP 503", "addresses": "CUCM server(s) that said nothing: cucm-sub2"}
    page = show(client, "/phones")
    assert [kind for kind, _ in page.status] == ["error", "error", "info"] and page.rows[0][0] == CONTROLLED
    assert "CUCM does not say now where all the phones are registered. CUCM server(s) that said nothing: cucm-sub2." in said(page)


def test_the_list_says_when_voice_apps_does_not_give_the_phones(site):
    client, *_ = site
    client.fake.gives_phones = False
    text = said(show(client, "/phones"))
    assert "this application may not have CUCM's phones" in text and "cucm_phones must be true" in text


def test_the_list_says_when_the_remote_control_is_paused_and_no_longer_after(site):
    client, state, _, fake = site
    clock = [1000.0]
    state.remote._clock = lambda: clock[0]
    state.remote.refused = "the phone refused the remote control account (HTTP 401)"
    state.remote._paused_until = clock[0] + 60
    assert "sends nothing to the phones for 1 more minute(s)" in said(show(client, "/phones"))
    clock[0] += 60
    assert "sends nothing to the phones" not in said(show(client, "/phones"))


def test_the_call_keys_follow_the_phones_model(site, clock):
    client, *_ = site
    fixed = keys_of(show(client, f"/phones/{CONTROLLED}"))  # a Cisco 8845
    assert "FixedFeature1" in fixed and "FixedFeature3" in fixed and "Hold" not in fixed
    client.fake.register(NO_IP, "192.0.2.53")
    clock.ahead += 61
    other = keys_of(show(client, f"/phones/{NO_IP}"))  # a Cisco 7841
    assert "Hold" in other and "FixedFeature1" not in other


# ----- CUCM, as voice-apps gives it ---------------------------------------------------------------


def take(state):
    """What the service does when voice-apps' settings changed."""
    async def go():
        await state.take_settings(await state.apps.settings())

    asyncio.run(go())


def test_every_page_says_when_cucm_is_not_set_up(site):
    client, state, _, fake = site
    client.fake.set_cucm(publisher="")
    take(state)
    for path in ("/phones", "/about", "/settings/remote"):
        page = show(client, path)
        assert page.status_code == 200, path
        assert "CUCM is not set up yet: set it up on Voice Apps Administration" in said(page), path
    text = show(client, "/phones").root.text
    assert "refresh the page in a moment" not in text and CONTROLLED not in text
    # The phones' own pages lead back to the list, which says why; no key goes out.
    gone = client.get(f"/ui/phones/{CONTROLLED}")
    assert gone.status_code == 303 and gone.headers["location"] == f"{BASE}/phones"
    assert client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(site[2])}).status_code == 503
    assert fake.sent == []


def test_while_cucm_refuses_the_password_the_phones_stay_and_the_pages_say_when_it_is_tried_again(site):
    """PRC's own questions to CUCM wait; the phones, that voice-apps reads, and their screens and keys go on."""
    client, state, admin, fake = site
    guard = state.cucm.thing.guard
    guard.refused, guard._refused_at = "HTTP 401", guard._clock()
    page = show(client, "/phones")
    text = said(page)
    assert page.status_code == 200 and page.rows[0][0] == CONTROLLED
    assert "CUCM refuses the password of the account voice-apps-api (locked?)" in text
    assert re.search(r"does not ask CUCM again before \d\d:\d\d\. If the password changed in CUCM, save the new one on", text)
    assert client.get(f"/ui/phones/{CONTROLLED}").status_code == 200
    assert post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1").status_code == 200
    assert len(fake.sent) == 2


def test_a_refused_phone_that_cucm_no_longer_gives_to_the_account(site, clock):
    """CUCM itself is asked, and is believed before the lists: the other phones go on."""
    client, state, admin, fake = site
    state.remote.still_controls = state.still_controls
    show(client, "/phones")
    state.cucm.thing.axl.answers |= {"FROM applicationuser au": [{"pk": "1", "userid": CONTROL_USER}],
                                     "FROM applicationuserdevicemap": [{"devicename": OTHER}]}
    fake.answer = PhoneRefused("HTTP 401")
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, action="Soft1")
    assert key.status_code == 409 and "no longer controls it" in told(key)
    fake.answer = None
    clock.ahead += 1
    page = show(client, "/phones")
    assert [row[7] for row in page.rows] == ["Not controlled", "Controlled", "Not controlled", "Not controlled"]
    assert show(client, f"/phones/{CONTROLLED}").status[0][0] == "error" and len(fake.sent) == 1
    assert show(client, f"/phones/{OTHER}").status == [("info", "Status: Ready")]


def test_a_phone_page_open_while_another_cucm_is_set(site, monkeypatch):
    """The phones are dropped while the page asks for a phone again: back to the list, never an error."""
    client, state, admin, fake = site

    async def look_up(name):
        state.inventory = None

    monkeypatch.setattr(state, "look_up", look_up)
    assert client.get("/ui/phones/SEP00AA0000FFFF").headers["location"] == f"{BASE}/phones" and fake.sent == []
