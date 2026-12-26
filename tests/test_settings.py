"""Settings set on the config page (kept in the database; config.toml holds only the bootstrap ones), and the service's
jobs: a refused password, CUCM not set up, a failure that lasts. (voice-apps' settings: test_shared_settings.py.)"""

from __future__ import annotations

import asyncio
import logging

import pytest

from voiceprc import cli
from voiceprc import config as config_mod
from voiceprc.config import BOOTSTRAP, PAGE_SETTINGS, ConfigError
from voiceprc.cucm import soap
from voiceprc.cucm.clients import CucmNotSet
from voiceprc.server import LOG_REPEAT_SECONDS
from voiceprc.store import Store, StoreError
from tests.fakecucm import EXAMPLE, make_state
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


# ----- the jobs: a refused password, CUCM not set up, a failure that lasts -----


@pytest.fixture
def state(tmp_path):
    state = make_state(tmp_path)
    yield state
    state.store.close()


def run_job(state, outcomes, *, seconds=0.01, during=None):
    """Run job "phones" through State._every: each run raises the next of `outcomes` (None: it works), then the loop is
    ended. After a refused password or a CUCM that is not set up, the wait is ended as a change of settings does.
    `during(state, i)` looks at the state before run i. Returns the waits asked for between the runs."""
    waits = []

    async def go():
        runs = []
        done = asyncio.Event()

        async def job():
            i = len(runs)
            runs.append(i)
            if during is not None:
                during(state, i)
            if i == len(outcomes):
                done.set()
                await asyncio.sleep(60)
            if outcomes[i] is not None:
                raise outcomes[i]

        once = state._once

        async def shorter(*args):
            waits.append(await once(*args))
            return 0.001  # do not wait for real

        state._once = shorter
        loop = asyncio.create_task(state._every("phones", seconds, job))
        await asyncio.wait_for(done.wait(), 10)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(go())
    return waits


def messages(caplog, level=None):
    return [r.getMessage() for r in caplog.records if r.name == "voiceprc.server" and (level is None or r.levelno == level)]


def test_a_job_waits_while_cucm_is_not_set_up_and_says_so_once_per_reason(state, caplog):
    seen = {}

    def during(state, i):
        seen[i] = dict(state.jobs.get("phones", {}))

    caplog.set_level(logging.INFO, logger="voiceprc.server")
    waits = run_job(state, [CucmNotSet("CUCM is not set up yet"), CucmNotSet("CUCM is not set up yet"),
                            CucmNotSet("no CUCM account"), None], during=during)
    assert waits[:3] == [None, None, None]  # until the settings change: nothing to try again before
    assert seen[1] == {"waiting": True, "reason": "CUCM is not set up yet"}  # not a failure, nor a refused password
    assert seen[3]["reason"] == "no CUCM account"
    assert messages(caplog, logging.WARNING) == ["phones refresh waiting: CUCM is not set up yet",
                                                 "phones refresh waiting: no CUCM account"]
    assert messages(caplog, logging.INFO) == ["phones refresh works again"]
    assert "waiting" not in seen[4] and "ok_at" in seen[4]


def test_a_failing_job_is_logged_when_it_fails_when_the_failure_changes_and_then_hourly(state, caplog):
    def during(state, i):
        if i == 5:  # an hour has passed since the last line about it
            key, at = state._failing["phones"]
            state._failing["phones"] = (key, at - LOG_REPEAT_SECONDS - 1)

    caplog.set_level(logging.INFO, logger="voiceprc.server")
    outcomes = [soap.CucmRateLimited(f"throttled, retry in {n}.{n} s") for n in range(3)]  # texts that change
    outcomes += [ValueError("bad answer"), ValueError("bad answer again"), ValueError("bad answer still")]
    assert run_job(state, outcomes, during=during, seconds=300) == [30] * 6  # sooner than every 5 minutes
    assert messages(caplog, logging.WARNING) == [
        "phones refresh failed: throttled, retry in 0.0 s",  # the first failure
        "phones refresh failed: bad answer",  # another failure
        "phones refresh still failing (6 times): bad answer still",  # an hour later
    ]


def test_a_job_counts_its_failures_and_forgets_them_once_it_works(state):
    seen = {}

    def during(state, i):
        seen[i] = dict(state.jobs.get("phones", {}))

    run_job(state, [ValueError("a"), ValueError("b"), None, ValueError("c")], during=during)
    assert seen[1]["failures"] == 1 and seen[2]["failures"] == 2 and seen[2]["error"] == "b"
    assert "failures" not in seen[3] and "error" not in seen[3] and "ok_at" in seen[3]
    assert seen[4]["failures"] == 1 and seen[4]["ok_at"] == seen[3]["ok_at"]  # when it last worked is still said


def test_a_refused_password_pauses_the_job_until_the_guards_next_try(state, caplog):
    seen = {}

    def during(state, i):
        seen[i] = (dict(state.jobs.get("phones", {})), state.health())

    waits = run_job(state, [soap.CucmAuthError("refused", retry_in=0.0), soap.CucmAuthError("refused", retry_in=1500.0),
                            soap.CucmAuthError("refused")], during=during)
    assert waits == [1.0, 1500.0, soap.AUTH_RETRY_SECONDS]
    info, health = seen[1]
    assert info["paused"] is True and "failures" not in info
    assert health["paused (CUCM refused the password, retried every 35 minutes)"] == ["phones"]
    assert health["ready"] is False
    assert len(messages(caplog, logging.ERROR)) == 1  # once, not at each try
