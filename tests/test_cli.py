"""The command line: voice-prc settings (every setting and where it comes from, never a password), voice-prc check (the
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
from voiceapps_client.testing import PUBLISHER, FakeVoiceApps

from voiceprc import cli, config
from voiceprc.config import BOOTSTRAP, PAGE_SETTINGS
from voiceprc.cucm import soap
from voiceprc.phone.client import PhoneRefused
from voiceprc.store import Store
from voiceprc.web.settings import DEFAULTS, TITLE
from tests.fakecucm import Clock, FakeClients, FakeCucm, controlling
from tests.test_remote import FakePhones

URL = "https://svc.example.test/prc"
API_PASSWORD, REMOTE_USER, REMOTE_SECRET = "Axl-Pa55word!", "voice-prc-remote", "Remote-Secret-42!"
SOCKET = "/run/voice-apps.d/voice-prc/apps.sock"
PHONE, IP = "SEP00AA00000001", "192.0.2.50"


def config_file(tmp_path, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(f"""[database]
path = "{(tmp_path / 'voice-prc.db').as_posix()}"
[web]
listen_socket = ""
admin_base_url = "{URL}"
{extra}""", encoding="utf-8")
    return path


@contextlib.contextmanager
def db(tmp_path):
    store = Store(tmp_path / "voice-prc.db")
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
        assert f"voice-prc {name}" in cli.__doc__ and parser.parse_args([name, *more]).func is func
    for gone in ("setup-code", "admins"):  # the login, the setup and the administrators are voice-apps'
        assert gone not in cli.__doc__
        with pytest.raises(SystemExit):
            parser.parse_args([gone])


# ----- voice-prc settings ------------------------------------------------------------------


def setting_lines(out):
    """voice-prc settings: {key: its line}."""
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
    assert "Origins: database = set on the config page; default = PRC's own" in out
    assert out.rstrip().endswith("the time zone: voice-apps (Navigation > Voice Apps Administration).")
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


def test_the_settings_name_the_page_that_sets_them():
    """voice-prc settings and the error texts name the page that sets each setting (web/settings.py)."""
    assert set(DEFAULTS) == set(PAGE_SETTINGS)
    assert {cli.setting_menu(key) for key in DEFAULTS} == {f"System > {TITLE}"} == set(cli.SETTING_MENUS)


# ----- voice-prc check, phones, screenshot -----------------------------------------------------


class Commands:
    """The commands' context, with stand-ins for voice-apps, CUCM and the phones; run() is one command."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.path, self.capsys = config_file(tmp_path), capsys
        self.store = Store(tmp_path / "voice-prc.db")
        self.store.set_settings({"phones.control_user": REMOTE_USER}, secrets={"remote_password": REMOTE_SECRET})
        self.fake = FakeVoiceApps("voice-prc", password=True, phones=True, timezone="Europe/Paris")
        self.fake.add_phone(PHONE, IP, app_users=(REMOTE_USER,), lines=("1001",), description="Reception",
                            model="Cisco 8845")
        self.fake.add_phone("SEP00AA00000002", lines=("1002",), description="Lab")
        self.fake.addresses["SEP00AA00000002"]["status"] = ""  # CUCM knows of no registration
        self.cucm = FakeCucm(controlling(PHONE, user=REMOTE_USER))
        self.sent = []  # to the phones

        def clients(settings, guard):
            made = FakeClients(self.cucm, settings, guard)
            made.axl.url = f"https://{settings.publisher}:8443/axl/"
            return made

        monkeypatch.setattr(cli, "CucmClients", clients)
        monkeypatch.setattr(cli, "VoiceApps", lambda key: self.fake.client())

        def phones(user, password):
            assert (user, password) == self.expected
            made = FakePhones()
            made.sent = self.sent
            made.answer = self.phone_answer
            return made

        self.phone_answer = None
        self.expected = (REMOTE_USER, REMOTE_SECRET)  # what may go to the phones
        monkeypatch.setattr(cli, "PhoneClient", phones)

    def run(self, *argv):
        status, out, err = main(self.capsys, "-c", str(self.path), *argv)
        assert API_PASSWORD not in out + err and REMOTE_SECRET not in out + err
        return status, out, err


@pytest.fixture
def commands(tmp_path, monkeypatch, capsys):
    made = Commands(tmp_path, monkeypatch, capsys)
    yield made
    made.store.close()


def test_check_tests_the_login_then_cucm_then_the_phones(commands):
    status, out, _ = commands.run("check")
    assert status == 0 and "Addresses      1 of the 2 desk phones registered\n" in out and "WARNING" not in out
    commands.fake.list_problems = {"addresses": "cucm-sub2 did not answer"}  # the others did
    status, out, _ = commands.run("check")
    assert status == 0
    assert f"Login          voice-apps answers on {SOCKET}: CUCM publisher {PUBLISHER}, time zone Europe/Paris\n" in out
    assert f"AXL            https://{PUBLISHER}:8443/axl/  OK as voice-apps-api, CUCM 15.0.1.12900(234)\n" in out
    assert (f"Account        {REMOTE_USER} (System > Remote Control Settings): an application user, 1 desk phone(s) among "
            "its Controlled Devices\n") in out
    assert "Phones         2 desk phone(s) in CUCM, 1 controlled by the remote control account, as voice-apps" in out
    assert "Addresses      1 of the 2 desk phones registered\n" in out
    assert "WARNING: where the phones are registered: cucm-sub2 did not answer" in out and "Database " in out


def test_check_fails_when_nobody_can_say_where_the_phones_are(commands, monkeypatch):
    """No screen and no key works then."""
    commands.fake.list_problems = {"addresses": "HTTP 403: the account lacks a role"}
    status, out, _ = commands.run("check")
    assert status == 1 and "Addresses " not in out
    assert "Phones         where the phones are registered: HTTP 403: the account lacks a role\n" in out
    commands.fake.list_problems = {}
    answers = ["", "", "timeout"]  # CUCM is silent: the reason comes with a later answer

    async def locate(self, names, max_age, wait=4.0):
        return answers.pop(0)

    monkeypatch.setattr(cli.CommonPhones, "locate", locate)
    monkeypatch.setattr(cli, "READ_SECONDS", 0)
    status, out, _ = commands.run("check")
    assert status == 1 and "Phones         where the phones are registered: timeout\n" in out and answers == []


def test_a_phone_that_cucm_said_nothing_of_is_not_said_to_be_down(commands, tmp_path):
    """With thousands of phones, Voice Apps has not asked about all of them yet; or a CUCM server says nothing."""
    del commands.fake.addresses[PHONE]
    status, out, _ = commands.run("check")
    assert status == 0 and "Addresses      0 of the 2 desk phones registered\n" in out
    assert "WARNING: CUCM did not say where 1 of these phones are registered: try again in a minute" in out
    status, out, _ = commands.run("phones")
    assert status == 0 and re.search(rf"{PHONE} +Cisco 8845 +not known now +controlled ", out)
    assert re.search(r"SEP00AA00000002 .*no registration known ", out) and "WARNING: CUCM did not say where 1 of" in out
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and f"error: PRC does not know where {PHONE} is registered: nothing is sent to it (" in err
    assert "not registered with CUCM" not in err and commands.sent == []


def test_a_command_says_how_old_the_phones_are_when_cucm_is_silent(commands, monkeypatch):
    clock, real, answers = Clock(monkeypatch), cli.CommonPhones.read, []
    assert "WARNING" not in commands.run("phones")[1]
    clock.ahead += 3 * 3600
    commands.fake.list_problems = dict.fromkeys(commands.fake.lists, "silent")  # the lists stay as they were

    async def read(self, max_age, wait=4.0):
        await real(self, max_age, wait)
        clock.ahead += wait
        return answers.pop(0) if answers else ""

    async def sleep(seconds):
        pass

    monkeypatch.setattr(cli.CommonPhones, "read", read)
    monkeypatch.setattr(cli, "asyncio", type("asyncio", (), {"sleep": staticmethod(sleep), "run": staticmethod(asyncio.run)}))
    answers += ["", "timeout"]
    status, out, _ = commands.run("phones")
    assert status == 0 and "2 of 2" in out and answers == []
    assert "WARNING: the phones could not be read again in CUCM: timeout" in out
    status, out, _ = commands.run("phones")  # it never says why
    assert status == 0 and re.search(r"WARNING: CUCM did not answer in time: the phones are as they were read 18\d minute", out)


def test_check_tells_what_voice_apps_and_cucm_do_each_on_its_own(commands):
    """PRC's own questions may fail while voice-apps gives the phones, and the other way round."""
    commands.cucm.axl.fail = soap.CucmFault("not now")
    status, out, _ = commands.run("check")
    assert status == 1 and "CUCM           " in out and "Phones         2 desk phone(s)" in out
    commands.cucm.axl.fail, commands.fake.gives_phones = None, False
    status, out, _ = commands.run("check")
    assert status == 1 and "Account        voice-prc-remote" in out
    assert "Phones         Voice Apps does not give PRC the phones of CUCM" in out and "cucm_phones must be true" in out


def test_check_login_sends_nothing_to_cucm(commands):
    """The installer's, several times in a row: a password that CUCM refuses must not be sent each time."""
    status, out, _ = commands.run("check", "--login")
    assert status == 0 and "Login          voice-apps answers" in out and "Database " in out
    assert "AXL" not in out and commands.cucm.axl.queries == []
    commands.fake.down = True
    status, out, _ = commands.run("check", "--login")
    assert status == 1 and f"does not answer on {SOCKET}: nobody can log in (systemctl status voice-apps)" in out


def test_check_says_which_role_the_account_of_voice_apps_lacks(commands):
    for exc, said in (
        (soap.CucmAuthError("HTTP 401"), "CUCM refuses the account voice-apps-api or its password (HTTP 401)"),
        (soap.CucmForbidden("HTTP 403"), "give the account the roles “Standard AXL API Users”"),
        (httpx.ConnectError("connection refused"), f"{PUBLISHER}"),
    ):
        commands.cucm.axl.fail = exc
        status, out, _ = commands.run("check")
        assert status == 1 and said in out and "Database " in out, said


def test_check_says_why_voice_apps_has_not_read_the_phones(commands):
    commands.fake.list_problems = {"phones": "HTTP 403: the account lacks a role"}
    status, out, _ = commands.run("check")
    assert status == 1 and "OK as voice-apps-api" in out
    assert "Phones         voice-apps has not read the phones in CUCM yet: HTTP 403: the account lacks a role" in out


def test_check_when_cucm_is_not_set_up_in_voice_apps(commands):
    commands.fake.set_cucm(publisher="")
    status, out, _ = commands.run("check")
    assert status == 1 and "CUCM publisher not set up yet" in out
    assert "CUCM           CUCM is not set up yet: set it up on Voice Apps Administration" in out
    assert commands.cucm.axl.queries == []
    commands.fake.set_cucm(publisher=PUBLISHER, password="")
    assert "cucm_password is not true for PRC on the server" in commands.run("check")[1]


def test_check_while_voice_apps_does_not_answer_uses_the_settings_it_last_gave(commands):
    commands.fake.down = True
    status, out, _ = commands.run("check")
    assert status == 1 and "does not answer" in out and "CUCM           PRC does not know CUCM's settings yet" in out
    commands.fake.down = False
    commands.store.keep_shared_settings(asyncio.run(commands.fake.client().settings()).dump())
    commands.fake.down = True
    status, out, _ = commands.run("check")
    assert status == 1  # nobody can log in
    assert "with the settings that voice-apps gave last:" in out and "OK as voice-apps-api" in out
    assert "Phones  " not in out  # voice-apps gives them: nothing more to say


def test_check_says_why_nothing_can_be_controlled(commands):
    commands.fake.set_cucm(api_user=REMOTE_USER.upper())
    status, out, _ = commands.run("check")
    assert status == 0 and "WARNING: The remote control account, voice-prc-remote, is also the CUCM account" in out
    commands.fake.set_cucm(api_user="voice-apps-api")
    commands.store.set_settings({"phones.control_user": None})
    out = commands.run("check")[1]
    assert "Account        none (System > Remote Control Settings)\n" in out and "No remote control account is set" in out


def test_phones_lists_them_with_their_registration(commands):
    status, out, _ = commands.run("phones")
    assert status == 0 and re.search(rf"{PHONE} +Cisco 8845 +Registered {IP} +controlled +1001  Reception\n", out)
    assert re.search(r"SEP00AA00000002 .*no registration known +NOT controlled +1002  Lab\n", out)
    assert f"2 of 2 desk phone(s); remote control account: {REMOTE_USER}" in out and "WARNING" not in out
    assert "1 of 2 desk phone(s)" in commands.run("phones", "lab")[1]
    assert commands.cucm.axl.queries == []  # voice-apps read all this
    commands.fake.list_problems = {"phones": "HTTP 503", "addresses": "HTTP 503"}  # what it read before stays
    status, out, _ = commands.run("phones")
    assert status == 0 and "2 of 2 desk phone(s)" in out and "WARNING: the phones could not be read again in CUCM: HTTP 503" in out
    commands.fake.gives_phones = False
    status, out, err = commands.run("phones")
    assert status == 2 and "error: Voice Apps does not give PRC the phones of CUCM" in err
    commands.fake.down = True
    status, out, err = commands.run("phones")
    assert status == 2 and "CUCM's settings yet" in err
    commands.fake.down = False
    commands.fake.set_cucm(publisher="")
    status, out, err = commands.run("phones")
    assert status == 2 and "error: CUCM is not set up yet" in err


def test_a_command_waits_for_the_first_reading_of_the_phones(commands, monkeypatch):
    """After an installation, voice-apps reads them for the first time: that may take longer than one answer."""
    real, tries = cli.CommonPhones.read, []

    async def read(self, max_age, wait=4.0):
        tries.append(max_age)
        return "" if len(tries) < 3 else await real(self, max_age, wait)

    async def sleep(seconds):
        pass

    monkeypatch.setattr(cli.CommonPhones, "read", read)
    monkeypatch.setattr(cli, "asyncio", type("asyncio", (), {"sleep": staticmethod(sleep), "run": staticmethod(asyncio.run)}))
    status, out, _ = commands.run("phones")
    assert status == 0 and len(tries) == 3 and "2 of 2" in out
    monkeypatch.setattr(cli, "FIRST_READ_SECONDS", 0)
    tries.clear()
    status, _, err = commands.run("phones")
    assert status == 2 and "has not read the phones in CUCM yet: try again in a moment" in err


def test_screenshot_saves_the_screen(commands, tmp_path):
    target = tmp_path / "screen.png"
    status, out, err = commands.run("screenshot", PHONE, str(target))
    assert status == 0, err
    assert target.read_bytes().startswith(b"\x89PNG") and commands.sent == [("screenshot", IP)]
    status, _, err = commands.run("screenshot", "SEP00AA00000002", str(target))
    assert status == 1 and "does not control SEP00AA00000002" in err and len(commands.sent) == 1
    commands.fake.register(PHONE)
    commands.fake.list_problems = {"addresses": ""}
    status, _, err = commands.run("screenshot", PHONE, str(target))
    assert status == 1 and f"error: {PHONE} is not registered with CUCM\n" in err and len(commands.sent) == 1


def test_screenshot_asks_cucm_itself_about_the_account(commands, tmp_path):
    """The lists of Voice Apps may be old, and they do not show that an account is of both kinds."""
    target, answers = str(tmp_path / "x.png"), commands.cucm.axl.answers
    answers["FROM enduser eu"] = [{"pk": "2", "userid": REMOTE_USER, "status": "1"}]
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 1 and "is both an application user and an end user" in err
    answers["FROM enduser eu"], answers["FROM applicationuserdevicemap"] = [], [{"devicename": "SEP00AA00000009"}]
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 1 and f"error: the remote control account does not control {PHONE}\n" in err
    commands.cucm.axl.fail = soap.CucmFault("not now")
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 2 and "error: " in err and commands.sent == []


def test_screenshot_sends_what_is_saved_when_cucm_has_answered(commands, tmp_path, monkeypatch):
    """CUCM may take half a minute. The old password would be refused; and the one of another account must not go to a
    phone that this one controls."""
    target, real, meanwhile = str(tmp_path / "x.png"), cli.read_account, []

    async def read_account(*args):
        said = await real(*args)
        commands.store.set_settings(*meanwhile)
        return said

    monkeypatch.setattr(cli, "read_account", read_account)
    commands.expected = (REMOTE_USER, "Renewed-1!")
    meanwhile[:] = {}, None, {"remote_password": "Renewed-1!"}
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 0 and len(commands.sent) == 1, err
    meanwhile[:] = {"phones.control_user": "another"}, None, {"remote_password": "Another-1!"}
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 1 and "error: the remote control account was changed meanwhile: nothing was sent. Try again\n" in err
    commands.store.set_settings({"phones.control_user": REMOTE_USER})
    meanwhile[:] = {"phones.control_user": None}, None, None
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 1 and "error: Remote control is not set up" in err and len(commands.sent) == 1


def test_a_command_does_not_help_cucm_to_lock_the_account_of_voice_apps(commands, tmp_path):
    target = str(tmp_path / "x.png")
    commands.cucm.axl.fail = soap.CucmAuthError("HTTP 401")
    for command in (["check"], ["screenshot", PHONE, target]):
        said = " ".join(commands.run(*command)[1:])
        assert "Each run of this command sends it once more: do not repeat it meanwhile" in said and "35 minutes" not in said
    commands.fake.list_problems = dict.fromkeys(commands.fake.lists, "HTTP 401 (voice-apps-api)")  # Voice Apps was refused too
    asked = []
    commands.cucm.axl.fail, commands.cucm.axl.sql_all = None, lambda *a, **k: asked.append(a)
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 1 and asked == [] == commands.sent
    assert "HTTP 401 (voice-apps-api). CUCM is not asked again, so that it does not lock the account\n" in err


def test_a_command_says_how_old_the_registrations_are_when_cucm_is_silent(commands, monkeypatch):
    clock, waits = Clock(monkeypatch), [0, 15]
    real = cli.CommonPhones.locate

    async def locate(self, names, max_age, wait=4.0):
        waited = waits.pop(0)
        if waited:  # Voice Apps gives what it knew, and no reason yet
            commands.fake.list_problems = {"addresses": "asking"}
        await real(self, names, max_age, wait)
        clock.ahead += waited
        return ""

    monkeypatch.setattr(cli.CommonPhones, "locate", locate)
    assert "WARNING" not in commands.run("check")[1]
    clock.ahead += 10 * 60
    status, out, _ = commands.run("check")
    assert status == 0 and "Addresses      1 of the 2 desk phones registered\n" in out
    assert "WARNING: CUCM did not answer in time: where the phones are registered is as it was 10 minute(s) ago" in out


def test_screenshot_says_what_is_wrong_with_the_phone(commands, tmp_path):
    target = str(tmp_path / "x.png")
    commands.fake.addresses[PHONE]["ips"] = []
    status, _, err = commands.run("screenshot", PHONE, target)
    assert status == 1 and f"error: {PHONE} is registered without an IP address\n" in err
    commands.fake.list_problems = {"lines": "HTTP 503"}
    status, _, err = commands.run("screenshot", "SEP00AA00000009", target)  # perhaps just added
    assert status == 1 and "error: SEP00AA00000009 is not a desk phone of CUCM" in err
    assert "WARNING: the phones could not be read again in CUCM: HTTP 503" in err and commands.sent == []


def test_screenshot_sends_nothing_after_a_refusal(commands, tmp_path):
    commands.phone_answer = PhoneRefused("HTTP 401")
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and "refused the remote control account voice-prc-remote" in err
    assert [(u, n) for u, n, _ in commands.store.refusals(0)] == [(REMOTE_USER, 1)]  # counted with the service's
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and "nothing is sent with it for" in err and len(commands.sent) == 1


def test_screenshot_never_uses_the_account_of_voice_apps(commands, tmp_path):
    commands.fake.set_cucm(api_user=REMOTE_USER)
    status, _, err = commands.run("screenshot", PHONE, str(tmp_path / "x.png"))
    assert status == 1 and "is also the CUCM account of this server's applications" in err and commands.sent == []


# ----- voice-prc serve -----------------------------------------------------


def serve(monkeypatch, caplog, path, before=lambda: None):
    """voice-prc serve, without a server: the State and the AdminViews it made."""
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
    assert state.apps.key == "voice-prc" and admin.base == URL
    assert "config.toml still has a [cucm] section: ignored" in caplog.text
    # The first start: voice-apps has not been asked yet.
    assert state.cucm is None and "PRC does not know CUCM's settings yet" in caplog.text
    assert "remote control is off: Remote control is not set up" in caplog.text


def test_serve_starts_with_the_settings_that_voice_apps_gave_last(tmp_path, monkeypatch, caplog):
    with db(tmp_path) as store:
        fake = FakeVoiceApps("voice-prc", password=True, phones=True)
        store.keep_shared_settings(asyncio.run(fake.client().settings()).dump())
        store.set_settings({"phones.control_user": REMOTE_USER}, secrets={"remote_password": REMOTE_SECRET})
    state, _ = serve(monkeypatch, caplog, config_file(tmp_path))
    assert state.cucm.thing.publisher == PUBLISHER and state.cucm.thing.user == "voice-apps-api"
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
        cli.refuse_root(owned / "voice-prc.db")
    cli.refuse_root(tmp_path / "missing" / "voice-prc.db")  # not there yet: nothing to spoil
