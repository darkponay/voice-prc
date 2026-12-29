"""What the pages and "voice-prc check" say of a request that CUCM refused or did not answer (cucm/explain.py), from what
the real client raises for CUCM's answers. voice-apps tests the connection: these texts name what only PRC needs (the
roles for its SQL) and send to the page that sets the rest."""

from __future__ import annotations

import asyncio
import ssl

import httpx
import pytest

from voiceprc.cucm import explain, soap
from voiceprc.cucm.axl import AxlClient
from voiceprc.cucm.explain import ACCOUNT, CONNECTION
from voiceprc.cucm.phones import read_account

HOST, USER, PASSWORD = "cucm-pub.example.test", "voice-apps-api", "Axl-Pa55word!"
FAULT = ('<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body><e:Fault><faultcode>e:Server</faultcode>'
         "<faultstring>{}</faultstring></e:Fault></e:Body></e:Envelope>")


def said(doing, answer):
    """The text for one read, `doing`, when CUCM answers `answer` (a response, or the error of the connection)."""
    def handler(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def go():
        transport = httpx.MockTransport(handler)
        axl = AxlClient(HOST, USER, PASSWORD, transport=transport, retry_delay=0)
        try:
            if doing == CONNECTION:
                await axl.ccm_version()
            else:
                await read_account(axl, "voice-prc-remote", HOST)
        except Exception as exc:
            return explain.explain(exc, doing, host=HOST, user=USER, version="15.0")
        finally:
            await axl.aclose()
        raise AssertionError("nothing failed")

    text = asyncio.run(go())
    assert PASSWORD not in text and "{" not in text
    return text


@pytest.mark.parametrize("doing", [CONNECTION, ACCOUNT])
def test_a_refused_password_is_corrected_on_voice_apps_administration(doing):
    text = said(doing, httpx.Response(401))
    assert f"CUCM refuses the account {USER} or its password (HTTP 401)" in text
    assert text.endswith("once every 35 minutes at most, so that CUCM does not lock it.")
    assert "on Voice Apps Administration (CUCM Settings)" in text and "once every 35 minutes at most" in text


@pytest.mark.parametrize("doing", [CONNECTION, ACCOUNT])
def test_a_missing_role_is_named(doing):
    text = said(doing, httpx.Response(403))
    assert "CUCM accepts the account voice-apps-api and its password" in text and "(HTTP 403)" in text
    assert all(f"“{role}”" in text for role in ("Standard AXL API Users", "Standard AXL API Access")), text


def test_an_account_that_axl_accepts_but_not_for_sql():
    text = said(ACCOUNT, httpx.Response(500, text=FAULT.format("User is not authorized to perform executeSQLQuery")))
    assert "refuses PRC's reading of the remote control account (" in text and "executeSQLQuery" in text
    assert "“Standard AXL API Access”" in text


def test_a_fault_of_the_connection_test_is_about_the_axl_version():
    text = said(CONNECTION, httpx.Response(500, text=FAULT.format("Unsupported version")))
    assert "Unsupported version" in text and "is the AXL version 15.0, set on Voice Apps Administration" in text


@pytest.mark.parametrize("doing", [CONNECTION, ACCOUNT])
def test_a_service_that_is_not_started_is_named(doing):
    text = said(doing, httpx.Response(404))
    assert "(HTTP 404)" in text and "“Cisco AXL Web Service”" in text


def refused_certificate(reason):
    """What httpx raises when Python refuses a server's certificate."""
    text = f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: {reason} (_ssl.c:1028)"
    cause = ssl.SSLCertVerificationError(1, text)
    cause.verify_message = reason
    error = httpx.ConnectError(str(cause))
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("reason, expected", [
    ("self-signed certificate", "is not recognized (self-signed certificate): set CUCM's certificate"),
    ("unable to get local issuer certificate", "is not recognized (unable to get local issuer certificate)"),
    ("certificate has expired", "has expired (certificate has expired): renew CUCM's Tomcat certificate"),
    ("Hostname mismatch, certificate is not valid for 'x'.", "is not issued for this name (Hostname mismatch"),
    ("IP address mismatch, certificate is not valid for '192.0.2.1'.", "is not issued for this name (IP address mismatch"),
])
def test_a_refused_certificate_says_why(reason, expected):
    text = said(ACCOUNT, refused_certificate(reason))
    assert HOST in text and expected in text
    # Without its cause (a text only), the same.
    bare = httpx.ConnectError(f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: {reason} (_ssl.c:1028)")
    assert expected in said(ACCOUNT, bare)


@pytest.mark.parametrize("doing", [CONNECTION, ACCOUNT])
def test_a_server_that_does_not_answer(doing):
    assert f"cannot reach {HOST} on port 8443 (connection refused)" in said(doing, httpx.ConnectError("connection refused"))
    for timeout in (httpx.ConnectTimeout(""), httpx.ReadTimeout("")):
        assert f"{HOST} does not answer on port 8443 (timeout)" in said(doing, timeout)


def test_cucm_limiting_requests():
    text = said(ACCOUNT, httpx.Response(503))
    assert "CUCM is limiting requests right now" in text and text.endswith("): try again in a minute.")  # PRC does not


def test_anything_else_is_shown_as_it_came_and_cut():
    text = explain.explain(soap.CucmError("x" * 5000), ACCOUNT, host=HOST, user=USER, version="15.0")
    assert text.startswith("CUCM answered in an unexpected way (xxx") and len(text) < 400
    assert "(KeyError)" in explain.explain(KeyError(), ACCOUNT, host=HOST, user=USER, version="15.0")
