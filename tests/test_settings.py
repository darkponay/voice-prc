"""Settings set on the config page (kept in the database; config.toml holds only the bootstrap ones). (voice-apps' settings:
test_shared_settings.py.)"""

from __future__ import annotations

import pytest

from voiceprc import cli
from voiceprc import config as config_mod
from voiceprc.config import BOOTSTRAP, PAGE_SETTINGS, ConfigError
from voiceprc.store import Store, StoreError
from tests.fakecucm import EXAMPLE
from tests.test_cli import config_file


def test_the_page_settings_and_the_bootstrap_ones_do_not_overlap():
    assert not set(PAGE_SETTINGS) & set(BOOTSTRAP)
    assert set(BOOTSTRAP) == {"database.path", "web.listen_socket", "web.listen_host", "web.listen_port",
                              "web.trusted_proxies", "web.admin_base_url"}
    assert set(PAGE_SETTINGS) == {"phones.control_user", "phones.live_view_seconds"}


def test_settings_come_from_the_database_and_say_where_they_come_from(tmp_path):
    path = config_file(tmp_path)
    cfg = config_mod.load(path, {"phones.live_view_seconds": 5})
    assert cfg.phones.live_view_seconds == 5 and cfg.origins["phones.live_view_seconds"] == "database"
    assert cfg.phones.control_user == "" and cfg.origins["phones.control_user"] == "default"
    with pytest.raises(ConfigError, match="phones.live_view_seconds must be at most 60"):  # validated as at start
        config_mod.load(path, {"phones.live_view_seconds": 61})
    with pytest.raises(ConfigError, match="may not set: database.path"):  # bootstrap settings stay in the file
        config_mod.load(path, {"database.path": "/tmp/x"})


def test_the_store_keeps_settings_and_secrets_together(tmp_path):
    store = Store(tmp_path / "voice-prc.db")
    try:
        store.set_settings({"phones.control_user": "voice-prc-remote", "phones.live_view_seconds": 5}, by="bjones",
                           secrets={"remote_password": "pw"})
        assert store.settings() == {"phones.control_user": "voice-prc-remote", "phones.live_view_seconds": 5}
        assert store.secret("remote_password") == "pw" and store.setting_info()["phones.control_user"][1] == "bjones"
        store.set_settings({"phones.control_user": None})  # back to the default
        assert "phones.control_user" not in store.settings()
        with pytest.raises(StoreError):
            store.set_settings({}, secrets={"remote_password": ""})
    finally:
        store.close()


def test_the_effective_configuration_reads_the_database(tmp_path):
    path = config_file(tmp_path)
    assert cli.effective_config(path).phones.live_view_seconds == 3  # no database yet: the defaults
    store = Store(tmp_path / "voice-prc.db")
    store.set_settings({"phones.live_view_seconds": 5})
    store.close()
    cfg = cli.effective_config(path)
    assert cfg.phones.live_view_seconds == 5 and cfg.origins["phones.live_view_seconds"] == "database"


def test_the_example_configuration_still_loads():
    cfg = config_mod.load(EXAMPLE)  # the bootstrap settings only
    assert all(cfg.origins[k] == "default" for k in PAGE_SETTINGS) and cfg.notes == ()
