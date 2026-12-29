import os
import sqlite3
import stat

import pytest

from voiceprc.store import MIGRATIONS, Store, StoreError


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "voice-prc.db")
    yield s
    s.close()


def test_a_new_database_has_the_tables_of_every_migration(store):
    db = store._db
    assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 2
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    # No login, no setup code: they are voice-apps'.
    assert {name: [r[1] for r in db.execute(f"PRAGMA table_info({name})")] for name in tables} == {
        "meta": ["key", "value"],
        "refusal": ["account", "count", "last_at"],
        "secret": ["name", "value", "set_at", "set_by"],
        "setting": ["key", "value", "set_at", "set_by"],
        "shared": ["id", "settings"],
    }
    assert store.data_version() == 0


def test_only_the_writes_the_service_reloads_bump_the_version(store):
    """Settings and passwords are read when needed: they never bump data_version."""
    store.set_settings({"phones.live_view_seconds": 5}, by="bjones", secrets={"remote_password": "pw"})
    store.set_secret("remote_password", "pw2")
    store.keep_shared_settings("{}")
    store.record_refusal("Voice-PRC-Remote", 1, 2e9)
    store.clear_refusals("voice-prc-remote")
    assert store.data_version() == 0
    with store._write():
        pass
    assert store.data_version() == 1


def test_reopen_keeps_data(tmp_path):
    path = tmp_path / "voice-prc.db"
    s = Store(path)
    s.set_settings({"phones.live_view_seconds": 5}, secrets={"remote_password": "pw"})
    s.close()
    s = Store(path)
    assert s.settings() == {"phones.live_view_seconds": 5} and s.secret("remote_password") == "pw"
    s.close()


def test_failed_write_changes_nothing(store):
    store.set_settings({"phones.control_user": "remote-a"})
    with pytest.raises(StoreError, match="cannot be empty"):
        store.set_settings({"phones.control_user": "remote-b", "phones.live_view_seconds": 9},
                           secrets={"remote_password": ""})
    assert store.settings() == {"phones.control_user": "remote-a"} and store.secret("remote_password") is None


def test_the_settings_and_the_password_are_read_together(store):
    assert store.settings_and_secret("remote_password") == ({}, None)
    store.set_settings({"phones.control_user": "remote-a", "phones.live_view_seconds": 9},
                       secrets={"remote_password": "pw", "another": "x"})
    assert store.settings_and_secret("remote_password") == (store.settings(), "pw")
    assert store.settings() == {"phones.control_user": "remote-a", "phones.live_view_seconds": 9}


def test_a_setting_written_by_hand_is_given_as_it_is(store):
    """A null is a setting not set; a text that is not JSON is left to config.py, and the page can replace it."""
    with store._write() as db:
        db.executemany("INSERT INTO setting (key, value, set_at, set_by) VALUES (?, ?, '', NULL)",
                       [("a.nothing", "null"), ("a.text", "not JSON"), ("a.number", "5")])
    assert store.settings() == {"a.text": "not JSON", "a.number": 5}


def test_the_shared_settings_are_one_row_replaced_each_time(store):
    assert store.shared_settings() is None
    store.keep_shared_settings('{"version": 1}')
    store.keep_shared_settings('{"version": 2}')
    assert store.shared_settings() == '{"version": 2}'


def test_the_refusals_are_kept_by_casefolded_user_id(store):
    store.record_refusal("Voice-PRC-Remote", 1, 100.0)
    store.record_refusal("voice-prc-remote", 2, 200.0)
    store.record_refusal("another", 1, 50.0)
    assert sorted(store.refusals(0)) == [("another", 1, 50.0), ("voice-prc-remote", 2, 200.0)]
    assert store.refusals(100.0) == [("voice-prc-remote", 2, 200.0)]  # older streaks are deleted
    assert store._read("SELECT COUNT(*) FROM refusal")[0][0] == 1
    store.clear_refusals("VOICE-PRC-REMOTE")
    assert store.refusals(0) == []


def test_a_database_of_version_0_1_keeps_the_remote_control_account_only(tmp_path):
    """Migration 2, on a database as PRC 0.1 left it: its login, its CUCM settings and its administrators go, with the
    password of its CUCM account; the remote control account stays, with its password and its refusals (else the update
    would allow two more, and CUCM could lock it)."""
    path = tmp_path / "voice-prc.db"
    db = sqlite3.connect(path)
    db.executescript(MIGRATIONS[0])
    db.execute("PRAGMA user_version = 1")
    at = "2026-12-01T00:00:00+00:00"
    db.executemany("INSERT INTO setting (key, value, set_at, set_by) VALUES (?, ?, ?, 'bjones')", [
        (key, value, at) for key, value in (
            ("cucm.publisher", '"cucm-pub.example.test"'), ("cucm.api_user", '"voice-prc-api"'), ("cucm.ca_pem", '"pem"'),
            ("cucm.axl_version", '"14.0"'), ("web.timezone", '"Europe/Paris"'), ("web.admin_groups", '["G"]'),
            ("web.admin_users", '["x"]'), ("web.admin_refresh_seconds", "120"),
            ("phones.control_user", '"voice-prc-remote"'), ("phones.live_view_seconds", "5"))])
    db.executemany("INSERT INTO secret (name, value, set_at, set_by) VALUES (?, ?, ?, 'bjones')",
                   [("cucm_password", "Axl-Pa55word!", at), ("remote_password", "remote", at)])
    db.executemany("INSERT INTO login_failure (userid, count, last_at) VALUES (?, ?, ?)",
                   [("remote:voice-prc-remote", 2, 2e9), ("bjones", 1, 2e9)])
    db.execute("INSERT INTO last_login (userid, at, address) VALUES ('bjones', ?, '192.0.2.7')", (at,))
    db.commit()
    db.close()
    s = Store(path)
    try:
        assert s.settings() == {"phones.control_user": "voice-prc-remote", "phones.live_view_seconds": 5}
        assert s.setting_info()["phones.control_user"] == (at, "bjones")
        assert s.secret("cucm_password") is None and s.secret("remote_password") == "remote"
        assert s.refusals(0) == [("voice-prc-remote", 2, 2e9)] and s.shared_settings() is None
        tables = {r["name"] for r in s._read("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert not tables & {"last_login", "login_failure", "setup_code"}
    finally:
        s.close()
    Store(path).close()  # once only


def test_two_stores_on_one_new_file_migrate_once(tmp_path):
    a, b = Store(tmp_path / "x.db"), Store(tmp_path / "x.db")
    a.set_settings({"phones.live_view_seconds": 5})
    assert b.settings() == {"phones.live_view_seconds": 5}
    a.close()
    b.close()


def test_concurrent_first_opens(tmp_path):
    import threading

    errors = []

    def open_and_close(path):
        try:
            Store(path).close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    for n in range(10):
        path = tmp_path / f"c{n}.db"
        threads = [threading.Thread(target=open_and_close, args=(path,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


def test_database_folder_that_cannot_be_created(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    with pytest.raises(StoreError, match="cannot create the database folder"):
        Store(blocker / "voice-prc.db")


def test_the_database_is_readable_by_voice_prc_only(tmp_path):
    path = tmp_path / "voice-prc.db"
    Store(path).close()
    os.chmod(path, 0o644)
    s = Store(path)  # opened again: made private (it holds passwords)
    try:
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        s.close()


def test_a_database_of_a_newer_version_is_refused_and_left_as_it_is(tmp_path):
    path = tmp_path / "voice-prc.db"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    db.close()
    with pytest.raises(StoreError, match="created by a newer version of PRC"):
        Store(path)
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) + 1
    finally:
        db.close()
