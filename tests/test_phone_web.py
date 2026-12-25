"""Device > Phone (web/phones.py): the list of phones, a phone's Remote Control page, its live
view and its keys."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time

import pytest

from ciscoprc.cucm import phones, soap
from ciscoprc.cucm.phones import Inventory, Line, Phone
from ciscoprc.cucm.risport import Registration
from ciscoprc.phone.client import PhoneRefused
from ciscoprc.remote import Remote
from ciscoprc.server import NO_PASSWORD
from ciscoprc.web import phones as phone_pages
from tests.test_phones import row
from tests.test_remote import FakePhones
from tests.test_web import BASE, LOGIN, ORIGIN, csrf_of, login, page, web  # noqa: F401 - web: the fixture

CONTROLLED, OTHER, DOWN, NO_IP = "SEP00AA00000001", "SEP00AA00000002", "SEP00AA00000003", "SEP00AA00000004"
IP = "192.0.2.50"
JSON = {**ORIGIN, "Accept": "application/json"}


def phone(name, *lines, **fields):
    return Phone(name, fields.get("description", f"{name} desk"), fields.get("model", "Cisco 8845"), "DP-Paris",
                 fields.get("owner", ""), tuple(Line(i, dn) for i, dn in enumerate(lines, 1)))


def registration(name, status="Registered", ips=(IP,)):
    return Registration(name, status, tuple(ips), "cucm-sub1" if status == "Registered" else None, 1794900000)


@pytest.fixture
def site(web, monkeypatch):  # noqa: F811
    """The config page, logged in, with four phones read from CUCM: the account controls three."""
    client, state, _, admin = web
    # What a page reads again when a phone is not controlled (State.reload_phones).
    state.cucm.thing.axl.answers.update({
        "FROM applicationuser au": [{"pk": "1", "userid": "cisco-prc-remote"}],
        "FROM applicationuserdevicemap": [{"devicename": name} for name in (CONTROLLED, DOWN, NO_IP)],
        "FROM device d": [row(CONTROLLED, 1, "1001"), row(CONTROLLED, 2, "1002"), row(OTHER, 1, "1003"),
                          row(DOWN, 1, "1004"), {**row(NO_IP, 1, "1005"), "modelname": "Cisco 7841"}]})
    monkeypatch.setattr(phone_pages, "SETTLE_SECONDS", 0)
    state.cfg = dataclasses.replace(state.cfg, phones=dataclasses.replace(state.cfg.phones,
                                                                          control_user="cisco-prc-remote"))
    state.inventory = Inventory(
        phones={p.key: p for p in (phone(CONTROLLED, "1001", "1002", owner="bjones"), phone(OTHER, "1003"),
                                   phone(DOWN, "1004"), phone(NO_IP, "1005", model="Cisco 7841"))},
        account="cisco-prc-remote", kind=phones.APPLICATION, controlled=frozenset({CONTROLLED, DOWN, NO_IP}))
    now = time.monotonic()
    state.registrations = {reg.name: (reg, now) for reg in (
        registration(CONTROLLED), registration(OTHER, ips=("192.0.2.51",)), registration(DOWN, "UnRegistered", ()),
        registration(NO_IP, ips=()))}
    state.registrations_at = now
    fake = FakePhones()
    state.remote = Remote(fake)
    assert login(client).status_code == 200
    return client, state, admin, fake


def post(client, admin, path, headers=ORIGIN, **form):
    return client.post(f"/ui/phones/{path}", data={"csrf": csrf_of(admin), **form}, headers=headers)


def test_the_list_shows_every_desk_phone_its_registration_and_control(site):
    client, *_ = site
    page = client.get("/ui/phones")
    assert page.status_code == 200
    listed = re.findall(rf'<a href="{re.escape(BASE)}/phones/(SEP\w+)"', page.text)
    assert sorted(set(listed)) == [CONTROLLED, OTHER, DOWN, NO_IP]
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page.text))
    assert "Registered with cucm-sub1" in text and "UnRegistered" in text and IP in text
    assert f'href="{BASE}/phones/{CONTROLLED}"' in page.text
    assert "4 desk phones" in text
    found = client.get("/ui/phones", params={"field": "number", "op": "begins", "q": "1003"})
    assert OTHER in found.text and CONTROLLED not in re.sub(r'href="[^"]+"', "", found.text.split("<table", 1)[-1])


def test_the_list_says_why_no_phone_can_be_controlled(site):
    client, state, *_ = site
    fake = client.fake
    state.inventory = dataclasses.replace(state.inventory, controlled=frozenset())
    assert "controls no phone in CUCM" in client.get("/ui/phones").text
    state.inventory = dataclasses.replace(state.inventory, controlled=frozenset({CONTROLLED}))
    state.remote = Remote(None, why=NO_PASSWORD)
    assert "password is not set" in client.get("/ui/phones").text
    fake.cucm["api_user"] = "cisco-prc-remote"  # cisco-apps' account is given this one meanwhile
    fake.version += 1
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    assert "is also the CUCM account of this server's applications" in page(client, "/ui/phones")[1]


def test_a_controlled_phone_shows_its_screen_and_its_keys(site):
    client, _, _, fake = site
    page = client.get(f"/ui/phones/{CONTROLLED.lower()}")
    assert page.status_code == 200 and fake.sent == [("screenshot", IP)]
    assert re.search(r'<img id="screen"[^>]* src="data:image/png;base64,[A-Za-z0-9+/=]+" width="2" height="1"', page.text)
    assert "sent as BMP 24 bits" in page.text
    assert 'name="key" value="Soft1"' in page.text and 'name="key" value="Line2"' in page.text
    assert " disabled" not in page.text.split('id="keyform"', 1)[1].split("</form>", 1)[0]
    assert re.search(rf'<script src="{re.escape(BASE)}/static/remote\.js\?v=\w+" defer>', page.text)
    csp = page.headers["content-security-policy"]
    assert re.search(rf"script-src [^;]*{re.escape(BASE)}/static/remote\.js[ ;]", csp)
    assert re.search(rf"connect-src [^;]*{re.escape(BASE)}/phones/($|[ ;])", csp)
    script = client.get("/ui/static/remote.js")
    assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")


@pytest.mark.parametrize("name, text", [
    (OTHER, "does not control SEP00AA00000002"),
    (DOWN, "is not registered with CUCM (RisPort70: UnRegistered)"),
    (NO_IP, "RisPort70 gives no IP address"),
])
def test_a_phone_that_cannot_be_reached_gets_nothing(site, name, text):
    client, _, admin, fake = site
    page = client.get(f"/ui/phones/{name}")
    assert page.status_code == 200 and text in page.text
    assert "remote.js" not in page.text and re.search(r'value="Soft1"[^>]*disabled', page.text)
    key = post(client, admin, f"{name}/key", key="Soft1")
    assert key.status_code == 303 and text in client.get(key.headers["location"]).text
    screen = client.get(f"/ui/phones/{name}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    assert screen.status_code == 409 and text in screen.json()["error"]
    assert fake.sent == []


def test_registrations_too_old_are_not_trusted(site):
    client, state, admin, fake = site
    state.registrations = {key: (reg, time.monotonic() - 3600) for key, (reg, _) in state.registrations.items()}
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    assert screen.status_code == 503 and "does not know where" in screen.json()["error"] and fake.sent == []


def test_a_phone_not_in_cucm_is_not_found(site):
    client, _, admin, fake = site
    assert client.get("/ui/phones/SEP0000DEADBEEF").status_code == 404
    assert client.get("/ui/phones/CSFJDUPONT").status_code == 404
    assert post(client, admin, "SEP0000DEADBEEF/key", headers=JSON, key="Soft1").status_code == 404
    assert fake.sent == []


def test_a_key_is_sent_once_logged_and_back_to_the_page(site, caplog):
    client, _, admin, fake = site
    caplog.set_level(logging.INFO, logger="ciscoprc.remote")
    sent = post(client, admin, f"{CONTROLLED}/key", key="NavSelect")
    assert sent.status_code == 303 and sent.headers["location"] == f"{BASE}/phones/{CONTROLLED}"
    assert fake.sent == [("execute", IP, ("Key:NavSelect",))]
    page = client.get(sent.headers["location"])
    assert "sent to SEP00AA00000001." in page.text
    assert any("bjones sent Key:NavSelect to SEP00AA00000001" in r.getMessage() for r in caplog.records)
    # The same key again: a second press (no single-use form token).
    assert post(client, admin, f"{CONTROLLED}/key", key="NavSelect").status_code == 303
    assert fake.sent[-1] == ("execute", IP, ("Key:NavSelect",))


def test_keys_for_the_script_answer_json(site):
    client, _, admin, fake = site
    answer = post(client, admin, f"{CONTROLLED}/key", headers=JSON, key="Soft2")
    assert answer.status_code == 200 and answer.json() == {"ok": True, "text": "“Softkey 2” sent to SEP00AA00000001."}
    fake.answer = PhoneRefused("the phone refused the remote control account (HTTP 401)")
    refused = post(client, admin, f"{CONTROLLED}/key", headers=JSON, key="Soft2")
    assert refused.status_code == 503 and "sends nothing to the phones" in refused.json()["text"]
    again = post(client, admin, f"{CONTROLLED}/key", headers=JSON, key="Soft2")
    assert again.status_code == 503 and len(fake.sent) == 2  # paused: not sent


def test_only_known_keys_and_numbers_are_sent(site):
    client, _, admin, fake = site
    assert post(client, admin, f"{CONTROLLED}/key", key="Init:Services").status_code == 400
    bad = post(client, admin, f"{CONTROLLED}/dial", number="12a")
    assert bad.status_code == 303 and "Type a number of 1 to 32 digits" in client.get(bad.headers["location"]).text
    assert post(client, admin, f"{CONTROLLED}/dial", headers=JSON, number="Key:Soft1").status_code == 400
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
    assert script.status_code == 409 and script.json() == {"stale": True}  # as the live view
    other_site = post(client, admin, f"{CONTROLLED}/key", headers={"Origin": "https://evil.example"}, key="Soft1")
    assert other_site.status_code == 403 and fake.sent == []
    assert client.get(f"/ui/phones/{CONTROLLED}/key").status_code == 405


def test_the_live_view_answers_json_with_the_token_in_its_header(site):
    client, _, admin, fake = site
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    assert screen.status_code == 200
    data = screen.json()
    assert data["image"].startswith("data:image/png;base64,") and (data["width"], data["height"]) == (2, 1)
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


def test_the_live_view_says_when_cisco_apps_does_not_answer(site):
    """The script goes on showing the page: the login may answer again in a moment."""
    client, _, admin, fake = site
    token = csrf_of(admin)
    client.fake.down = True
    for answer in (client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": token}),
                   client.post(f"/ui/phones/{CONTROLLED}/key", data={"csrf": token, "key": "Soft1"}, headers=JSON)):
        assert answer.status_code == 503 and answer.json()["ok"] is False
        assert "common login of this server does not answer" in answer.json()["error"] == answer.json()["text"]
    assert fake.sent == []


def test_the_pages_work_before_the_phones_are_read(site):
    client, state, admin, fake = site
    state.inventory = None
    listing = client.get("/ui/phones")
    assert listing.status_code == 200
    page = client.get(f"/ui/phones/{CONTROLLED}")
    assert page.status_code == 303 and page.headers["location"] == f"{BASE}/phones"
    assert "have not been read in CUCM yet" in client.get("/ui/phones").text
    # A page open since before a restart of Cisco PRC (the session outlives it) says the same, not "not in CUCM".
    screen = client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(admin)})
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, key="Soft1")
    for answer in (screen, key):
        said = answer.json()
        assert answer.status_code == 503 and said["error"] == said["text"] and "not been read in CUCM yet" in said["text"]
    assert post(client, admin, f"{CONTROLLED}/key", key="Soft1").headers["location"] == f"{BASE}/phones"
    assert fake.sent == []


def test_the_script_handles_every_answer_of_the_server():
    """static/remote.js: what it reads from the server, and that it sends what the forms send."""
    from importlib import resources
    script = resources.files("ciscoprc.web").joinpath("static/remote.js").read_text(encoding="utf-8")
    for needed in ("X-CSRF-Token", "application/json", "visibilitychange", ".login", ".stale", "data-seconds",
                   "liveview"):
        assert needed in script or needed.removeprefix(".") in script, needed
    assert "innerHTML" not in script and "eval(" not in script


def test_the_list_says_why_the_phones_were_never_read(site):
    client, state, _, _ = site
    state.inventory = None

    async def fault():
        raise soap.CucmFault("no SELECT permission")

    async def forbidden():
        raise soap.CucmForbidden("HTTP 403")

    for _ in range(4):
        asyncio.run(state._once("phones", 300, fault))
    asyncio.run(state._once("registrations", 60, forbidden))
    text = page(client, "/ui/phones")[1]
    assert "Reading the phones in CUCM fails (4 tries). CUCM accepts the account cisco-apps-api, but refuses its " \
           "reading of the phones (no SELECT permission): give it “Standard AXL API Access”" in text
    assert "Reading in CUCM where the phones are registered fails (1 try). CUCM accepts the account cisco-apps-api" in text
    assert "“Standard SERVICEABILITY Read Only”" in text and "refresh the page in a moment" not in text


def test_the_list_says_when_the_remote_control_is_paused_and_no_longer_after(site):
    client, state, _, fake = site
    clock = [1000.0]
    state.remote._clock = lambda: clock[0]
    state.remote.refused = "the phone refused the remote control account (HTTP 401)"
    state.remote._paused_until = clock[0] + 60
    assert "sends nothing to the phones for 1 more minute(s)" in client.get("/ui/phones").text
    clock[0] += 60
    assert "sends nothing to the phones" not in client.get("/ui/phones").text


def test_the_call_keys_follow_the_phones_model(site):
    client, _, _, _ = site
    fixed = client.get(f"/ui/phones/{CONTROLLED}").text  # a Cisco 8845
    assert 'value="FixedFeature1"' in fixed and 'value="FixedFeature3"' in fixed and 'value="Hold"' not in fixed
    other = client.get(f"/ui/phones/{NO_IP}").text  # a Cisco 7841
    assert 'value="Hold"' in other and 'value="FixedFeature1"' not in other


# ----- CUCM, as cisco-apps gives it ---------------------------------------------------------------


def take(state):
    """What the service does when cisco-apps' settings changed."""
    async def go():
        await state.take_settings(await state.apps.settings())

    asyncio.run(go())


def test_every_page_says_when_cucm_is_not_set_up(site):
    client, state, _, fake = site
    client.fake.set_cucm(publisher="")
    take(state)
    for path in ("/ui/phones", "/ui/about", "/ui/settings/remote"):
        status, text = page(client, path)
        assert status == 200 and "CUCM is not set up yet: set it up on Cisco Apps Administration" in text, path
    text = page(client, "/ui/phones")[1]
    assert "refresh the page in a moment" not in text and CONTROLLED not in text
    # The phones' own pages lead back to the list, which says why; no key goes out.
    gone = client.get(f"/ui/phones/{CONTROLLED}")
    assert gone.status_code == 303 and gone.headers["location"] == f"{BASE}/phones"
    assert client.get(f"/ui/phones/{CONTROLLED}/screen", headers={"X-CSRF-Token": csrf_of(site[2])}).status_code == 503
    assert fake.sent == []


def test_while_cucm_refuses_the_password_the_phones_stay_and_the_pages_say_when_it_is_tried_again(site):
    """The screens and keys do not need cisco-apps' account: they go on with the phones as last read."""
    client, state, admin, fake = site
    guard = state.cucm.thing.guard
    guard.refused, guard._refused_at = "HTTP 401", guard._clock()

    async def refused():
        raise soap.CucmAuthError("HTTP 401", retry_in=2100.0)

    asyncio.run(state._once("phones", 300, refused))
    status, text = page(client, "/ui/phones")
    assert status == 200 and CONTROLLED in text
    assert "CUCM refuses the password of the account cisco-apps-api (locked?)" in text
    assert re.search(r"will try again at \d\d:\d\d\. If it changed in CUCM, save the new one on Cisco Apps Admin", text)
    assert text.count("CUCM refuses the") == 1  # said once, not for each job too
    assert client.get(f"/ui/phones/{CONTROLLED}").status_code == 200
    assert post(client, admin, f"{CONTROLLED}/key", headers=JSON, key="Soft1").status_code == 200
    assert len(fake.sent) == 2


def test_once_the_registrations_are_too_old_nothing_is_sent_and_the_reason_is_given(site):
    """They are read with the account that CUCM refuses (help topic “CUCM Settings”: 15 minutes)."""
    client, state, admin, fake = site
    guard = state.cucm.thing.guard
    guard.refused, guard._refused_at = "HTTP 401", guard._clock()
    state.registrations = {name: (reg, at - 16 * 60) for name, (reg, at) in state.registrations.items()}
    key = post(client, admin, f"{CONTROLLED}/key", headers=JSON, key="Soft1")
    assert key.status_code == 503 and fake.sent == []
    assert "cannot read CUCM now, and no longer knows where SEP00AA00000001 is registered" in key.json()["text"]


def test_a_phone_page_open_while_another_cucm_is_set(site, monkeypatch):
    """The phones are dropped while the page asks for a phone again: back to the list, never an error."""
    client, state, admin, fake = site

    async def reload():
        state.inventory = None

    monkeypatch.setattr(state, "reload_phones", reload)
    assert client.get("/ui/phones/SEP00AA0000FFFF").headers["location"] == f"{BASE}/phones" and fake.sent == []
