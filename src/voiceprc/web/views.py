"""The administrators' pages. Apache maps the public address, https://<host>/prc/..., to /ui/... here.

    GET  /ui/, /ui, /ui/login     PRC's own address (web.admin_base_url): to About, through the host's login page
    GET  /ui/about                the page after the login (Help > About, and the header)
    GET  /ui/settings/remote, ... System > Remote Control Settings (web/settings.py)
    GET  /ui/phones, ...          Device > Phone: the phones, and each one's Remote Control page (web/phones.py)
    GET  /ui/static/voice-prc.css where a phone's screen and its keys are, which no other application has
    GET  /ui/static/remote.js     the live view of a phone's screen (its Remote Control page only)

The login is the host's, one for all its applications: voice-apps' service checks the passwords with CUCM, knows who is an
administrator and keeps the sessions; PRC asks it at every request, through voiceapps_client. Two classes of this
library do what is the same in every application. CommonPages: who may see a page (_guard), Logout, the inactivity box, the
security headers. PageKit: how a page looks and works, as CUCM's, with Related Links and the online help. The files of this
folder give the data: the only HTML is a phone's page (templates/phone.html) and the topics of the help (templates/help/).

CUCM's images, <web.admin_base_url>/static/cucm/<file>, are not served here: Apache serves them from voice-apps' folder
(deploy/apache/voice-prc-ssl.conf).

Apache adds "X-Voice-Prc-Https: 1"; requests without it are refused, so these pages are never served over plain HTTP.

Every administrator sees and controls every phone, and sets every setting. Every form posts the session's token for
PRC, and the browser's Origin must be this site (Sec-Fetch-Site, when sent, must say same-origin). The remote control
account's password is kept in the database (“Remote Control Settings”), and never shown back on a page (not even in a form
refused for another field), logged or put in a URL.
"""

from __future__ import annotations

import importlib.metadata
import platform
import socket
import time
from collections.abc import Iterable
from datetime import datetime
from importlib import resources
from typing import TYPE_CHECKING, Any

import jinja2
from voiceapps_client import texts
from voiceapps_client.onlinehelp import Help, Section, Topic
from voiceapps_client.pages import Entry, Menu, PageKit
from voiceapps_client.web import CommonPages
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

import voiceprc
from voiceprc.net import parse_ip
from voiceprc.web import settings
from voiceprc.web.phones import NUMBER, PHONES_PATH, REMOTE_SCRIPT, REMOTE_TOPIC, PhonePages
from voiceprc.web.settings import SETTINGS_PATH, SettingsPages

if TYPE_CHECKING:
    from voiceapps_client import Session

    from voiceprc.server import State

NAME = "Phone Remote Control"
# What it is, word for word as on voice-apps' login page (its preset, share/products/voice-prc.toml).
NOTICE = "PRC shows the screen of Cisco IP phones and presses their keys, from the web."
HTTPS_HEADER = "x-voice-prc-https"
SHEET = "/static/voice-prc.css"

CUCM_REFUSES = ("CUCM refuses the password of the account {user} (locked?): PRC cannot check the remote control account, "
                "and does not ask CUCM again before {time}. If the password changed in CUCM, save the new one on Voice Apps "
                "Administration (CUCM Settings): PRC then uses it at once.")


def version() -> str:
    """PRC's version, as installed (else the package's own)."""
    try:
        return importlib.metadata.version("voice-prc")
    except importlib.metadata.PackageNotFoundError:
        return voiceprc.__version__


def system() -> str:
    """The operating system PRC runs on ("Debian GNU/Linux 13 (trixie)"), for the About
    page's “Installation”, where CUCM's says what it is installed on."""
    try:
        name = platform.freedesktop_os_release().get("PRETTY_NAME")
    except OSError:
        name = None
    return name or f"{platform.system()} {platform.release()}".strip()


class AdminViews(SettingsPages, PhonePages, PageKit, CommonPages):
    # The table of contents, as CUCM's help orders it: the guide, the overview, then one part per menu with a topic per
    # page; and, last, what to do when something is wrong. Each topic is a template: templates/help/<id>.html.
    help = Help("PRC Administration Online Help", (
        Section("About this Guide", (Topic("about-guide", "About this Guide"),)),
        Section("PRC Administration Overview", (
            Topic("overview", "PRC Administration Overview"),
            Topic("login", "Login and Sessions"),
            Topic("about", "About Page"),
        )),
        Section("System Menu", (
            Topic("settings-pages", "Settings of PRC"),
            Topic("remote-settings", "Remote Control Settings"),
        )),
        Section("Device Menu", (
            Topic("phones", "Find and List Phones"),
            Topic("remote-control", "Remote Control"),
        )),
        Section("Troubleshooting", (Topic("troubleshooting", "Troubleshooting"),)),
    ))

    def __init__(self, state: State) -> None:
        self.state = state
        self._testing: set[str] = set()  # remote control accounts being tested (web/settings.py)
        # The live view's calls by their folder (/phones/: a phone's screen, key and dial).
        self.set_up_common(state.apps, state.cfg.web.admin_base_url, name=NAME, scripts=(REMOTE_SCRIPT,),
                           calls=(f"{PHONES_PATH}/",))
        sheet = resources.files("voiceprc.web").joinpath(SHEET.lstrip("/")).read_bytes()
        self.set_up_pages(jinja2.PackageLoader("voiceprc.web"), sheet=(SHEET, sheet))
        self._load_remote_js()

    def routes(self) -> list[Route]:
        return [*self.common_routes(), *self.page_routes(), Route("/ui/about", self.about),
                *self.settings_routes(), *self.phone_routes()]

    # ----- what the library asks for --------------------------------------------------------

    def _https(self, request: Request) -> bool:
        """True if Apache's HTTPS site sent the request. Only Apache (and the
        voice-prc group) can reach the Unix socket; over TCP, only trusted proxies."""
        if request.headers.get(HTTPS_HEADER) != "1":
            return False
        if self.state.cfg.web.listen_socket:
            return True
        peer = parse_ip(request.client.host) if request.client else None
        return peer is not None and peer in self.state.cfg.web.trusted_proxies

    def menus(self, session: Session) -> list[Menu]:
        """The menus. PageKit adds Help at the end."""
        return [Menu("System", [Entry(settings.TITLE, SETTINGS_PATH)]), Menu("Device", [Entry("Phone", PHONES_PATH)])]

    def targets(self) -> dict[str, str]:
        """What Related Links may open."""
        return {"settings_remote": SETTINGS_PATH, "phones": PHONES_PATH}

    def notices(self, session: Session) -> list[tuple[str, str]]:
        notice = self._cucm_notice()
        return [("warning", notice)] if notice else []

    def help_context(self, topic: str) -> dict[str, Any]:
        """The fields hold their own descriptions."""
        return {"fields": [NUMBER] if topic == REMOTE_TOPIC else settings.FIELDS}

    def page(self, template: str, session: Session | None, status: int = 200, *, messages: Iterable[tuple[str, Any]] = (),
             notices: Iterable[tuple[str, str]] | None = None, **more: Any) -> Response:
        """The kit's page. What lasts may also be why something was refused: it is then said once, as that error."""
        messages = list(messages)
        if notices is None and session is not None:
            told = [text for _, text in (*session.flash, *messages)]
            notices = [notice for notice in self.notices(session) if notice[1] not in told]
        return super().page(template, session, status, messages=messages, notices=notices, **more)

    def _cucm_notice(self) -> str | None:
        """While PRC cannot ask CUCM itself: why, and until when (voice-apps gives no way in, or CUCM refuses
        its account)."""
        if self.state.cucm is None:
            return self.state.cucm_missing
        retry_at = self.state.cucm_retry_at()
        if retry_at is None:
            return None
        return CUCM_REFUSES.format(user=self.state.shared.api_user,
                                   time=datetime.fromtimestamp(retry_at, self._zone()).strftime("%H:%M"))

    # ----- About ----------------------------------------------------------------------------

    async def about(self, request: Request) -> Response:
        """The page after login, as CUCM's showHome.do: the version, what PRC is installed
        on, when the phones it shows were read in CUCM (CUCM's: its last backup), and the administrator's previous login."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        return self.page("voiceapps/about.html", session, topic="about", short_name="PRC", about=[NOTICE], facts=[
            f"System version: {version()}",
            f"Installation: {system()}, Python {platform.python_version()}, server {socket.gethostname()}",
            f"Last Successful CUCM Read: {self._last_read()}",
        ])

    def _last_read(self) -> str:
        """What PRC shows of CUCM: the phones."""
        seconds = self.state.phones_age()
        if seconds is not None:
            return texts.age(time.time() - seconds)
        if not self.state.cucm_known:
            return "none yet (see Status)"
        if self.state.trouble.get("phones"):  # every read failed so far
            return "none yet (the reads fail: see Device > Phone)"
        return "none yet (the service is starting)"
