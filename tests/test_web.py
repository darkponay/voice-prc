"""The config page (administrators only): the host's common login, CSRF, the header, the menus. What every application does
alike (who may see a page, Logout, the inactivity box, how a page looks) is tested with the library, in voice-apps; here,
that PRC uses it."""

import dataclasses
import re

import pytest
from voiceapps_client import COOKIE
from voiceapps_client.reading import read
from voiceapps_client.testing import APPS, PUBLISHER, FakeVoiceApps
from starlette.testclient import TestClient

from voiceprc import config
from voiceprc.server import create_app
from voiceprc.web.settings import SETTINGS_BODY
from voiceprc.web.views import AdminViews
from tests.fakecucm import BASE, EXAMPLE, SITE, make_state

ORIGIN = {"Origin": SITE}
LOGIN = f"{SITE}/?app=voice-prc"  # the host's login page, PRC chosen
PERSON = {"Accept": "text/html"}  # a browser that opens a page: a refusal is one too; for a program, a line of text


def browser(app, fake):
    """A browser behind Apache's HTTPS site; login() gives it a session of `fake`."""
    client = TestClient(app, base_url=SITE, headers={"X-Voice-Prc-Https": "1"}, follow_redirects=False)
    client.fake = fake
    return client


@pytest.fixture
def web(tmp_path):
    """(the browser, the state, the stand-in for voice-apps, the views)"""
    fake = FakeVoiceApps("voice-prc", password=True, phones=True)
    state = make_state(tmp_path, fake=fake)
    admin = AdminViews(state)
    yield browser(create_app(state, run_jobs=False, admin=admin), fake), state, fake, admin
    state.store.close()


def login(client, user="bjones", name="Bob Jones", **more):
    """Somebody logs in on the host's login page, and lands on PRC's home page."""
    if COOKIE in client.cookies:
        client.cookies.delete(COOKIE)
    client.cookies.set(COOKIE, client.fake.log_in(user, name, **more), domain="testserver.local", path="/")
    return client.get("/ui/about")


def session_of(admin):
    (session,) = admin.apps._sessions.values()
    return session


def csrf_of(admin):
    return session_of(admin).csrf


def show(client, path, **params):
    """A page, as its reader sees it (voiceapps_client.reading)."""
    return read(client.get(f"/ui{path}", params=params or None))


# ----- who gets in -----------------------------------------------------------------------------


def test_plain_http_is_refused(web):
    client, *_ = web
    login(client)
    for path in ("/ui/", "/ui/about", "/ui/go?to=phones", "/ui/session"):
        assert client.get(path, headers={"X-Voice-Prc-Https": ""}).status_code == 403, path


def test_https_header_is_trusted_only_from_the_socket_or_a_proxy(tmp_path):
    state = make_state(tmp_path, socket=False)
    app = create_app(state, run_jobs=False, admin=AdminViews(state))
    headers = {"X-Voice-Prc-Https": "1"}
    outsider = TestClient(app, base_url=SITE, client=("192.0.2.9", 5000), follow_redirects=False)
    assert outsider.get("/ui/about", headers=headers).status_code == 403
    proxy = TestClient(app, base_url=SITE, client=("127.0.0.1", 5000), follow_redirects=False)
    assert proxy.get("/ui/about", headers=headers).headers["location"] == LOGIN
    state.store.close()


def test_the_login_is_the_hosts(web):
    client, state, fake, admin = web
    assert client.get("/ui/").headers["location"] == f"{BASE}/about"
    assert client.get("/ui/login").headers["location"] == f"{BASE}/about"  # a bookmark of the login page of version 0.1
    for path in ("/ui/about", "/ui/phones", "/ui/settings/remote", "/ui/help/"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == LOGIN, path
    home = login(client)
    assert home.status_code == 200 and "bjones" in read(home).root.text
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
    assert home.headers["cache-control"] == "no-store"
    # No page asks for a password of CUCM, and nothing of the login is PRC's.
    assert 'type="password"' not in home.text and client.post("/ui/login", headers=ORIGIN).status_code == 405
    # Logged out in another application of the host: here too, at the next click.
    fake.logins.clear()
    assert client.get("/ui/phones").headers["location"] == f"{LOGIN}&expired=1"


def test_an_administrator_no_more_loses_access_at_the_next_click(web):
    client, _, fake, _ = web
    login(client)
    fake.not_admin.add("bjones")
    assert client.get("/ui/phones").headers["location"] == f"{LOGIN}&ended=1"


def test_while_voice_apps_does_not_answer_the_pages_say_so(web):
    client, _, fake, _ = web
    login(client)
    fake.down = True
    response = client.get("/ui/phones")
    assert response.status_code == 503 and "common login of this server does not answer" in response.text
    page = read(client.get("/ui/phones", headers=PERSON))
    assert page.status_code == 503 and "This page is not available now." in page.root.text
    assert "The common login of this server does not answer" in page.root.text and page.menus == {}
    assert client.get("/health").json()["ready"] is False
    assert client.get("/health").json()["login (voice-apps)"] == "does not answer"
    fake.down = False
    assert client.get("/ui/phones").status_code == 200
    assert client.get("/health").json()["login (voice-apps)"] == "answers"


def test_forms_need_csrf_and_same_origin(web):
    client, state, _, admin = web
    login(client)
    csrf = csrf_of(admin)
    for path in ("/ui/settings/remote/save", "/ui/phones/SEP00AA00000001/key", "/ui/phones/SEP00AA00000001/dial"):
        for data, headers in (({}, ORIGIN), ({"csrf": "nope"}, ORIGIN), ({"csrf": "é"}, ORIGIN),
                              ({"csrf": csrf}, {"Origin": "https://evil.example"}), ({"csrf": csrf}, {}),
                              ({"csrf": csrf}, {**ORIGIN, "Sec-Fetch-Site": "cross-site"})):
            assert client.post(path, data=data, headers=headers).status_code == 403, (path, data, headers)
    assert state.store.settings() == {}


def test_too_large_forms_are_refused(web):
    client, *_ = web
    login(client)
    for path, most in (("/ui/settings/remote/save", SETTINGS_BODY), ("/ui/phones/SEP00AA00000001/key", 4096)):
        response = client.post(path, content=b"x", headers={
            **ORIGIN, "Content-Length": str(most + 1), "Content-Type": "multipart/form-data; boundary=x"})
        assert response.status_code == 413, path


def test_logout_ends_the_session_everywhere(web):
    client, _, fake, admin = web
    login(client)
    assert client.post("/ui/logout", data={"csrf": "nope"}, headers=ORIGIN).status_code == 403 and fake.logins
    response = client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    assert response.status_code == 303 and response.headers["location"] == LOGIN and not fake.logins
    assert client.get("/ui/phones").headers["location"].startswith(LOGIN)


def test_the_files_of_the_pages_are_at_voice_prcs_address(web):
    client, *_ = web
    page = read(login(client)).root
    # The kit's style sheet, then PRC's own: the screen and the keys of a phone.
    sheets = [link.attrs["href"] for link in page.all("link", rel="stylesheet")]
    assert [re.sub(r"\?v=[0-9a-f]{12}$", "", sheet) for sheet in sheets] == [
        f"{BASE}/static/voiceapps.css", f"{BASE}/static/voice-prc.css"]  # with their version: a new one is not hidden
    for sheet in sheets:
        response = client.get(sheet.removeprefix(SITE))
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/css")
    # CUCM's favicon, at PRC's address like its other images: Apache serves them (deploy/apache), PRC has none.
    assert page.first("link", rel="icon").attrs["href"] == f"{BASE}/static/cucm/favicon.ico"
    assert client.get("/ui/static/cucm/Save24.gif").status_code == 404


def test_admin_url_must_be_https(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[web]\nadmin_base_url = "http://h/prc"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="https"):
        config.load(path)
    assert config.load(EXAMPLE).web.admin_base_url == "https://svc.example.net/prc"


def test_admin_url_checks():
    config._admin_url("https://svc.example.net/prc")
    config._admin_url("https://svc.example.net:8443")
    for bad in ("https://host:99999/x", "https://host:abc", "https://exemple-é.fr", "https://user@host/x"):
        with pytest.raises(config.ConfigError):
            config._admin_url(bad)


def test_what_starlette_answers_itself_has_the_security_headers_too(web):
    client, *_ = web
    login(client)
    # Never a redirect to the backend's address.
    for path in ("/ui/nothing", "/ui/about/", "/ui/static/other.css", "/nothing"):
        response = client.get(path)
        assert response.status_code == 404 and response.text == "Not Found", path
        assert response.headers["x-content-type-options"] == "nosniff", path
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"], path
        assert response.headers["cache-control"] == "no-store", path
    response = client.get("/ui/session/keepalive")
    assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert response.headers["x-frame-options"] == "DENY"


def test_a_person_gets_a_page_for_a_refusal(web, monkeypatch):
    client, state, *_ = web
    login(client)
    page = read(client.get("/ui/nothing", headers=PERSON))
    assert page.status_code == 404 and "The requested page does not exist." in page.root.text
    assert page.link("click here") == f"{BASE}/about"
    page = read(client.post("/ui/settings/remote/save", data={"csrf": "nope"}, headers={**ORIGIN, **PERSON}))
    assert page.status_code == 403 and "Please retry the operation." in page.root.text  # CUCM's words
    page = read(client.post("/ui/logout", data={"csrf": "nope"}, headers={**ORIGIN, **PERSON}))
    assert page.status_code == 403 and "Form refused (expired page)." in page.root.text
    # A mistake of PRC: the service's log says which one, the page does not.
    monkeypatch.setattr(state, "phones_age", lambda: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        client.get("/ui/phones")
    person = TestClient(client.app, base_url=SITE, headers={**client.headers, **PERSON}, cookies=client.cookies,
                        raise_server_exceptions=False)
    response = person.get("/ui/phones")
    assert response.status_code == 500 and "An error has occurred" in read(response).root.text
    assert "ZeroDivisionError" not in response.text
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


# ----- the header, the menus, the scripts --------------------------------------------------------


def test_the_navigation_menu_is_the_one_of_every_application(web):
    """The applications of the host, Voice Apps Administration, then CUCM's; "Go" asks voice-apps."""
    client, *_ = web
    home = login(client)
    page = show(client, "/phones").root
    assert "Phone Remote Control For Cisco Unified Communications Solutions" in page.text
    jump = page.first("select", id="appNav")
    assert [(o.attrs["value"], o.text) for o in jump.all("option")] == [(a["key"], a["name"]) for a in APPS]
    assert [o.attrs["value"] for o in jump.all("option", selected=True)] == ["voice-prc"]
    assert f"{SITE}/voice-apps/go" in [form.attrs["action"] for form in page.all("form", method="get")]
    # Browsers check the menu's form redirect against form-action: CUCM's origin, and only it, is allowed.
    assert f"form-action 'self' https://{PUBLISHER}:8443;" in home.headers["content-security-policy"]


def test_related_links_go_has_fixed_targets(web):
    client, *_ = web
    assert client.get("/ui/go?to=phones").headers["location"] == f"{BASE}/phones"
    assert client.get("/ui/go?to=settings_remote").headers["location"] == f"{BASE}/settings/remote"
    for target in ("home", "ccmadmin", "admins", "settings_cucm", "settings_", "https://evil.example", "//evil.example", "²",
                   ""):
        assert client.get("/ui/go", params={"to": target}).headers["location"] == f"{BASE}/about", target


def test_the_menus_are_system_then_help(web):
    """CUCM's order: System first, then Device, Help last; each item a noun that opens its page."""
    client, *_ = web
    login(client)
    assert show(client, "/phones").menus == {
        "System": [("Remote Control Settings", f"{BASE}/settings/remote")],
        "Device": [("Phone", f"{BASE}/phones")],
        "Help": [("Contents", f"{BASE}/help/"), ("This Page", f"{BASE}/help/phones"), ("About", f"{BASE}/about")],
    }


def test_pages_have_no_inline_style_nor_script(web):
    """The Content-Security-Policy blocks them. It allows each script by its address: the kit's two, and the live view's,
    which only the page of a phone has (test_phone_web.py)."""
    client, *_ = web
    login(client)
    for path in ("/phones", "/about", "/settings/remote", "/help/", "/help/remote-settings"):
        response = client.get(f"/ui{path}")
        page = read(response).root
        assert not page.all(style=True) and not page.all("style"), path
        scripts = page.all("script")
        assert all("src" in script.attrs and not script.text for script in scripts), path
        named = [script.attrs["src"].split("?")[0] for script in scripts]
        expected = [] if path.startswith("/help") else [f"{BASE}/static/idle.js", f"{BASE}/static/voiceapps.js"]
        assert sorted(named) == expected, path
        policy = next(part.split() for part in response.headers["content-security-policy"].split(";")
                      if part.split()[:1] == ["script-src"])
        assert set(policy[1:]) == {f"{BASE}/static/{name}.js" for name in ("voiceapps", "idle", "remote")}, path


def test_the_inactivity_box_is_on_every_page(web):
    client, _, fake, admin = web
    text = login(client).text
    assert "timeoutWarningDialog" in text
    (session,) = fake.logins.values()
    session.idle_left = 100
    uses = session.uses
    assert client.get("/ui/session").json() == {"idle_left": 100, "max_left": 28800} and session.uses == uses  # only asks
    kept = client.post("/ui/session/keepalive", headers={**ORIGIN, "X-CSRF-Token": csrf_of(admin)})
    assert kept.json()["idle_left"] == 1800 and session.uses == uses + 1


def test_times_are_shown_with_the_time_zone_of_voice_apps(web):
    client, state, _, admin = web
    login(client)
    state.store.set_settings({}, by="asmith", secrets={"remote_password": "Remote-Secret-42!"})
    with state.store._write(bump=False) as db:
        db.execute("UPDATE secret SET set_at = '2026-11-19T16:30:05+00:00'")
    for zone, shown in (("Europe/Paris", "2026-11-19 17:30 CET"), ("Asia/Tokyo", "2026-11-20 01:30 JST")):
        state.shared = dataclasses.replace(state.shared, timezone=zone)  # changed there: no restart
        client.fake.timezone = zone
        assert f"Set on {shown} by asmith." in show(client, "/settings/remote").root.text
        assert admin._time("2026-11-19T16:30:05+00:00") == f"{shown.split()[1]}:05 {shown.split()[2]}"  # a screen's


def test_the_pages_carry_voice_prcs_names_only(web):
    """The names of PRC: outside "Navigation", no page names another application, its paths or its marker."""
    client, *_ = web
    login(client)
    for path in ("/ui/about", "/ui/phones", "/ui/settings/remote", "/ui/help/"):
        text = re.sub(r'<select id="appNav".*?</select>', "", client.get(path).text, flags=re.S)
        for other in ("Phone Directories", "voice-pdm", "/pdm", "Pdm-Https", "Unified Messaging", "voice-umb", "/umb",
                      "Umb-Https", "Unity Connection", "Stalwart", "voicemail", "Certificate Lifecycle", "voice-clm",
                      "/clm", "SIP Trunk", "voice-stm", "/stm"):
            assert other not in text, (path, other)
        # The short names as words only: three letters may be in a token by chance.
        assert re.findall(r"\b(?:PDM|UMB|CLM|STM)\b", text) == [], path
