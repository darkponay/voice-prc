"""A fresh install's whole life, from the installer's bootstrap file to an administrator pressing a phone's key.

1. deploy/install.sh writes the bootstrap file (config.example.toml, for the host); there is no database yet;
2. serve() starts while CUCM is not set up in cisco-apps: the pages open and say so, nothing is sent anywhere;
3. CUCM is set up on Cisco Apps Administration: Cisco PRC reads the phones at once, without a restart and without anyone
   typing CUCM's settings for it;
4. an administrator sets the remote control account, which CUCM's authentication service checks, then sees a phone's screen
   and presses a key, at once too;
5. "cisco-prc check" reads the same things, "cisco-prc settings" says where each setting comes from;
6. started again while cisco-apps does not run: the phones are read with the settings cisco-apps last gave.

serve() itself builds the service, with its jobs and its real clients (uvicorn.Server is replaced by one that serves the app
through a TestClient, as Apache would send it: /prc/ to /ui/, with X-Cisco-Prc-Https). Nothing reaches the network: `Lab`
answers in place of httpx's connections, for CUCM (AXL, RisPort70, the authentication service) and for the phone. No
password ever appears in a response, a log record or the command line's output."""

from __future__ import annotations

import base64
import logging
import os
import re
import stat
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs

import ciscoapps_client
import httpx
import pytest
import uvicorn
from ciscoapps_client import COOKIE
from ciscoapps_client.reading import read
from ciscoapps_client.testing import PUBLISHER, FakeCiscoApps
from starlette.testclient import TestClient

from ciscoprc import cli
from ciscoprc import server as server_module
from ciscoprc.config import PAGE_SETTINGS
from ciscoprc.store import Store
from tests.fakecucm import API_PASSWORD, API_USER, CONTROL_PASSWORD, CONTROL_USER
from tests.test_remote import SCREEN
from tests.test_risport import device, response

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy" / "install.sh"
EXAMPLE = ROOT / "config.example.toml"
HOST = "svc.example.test"  # install.sh --host svc.example.test
SITE = f"https://{HOST}"  # what the browser opens
BASE = f"{SITE}/prc"  # web.admin_base_url, as the installer writes it
SOCKET = "/run/cisco-prc/http.sock"
ORIGIN = {"Origin": SITE}
APACHE = {"X-Cisco-Prc-Https": "1", "X-Forwarded-For": "192.0.2.10"}  # what Apache's HTTPS site adds
PHONE, PHONE_IP = "SEP00AA00000001", "192.0.2.50"


def installers_bootstrap(tmp_path: Path) -> tuple[Path, Path]:
    """The bootstrap file as install.sh's bootstrap_file() writes it for HOST: its first line, then config.example.toml,
    with svc.example.net replaced by the host. Only the database's path is moved, from /var/lib/cisco-prc (the folder
    state_dir() makes, 0700) to one here. Returns the file and the database's path (not created)."""
    script = INSTALL.read_text(encoding="utf-8")
    # What this function does is what these lines of install.sh do.
    assert r'''printf '# Written by deploy/install.sh on %s for %s.\n' "$(date +%Y-%m-%d)" "$HOST"''' in script
    assert r'''sed "s/svc\.example\.net/$HOST/g" "$CODE/config.example.toml"''' in script
    assert 'install -d -m 700 -o cisco-prc -g cisco-prc "$STATE"' in script and "STATE=/var/lib/cisco-prc" in script
    text = f"# Written by deploy/install.sh on {date.today():%Y-%m-%d} for {HOST}.\n"
    text += EXAMPLE.read_text(encoding="utf-8").replace("svc.example.net", HOST)
    state = tmp_path / "var-lib-cisco-prc"
    state.mkdir()
    if os.name == "posix":
        state.chmod(0o700)
    database = state / "cisco-prc.db"
    written = 'path = "/var/lib/cisco-prc/cisco-prc.db"'
    assert text.count(written) == 1
    text = text.replace(written, f'path = "{database.as_posix()}"')
    assert f'admin_base_url = "{BASE}"' in text and f'listen_socket = "{SOCKET}"' in text
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path, database


def soap(body: str) -> httpx.Response:
    return httpx.Response(200, text=f'<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body>{body}'
                                    "</e:Body></e:Envelope>")


class Lab:
    """CUCM and one phone, on the other side of httpx's connections. `asked`: (service, user) of each request, once its
    password was found right."""

    ROWS = {
        "FROM device d": f"<row><devicename>{PHONE}</devicename><devdesc>Lobby</devdesc><modelname>Cisco 7975</modelname>"
                         "<poolname>DP-Paris</poolname></row>",
        "FROM applicationuser au": f"<row><pk>1</pk><userid>{CONTROL_USER}</userid></row>",
        "FROM applicationuserdevicemap m": f"<row><mapid>1</mapid><devicename>{PHONE}</devicename></row>",
    }

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.keys: list[str] = []

    async def __call__(self, transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        await request.aread()
        body, path, host = request.content.decode(), request.url.path, request.url.host
        if path == "/ccmcip/authenticate.jsp":  # the remote control account, as a phone asks
            form = {k: v[0] for k, v in parse_qs(body).items()}
            assert (host, form["Password"], form["devicename"]) == (PUBLISHER, CONTROL_PASSWORD, PHONE)
            self.asked.append(("authenticate", form["UserID"]))
            return httpx.Response(200, text="AUTHORIZED\n")
        user, password = base64.b64decode(request.headers["Authorization"][6:]).decode().split(":", 1)
        service = {"/axl/": "axl", "/realtimeservice2/services/RISService70": "ris"}.get(path, path)
        assert host == (PUBLISHER if service in ("axl", "ris") else PHONE_IP)
        # A phone never sees the account that reads CUCM, and CUCM's services are never sent the phones' one.
        assert (user, password) == ((API_USER, API_PASSWORD) if host == PUBLISHER else (CONTROL_USER, CONTROL_PASSWORD))
        self.asked.append((service, user))
        if service == "ris":
            return httpx.Response(200, content=response({"pub": [device(PHONE, ip=PHONE_IP)]}))
        if service == "/CGI/Screenshot":
            return httpx.Response(200, content=SCREEN, headers={"Content-Type": "image/bmp"})
        if service == "/CGI/Execute":
            self.keys.append(parse_qs(body)["XML"][0])
            return httpx.Response(200, text='<CiscoIPPhoneResponse><ResponseItem Status="0" Data="Success" URL="Key:Soft1"/>'
                                            "</CiscoIPPhoneResponse>", headers={"Content-Type": "text/xml"})
        if "getCCMVersion" in body:
            return soap("<r><return><componentVersion><version>15.0.1.12900(234)</version></componentVersion></return></r>")
        rows = next((rows for marker, rows in self.ROWS.items() if marker in body), "")
        return soap(f"<r><return>{rows}</return></r>")


@pytest.fixture
def lab(monkeypatch):
    lab = Lab()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", lambda self, request: lab(self, request))
    return lab


def served(monkeypatch, during):
    """uvicorn.Server as serve() uses it, without a socket: run() calls during(the browser), the service's jobs running."""
    class Server:
        def __init__(self, config):
            self.config = config
            self.should_exit = False

        def run(self):
            assert self.config.uds == SOCKET  # where Apache's ProxyPass sends
            with TestClient(self.config.app, base_url=SITE, headers=APACHE, follow_redirects=False) as client:
                during(client)

    monkeypatch.setattr(uvicorn, "Server", Server)


def health(client, until) -> dict:
    """/health, once `until` is true of it (the jobs run meanwhile)."""
    for _ in range(500):
        answer = client.get("/health").json()
        if until(answer):
            return answer
        time.sleep(0.01)
    raise AssertionError(answer)


def test_a_fresh_install_from_the_installers_file_to_a_key_pressed_on_a_phone(tmp_path, monkeypatch, capsys, caplog, lab):
    monkeypatch.delenv("CISCO_PRC_CONFIG", raising=False)
    caplog.set_level(logging.DEBUG)
    fake = FakeCiscoApps("cisco-prc", password=True, timezone="Europe/Paris")
    fake.set_cucm(publisher="", api_user="", password="")  # its own setup is not finished
    for module in (cli, server_module, ciscoapps_client):  # wherever serve() and the commands make their client
        if hasattr(module, "CiscoApps"):
            monkeypatch.setattr(module, "CiscoApps", lambda key, *a, **k: fake.client())
    seen = []

    def shown(client, path, **more):
        page = client.get(path, **more)
        assert page.status_code == 200, (path, page.status_code)
        seen.append(page.text)
        return read(page).root.text

    # ----- 1. the bootstrap file, and no database ----------------------------------------------
    config, database = installers_bootstrap(tmp_path)
    cfg = cli.effective_config(config)
    assert not database.exists()  # effective_config reads the file alone, creates nothing
    assert cfg.web.admin_base_url == BASE and cfg.web.listen_socket == SOCKET and cfg.database.path == database
    assert all(cfg.origins[key] == "default" for key in PAGE_SETTINGS) and cfg.notes == ()  # the file sets none

    def first_day(client):
        # ----- 2. CUCM is not set up yet ---------------------------------------------------------
        answer = health(client, lambda h: "is not set up yet" in h["CUCM"])
        assert answer["ready"] is False and answer["login (cisco-apps)"] == "answers"
        if os.name == "posix":  # it keeps passwords: Cisco PRC's own user only
            assert stat.S_IMODE(database.stat().st_mode) == 0o600
        assert client.get("/ui/").headers["location"] == f"{BASE}/about"
        assert client.get("/ui/about").headers["location"] == f"{SITE}/?app=cisco-prc"  # the host's login page
        client.cookies.set(COOKIE, fake.log_in("jdupont", "Jeanne Dupont"), domain=HOST, path="/")
        about = shown(client, "/ui/about")
        assert "Cisco Phone Remote Control" in about and "jdupont" in about
        assert "CUCM is not set up yet: set it up on Cisco Apps Administration" in shown(client, "/ui/phones")
        assert lab.asked == []

        # ----- 3. then it is ------------------------------------------------------------------------
        fake.set_cucm(publisher=PUBLISHER, api_user=API_USER, password=API_PASSWORD)
        client.get("/ui/phones")  # any page shows Cisco PRC that the settings changed (else within 30 seconds)
        answer = health(client, lambda h: h["ready"])
        assert answer["CUCM"] == "set up" and answer["phones"] == 1 and answer["phones controlled"] == 0
        page = shown(client, "/ui/phones")
        assert PHONE in page and "Registered with pub" in page and PHONE_IP in page and "Not controlled" in page
        assert {service for service, _ in lab.asked} == {"axl", "ris"}  # nothing to the phone

        # ----- 4. the remote control account, the phone's screen, a key ------------------------------
        page = read(client.get("/ui/settings/remote"))
        saved = client.post("/ui/settings/remote/save", headers=ORIGIN, data={
            **dict(page.form()[2]), "phones-control-user": CONTROL_USER, "password": CONTROL_PASSWORD,
            "password-confirm": CONTROL_PASSWORD, "action": "save"})
        assert saved.status_code == 303, read(saved).status
        assert lab.asked.count(("authenticate", CONTROL_USER)) == 1
        shown(client, "/ui/settings/remote")
        health(client, lambda h: h["phones controlled"] == 1)
        assert PHONE in shown(client, f"/ui/phones/{PHONE}")
        token = re.search(r'name="csrf" value="([^"]+)"', client.get(f"/ui/phones/{PHONE}").text).group(1)
        screen = client.get(f"/ui/phones/{PHONE}/screen", headers={"X-CSRF-Token": token})
        assert screen.status_code == 200 and lab.asked[-1] == ("/CGI/Screenshot", CONTROL_USER)
        pressed = client.post(f"/ui/phones/{PHONE}/key", data={"csrf": token, "key": "Soft1"}, headers=ORIGIN)
        assert pressed.status_code == 303 and len(lab.keys) == 1 and "Key:Soft1" in lab.keys[0]

    served(monkeypatch, first_day)
    assert cli.serve(cfg) == 0

    # ----- 5. the commands --------------------------------------------------------------------
    assert cli.main(["-c", str(config), "check"]) == 0
    out = capsys.readouterr().out
    assert f"CUCM publisher {PUBLISHER}, time zone Europe/Paris" in out and "CUCM 15.0.1.12900(234)" in out
    assert "1 desk phone(s) in CUCM, 1 controlled" in out and "1 of the 1 desk phones registered" in out
    seen.append(out)
    assert cli.main(["-c", str(config), "settings"]) == 0
    out = capsys.readouterr().out
    assert f'"{CONTROL_USER}"' in out and "by jdupont)" in out
    seen.append(out)

    # ----- 6. started again, without cisco-apps --------------------------------------------------
    fake.down = True

    def without_cisco_apps(client):
        answer = health(client, lambda h: h["phones controlled"] == 1 and h["login (cisco-apps)"] == "does not answer")
        assert answer["ready"] is False and answer["CUCM"] == "set up"  # the phones are read, the pages wait
        assert client.get("/ui/phones").status_code == 503

    served(monkeypatch, without_cisco_apps)
    before = len(lab.asked)
    assert cli.serve(cli.effective_config(config)) == 0
    assert ("axl", API_USER) in lab.asked[before:]

    store = Store(database)
    try:
        assert store.secret("remote_password") == CONTROL_PASSWORD
    finally:
        store.close()
    for text in (*seen, caplog.text):
        assert API_PASSWORD not in text and CONTROL_PASSWORD not in text
