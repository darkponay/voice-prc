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


def test_prc_sends_the_refused_password_once_and_says_until_when(tmp_path):
    """A real State, with CUCM refusing voice-apps' account: one request, then a pause."""
    calls = []

    def refuse(request):
        calls.append(request.url.path)
        return httpx.Response(401)

    def clients(settings, guard):
        made = CucmClients(settings, guard)
        made.axl = AxlClient(settings.publisher, settings.api_user, settings.password, guard=guard,
                             transport=httpx.MockTransport(refuse))
        return made

    state = make_state(tmp_path, cucm=clients, settings={"phones.control_user": "voice-prc-remote"})
    assert state.cucm_retry_at() is None
    for _ in range(3):
        with pytest.raises(soap.CucmAuthError):
            asyncio.run(state.ask_account())
    assert calls == ["/axl/"]
    assert 34 * 60 < state.cucm_retry_at() - time.time() <= 35 * 60
    health = state.health()
    assert health["CUCM refused voice-apps' account (minutes before PRC tries again)"] == 35
    assert "Axl-Pa55word!" not in repr(health)
    # The pause is over: nothing is said until one request tells.
    guard = state.cucm.thing.guard
    guard._refused_at -= soap.AUTH_RETRY_SECONDS
    assert state.cucm_retry_at() is None
    with pytest.raises(soap.CucmAuthError):
        asyncio.run(state.ask_account())
    assert len(calls) == 2 and state.cucm_retry_at() is not None
    state.store.close()
