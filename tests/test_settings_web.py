"""The settings page (System > Remote Control Settings): every setting of config.PAGE_SETTINGS, checked as at start, only
what changed written, a value equal to its default removed, “Set to Default”, a page saved over newer settings refused
(409); the remote control account tested as the phones check it before it is saved, then used at once. Its password is
typed twice and never shown again: every response and log record is searched for it."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from voiceapps_client import pages, texts
from voiceapps_client.reading import read
from voiceapps_client.testing import PUBLISHER, FakeVoiceApps

from voiceprc.config import PAGE_SETTINGS
from voiceprc.cucm import soap
from voiceprc.phone.client import PhoneRefused
from voiceprc.remote import LIMIT, RemoteError
from voiceprc.server import NO_PASSWORD, REMOTE_PASSWORD, create_app
from voiceprc.web import settings
from voiceprc.web.views import AdminViews
from tests.fakecucm import API_PASSWORD, API_USER, Axl, FakeCucm, fill, make_state
from tests.test_remote import FakePhones
from tests.test_web import BASE, LOGIN, ORIGIN, browser, csrf_of, login

REMOTE_USER, REMOTE_SECRET, OTHER_SECRET = "voice-prc-remote", "Remote-Secret-42!", "Other-Secret-43!"
SET = {"phones.live_view_seconds": 4}  # set some time ago; the other setting has its default
SET_BY = "jdoe"
PHONE = "SEP00AA00000001"
PASSWORD, CONFIRM = "Remote Control Account Password", "Confirm Remote Control Account Password"
PATH = "/ui/settings/remote"


def said(page):
    """The Status box, as one text."""
    return " ".join(text for _, text in page.status)


def shown(t):
    return read(t.client.get(PATH))


def press(t, button, page=None, **typed):
    """A button of the settings page, as shown now (or `page`), with `typed` in its fields: the page that comes."""
    answer = (page or shown(t)).press(t.client, button, headers=ORIGIN, **typed)
    return shown(t) if answer.status_code == 303 else answer


def save(t, **typed):
    return press(t, "Save", **typed)


@pytest.fixture
def site(tmp_path, monkeypatch, caplog):
    """PRC, and bjones logged in; the remote control account in CUCM (an application user controlling two phones),
    and CUCM's authentication service: what it was asked, and what it answers. Every response is kept, and searched for
    the passwords at the end."""
    caplog.set_level(logging.DEBUG)
    fake = FakeVoiceApps("voice-prc", password=True, phones=True)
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


def remote(site, button="Save", *, user=REMOTE_USER, password=REMOTE_SECRET, **typed):
    return press(site, button, **{"phones-control-user": user, "password": password, "password-confirm": password, **typed})


# ----- the page ----------------------------------------------------------------------------------


def test_what_voice_apps_sets_has_no_page_here(site):
    for gone in ("cucm", "access"):  # what version 0.1 had there
        assert site.client.get(f"/ui/settings/{gone}").status_code == 404


def test_every_setting_is_on_the_page():
    assert sorted(f.key for f in settings.FIELDS if f.kind != "password") == sorted(PAGE_SETTINGS)
    assert settings.PASSWORD.kind == "password" and settings.REMOTE_PASSWORD == REMOTE_PASSWORD


def test_the_page_shows_its_settings_and_the_suggested_values(site):
    page = shown(site)
    assert page.title == "Remote Control Settings" and page.status == [("info", "Status: Ready")]
    assert page.toolbar == page.bottom == ["Save", "Set to Default", "Test Account"]
    assert page.related == [("phones", "Phones")]
    assert list(page.groups) == ["Remote Control Account Information", "Live View Information"]
    account, live = page.groups.values()
    assert page.values["Remote Control Account"] == "" and page.values["Live View Refresh"] == "4"
    assert settings.NO_ROLES in page.root.first("fieldset", class_="content-buttonbar").text  # as every warning: a note
    assert "No password is set." in account.text and "Leave both fields empty" not in account.text
    assert "Suggested Value" in live.text and live.text.endswith("seconds 3")
    # Nothing of voice-apps' is asked for again.
    for gone in ("CUCM Publisher", "AXL Version", "CUCM Certificate", "Administration Groups", "Time Zone", "Restart"):
        assert gone not in page.root.text, gone


# ----- “Save” ---------------------------------------------------------------------------


def test_only_what_changed_is_saved_and_it_applies_at_once(site, caplog):
    assert save(site).status == [("info", texts.NO_CHANGE)] and site.store.settings() == SET
    saved = save(site, phones_live_view_seconds="5")
    assert saved.status == [("info", texts.UPDATED)]
    assert site.store.settings() == {"phones.live_view_seconds": 5}
    assert site.store.setting_info()["phones.live_view_seconds"][1] == "bjones"
    assert site.state.cfg.phones.live_view_seconds == 5  # the running service: no restart
    assert site.cucm.axl.queries == [] and site.asked == [] and site.phones == []  # nothing that needs CUCM
    assert any("bjones saved “Remote Control Settings”: phones.live_view_seconds = 5" in r.getMessage()
               for r in caplog.records)


def test_values_are_checked_as_at_start_with_a_message_under_the_field(site):
    seconds, account = "phones-live-view-seconds", "phones-control-user"
    for name, typed, message in (
        (seconds, "1", "Live View Refresh must be a value from 2 to 60 (inclusive)."),
        (seconds, "61", "Live View Refresh must be a value from 2 to 60 (inclusive)."),
        (seconds, "soon", "Live View Refresh - must be a number."),
        (seconds, "", "Live View Refresh - is Required."),
        (account, 'say "hi"', "Type the user ID of a CUCM user"),
        (account, "phone:dir", "Type the user ID of a CUCM user"),
        (account, "x" * 256, "Remote Control Account cannot contain more than 128 characters."),
    ):
        refused = save(site, **{name: typed})
        assert refused.status_code == 400 and message in refused.problems[name], (typed, refused.problems)
        assert said(refused).startswith("Update failed.") and message in said(refused) and refused.focus == name
        tested = press(site, "Test Account", **{name: typed})  # checked before CUCM is asked
        assert tested.status_code == 400 and message in said(tested) and "Update failed" not in said(tested)
    assert site.store.settings() == SET and site.cucm.axl.queries == [] and site.asked == []


def test_a_form_without_one_of_the_fields_is_refused(site):
    """A program's, or a page of another version: a field that is not there is never taken as an empty one."""
    method, address, fields = shown(site).form()
    for missing in ("phones-control-user", "phones-live-view-seconds", "password"):
        data = {**dict(shown(site).form()[2]), "phones-live-view-seconds": "9"}
        del data[missing]
        response = site.client.post(f"{PATH}/save", data=data, headers=ORIGIN)
        assert response.status_code == 400 and response.text == "The form is not complete.", missing
    assert method == "post" and address == f"{BASE}/settings/remote/save" and dict(fields)["phones-control-user"] == ""
    # Without the second password only: as two that differ.
    data = {**dict(shown(site).form()[2]), "phones-control-user": REMOTE_USER, "password": REMOTE_SECRET}
    del data["password-confirm"]
    response = site.client.post(f"{PATH}/save", data=data, headers=ORIGIN)
    assert response.status_code == 400 and texts.not_the_same(PASSWORD) in said(read(response)) and site.asked == []
    assert site.store.settings() == SET


def test_a_value_equal_to_its_default_leaves_the_database(site):
    assert save(site, phones_live_view_seconds="3").status == [("info", texts.UPDATED)]
    assert site.store.settings() == {} and site.state.cfg.phones.live_view_seconds == 3
    assert shown(site).values["Live View Refresh"] == "3"


def test_set_to_default_fills_the_page_and_saves_nothing(site):
    assert remote(site).status == [("info", texts.UPDATED)]
    before = site.store.settings()
    page = press(site, "Set to Default", phones_live_view_seconds="50")
    assert page.status_code == 200 and page.status == [("warning", texts.SUGGESTED)]
    assert page.values["Live View Refresh"] == "3"
    assert page.values["Remote Control Account"] == REMOTE_USER  # no suggested value: as it was
    assert site.store.settings() == before and site.store.secret(REMOTE_PASSWORD) == REMOTE_SECRET
    assert site.state.cfg.phones.live_view_seconds == 4 and len(site.asked) == 1  # nothing was sent to CUCM either
    assert press(site, "Save", page).status == [("info", texts.UPDATED)]  # then "Save", from that page
    assert site.store.settings() == {"phones.control_user": REMOTE_USER}
    # What was typed in a field without a suggested value stays, even when it is wrong.
    page = press(site, "Set to Default", phones_control_user="a:b", phones_live_view_seconds="soon")
    assert page.status_code == 200 and page.problems == {}
    assert (page.values["Remote Control Account"], page.values["Live View Refresh"]) == ("a:b", "3")
    # A password that was typed is not on the page that comes back: it says so.
    page = press(site, "Set to Default", password=OTHER_SECRET, password_confirm=OTHER_SECRET)
    assert texts.NOT_KEPT in page.groups["Remote Control Account Information"].text and page.values[PASSWORD] == ""


def test_a_page_saved_over_newer_settings_is_refused_with_the_fresh_values(site):
    page = shown(site)
    site.store.set_settings({"phones.live_view_seconds": 9}, by="asmith")  # another administrator, meanwhile
    refused = press(site, "Save", page, phones_live_view_seconds="5")
    assert refused.status_code == 409
    assert refused.status == [("error", texts.changed_meanwhile("This configuration"))]
    assert refused.values["Live View Refresh"] == "9" and site.store.settings() == {"phones.live_view_seconds": 9}
    assert press(site, "Save", refused, phones_live_view_seconds="5").status == [("info", texts.UPDATED)]  # the fresh page


def test_a_value_put_back_to_its_default_meanwhile_names_nobody(site):
    """It leaves no row in the database: whoever set the newest one that is left did not change the page."""
    page = shown(site)
    site.store.set_settings({"phones.live_view_seconds": None}, by="asmith")
    refused = press(site, "Save", page, phones_live_view_seconds="5")
    assert refused.status_code == 409 and SET_BY not in said(refused) and "another administrator" in said(refused)
    assert site.store.settings() == {} and refused.values["Live View Refresh"] == "3"


def test_a_password_changed_meanwhile_refuses_the_page_too(site):
    page = shown(site)
    site.store.set_settings({}, by="asmith", secrets={REMOTE_PASSWORD: OTHER_SECRET})
    refused = press(site, "Save", page, phones_live_view_seconds="5")
    assert refused.status_code == 409 and refused.status == [("error", texts.changed_meanwhile("This configuration"))]
    assert site.store.settings() == SET and site.store.secret(REMOTE_PASSWORD) == OTHER_SECRET


def test_two_saves_at_the_same_moment_do_not_mix(site, monkeypatch):
    """The settings are read again right before they are written: a save that came in between wins."""
    real = site.admin._remote_check

    async def meanwhile(*args):
        site.store.set_settings({"phones.live_view_seconds": 9}, by="asmith")
        return await real(*args)

    monkeypatch.setattr(site.admin, "_remote_check", meanwhile)
    refused = remote(site)
    assert refused.status_code == 409 and refused.status == [("error", texts.changed_meanwhile("This configuration"))]
    assert site.store.settings() == {"phones.live_view_seconds": 9} and site.store.secret(REMOTE_PASSWORD) is None


def test_a_database_that_cannot_be_written_is_said(site, monkeypatch):
    def fails(*args, **kwargs):
        raise settings.StoreError("disk full")

    monkeypatch.setattr(site.store, "set_settings", fails)
    refused = save(site, phones_live_view_seconds="5")
    assert refused.status_code == 500 and refused.status == [("error", f"Update failed. {settings.NOT_WRITTEN}")]
    assert refused.values["Live View Refresh"] == "5" and site.state.cfg.phones.live_view_seconds == 4


def test_forms_need_a_session_their_origin_and_their_tokens(site):
    data = {**dict(shown(site).form()[2]), "phones-live-view-seconds": "5", "action": "save"}
    path = f"{PATH}/save"
    assert site.client.post(path, data=data, headers={"Origin": "https://evil.example"}).status_code == 403
    assert site.client.post(path, data={**data, "csrf": "nope"}, headers=ORIGIN).status_code == 403
    assert site.client.post(path, data=data, headers=ORIGIN).status_code == 303
    assert shown(site).status == [("info", texts.UPDATED)]
    resent = site.client.post(path, data=data, headers=ORIGIN)  # a double click
    assert resent.status_code == 303 and shown(site).status == [("warning", texts.FORM_USED)]
    site.client.cookies.clear()
    assert site.client.get(PATH).headers["location"] == LOGIN
    assert site.client.post(path, data=data, headers=ORIGIN).headers["location"] == LOGIN


def test_only_pages_with_a_form_use_up_a_form_token(site):
    """Phone pages and lists, shown many times, never push out the token of a settings page still open in another tab."""
    page = shown(site)
    for _ in range(60):
        assert site.client.get("/ui/about").status_code == site.client.get("/ui/phones").status_code == 200
    assert press(site, "Save", page, phones_live_view_seconds="5").status == [("info", texts.UPDATED)]
    assert site.store.settings()["phones.live_view_seconds"] == 5


def test_the_page_says_when_the_saved_settings_cannot_be_read(site):
    site.store.set_settings({"phones.live_view_seconds": 999})
    page = shown(site)
    assert page.status_code == 200 and page.status[0][0] == "warning" and "do not give a valid configuration" in said(page)


def test_settings_that_cannot_be_applied_at_once_are_said_to_be_saved(site, monkeypatch):
    async def fails():
        raise settings.StoreError("disk full")

    monkeypatch.setattr(site.state, "apply_settings", fails)
    page = save(site, phones_live_view_seconds="5")
    assert ("info", texts.UPDATED) in page.status
    assert "could not take these settings at once (disk full)" in said(page) and "systemctl restart voice-prc" in said(page)
    assert site.store.settings() == {"phones.live_view_seconds": 5}


# ----- the remote control account: tested as the phones check it -----------------------------------


def test_the_remote_account_is_tested_as_the_phones_check_it_then_saved_and_used(site):
    assert site.state.remote.client is None
    page = remote(site)
    assert page.status == [("info", texts.UPDATED)]
    # Its password with one of its Controlled Devices, the first in order.
    assert site.asked == [(PUBLISHER, REMOTE_USER, REMOTE_SECRET, PHONE)]
    assert site.store.settings()["phones.control_user"] == REMOTE_USER
    assert site.store.secret(REMOTE_PASSWORD) == REMOTE_SECRET
    assert re.search(r"Set on \S+ \S+ \S+ by bjones\. Leave both fields empty to keep it\.",
                     page.groups["Remote Control Account Information"].text)
    # At once: the next key goes with it.
    fill(site.fake, PHONE, controlled=[PHONE])
    asyncio.run(site.state.look_up(PHONE))
    assert [p[:2] for p in site.phones] == [(REMOTE_USER, REMOTE_SECRET)] and site.state.remote.user == REMOTE_USER
    asyncio.run(site.state.remote.execute(PHONE, "192.0.2.50", ["Key:Soft1"], who="bjones"))
    assert site.phones[0][2].sent == [("execute", "192.0.2.50", ("Key:Soft1",))]


def test_test_account_saves_nothing(site):
    tested = remote(site, "Test Account", phones_live_view_seconds="7")
    assert tested.status_code == 200
    assert tested.status == [
        ("info", f"CUCM accepts the remote control account {REMOTE_USER} and its password for {PHONE}, as the phones will "
                 "check it: the account controls 2 devices."), ("info", "Nothing was saved.")]
    assert site.store.settings() == SET and site.store.secret(REMOTE_PASSWORD) is None and site.phones == []
    assert tested.values["Remote Control Account"] == REMOTE_USER  # what was typed, to save it now
    assert tested.values["Live View Refresh"] == "7" and tested.values[PASSWORD] == tested.values[CONFIRM] == ""
    assert texts.NOT_KEPT in tested.groups["Remote Control Account Information"].text


def test_the_password_is_write_only(site):
    for page in (shown(site), remote(site, "Test Account"), remote(site, phones_live_view_seconds="x"), remote(site),
                 remote(site, password_confirm="another"), press(site, "Set to Default", password=OTHER_SECRET)):
        for name in ("password", "password-confirm"):
            field = page.root.first("input", name=name).attrs
            assert field["type"] == "password" and field.get("value", "") == "" and field["autocomplete"] == "new-password"
    # (The fixture searches every page and every log record for the passwords.)


def test_a_password_typed_with_another_mistake_is_not_sent_and_must_be_typed_again(site):
    refused = remote(site, phones_live_view_seconds="x")
    assert refused.status_code == 400 and site.asked == [] and site.cucm.axl.queries == []
    assert texts.NOT_KEPT in refused.groups["Remote Control Account Information"].text


@pytest.mark.parametrize("button", ["Save", "Test Account"])
@pytest.mark.parametrize("typed, confirm", [(REMOTE_SECRET, OTHER_SECRET), (REMOTE_SECRET, ""), ("", REMOTE_SECRET),
                                            (REMOTE_SECRET, REMOTE_SECRET.lower()), (REMOTE_SECRET, REMOTE_SECRET + " ")])
def test_two_passwords_that_differ_are_neither_sent_nor_saved(site, button, typed, confirm):
    refused = remote(site, button, password=typed, password_confirm=confirm)
    assert refused.status_code == 400 and texts.not_the_same(PASSWORD) in said(refused)
    assert texts.not_the_same(PASSWORD) in refused.problems["password"] and refused.focus == "password"
    assert site.asked == [] and site.cucm.axl.queries == [] and site.store.refusals(0) == []
    assert site.store.settings() == SET and site.store.secret(REMOTE_PASSWORD) is None


def test_a_password_is_sent_and_saved_as_it_was_typed(site):
    """Spaces at its ends, capitals, letters with accents: never cleaned nor cut."""
    for typed in ("  two spaces  ", "é$%&<>'\"+=", "x" * 127):
        assert remote(site, password=typed).status == [("info", texts.UPDATED)], typed
        assert site.asked[-1][2] == typed and site.store.secret(REMOTE_PASSWORD) == typed
    assert remote(site, password="y" * 201).status_code == 400 and len(site.asked) == 3  # refused, not cut
    assert site.store.secret(REMOTE_PASSWORD) == "x" * 127


def test_a_refused_password_is_not_saved_and_counted(site):
    site.authurl["answer"] = settings.authurl.UNAUTHORIZED
    for n in range(1, LIMIT + 1):
        refused = remote(site)
        assert refused.status_code == 400 and "CUCM refuses the remote control account" in said(refused)
        assert f"Refusal {n} of {LIMIT}" in said(refused) and refused.focus == "password"
    throttled = remote(site)
    assert throttled.status_code == 429 and len(site.asked) == LIMIT  # not sent
    assert "refused the remote control account voice-prc-remote 2 times in a row" in said(throttled)
    assert site.store.secret(REMOTE_PASSWORD) is None
    # Kept in the database: a restart does not reset the count.
    assert [(u, c) for u, c, _ in site.store.refusals(0)] == [(REMOTE_USER, LIMIT)]


def test_a_user_id_with_braces_is_a_user_id_like_another(site):
    """The messages are templates: what is typed is never read as one."""
    site.cucm.axl.answers["FROM applicationuser au"] = [{"pk": "1", "userid": "{remote} {0}"}]
    site.authurl["answer"] = settings.authurl.UNAUTHORIZED
    refused = remote(site, user="{remote} {0}")
    assert refused.status_code == 400
    assert "refuses the remote control account {remote} {0} for " in said(refused) and "Refusal 1 of 2" in said(refused)


def test_a_user_id_that_cucm_cannot_be_asked_about_is_refused_at_once(site):
    for user in ("a/b", "a\\b", "a:b"):
        refused = remote(site, user=user)
        assert refused.status_code == 400 and "without quotation marks, slashes" in said(refused), user
    assert site.asked == [] and site.store.settings() == SET


def test_saved_settings_that_cannot_be_used_are_shown_before_a_save_replaces_them(site):
    """Values that make no valid configuration, written behind the running service."""
    site.store.set_settings({"phones.control_user": "stored", "phones.live_view_seconds": 999}, by=SET_BY)
    page = shown(site)
    assert "the page shows the ones in service" in said(page) and page.values["Remote Control Account"] == ""
    lost = page.groups[texts.UNUSABLE_LEGEND].text
    assert "Remote Control Account(empty)stored" in lost and "Live View Refresh4999" in lost
    assert save(site).status == [("info", texts.UPDATED)]  # with the values shown
    assert site.store.settings() == SET and texts.UNUSABLE_LEGEND not in shown(site).groups


def test_the_password_saved_goes_to_no_other_account_even_when_the_settings_cannot_be_used(site):
    """The page then shows the account in service, not the one that the password was typed for."""
    site.state.cfg = replace(site.state.cfg, phones=replace(site.state.cfg.phones, control_user="before"))
    site.store.set_settings({"phones.control_user": "stored", "phones.live_view_seconds": 999}, by=SET_BY,
                            secrets={settings.REMOTE_PASSWORD: "typed-for-stored"})
    page = shown(site)
    assert page.values["Remote Control Account"] == "before"
    refused = save(site)
    assert refused.status_code == 400 and settings.PASSWORD_AGAIN in said(refused) and site.asked == []


def test_the_phones_refusals_count_for_the_test_too(site):
    """One count per account: 2 refusals by the phones, and the test sends nothing either."""
    book = site.state.remote.book
    for _ in range(LIMIT):
        asyncio.run(book.refused(REMOTE_USER))
    throttled = remote(site, "Test Account")
    assert throttled.status_code == 429 and site.asked == []
    assert "2 times in a row (by this test or by the phones)" in said(throttled)


def test_an_accepted_test_ends_the_count_and_the_pause_of_the_phones(site):
    """The account was locked, then unlocked in CUCM: "Test Account" shows it, and the phones are used again."""
    assert remote(site).status == [("info", texts.UPDATED)]
    service, phones = site.state.remote, site.phones[0][2]
    fill(site.fake, PHONE, controlled=[PHONE])
    asyncio.run(site.state.look_up(PHONE))
    phones.answer = PhoneRefused("HTTP 401")
    with pytest.raises(RemoteError):
        asyncio.run(service.screenshot(PHONE, "192.0.2.50"))
    assert service.retry_in() > 0 and service.book.count(REMOTE_USER) == 1
    assert remote(site, "Test Account", password=OTHER_SECRET).status_code == 200
    assert service.book.count(REMOTE_USER) == 0 and site.store.refusals(0) == []
    assert service.retry_in() > 0  # another password than the phones': it says nothing of theirs
    assert remote(site, "Test Account", password="").status_code == 200
    assert service.retry_in() is None


@pytest.mark.parametrize("axl, text", [
    ({}, "is not a CUCM user"),
    ({"apps": [{"pk": "1"}]}, "controls no phone in CUCM"),
])
def test_an_account_that_controls_nothing_is_not_tested(site, axl, text):
    site.state.cucm.thing.axl = Axl(**axl)
    refused = remote(site)
    assert refused.status_code == 400 and text in said(refused) and site.asked == []
    assert text in refused.problems["phones-control-user"]


def test_groups_are_a_warning(site):
    site.cucm.axl.answers["dirgroupmap"] = [{"groupname": "Standard CCM End Users"}]
    for page in (remote(site, "Test Account"), remote(site)):
        assert page.status[0][0] == "warning" and "belongs to “Standard CCM End Users”" in page.status[0][1]
    assert ("info", texts.UPDATED) in page.status


def test_the_remote_account_must_not_be_the_account_of_voice_apps(site):
    refused = remote(site, user=API_USER.upper())
    assert refused.status_code == 400 and site.asked == [] and site.cucm.axl.queries == []
    assert refused.problems == {"phones-control-user": settings.SAME_ACCOUNT}
    assert "cannot be the CUCM account of this server's applications" in settings.SAME_ACCOUNT
    assert site.store.settings() == SET


def test_a_saved_password_is_only_reused_for_the_same_account(site):
    needed = remote(site, password="")
    assert needed.status_code == 400 and needed.problems == {"password": texts.required("Remote Control Account Password")}
    assert remote(site).status == [("info", texts.UPDATED)]
    # The same account, the password not typed again: the saved one is tested.
    again = remote(site, "Test Account", password="")
    assert again.status_code == 200 and site.asked[-1][2] == REMOTE_SECRET
    # Another account: its own password, never the saved one.
    other = remote(site, user="another-remote", password="")
    assert other.status_code == 400 and "type its password" in said(other)
    alone = save(site, phones_control_user="", password=OTHER_SECRET, password_confirm=OTHER_SECRET)
    assert alone.status_code == 400 and alone.problems == {"phones-control-user": texts.required("Remote Control Account")}
    assert len(site.asked) == 2


def test_remote_control_is_turned_off_by_an_empty_account(site):
    assert remote(site).status == [("info", texts.UPDATED)]
    off = save(site, phones_control_user="")
    assert ("info", texts.UPDATED) in off.status and len(site.asked) == 1  # nothing to test
    assert site.state.remote.client is None and site.state.cfg.phones.control_user == ""
    assert "phones.control_user" not in site.store.settings()  # empty is its default
    assert site.state.remote.why != NO_PASSWORD


def test_the_authentication_service_unreachable_is_said(site):
    site.authurl["answer"] = settings.authurl.AuthUrlError("cucm: refused", delivered=False)
    refused = remote(site)
    assert refused.status_code == 400 and "cannot ask CUCM's authentication service" in said(refused)
    assert f"https://{PUBLISHER}:8443/ccmcip/authenticate.jsp" in said(refused)
    assert site.state.remote.book.count(REMOTE_USER) == 0  # never sent: not counted
    # Sent, and no answer: CUCM may have counted it, so it counts.
    site.authurl["answer"] = settings.authurl.AuthUrlError("cucm: read timeout", delivered=True)
    lost = remote(site)
    assert lost.status_code == 400 and "this test counts as a refusal" in said(lost)
    assert site.state.remote.book.count(REMOTE_USER) == 1


# ----- with the CUCM that voice-apps gives -----------------------------------------------------------


def test_the_account_is_not_tested_nor_saved_while_cucm_is_not_set_up(site):
    async def take():
        await site.state.take_settings(await site.state.apps.settings())

    site.fake.set_cucm(publisher="")
    asyncio.run(take())
    refused = remote(site)
    assert refused.status_code == 503 and site.asked == [] and site.store.settings() == SET
    assert "Update failed. CUCM is not set up yet: set it up on Voice Apps Administration" in said(refused)
    assert ("info", texts.UPDATED) in save(site, phones_live_view_seconds="5").status  # what needs no test is saved
    site.fake.set_cucm(publisher="other-pub.example.test")
    asyncio.run(take())
    assert remote(site).status == [("info", texts.UPDATED)]
    assert site.asked[0][0] == "other-pub.example.test"  # the new one, live


@pytest.mark.parametrize("exc, why", [
    (soap.CucmAuthError("HTTP 401"), "CUCM refuses the account voice-apps-api or its password"),
    (soap.CucmFault("no SELECT permission"), "refuses PRC's reading of the remote control account (no SELECT permission)"),
    (httpx.ConnectError("connection refused"), f"cannot reach {PUBLISHER} on port 8443"),
])
def test_what_keeps_voice_prc_from_reading_the_account_is_said(site, exc, why):
    """voice-apps' account, not the one on the page: no field is marked."""
    site.cucm.axl.fail = exc
    refused = remote(site)
    assert refused.status_code == 400 and site.asked == [] and site.store.settings() == SET
    assert "PRC could not read the account voice-prc-remote in CUCM." in said(refused)
    assert why in said(refused) and refused.problems == {}


def test_one_test_at_a_time_per_account(site):
    """Two administrators testing the same account: the second one's password is not sent meanwhile."""
    site.admin._testing.add(REMOTE_USER)
    busy = remote(site, "Test Account")
    assert busy.status_code == 503 and busy.status == [("error", settings.CHECK_BUSY)] and site.asked == []
    site.admin._testing.clear()
    assert remote(site, "Test Account").status_code == 200 and site.admin._testing == set()


def test_a_test_that_lasts_goes_on_after_its_page(site, monkeypatch):
    monkeypatch.setattr(pages, "WAIT_SECONDS", 0.05)
    release = []

    async def slow(*args, **kwargs):
        while not release:
            await asyncio.sleep(0.01)
        return settings.authurl.UNAUTHORIZED

    monkeypatch.setattr(settings.authurl, "check", slow)
    with site.client:  # one event loop for the requests: the test goes on in it
        page = remote(site, "Test Account")
        assert page.status_code == 503 and page.status == [("error", settings.CHECK_SLOW)]
        again = remote(site, "Test Account")
        assert again.status_code == 503 and again.status == [("error", settings.CHECK_BUSY)]
        release.append(True)
        for _ in range(100):
            site.client.get("/ui/session")
            if not site.admin._testing:
                break
        assert site.admin._testing == set()
        assert site.state.remote.book.count(REMOTE_USER) == 1  # counted, though no page waited for it
    assert csrf_of(site.admin)
