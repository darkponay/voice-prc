"""The settings page (System > Remote Control Settings): every setting of config.PAGE_SETTINGS with its value and its
origin (“database” or “default”), checked as at start, only what changed written, “Revert to the Default Value”, a page saved
over newer settings refused (409); the remote control account tested as the phones check it before it is saved, then used at
once. Its password is write-only: every response and log record is searched for it."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from types import SimpleNamespace

import httpx
import pytest
from ciscoapps_client.testing import PUBLISHER, FakeCiscoApps

from ciscoprc.config import PAGE_SETTINGS
from ciscoprc.cucm import soap
from ciscoprc.phone.client import PhoneRefused
from ciscoprc.remote import LIMIT, RemoteError
from ciscoprc.server import NO_PASSWORD, REMOTE_PASSWORD, create_app
from ciscoprc.web import settings, views
from ciscoprc.web.views import AdminViews
from tests.fakecucm import API_PASSWORD, API_USER, Axl, FakeCucm, make_state
from tests.test_remote import FakePhones
from tests.test_web import BASE, LOGIN, ORIGIN, browser, csrf_of, login, menu_of

REMOTE_USER, REMOTE_SECRET, OTHER_SECRET = "cisco-prc-remote", "Remote-Secret-42!", "Other-Secret-43!"
SET = {"phones.live_view_seconds": 4}  # set some time ago; the other setting has its default
SET_BY = "jdoe"
PHONE = "SEP00AA00000001"


def words(response):
    """A page as it reads: no tags, one space."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", response.text)))


def status_box(response):
    page = response.text
    start = page.index('<fieldset class="status">')
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page[start:page.index("</fieldset>", start)])))


def under_a_field(response, message):
    """The message is under a field, not only in the Status box."""
    page = response.text
    return message in html.unescape(page[page.index('id="pageform"'):])


def form_of(response):
    """What a browser would send with “Save”: the page form's fields as shown."""
    page = response.text
    start = page.index('<form method="post" action="')
    start = page.index('id="pageform"', start)
    inner = page[start:page.index("</form>", start)]
    data: dict[str, object] = {}
    for tag in re.findall(r"<input [^>]*>", inner) + re.findall(r'<input [^>]*form="pageform"[^>]*>', page):
        name = re.search(r'name="([^"]+)"', tag)
        if name is None or 'type="checkbox"' in tag and " checked" not in tag:
            continue
        value = re.search(r'value="([^"]*)"', tag)
        data[name.group(1)] = html.unescape(value.group(1)) if value else ""
    for name, options in re.findall(r'<select id="[^"]+" name="([^"]+)" form="pageform"[^>]*>(.*?)</select>', page,
                                    re.S):
        chosen = re.search(r'<option value="([^"]*)" selected>', options)
        data[name] = chosen.group(1) if chosen else re.search(r'<option value="([^"]*)"', options).group(1)
    for name, text in re.findall(r'<textarea id="[^"]+" name="([^"]+)"[^>]*form="pageform"[^>]*>(.*?)</textarea>',
                                 page, re.S):
        data[name] = html.unescape(text)
    data.pop("action", None)
    return data


def save(t, **changes):
    """“Save” on the settings page, as shown now, with `changes`."""
    shown = t.client.get("/ui/settings/remote")
    assert shown.status_code == 200
    return t.client.post("/ui/settings/remote/save", data={**form_of(shown), **changes}, headers=ORIGIN)


def shown(t):
    return t.client.get("/ui/settings/remote")


@pytest.fixture
def site(tmp_path, monkeypatch, caplog):
    """Cisco PRC, and bjones logged in; the remote control account in CUCM (an application user controlling two phones),
    and CUCM's authentication service: what it was asked, and what it answers. Every response is kept, and searched for
    the passwords at the end."""
    caplog.set_level(logging.DEBUG)
    fake = FakeCiscoApps("cisco-prc", password=True)
    cucm = FakeCucm(Axl(apps=[{"pk": "1", "userid": REMOTE_USER}],
                        app_devices=[{"devicename": "SEP00AA00000002"}, {"devicename": PHONE}]))
    phones = []  # the phones' clients: (user, password, FakePhones)

    def phones_client(user, password):
        phones.append((user, password, FakePhones()))
        phones[-1][2].user = user
        return phones[-1][2]

    state = make_state(tmp_path, fake=fake, cucm=cucm, phones=phones_client)
    state.store.set_settings(SET, by=SET_BY)
    asyncio.run(state.apply_settings())
    asked = []
    authurl = {"answer": settings.authurl.AUTHORIZED, "asked": asked}

    async def check(publisher, userid, password, device, *, verify, **kwargs):
        asked.append((publisher, userid, password, device))
        answer = authurl["answer"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(settings.authurl, "check", check)
    admin = AdminViews(state)
    client = browser(create_app(state, run_jobs=False, admin=admin), fake)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    login(client)
    yield SimpleNamespace(client=client, state=state, store=state.store, admin=admin, fake=fake, cucm=cucm, asked=asked,
                          authurl=authurl, phones=phones)
    assert seen
    for response in seen:
        text = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        assert not any(p in text for p in (REMOTE_SECRET, OTHER_SECRET, API_PASSWORD)), response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert not any(p in logged for p in (REMOTE_SECRET, OTHER_SECRET, API_PASSWORD)), record.name
    state.store.close()


def remote_save(site, **changes):
    return save(site, **{"phones-control-user": REMOTE_USER, "password": REMOTE_SECRET, **changes})


# ----- the menu and the page ----------------------------------------------------------------------


def test_the_system_menu_offers_the_settings_page(site):
    menu = menu_of(site.client.get("/ui/about").text)
    system = menu[menu.index(">System<"):menu.index(">Device<")]
    assert re.findall(r'<a href="([^"]+)">([^<]+)</a>', system) == [
        (f"{BASE}/settings/remote", "Remote Control Settings")]
    # What version 0.1 had there is cisco-apps' now.
    for gone in ("cucm", "access"):
        assert site.client.get(f"/ui/settings/{gone}").status_code == 404


def test_every_setting_is_on_one_page():
    keys = [k for page in settings.PAGES.values() for k in page.keys]
    assert sorted(keys) == sorted(PAGE_SETTINGS) and len(keys) == len(set(keys))
    remote = settings.PAGES["remote"]
    assert (remote.password, remote.password_label, remote.account_key) == (
        "remote_password", "Remote Control Account Password", "phones.control_user")
    assert settings.PASSWORDS == ("remote_password",) == (REMOTE_PASSWORD,)


def test_the_page_shows_its_settings_values_and_origins(site):
    page = shown(site)
    text = words(page)
    assert re.search(r"Live View Refresh \(seconds\) .*?Value: database \(set \S+ \S+ \S+ by jdoe\)", text)
    assert "Revert to the Default Value (the default: 3)" in text and 'value="4"' in page.text
    assert re.search(r"Remote Control Account .*?Value: default", text)
    assert '<label for="password">Remote Control Account Password</label>' in page.text  # under its account
    places = [text.index(t) for t in ("Remote Control Account", "Remote Control Account Password", "Live View Refresh")]
    assert places == sorted(places)
    assert "Password: not set" in text and "Test Account" in text
    assert "is tested in CUCM before being saved, as the phones will check it" in text
    assert "Cisco PRC uses the settings saved at once, without a restart." in text
    # Nothing of cisco-apps' is asked for again.
    for gone in ("CUCM Publisher", "AXL Version", "CUCM Certificate", "Administration Groups", "Time Zone", "Restart"):
        assert gone not in text, gone


# ----- “Save” ---------------------------------------------------------------------------


def test_only_what_changed_is_saved_and_it_applies_at_once(site, caplog):
    unchanged = save(site)
    assert unchanged.status_code == 303 and site.store.settings() == SET
    box = status_box(shown(site))
    assert "Update successful" in box and "Nothing changed." in box
    saved = save(site, **{"phones-live-view-seconds": "5"})
    assert saved.status_code == 303 and saved.headers["location"] == BASE + "/settings/remote"
    assert site.store.settings() == {"phones.live_view_seconds": 5}
    assert site.store.setting_info()["phones.live_view_seconds"][1] == "bjones"
    assert "Settings saved (1): Cisco PRC uses them now." in status_box(shown(site))
    assert site.state.cfg.phones.live_view_seconds == 5  # the running service: no restart
    assert site.cucm.axl.queries == [] and site.asked == [] and site.phones == []  # nothing that needs CUCM
    assert any("bjones saved “Remote Control Settings”: phones.live_view_seconds = 5" in r.getMessage()
               for r in caplog.records)


def test_values_are_checked_as_at_start_with_a_message_under_the_field(site):
    for changes, message in (
        ({"phones-live-view-seconds": "1"}, "A number of seconds from 2 to 60."),
        ({"phones-live-view-seconds": "61"}, "A number of seconds from 2 to 60."),
        ({"phones-live-view-seconds": "soon"}, "A number of seconds from 2 to 60."),
        ({"phones-control-user": 'say "hi"'}, "Type the user ID of a CUCM user"),
        ({"phones-control-user": "phone:dir"}, "Type the user ID of a CUCM user"),
        ({"phones-control-user": "x" * 256}, "255 characters at most."),
    ):
        response = save(site, **changes)
        assert response.status_code == 400 and under_a_field(response, message), (changes, status_box(response))
        assert "Nothing was saved." in status_box(response)
    assert site.store.settings() == SET and site.cucm.axl.queries == [] and site.asked == []


def test_a_setting_goes_back_to_its_default(site):
    response = save(site, revert="phones.live_view_seconds")
    assert response.status_code == 303 and site.store.settings() == {}
    assert site.state.cfg.phones.live_view_seconds == 3
    assert re.search(r"Live View Refresh \(seconds\) .*?Value: default", words(shown(site)))


def test_a_page_saved_over_newer_settings_is_refused_with_the_fresh_values(site):
    page = shown(site)
    site.store.set_settings({"phones.live_view_seconds": 9}, by="asmith")  # another admin, meanwhile
    response = site.client.post("/ui/settings/remote/save",
                                data={**form_of(page), "phones-live-view-seconds": "5"}, headers=ORIGIN)
    assert response.status_code == 409
    assert "These settings were changed meanwhile by asmith: nothing was saved." in status_box(response)
    assert 'value="9"' in response.text and site.store.settings() == {"phones.live_view_seconds": 9}
    assert save(site, **{"phones-live-view-seconds": "5"}).status_code == 303  # from the fresh page


def test_forms_need_a_session_their_origin_and_their_tokens(site):
    data = {**form_of(shown(site)), "phones-live-view-seconds": "5"}
    path = "/ui/settings/remote/save"
    assert site.client.post(path, data=data, headers={"Origin": "https://evil.example"}).status_code == 403
    assert site.client.post(path, data={**data, "csrf": "nope"}, headers=ORIGIN).status_code == 403
    assert site.client.post(path, data=data, headers=ORIGIN).status_code == 303
    resent = site.client.post(path, data=data, headers=ORIGIN)  # a double click
    assert resent.status_code == 303 and "This form was already sent" in status_box(shown(site))
    site.client.cookies.clear()
    assert site.client.get("/ui/settings/remote").headers["location"] == LOGIN
    assert site.client.post(path, data=data, headers=ORIGIN).headers["location"] == LOGIN


def test_only_pages_with_a_form_use_up_a_form_token(site):
    """Phone pages and lists, shown many times, never push out the token of a settings page still open in another tab."""
    page = shown(site)
    for _ in range(60):
        assert site.client.get("/ui/about").status_code == 200
    saved = site.client.post("/ui/settings/remote/save", data={**form_of(page), "phones-live-view-seconds": "5"},
                             headers=ORIGIN)
    assert saved.status_code == 303 and site.store.settings()["phones.live_view_seconds"] == 5


def test_the_page_says_when_the_saved_settings_cannot_be_read(site):
    site.store.set_settings({"phones.live_view_seconds": 999})
    page = shown(site)
    assert page.status_code == 200 and "do not give a valid configuration" in status_box(page)


def test_settings_that_cannot_be_applied_at_once_are_said_to_be_saved(site, monkeypatch):
    async def fails():
        raise settings.StoreError("disk full")

    monkeypatch.setattr(site.state, "apply_settings", fails)
    assert save(site, **{"phones-live-view-seconds": "5"}).status_code == 303
    box = status_box(shown(site))
    assert "could not take these settings at once (disk full)" in box and "systemctl restart cisco-prc" in box
    assert site.store.settings() == {"phones.live_view_seconds": 5}


# ----- the remote control account: tested as the phones check it -----------------------------------


def test_the_remote_account_is_tested_as_the_phones_check_it_then_saved_and_used(site):
    assert site.state.remote.client is None
    saved = remote_save(site)
    assert saved.status_code == 303, status_box(saved)
    # Its password with one of its Controlled Devices, the first in order.
    assert site.asked == [(PUBLISHER, REMOTE_USER, REMOTE_SECRET, PHONE)]
    assert site.store.settings()["phones.control_user"] == REMOTE_USER
    assert site.store.secret(REMOTE_PASSWORD) == REMOTE_SECRET
    page = shown(site)
    box = status_box(page)
    assert "New remote control account password saved" in box and "Password: set in the database" in words(page)
    # At once: the next key goes with it.
    assert [p[:2] for p in site.phones] == [(REMOTE_USER, REMOTE_SECRET)] and site.state.remote.user == REMOTE_USER
    asyncio.run(site.state.remote.execute(PHONE, "192.0.2.50", ["Key:Soft1"], who="bjones"))
    assert site.phones[0][2].sent == [("execute", "192.0.2.50", ("Key:Soft1",))]


def test_test_account_saves_nothing(site):
    tested = remote_save(site, action="test")
    assert tested.status_code == 200
    assert f"CUCM accepts the remote control account {REMOTE_USER} and its password for {PHONE}" in status_box(tested)
    assert "the account controls 2 devices" in status_box(tested) and "Nothing was saved." in status_box(tested)
    assert site.store.settings() == SET and site.store.secret(REMOTE_PASSWORD) is None and site.phones == []
    assert f'value="{REMOTE_USER}"' in tested.text  # what was typed, to save it now


def test_the_password_is_write_only(site):
    field = re.search(r'<input id="password"[^>]*>', shown(site).text).group(0)
    assert 'type="password"' in field and "value=" not in field and 'autocomplete="new-password"' in field
    refused = remote_save(site, **{"phones-live-view-seconds": "x"})  # refused for another field
    assert refused.status_code == 400 and "The password typed was not kept" in words(refused) and site.asked == []


def test_a_refused_password_is_not_saved_and_counted(site):
    site.authurl["answer"] = settings.authurl.UNAUTHORIZED
    for n in range(1, LIMIT + 1):
        refused = remote_save(site)
        assert refused.status_code == 400 and "CUCM refuses the remote control account" in status_box(refused)
        assert f"Refusal {n} of {LIMIT}" in status_box(refused)
    throttled = remote_save(site)
    assert throttled.status_code == 429 and len(site.asked) == LIMIT  # not sent
    assert "refused the remote control account cisco-prc-remote 2 times in a row" in status_box(throttled)
    assert site.store.secret(REMOTE_PASSWORD) is None
    # Kept in the database: a restart does not reset the count.
    assert [(u, c) for u, c, _ in site.store.refusals(0)] == [(REMOTE_USER, LIMIT)]


def test_the_phones_refusals_count_for_the_test_too(site):
    """One count per account: 2 refusals by the phones, and the test sends nothing either."""
    book = site.state.remote.book
    for _ in range(LIMIT):
        asyncio.run(book.refused(REMOTE_USER))
    throttled = remote_save(site, action="test")
    assert throttled.status_code == 429 and site.asked == []
    assert "2 times in a row (by this test or by the phones)" in status_box(throttled)


def test_an_accepted_test_ends_the_count_and_the_pause_of_the_phones(site):
    """The account was locked, then unlocked in CUCM: "Test Account" shows it, and the phones are used again."""
    assert remote_save(site).status_code == 303
    remote, phones = site.state.remote, site.phones[0][2]
    phones.answer = PhoneRefused("HTTP 401")
    with pytest.raises(RemoteError):
        asyncio.run(remote.screenshot(PHONE, "192.0.2.50"))
    assert remote.retry_in() > 0 and remote.book.count(REMOTE_USER) == 1
    assert remote_save(site, action="test", password=OTHER_SECRET).status_code == 200
    assert remote.book.count(REMOTE_USER) == 0 and site.store.refusals(0) == []
    assert remote.retry_in() > 0  # another password than the phones': it says nothing of theirs
    assert remote_save(site, action="test", password="").status_code == 200
    assert remote.retry_in() is None


@pytest.mark.parametrize("axl, text", [
    ({}, "is not a CUCM user"),
    ({"apps": [{"pk": "1"}]}, "controls no phone in CUCM"),
])
def test_an_account_that_controls_nothing_is_not_tested(site, axl, text):
    site.state.cucm.thing.axl = Axl(**axl)
    refused = remote_save(site)
    assert refused.status_code == 400 and text in status_box(refused) and site.asked == []


def test_groups_are_a_warning(site):
    site.cucm.axl.answers["dirgroupmap"] = [{"groupname": "Standard CCM End Users"}]
    assert remote_save(site).status_code == 303
    assert "belongs to “Standard CCM End Users”" in status_box(shown(site))


def test_the_remote_account_must_not_be_the_account_of_cisco_apps(site):
    refused = remote_save(site, **{"phones-control-user": API_USER.upper()})
    assert refused.status_code == 400 and site.asked == [] and site.cucm.axl.queries == []
    assert under_a_field(refused, "The remote control account cannot be the CUCM account of this server's applications")
    assert site.store.settings() == SET


def test_a_saved_password_is_only_reused_for_the_same_account(site):
    needed = remote_save(site, password="")
    assert needed.status_code == 400 and under_a_field(needed, settings.PASSWORD_NEEDED)
    assert remote_save(site).status_code == 303
    # The same account, the password not typed again: the saved one is tested.
    again = remote_save(site, password="", action="test")
    assert again.status_code == 200 and site.asked[-1][2] == REMOTE_SECRET
    # Another account: its own password, never the saved one.
    other = remote_save(site, password="", **{"phones-control-user": "another-remote"})
    assert other.status_code == 400 and "type its password" in status_box(other)
    alone = save(site, password=OTHER_SECRET, **{"phones-control-user": ""})
    assert alone.status_code == 400 and under_a_field(alone, "the password is its own")
    assert len(site.asked) == 2


def test_remote_control_is_turned_off_by_an_empty_account(site):
    assert remote_save(site).status_code == 303
    off = save(site, **{"phones-control-user": ""})
    assert off.status_code == 303 and len(site.asked) == 1  # nothing to test
    assert site.state.remote.client is None and "phones.control_user" in site.store.settings()
    # Set again without its password: the saved one is not sent for an account typed again.
    assert site.state.remote.why != NO_PASSWORD


def test_the_authentication_service_unreachable_is_said(site):
    site.authurl["answer"] = settings.authurl.AuthUrlError("cucm: refused", delivered=False)
    refused = remote_save(site)
    assert refused.status_code == 400 and "cannot ask CUCM's authentication service" in status_box(refused)
    assert f"https://{PUBLISHER}:8443/ccmcip/authenticate.jsp" in status_box(refused)
    assert site.state.remote.book.count(REMOTE_USER) == 0  # never sent: not counted
    # Sent, and no answer: CUCM may have counted it, so it counts.
    site.authurl["answer"] = settings.authurl.AuthUrlError("cucm: read timeout", delivered=True)
    lost = remote_save(site)
    assert lost.status_code == 400 and "this test counts as a refusal" in status_box(lost)
    assert site.state.remote.book.count(REMOTE_USER) == 1


# ----- with the CUCM that cisco-apps gives -----------------------------------------------------------


def test_the_account_is_not_tested_nor_saved_while_cucm_is_not_set_up(site):
    async def take():
        await site.state.take_settings(await site.state.apps.settings())

    site.fake.set_cucm(publisher="")
    asyncio.run(take())
    refused = remote_save(site)
    assert refused.status_code == 503 and site.asked == [] and site.store.settings() == SET
    assert "CUCM is not set up yet: set it up on Cisco Apps Administration" in status_box(refused)
    assert save(site, **{"phones-live-view-seconds": "5"}).status_code == 303  # what needs no test is saved
    site.fake.set_cucm(publisher="other-pub.example.test")
    asyncio.run(take())
    assert remote_save(site).status_code == 303 and site.asked[0][0] == "other-pub.example.test"  # the new one, live


@pytest.mark.parametrize("exc, said", [
    (soap.CucmAuthError("HTTP 401"), "CUCM refuses the account cisco-apps-api or its password"),
    (soap.CucmFault("no SELECT permission"), "refuses its reading of the phones (no SELECT permission)"),
    (httpx.ConnectError("connection refused"), f"cannot reach {PUBLISHER} on port 8443"),
])
def test_what_keeps_cisco_prc_from_reading_the_account_is_said(site, exc, said):
    """cisco-apps' account, not the one on the page: no field is marked."""
    site.cucm.axl.fail = exc
    refused = remote_save(site)
    assert refused.status_code == 400 and site.asked == [] and site.store.settings() == SET
    assert "Cisco PRC could not read the account cisco-prc-remote in CUCM." in status_box(refused)
    assert said in status_box(refused) and not under_a_field(refused, said)


def test_one_test_at_a_time_per_account(site, monkeypatch):
    """Two admins testing the same account: the second one's password is not sent meanwhile."""
    site.admin._testing.add(REMOTE_USER)
    busy = remote_save(site, action="test")
    assert busy.status_code == 503 and settings.CHECK_BUSY in status_box(busy) and site.asked == []
    site.admin._testing.clear()
    assert remote_save(site, action="test").status_code == 200 and site.admin._testing == set()


def test_a_test_that_lasts_goes_on_after_its_page(site, monkeypatch):
    monkeypatch.setattr(views, "REFRESH_WAIT_SECONDS", 0.05)
    release = []

    async def slow(*args, **kwargs):
        while not release:
            await asyncio.sleep(0.01)
        return settings.authurl.UNAUTHORIZED

    monkeypatch.setattr(settings.authurl, "check", slow)
    with site.client:  # one event loop for the requests: the test goes on in it
        page = remote_save(site, action="test")
        assert page.status_code == 503 and settings.CHECK_SLOW in status_box(page)
        again = remote_save(site, action="test")
        assert again.status_code == 503 and settings.CHECK_BUSY in status_box(again)
        release.append(True)
        for _ in range(100):
            site.client.get("/ui/session")
            if not site.admin._testing:
                break
        assert site.admin._testing == set()
        assert site.state.remote.book.count(REMOTE_USER) == 1  # counted, though no page waited for it
    assert csrf_of(site.admin)
