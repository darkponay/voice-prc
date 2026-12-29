"""The About page (the page after login) and the online help: Help > Contents, This Page (each page's own topic) and About."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from pathlib import Path

import pytest
from voiceapps_client.reading import read
from voiceapps_client.testing import IDLE_SECONDS, MAX_SECONDS
from voiceapps_client.web import WARNING_SECONDS

from voiceprc.web import settings, views
from voiceprc.web.views import AdminViews
from tests.fakecucm import Clock
from tests.test_web import BASE, LOGIN, login, show, web  # noqa: F401 - pytest fixture

HELP = Path(views.__file__).parent / "templates" / "help"
TOPICS = AdminViews.help.topics


# ----- About: the page after login --------------------------------------------------------------


def home(page) -> dict[str, object]:
    """The parts of the About page, as CUCM's home page has them: the band with its facts, the login, what the application
    is."""
    content = page.root.first("main")
    band = content.first("div", class_="homeband")
    login_line = next(n for n in content.all("div") if n.text.startswith("User "))
    return {
        "facts": [band.first(class_="cuesLoginProductName").text, *(n.text for n in band.all(class_="cuesLoginVersionInfo"))],
        "login": login_line.text,
        "notice": [p.text for p in content.first("div", class_="home-notice").all("p")],
    }


def test_login_lands_on_about_as_cucms_home_page(web, monkeypatch):  # noqa: F811
    client, state, *_ = web
    monkeypatch.setattr(views, "version", lambda: "9.8.7")
    monkeypatch.setattr(views, "system", lambda: "Debian GNU/Linux 13 (trixie)")
    monkeypatch.setattr(views.socket, "gethostname", lambda: "svc1")
    monkeypatch.setattr(views.platform, "python_version", lambda: "3.13.5")
    # The phones, what PRC shows of CUCM, read 2.5 minutes ago.
    clock = Clock(monkeypatch)
    asyncio.run(state.refresh())
    clock.ahead += 150
    about = login(client)
    assert client.get("/ui/").headers["location"] == f"{BASE}/about"  # PRC's own address
    page = read(about)
    assert about.status_code == 200 and page.tab == "Phone Remote Control"
    # CUCM's title bar, empty; no toolbar, no Related Links, and a Status box only with a message.
    assert (page.title, page.toolbar, page.bottom, page.related, page.status) == ("", [], [], [], [])
    parts = home(page)
    assert parts["facts"] == [
        "Phone Remote Control", "System version: 9.8.7",
        "Installation: Debian GNU/Linux 13 (trixie), Python 3.13.5, server svc1",
        "Last Successful CUCM Read: 2 minutes ago"]  # CUCM's: its last backup
    # CUCM shows the login before this one: there is none yet.
    assert parts["login"] == "User bjones has no earlier login to this server on record."
    # The first two: the same as on voice-apps' login page (its preset, share/products/voice-prc.toml).
    assert parts["notice"] == [
        "PRC shows the screen of Cisco IP phones and presses their keys, from the web.",
        "Not a Cisco product. The Cisco images come from the CUCM publisher.",
        "For information about PRC please see its Online Help."]
    assert [(a.attrs["href"], a.attrs["target"]) for a in page.root.first("main").all("a", href=True)] == [
        (f"{BASE}/help/", "HelpSystem")]
    login(client, previous_login=("2026-11-20T08:00:00+00:00", "192.0.2.7"))
    # As CUCM writes it: "User axluser last logged in to this cluster on Monday, January 5, 2026 9:10 AM CET, ..."
    again = home(show(client, "/about"))
    assert re.fullmatch(r"User bjones last logged in to this server on Friday, November 20, 2026 \d{1,2}:00 [AP]M "
                        r"\S+, from 192\.0\.2\.7 using HTTPS", again["login"])


def test_about_says_when_cucm_was_read_even_if_it_does_not_answer_now(web, monkeypatch):  # noqa: F811
    client, state, fake, _ = web
    clock = Clock(monkeypatch)
    login(client)
    asyncio.run(state.refresh())
    clock.ahead += 10 * 60
    fake.list_problems = {"phones": "HTTP 503"}
    asyncio.run(state.refresh())
    assert home(show(client, "/about"))["facts"][3] == "Last Successful CUCM Read: 10 minutes ago"


def test_about_says_when_cucm_was_not_read_yet_and_why(web):  # noqa: F811
    client, state, fake, _ = web
    login(client)
    assert home(show(client, "/about"))["facts"][3] == "Last Successful CUCM Read: none yet (the service is starting)"
    fake.list_problems = {"phones": "HTTP 503"}
    asyncio.run(state.refresh())
    assert home(show(client, "/about"))["facts"][3] == \
        "Last Successful CUCM Read: none yet (the reads fail: see Device > Phone)"
    fake.set_cucm(publisher="")
    asyncio.run(state.take_settings(asyncio.run(state.apps.settings())))
    page = show(client, "/about")
    assert home(page)["facts"][3] == "Last Successful CUCM Read: none yet (see Status)"
    assert any(kind == "warning" and "CUCM is not set up yet" in text for kind, text in page.status), page.status


def test_far_dates_never_break_a_page(web):  # noqa: F811
    client, state, fake, admin = web
    # East of UTC: 9999-12-31 23:59 UTC is past year 9999 there.
    state.shared = dataclasses.replace(state.shared, timezone="Europe/Paris")
    fake.timezone = "Europe/Paris"
    never = "9999-12-31T23:59:59+00:00"
    assert f"on {never}, from" in login(client, previous_login=(never, "192.0.2.7")).text  # shown as stored, no 500
    assert admin.when("2026-11-24T01:10:00+00:00") == "2026-11-24 02:10 CET"


def test_about_needs_a_session(web):  # noqa: F811
    client, *_ = web
    assert client.get("/ui/about").headers["location"] == LOGIN


# ----- the online help ---------------------------------------------------------------------------


def test_contents_lists_every_topic_by_menu_in_its_own_window(web):  # noqa: F811
    client, *_ = web
    assert client.get("/ui/help/").headers["location"] == LOGIN  # a session, as every page
    login(client)
    assert client.get("/ui/help").headers["location"] == f"{BASE}/help/"
    page = show(client, "/help/")
    assert page.status_code == 200 and page.tab == "Contents - PRC Administration Online Help"
    assert page.root.first("h1").text == "PRC Administration Online Help"
    assert page.menus == {} and page.root.all("script") == []  # a window of its own
    # CUCM's order: About this Guide, the overview, then one part per menu; and what to do when something is wrong.
    assert [(s.title, [t.id for t in s.topics]) for s in AdminViews.help.sections] == [
        ("About this Guide", ["about-guide"]),
        ("PRC Administration Overview", ["overview", "login", "about"]),
        ("System Menu", ["settings-pages", "remote-settings"]),
        ("Device Menu", ["phones", "remote-control"]),
        ("Troubleshooting", ["troubleshooting"])]
    every = [(f"{BASE}/help/{topic.id}", topic.title) for topic in TOPICS.values()]
    for part in (page.root.first("nav", class_="help-toc").first("ul"), page.root.first("main")):
        assert [(a.attrs["href"], a.text) for a in part.all("a")] == every


@pytest.mark.parametrize("topic", sorted(TOPICS))
def test_each_topic_has_its_page_with_the_contents_on_its_left(web, topic):  # noqa: F811
    client, *_ = web
    login(client)
    page = show(client, f"/help/{topic}")
    assert page.status_code == 200
    assert page.tab == f"{TOPICS[topic].title} - PRC Administration Online Help"
    assert [a.attrs["href"] for a in page.root.all("a", aria_current="page")] == [f"{BASE}/help/{topic}"]
    main = page.root.first("main", class_="help-topic")
    assert [h.text for h in main.all("h2")] == [TOPICS[topic].title]
    for linked in (a.attrs["href"] for a in main.all("a", href=True)):
        ours, theirs = linked.removeprefix(f"{BASE}/help/"), linked.removeprefix("https://testserver/voice-apps/help/")
        # A topic links only to topics that exist, and to those of voice-apps' help.
        assert ours in TOPICS or theirs in ("login", "administrators", "cucm-settings"), (topic, linked)


def test_every_topic_is_a_template_of_help():
    """help/<topic>.html, one per topic (English only: no folder per language), and nothing else. The one page that the
    library does not draw is a phone's."""
    assert sorted(p.name for p in HELP.iterdir()) == sorted(f"{t}.html" for t in TOPICS)
    assert sorted(p.name for p in HELP.parent.iterdir()) == ["help", "phone.html"]


def test_the_help_describes_each_field_of_the_settings(web):  # noqa: F811
    """What a field is for is written once, in the field: the page's link opens its place in the help."""
    client, *_ = web
    login(client)
    help_page = show(client, "/help/remote-settings").root
    for f in settings.FIELDS:
        row = help_page.first("tr", id=f.name)
        assert row is not None and row.text.startswith(f"{f.label}:"), f.key
    assert "Default: 3 Minimum: 2 Maximum: 60 Unit: seconds" in help_page.first("tr", id=settings.LIVE.name).text
    assert [row.attrs["id"] for row in help_page.all("tr", id=True)] == [f.name for f in settings.FIELDS]
    number = show(client, "/help/remote-control").root.all("tr", id=True)
    assert [row.attrs["id"] for row in number] == ["number"]
    link = show(client, "/settings/remote").link("Live View Refresh")
    assert link == f"{BASE}/help/remote-settings#{settings.LIVE.name}"


def test_the_topics_name_the_buttons_and_the_sentences_of_the_pages(web):  # noqa: F811
    client, *_ = web
    login(client)
    buttons = show(client, "/settings/remote").toolbar
    main = show(client, "/help/remote-settings").root.first("main")
    assert buttons == ["Save", "Set to Default", "Test Account"] and [dt.text for dt in main.all("dt")] == buttons
    trouble = " ".join(p.read_text(encoding="utf-8") for p in (HELP / "troubleshooting.html", HELP / "settings-pages.html"))
    for gone in ("Revert", "Value:", "Settings saved"):
        assert gone not in trouble, gone


def test_the_topics_send_to_voice_apps_help_for_what_is_shared(web):  # noqa: F811
    """The login, the administrators, CUCM's connection: described once, in Voice Apps' own help."""
    client, *_ = web
    login(client)
    for topic, theirs in (("login", "login"), ("settings-pages", "cucm-settings")):
        links = [a.attrs["href"] for a in show(client, f"/help/{topic}").root.first("main").all("a", href=True)]
        assert f"https://testserver/voice-apps/help/{theirs}" in links, topic


def test_the_login_topic_tells_the_common_logins_own_times(web):  # noqa: F811
    """The session's times are voice-apps' (voiceapps_client.testing answers with them), the box's the library's."""
    client, *_ = web
    login(client)
    main = show(client, "/help/login").root.first("main").text
    assert (f"after {IDLE_SECONDS // 60} minutes without a request in any application, and after "
            f"{MAX_SECONDS // 3600} hours in all") in main
    assert f"a box appears {WARNING_SECONDS // 60} minutes before the end" in main


@pytest.mark.parametrize("path", [
    "/ui/help/nope", "/ui/help/en", "/ui/help/..%2Fabout.html", "/ui/help/about.html", "/ui/help/%2E%2E",
    "/ui/help/en%2Fabout", "/ui/help/en/about", "/ui/help/en/login", "/ui/help/ABOUT",
    # templates outside help/ (a phone's page, the library's) and voice-apps' topics are never topics
    "/ui/help/help", "/ui/help/phone", "/ui/help/page", "/ui/help/administrators", "/ui/help/voiceapps%2Fpage",
    "/ui/help/..%2Fphone", "/ui/help/help%2Fabout", "/ui/help/%2E%2E%2Flogin",
])
def test_an_unknown_topic_is_404_never_a_file(web, path):  # noqa: F811
    client, *_ = web
    login(client)
    response = client.get(path)
    assert response.status_code == 404
    if "/" not in path.removeprefix("/ui/help/").replace("%2F", "/"):  # else no route at all: a plain 404
        assert [h.text for h in read(response).root.first("main").all("h2")] == ["Topic Not Found"]


# ----- “Help > This Page” on every page --------------------------------------------------------

# GET routes that are not pages with the menu bar.
NOT_PAGES = {"/ui", "/ui/", "/ui/go", "/ui/login", "/ui/session", "/ui/static/voiceapps.css", "/ui/static/voiceapps.js",
             "/ui/static/idle.js", "/ui/static/voice-prc.css", "/ui/static/remote.js", "/ui/phones/{name}/screen",
             "/ui/help", "/ui/help/", "/ui/help/{topic}"}


def test_every_page_opens_its_own_help_topic(web):  # noqa: F811
    client, _, fake, admin = web
    params = {"name": "SEP001122334455"}
    fake.add_phone("SEP001122334455", description="Lobby")
    login(client)
    seen = {}
    for route in admin.routes():
        if "GET" not in (route.methods or ()) or route.path in NOT_PAGES:
            continue
        path = re.sub(r"\{(\w+)\}", lambda m: params[m.group(1)], route.path)
        response = client.get(path)
        assert response.status_code in (200, 404), (path, response.status_code)
        topic = dict(read(response).menus["Help"])["This Page"].removeprefix(f"{BASE}/help/")
        assert topic in TOPICS, (path, topic)  # the page's own topic, not just the contents
        assert client.get(f"/ui/help/{topic}").status_code == 200, (path, topic)
        seen[route.path] = topic
    assert seen["/ui/about"] == "about" and seen["/ui/settings/remote"] == "remote-settings"
    assert seen["/ui/phones"] == "phones" and seen["/ui/phones/{name}"] in ("remote-control", "phones")
