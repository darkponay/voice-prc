"""A password that CUCM refuses is never sent again at once: each refused attempt
counts toward the account's lockout (the account may also be an admin's login)."""

import asyncio
import time

import httpx
import pytest

from voiceprc.cucm import soap
from voiceprc.cucm.axl import AxlClient
from voiceprc.cucm.clients import CucmClients
from voiceprc.secrets import SecretRefused
from tests.fakecucm import make_state


def cucm_pair(handler):
    """Two AXL clients of the same API user, sharing one AuthGuard."""
    guard = soap.AuthGuard()
    transport = httpx.MockTransport(handler)
    axl = AxlClient("cucm.test", "u", "p", transport=transport, retry_delay=0, guard=guard)
    other = AxlClient("cucm.test", "u", "p", transport=transport, retry_delay=0, guard=guard)
    return axl, other


def test_cucm_refusal_stops_every_client_of_the_guard():
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(401)

    async def go():
        axl, other = cucm_pair(handler)
        try:
            with pytest.raises(soap.CucmAuthError):
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await other.ccm_version()
        finally:
            await axl.aclose()
            await other.aclose()

    asyncio.run(go())
    assert calls == ["/axl/"]  # one refused request in all


def test_requests_running_together_send_one_refused_password():
    calls = []

    async def handler(request: httpx.Request):
        calls.append(request.url.path)
        await asyncio.sleep(0.1)  # all requests are started before the first answer
        return httpx.Response(401)

    async def go():
        axl, other = cucm_pair(handler)
        try:
            results = await asyncio.gather(
                axl.sql("SELECT 1 FROM device"),
                other.sql("SELECT 1 FROM device"),
                other.ccm_version(),
                return_exceptions=True,
            )
        finally:
            await axl.aclose()
            await other.aclose()
        return results

    results = asyncio.run(go())
    assert all(isinstance(r, soap.CucmAuthError) for r in results)
    assert len(calls) == 1


def test_missing_role_is_not_a_refused_password():
    calls = []

    def handler(request: httpx.Request):
        calls.append(1)
        return httpx.Response(403)

    async def go():
        axl, other = cucm_pair(handler)
        try:
            for _ in range(2):
                with pytest.raises(soap.CucmForbidden) as info:
                    await axl.sql("SELECT 1 FROM device")
                assert not isinstance(info.value, SecretRefused)
        finally:
            await axl.aclose()
            await other.aclose()

    asyncio.run(go())
    assert len(calls) == 2  # retried: the password was accepted


def test_a_job_pauses_on_a_refused_password_and_health_says_so(tmp_path):
    """The job of a real State, with CUCM refusing the password: one request, then a pause."""
    calls = []

    def refuse(request):
        calls.append(request.url.path)
        return httpx.Response(401)

    def clients(settings, guard):
        made = CucmClients(settings, guard)
        made.axl = AxlClient(settings.publisher, settings.api_user, settings.password, guard=guard,
                             transport=httpx.MockTransport(refuse))
        return made

    state = make_state(tmp_path, cucm=clients)

    async def go():
        job = asyncio.create_task(state._every("phones", 0.01, state.load_phones))
        await asyncio.sleep(0.3)
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)

    asyncio.run(go())
    assert calls == ["/axl/"]
    info = state.jobs["phones"]
    assert info["paused"] is True and "CUCM refuses the account voice-apps-api or its password" in info["text"]
    health = state.health()
    assert health["ready"] is False
    assert health["paused (CUCM refused the password, retried every 35 minutes)"] == ["phones"]
    assert "Axl-Pa55word!" not in repr(health) + repr(state.jobs)
    assert 34 * 60 < state.cucm_retry_at() - time.time() <= 35 * 60
    state.store.close()
