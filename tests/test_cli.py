"""The command line: cisco-prc settings (every setting and where it comes from, never a password), cisco-prc check (the
common login, CUCM and the database), phones, screenshot, and the service's start."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import re
from pathlib import Path

import httpx
import pytest
import uvicorn
from ciscoapps_client.testing import PUBLISHER, FakeCiscoApps

from ciscoprc import cli, config
from ciscoprc.config import BOOTSTRAP, PAGE_SETTINGS
from ciscoprc.cucm import soap
from ciscoprc.cucm.risport import Registration, Selection
from ciscoprc.phone.client import PhoneRefused
from ciscoprc.store import Store
from ciscoprc.web.settings import PAGES
from tests.fakecucm import Axl, FakeClients, FakeCucm
from tests.test_phones import row
from tests.test_remote import FakePhones

URL = "https://svc.example.test/prc"
API_PASSWORD, REMOTE_USER, REMOTE_SECRET = "Axl-Pa55word!", "cisco-prc-remote", "Remote-Secret-42!"
SOCKET = "/run/cisco-apps.d/cisco-prc/apps.sock"
PHONE, IP = "SEP00AA00000001", "192.0.2.50"


def config_file(tmp_path, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(f"""[database]
path = "{(tmp_path / 'cisco-prc.db').as_posix()}"
[web]
listen_socket = ""
admin_base_url = "{URL}"
{extra}""", encoding="utf-8")
    return path


@contextlib.contextmanager
def db(tmp_path):
    store = Store(tmp_path / "cisco-prc.db")
    try:
        yield store
    finally:
        store.close()


def main(capsys, *argv):
    status = cli.main(list(argv))
    out, err = capsys.readouterr()
    return status, out, err


def test_main_reports_config_errors(tmp_path, capsys):
    bad = tmp_path / "c.toml"
    bad.write_text('[web]\nadmin_base_url = "http://svc.example.net/prc"\n', encoding="utf-8")
    assert cli.main(["-c", str(bad), "check"]) == 2
    assert "web.admin_base_url must be an https:// address" in capsys.readouterr().err


def test_the_commands_are_the_ones_the_help_lists():
    parser = cli._parser()
    for name, func, more in (("settings", cli.cmd_settings, []), ("check", cli.cmd_check, []),
                             ("phones", cli.cmd_phones, []), ("serve", None, []),
                             ("screenshot", cli.cmd_screenshot, [PHONE, "x.png"])):
        assert f"cisco-prc {name}" in cli.__doc__ and parser.parse_args([name, *more]).func is func
    for gone in ("setup-code", "admins"):  # the login, the setup and the administrators are cisco-apps'
        assert gone not in cli.__doc__
        with pytest.raises(SystemExit):
            parser.parse_args([gone])


# ----- cisco-prc settings ------------------------------------------------------------------


def setting_lines(out):
    """cisco-prc settings: {key: its line}."""
    found = {}
    for line in out.splitlines():
        match = re.match(r"  ([a-z_]+\.[a-z_]+) ", line)
        if match:
            assert match.group(1) not in found, f"{match.group(1)} listed twice"
            found[match.group(1)] = line
    return found


def test_settings_lists_every_setting_with_its_value_and_origin(tmp_path, capsys):
    path = config_file(tmp_path, extra="[phones]\nlive_view_seconds = 9\n")  # ignored: a page setting
    with db(tmp_path) as store:
        store.set_settings({"phones.live_view_seconds": 5}, by="axluser")
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    lines = setting_lines(out)
    assert set(lines) == set(PAGE_SETTINGS) | set(BOOTSTRAP)
    assert re.search(r"\b5\s+database \(set on the config page \d{4}-\d\d-\d\dT[^ ]+ by axluser\)$",
                     lines["phones.live_view_seconds"])  # never the file's 9
    assert re.search(r'""\s+default$', lines["phones.control_user"]) and f'"{URL}"' in lines["web.admin_base_url"]
    # The bootstrap ones first, then the config page's by menu entry.
    assert out.index("  database.path") < out.index("\nSystem > Remote Control Settings\n") < out.index("  phones.")
    assert re.search(r"\n  Remote control account password\s+not set\n", out)
    assert "WARNING: config.toml still sets phones.live_view_seconds: ignored, it is set on the config page only" in out
    assert "Origins: database = set on the config page; default = Cisco PRC's own" in out
    assert out.rstrip().endswith("the time zone: cisco-apps (Navigation > Cisco Apps Administration).")
    with db(tmp_path) as store:
        store.set_settings({"phones.live_view_seconds": 6})  # no one named
    assert re.search(r"\b6\s+database \(set on the config page [^ ]+\)$",
                     setting_lines(main(capsys, "-c", str(path), "settings")[1])["phones.live_view_seconds"])


def test_settings_never_prints_a_password(tmp_path, capsys, caplog):
    path = config_file(tmp_path)
    with db(tmp_path) as store:
        store.set_secret("remote_password", REMOTE_SECRET, by="axluser")
        store.keep_shared_settings(f'{{"version": 3, "publisher": "p", "password": "{API_PASSWORD}"}}')
    with caplog.at_level(logging.DEBUG):
        status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0
    assert re.search(r"Remote control account password\s+set on the config page [^ ]+ by axluser\n", out)
    assert REMOTE_SECRET not in out + err + caplog.text and API_PASSWORD not in out + err + caplog.text


def test_settings_values_never_reach_the_terminal_as_control_characters(tmp_path):
    cfg = config.load(config_file(tmp_path))
    odd = dataclasses.replace(cfg, phones=dataclasses.replace(cfg.phones, control_user="x\x1b]0;title\x07\x9b2J"))
    text = cli.setting_text(odd, "phones.control_user")
    assert not any(c in text for c in "\x1b\x07\x9b") and "\\u001b" in text and "\\x9b" in text


def test_the_settings_are_grouped_as_the_config_pages_group_them():
    """cisco-prc settings and the error texts name the page that sets each setting, as the config page has them
    (web/settings.py)."""
    for page in PAGES.values():
        for key in page.keys:
            assert cli.setting_menu(key) == f"System > {page.title}", key
    assert {cli.setting_menu(k) for k in PAGE_SETTINGS} == set(cli.SETTING_MENUS)


# ----- cisco-prc check, phones, screenshot -----------------------------------------------------


class Commands:
    """The commands' context, with stand-ins for cisco-apps, CUCM and the phones; run() is one command."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.path, self.capsys = config_file(tmp_path), capsys
        self.store = Store(tmp_path / "cisco-prc.db")
        self.store.set_settings({"phones.control_user": REMOTE_USER}, secrets={"remote_password": REMOTE_SECRET})
        self.fake = FakeCiscoApps("cisco-prc", password=True, timezone="Europe/Paris")
        self.cucm = FakeCucm(Axl(
            rows=[row(PHONE, 1, "1001", desc="Reception"), row("SEP00AA00000002", 1, "1002", desc="Lab")],
            apps=[{"pk": "1", "userid": REMOTE_USER}], app_devices=[{"devicename": PHONE}]))
        self.sent = []  # to the phones

        def clients(settings, guard):
            made = FakeClients(self.cucm, settings, guard)
            made.axl.url = f"https://{settings.publisher}:8443/axl/"
            made.ris.nodes = (settings.publisher,)
            return made

        monkeypatch.setattr(cli, "CucmClients", clients)
        monkeypatch.setattr(cli, "CiscoApps", lambda key: self.fake.client())

        def phones(user, password):
            assert (user, password) == (REMOTE_USER, REMOTE_SECRET)
            made = FakePhones()
            made.sent = self.sent
            made.answer = self.phone_answer
            return made

        self.phone_answer = None
        monkeypatch.setattr(cli, "PhoneClient", phones)

    def registered(self, *names, problems=()):
        self.cucm.ris.answers = [Selection({n: Registration(n, "Registered", (IP,), "cucm-sub1", 1) for n in names},
                                           problems=list(problems))]

    def run(self, *argv):
        status, out, err = main(self.capsys, "-c", str(self.path), *argv)
        assert API_PASSWORD not in out + err and REMOTE_SECRET not in out + err
        return status, out, err


@pytest.fixture
def commands(tmp_path, monkeypatch, capsys):
    made = Commands(tmp_path, monkeypatch, capsys)
    yield made
    made.store.close()


def test_check_tests_the_login_then_cucm_as_cisco_prc_reads_it(commands):
    commands.registered(PHONE, problems=["cucm-sub2 did not answer"])
    status, out, _ = commands.run("check")
    assert status == 0
    assert f"Login          cisco-apps answers on {SOCKET}: CUCM publisher {PUBLISHER}, time zone Europe/Paris\n" in out
    assert f"AXL            https://{PUBLISHER}:8443/axl/  OK as cisco-apps-api, CUCM 15.0.1.12900(234)\n" in out
    assert (f"Phones         2 desk phone(s) in CUCM, 1 controlled by the remote control account {REMOTE_USER} (System > "
            "Remote Control Settings)\n") in out
    assert f"RisPort70      {PUBLISHER}  OK: 1 of the 2 desk phones registered\n" in out
    assert "WARNING: cucm-sub2 did not answer" in out and "Database " in out


def test_check_login_sends_nothing_to_cucm(commands):
    """The installer's, several times in a row: a password that CUCM refuses must not be sent each time."""
    status, out, _ = commands.run("check", "--login")
    assert status == 0 and "Login          cisco-apps answers" in out and "Database " in out
    assert "AXL" not in out and commands.cucm.axl.queries == []
    commands.fake.down = True
    status, out, _ = commands.run("check", "--login")
    assert status == 1 and f"does not answer on {SOCKET}: nobody can log in (systemctl status cisco-apps)" in out


def test_check_says_which_role_the_account_of_cisco_apps_lacks(commands):
    for exc, said in (
        (soap.CucmAuthError("HTTP 401"), "CUCM refuses the account cisco-apps-api or its password (HTTP 401)"),
        (soap.CucmForbidden("HTTP 403"), "give the account the roles “Standard AXL API Users”"),
        (httpx.ConnectError("connection refused"), f"{PUBLISHER}"),
    ):
        commands.cucm.axl.fail = exc
        status, out, _ = commands.run("check")
        assert status == 1 and said in out and "Database " in out, said
    commands.cucm.axl.fail = None
    commands.cucm.ris.answers = [soap.CucmForbidden("HTTP 403")]
    status, out, _ = commands.run("check")
    assert status == 1 and "OK as cisco-apps-api" in out and "“Standard SERVICEABILITY Read Only”" in out


def test_check_when_cucm_is_not_set_up_in_cisco_apps(commands):
    commands.fake.set_cucm(publisher="")
    status, out, _ = commands.run("check")
    assert status == 1 and "CUCM publisher not set up yet" in out
    assert "CUCM           CUCM is not set up yet: set it up on Cisco Apps Administration" in out
    assert commands.cucm.axl.queries == []
    commands.fake.set_cucm(publisher=PUBLISHER, password="")
    assert "cucm_password is not true for Cisco PRC on the server" in commands.run("check")[1]


def test_check_while_cisco_apps_does_not_answer_uses_the_settings_it_last_gave(commands):
    commands.fake.down = True
    status, out, _ = commands.run("check")
    assert status == 1 and "does not answer" in out and "CUCM           Cisco PRC does not know CUCM's settings yet" in out
    commands.fake.down = False
    commands.store.keep_shared_settings(asyncio.run(commands.fake.client().settings()).dump())
    commands.fake.down = True
    status, out, _ = commands.run("check")
    assert status == 1  # nobody can log in
    assert "with the settings that cisco-apps gave last:" in out and "OK as cisco-apps-api" in out


def test_check_says_why_nothing_can_be_controlled(commands):
    commands.fake.set_cucm(api_user=REMOTE_USER.upper())
    status, out, _ = commands.run("check")
    assert status == 0 and "WARNING: The remote control account, cisco-prc-remote, is also the CUCM account" in out
    commands.fake.set_cucm(api_user="cisco-apps-api")
    commands.store.set_settings({"phones.control_user": None})
    assert "controlled by the remote control account (none)" in commands.run("check")[1]


def test_phones_lists_them_with_their_registration(commands):
    commands.registered(PHONE)
    status, out, _ = commands.run("phones")
    assert status == 0 and re.search(rf"{PHONE} +Cisco 8845 +Registered {IP} +controlled +1001  Reception\n", out)
    assert re.search(r"SEP00AA00000002 .*not known to RisPort70 +NOT controlled +1002  Lab\n", out)
    assert f"2 of 2 desk phone(s); remote control account: {REMOTE_USER}" in out
    assert "1 of 2 desk phone(s)" in commands.run("phones", "lab")[1]
    commands.cucm.axl.fail = soap.CucmAuthError("HTTP 401")
    status, out, err = commands.run("phones")
    assert status == 2 and "error: CUCM refuses the account cisco-apps-api" in err
    commands.fake.set_cucm(publisher="")
    status, out, err = commands.run("phones")
    assert status == 2 and "error: CUCM is not set up yet" in err


def test_screenshot_saves_the_screen(commands, tmp_path):
    target = tmp_path / "screen.png"
    commands.registered(PHONE)
    status, out, err = commands.run("screenshot", PHONE, str(target))
    assert status == 0, err
    assert target.read_bytes().startswith(b"\x89PNG") and commands.sent == [("screenshot", IP)]
    status, _, err = commands.run("screenshot", "SEP00AA00000002", str(target))
    assert status == 1 and "does not control SEP00AA00000002" in err and len(commands.sent) == 1


def test_screenshot_sends_nothing_after_a_refusal(commands, tmp_path):
    commands.phone_answer = PhoneRefused("HTTP 401")
    commands.registered(PHONE)
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and "refused the remote control account cisco-prc-remote" in err
    assert [(u, n) for u, n, _ in commands.store.refusals(0)] == [(REMOTE_USER, 1)]  # counted with the service's
    commands.registered(PHONE)
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and "nothing is sent with it for" in err and len(commands.sent) == 1


def test_screenshot_never_uses_the_account_of_cisco_apps(commands, tmp_path):
    commands.fake.set_cucm(api_user=REMOTE_USER)
    commands.registered(PHONE)
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and "is also the CUCM account of this server's applications" in err and commands.sent == []


# ----- cisco-prc serve -----------------------------------------------------


def serve(monkeypatch, caplog, path, before=lambda: None):
    """cisco-prc serve, without a server: the State and the AdminViews it made."""
    built = {}

    class Server:
        def __init__(self, uvicorn_config):
            pass

        def run(self):
            pass

    def create_app(state, *, admin=None):
        built["state"], built["admin"] = state, admin
        return object()

    monkeypatch.setattr(cli, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    try:
        with caplog.at_level(logging.INFO):
            assert cli.serve(cli.effective_config(path)) == 0
    finally:
        asyncio.run(built["state"].aclose())
    return built["state"], built["admin"]


def test_serve_builds_the_pages_and_says_what_the_file_still_sets(tmp_path, monkeypatch, caplog):
    path = config_file(tmp_path, extra='[cucm]\npublisher = "old-pub.example.test"\n')  # an earlier version's
    state, admin = serve(monkeypatch, caplog, path)
    assert state.apps.key == "cisco-prc" and admin.base == URL
    assert "config.toml still has a [cucm] section: ignored" in caplog.text
    # The first start: cisco-apps has not been asked yet.
    assert state.cucm is None and "Cisco PRC does not know CUCM's settings yet" in caplog.text
    assert "remote control is off: Remote control is not set up" in caplog.text


def test_serve_starts_with_the_settings_that_cisco_apps_gave_last(tmp_path, monkeypatch, caplog):
    with db(tmp_path) as store:
        fake = FakeCiscoApps("cisco-prc", password=True)
        store.keep_shared_settings(asyncio.run(fake.client().settings()).dump())
        store.set_settings({"phones.control_user": REMOTE_USER}, secrets={"remote_password": REMOTE_SECRET})
    state, _ = serve(monkeypatch, caplog, config_file(tmp_path))
    assert state.cucm.thing.publisher == PUBLISHER and state.cucm.thing.user == "cisco-apps-api"
    assert state.remote.user == REMOTE_USER and "does not know" not in caplog.text and "is off" not in caplog.text
    assert API_PASSWORD not in caplog.text and REMOTE_SECRET not in caplog.text


def test_refuse_root_only_for_a_database_of_another_user(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    owned = tmp_path / "db"
    owned.mkdir()

    class Stat:
        st_uid = 1001

    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **k: Stat() if self == owned else real_stat(self, *a, **k))
    with pytest.raises(config.ConfigError, match="not as root"):
        cli.refuse_root(owned / "cisco-prc.db")
    cli.refuse_root(tmp_path / "missing" / "cisco-prc.db")  # not there yet: nothing to spoil
