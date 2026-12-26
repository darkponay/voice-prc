from pathlib import Path

import pytest

from voiceprc import config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


def test_example_config_loads():
    """The example is the bootstrap file only: every other setting has its default until it is
    set on the config page."""
    cfg = config.load(EXAMPLE)
    assert cfg.notes == ()
    assert set(cfg.origins.values()) == {"default"}
    assert cfg.phones.control_user == "" and cfg.phones.live_view_seconds == 3
    assert cfg.web.admin_base_url == "https://svc.example.net/prc"
    assert cfg.web.listen_socket == "/run/voice-prc/http.sock" and cfg.web.listen_port == 8087
    assert str(cfg.database.path).replace("\\", "/") == "/var/lib/voice-prc/voice-prc.db"


def _load(tmp_path, text="", settings=None):
    """The bootstrap file `text`, with the config page's `settings` (the database's)."""
    path = tmp_path / "c.toml"
    path.write_text(text, encoding="utf-8")
    return config.load(path, settings or {})


def test_bad_values(tmp_path):
    def load(settings=None, text=""):
        return _load(tmp_path, text, settings)

    with pytest.raises(config.ConfigError, match="unknown setting.*listen_prt"):
        load(text='[web]\nlisten_prt = 1\n')  # typo must not fall back to the default
    with pytest.raises(config.ConfigError, match="unknown section.*stalwart"):
        load(text='[stalwart]\nurl = "x"\n')
    with pytest.raises(config.ConfigError, match=r"unknown setting\(s\) in \[phones\]: language"):
        load(text='[phones]\nlanguage = "fr"\n')
    with pytest.raises(config.ConfigError, match="the config page may not set: database.path"):
        load({"database.path": "/tmp/x.db"})
    with pytest.raises(config.ConfigError, match="not found"):
        config.load(tmp_path / "missing.toml")
    bad = tmp_path / "latin1.toml"
    bad.write_bytes(b'[database]\npath = "/tmp/x.db"\n' + "# caf\xe9\n".encode("latin-1"))
    with pytest.raises(config.ConfigError, match="not UTF-8"):
        config.load(bad)


def test_trusted_proxies_are_normalized(tmp_path):
    cfg = _load(tmp_path, '[web]\ntrusted_proxies = ["::ffff:127.0.0.1", "fe80::1%eth0"]\n')
    assert {str(ip) for ip in cfg.web.trusted_proxies} == {"127.0.0.1", "fe80::1"}
    with pytest.raises(config.ConfigError, match="not an IP address"):
        _load(tmp_path, '[web]\ntrusted_proxies = ["apache"]\n')


def test_the_config_pages_address_is_checked(tmp_path):
    def load(url):
        return _load(tmp_path, f'[web]\nadmin_base_url = "{url}"\n').web.admin_base_url

    assert load("https://svc.example.net/prc/") == "https://svc.example.net/prc"
    assert load("https://[fd00::10]:8443/prc") == "https://[fd00::10]:8443/prc"
    for bad in ("http://svc.example.net/prc", "https://user@svc.example.net/prc", "https://svc.example.net/prc?x=1",
                "https://svc_1.example.net/prc", "https://svc.example.net:99999/prc", "svc.example.net"):
        with pytest.raises(config.ConfigError, match="must be an https:// address"):
            load(bad)
    with pytest.raises(config.ConfigError, match="punycode"):
        load("https://été.example.net/prc")


def test_ipv6_publisher_url_is_bracketed():
    from voiceprc.cucm.axl import AxlClient

    assert AxlClient("fd00::10", "u", "p").url == "https://[fd00::10]:8443/axl/"


def test_web_checks(tmp_path):
    cfg = _load(tmp_path, '[web]\nlisten_socket = "/run/voice-prc/http.sock"\n')
    assert cfg.web.listen_socket == "/run/voice-prc/http.sock"
    with pytest.raises(config.ConfigError, match="absolute path"):
        _load(tmp_path, '[web]\nlisten_socket = "http.sock"\n')


def test_what_voice_apps_sets_now_is_ignored_in_the_file_and_said(tmp_path):
    """The settings of version 0.1 that every application shares now: the file does not stop the service."""
    cfg = _load(tmp_path, """[cucm]
publisher = "bad:8443"
anything = 1

[web]
admin_base_url = "https://svc.example.net/prc"
timezone = "Mars/Olympus"
admin_users = ["bjones"]
""")
    assert cfg.web.admin_base_url == "https://svc.example.net/prc"
    where = "set on Voice Apps Administration, for every application of this server"
    assert len(cfg.notes) == 3 and all(where in note and "Remove it from config.toml." in note for note in cfg.notes)
    assert any("[cucm] section: ignored" in note for note in cfg.notes)
    assert any("web.timezone = " in note for note in cfg.notes) and any("web.admin_users = " in note for note in cfg.notes)
    for text in ("[ad]\n", "[general]\n", "[[stalwart]]\n", "[adx]\n"):
        with pytest.raises(config.ConfigError, match="unknown section"):
            _load(tmp_path, text)
    with pytest.raises(config.ConfigError, match="may not set: cucm.publisher"):  # nor from the database
        _load(tmp_path, settings={"cucm.publisher": "x"})


# A bootstrap file as the installer writes it on a real host (every page setting is in its database).
INSTALLED = """[database]
path = "/var/lib/voice-prc/voice-prc.db"

[web]
listen_socket = "/run/voice-prc/http.sock"
listen_host = "127.0.0.1"
listen_port = 8087
trusted_proxies = ["127.0.0.1", "::1"]
admin_base_url = "https://svc.example.net/prc"
"""

# A file that also sets page settings (written by hand).
PAGES = """[phones]
control_user = "old-remote"
live_view_seconds = 12

[web]
admin_base_url = "https://svc.example.net/prc"
"""


def test_the_installers_bootstrap_file_loads_with_no_note(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(INSTALLED, encoding="utf-8")
    cfg = config.load(path)
    assert cfg.notes == () and set(cfg.origins.values()) == {"default"}
    assert cfg.web.listen_socket == "/run/voice-prc/http.sock"
    assert cfg.web.admin_base_url == "https://svc.example.net/prc"
    assert str(cfg.database.path).replace("\\", "/") == "/var/lib/voice-prc/voice-prc.db"
    settings = {"phones.control_user": "voice-prc-remote", "phones.live_view_seconds": 5}
    cfg = config.load(path, settings)
    assert cfg.notes == () and cfg.phones.control_user == "voice-prc-remote"
    assert {k for k, v in cfg.origins.items() if v == "database"} == set(settings)


def test_page_settings_in_the_file_are_ignored_and_reported(tmp_path):
    """A page setting written in the file does not stop the service: it is ignored (the
    database's value, else the default, is used) and named in a note. A misspelled key is
    still refused."""
    path = tmp_path / "config.toml"
    path.write_text(PAGES, encoding="utf-8")
    cfg = config.load(path)
    assert cfg.phones.control_user == "" and cfg.phones.live_view_seconds == 3
    assert set(cfg.origins.values()) == {"default"}
    assert cfg.web.admin_base_url == "https://svc.example.net/prc"  # a bootstrap setting: read
    assert cfg.notes == (
        "config.toml still sets phones.control_user, phones.live_view_seconds: ignored, they are set on the config page "
        "only (System > Remote Control Settings). Remove them from config.toml (set them there first if they are not set "
        "yet).",)

    # The database's values are used, the file's never.
    cfg = config.load(path, {"phones.control_user": "voice-prc-remote"})
    assert cfg.phones.control_user == "voice-prc-remote" and cfg.phones.live_view_seconds == 3 and len(cfg.notes) == 1
    assert cfg.origins["phones.control_user"] == "database" and cfg.origins["phones.live_view_seconds"] == "default"

    # Ignored values are not checked either; one page setting alone gets its own wording.
    path.write_text("[phones]\nlive_view_seconds = 999\n", encoding="utf-8")
    assert config.load(path).notes == (
        "config.toml still sets phones.live_view_seconds: ignored, it is set on the config page only (System > Remote "
        "Control Settings). Remove it from config.toml (set it there first if it is not set yet).",)

    # A misspelled or unknown key is still refused.
    for typo in (PAGES.replace("control_user =", "control_users ="), PAGES.replace("live_view_seconds =", "live_view =")):
        path.write_text(typo, encoding="utf-8")
        with pytest.raises(config.ConfigError, match="unknown setting"):
            config.load(path)


def test_the_remote_control_settings(tmp_path):
    """phones.control_user: a CUCM user ID (empty: remote control off); phones.live_view_seconds: 2 to 60. (That it is
    not voice-apps' own CUCM account: tests/test_shared_settings.py, voice-apps may change its account at any time.)"""
    off = _load(tmp_path)
    assert off.phones.control_user == "" and off.phones.live_view_seconds == 3
    on = _load(tmp_path, settings={"phones.control_user": "voice-prc-remote", "phones.live_view_seconds": 5})
    assert on.phones.control_user == "voice-prc-remote" and on.phones.live_view_seconds == 5
    assert on.origins["phones.control_user"] == "database"
    assert config.setting_menu("phones.control_user") == config.REMOTE_MENU == "System > Remote Control Settings"
    for bad, match in (("svc:remote", "no “:”"), ('re"mote', "phones.control_user")):
        with pytest.raises(config.ConfigError, match=match):
            _load(tmp_path, settings={"phones.control_user": bad})
    for seconds in (1, 61):
        with pytest.raises(config.ConfigError, match="live_view_seconds"):
            _load(tmp_path, settings={"phones.live_view_seconds": seconds})
