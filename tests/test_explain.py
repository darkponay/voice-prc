"""What the pages and "cisco-prc check" say of a request that CUCM refused or did not answer (cucm/explain.py), from what
the real clients raise for CUCM's answers. cisco-apps tests the connection: these texts name what only Cisco PRC needs (the
roles for its SQL and for RisPort70) and send to the page that sets the rest."""

from __future__ import annotations

import asyncio
import ssl

import httpx
import pytest

from ciscoprc.cucm import explain, soap
from ciscoprc.cucm.axl import AxlClient
from ciscoprc.cucm.explain import CONNECTION, PHONES, REGISTRATIONS
from ciscoprc.cucm.phones import PHONES_SQL
from ciscoprc.cucm.risport import RisClient

HOST, USER, PASSWORD = "cucm-pub.example.test", "cisco-apps-api", "Axl-Pa55word!"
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
        ris = RisClient((HOST,), USER, PASSWORD, transport=transport)
        try:
            if doing == CONNECTION:
                await axl.ccm_version()
            elif doing == PHONES:
                await axl.sql_all(PHONES_SQL)
            else:
                await ris.select(["SEP00AA00000001"])
        except Exception as exc:
            return explain.explain(exc, doing, host=HOST, user=USER, version="15.0")
        finally:
            await axl.aclose()
            await ris.aclose()
        raise AssertionError("nothing failed")

    text = asyncio.run(go())
    assert PASSWORD not in text and "{" not in text
    return text


@pytest.mark.parametrize("doing", [CONNECTION, PHONES, REGISTRATIONS])
def test_a_refused_password_is_corrected_on_cisco_apps_administration(doing):
    text = said(doing, httpx.Response(401))
    assert f"CUCM refuses the account {USER} or its password (HTTP 401)" in text
    assert "on Cisco Apps Administration (CUCM Settings)" in text and "once every 35 minutes at most" in text


@pytest.mark.parametrize("doing, roles", [
    (CONNECTION, ["Standard AXL API Users", "Standard AXL API Access"]),
    (PHONES, ["Standard AXL API Users", "Standard AXL API Access"]),
    (REGISTRATIONS, ["Standard CCM Admin Users", "Standard SERVICEABILITY Read Only"]),
])
def test_a_missing_role_is_named(doing, roles):
    text = said(doing, httpx.Response(403))
    assert "CUCM accepts the account cisco-apps-api and its password" in text and "(HTTP 403)" in text
    assert all(f"“{role}”" in text for role in roles), text


def test_an_account_that_axl_accepts_but_not_for_sql():
    text = said(PHONES, httpx.Response(500, text=FAULT.format("User is not authorized to perform executeSQLQuery")))
    assert "refuses its reading of the phones (" in text and "executeSQLQuery" in text
    assert "“Standard AXL API Access”" in text


def test_a_fault_of_the_connection_test_is_about_the_axl_version():
    text = said(CONNECTION, httpx.Response(500, text=FAULT.format("Unsupported version")))
    assert "Unsupported version" in text and "is the AXL version 15.0, set on Cisco Apps Administration" in text


@pytest.mark.parametrize("doing, service", [
    (CONNECTION, "Cisco AXL Web Service"), (PHONES, "Cisco AXL Web Service"),
    (REGISTRATIONS, "SOAP - Real-Time Service APIs"),
])
def test_a_service_that_is_not_started_is_named(doing, service):
    text = said(doing, httpx.Response(404))
    assert "(HTTP 404)" in text and f"“{service}”" in text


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
    for doing in (PHONES, REGISTRATIONS):
        text = said(doing, refused_certificate(reason))
        assert HOST in text and expected in text
    # Without its cause (a text only), the same.
    bare = httpx.ConnectError(f"[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: {reason} (_ssl.c:1028)")
    assert expected in said(PHONES, bare)


@pytest.mark.parametrize("doing", [CONNECTION, PHONES])
def test_a_server_that_does_not_answer(doing):
    assert f"cannot reach {HOST} on port 8443 (connection refused)" in said(doing, httpx.ConnectError("connection refused"))
    for timeout in (httpx.ConnectTimeout(""), httpx.ReadTimeout("")):
        assert f"{HOST} does not answer on port 8443 (timeout)" in said(doing, timeout)


def test_risport_that_does_not_answer():
    text = said(REGISTRATIONS, httpx.ConnectError("connection refused"))
    assert text.startswith(f"{HOST} does not answer RisPort70 on port 8443 (connection refused): check the network")
    assert "RisPort70 on port 8443 (timeout)" in said(REGISTRATIONS, httpx.ReadTimeout(""))


@pytest.mark.parametrize("doing", [PHONES, REGISTRATIONS])
def test_cucm_limiting_requests(doing):
    assert "CUCM is limiting requests right now" in said(doing, httpx.Response(503))


def test_anything_else_is_shown_as_it_came_and_cut():
    text = explain.explain(soap.CucmError("x" * 5000), PHONES, host=HOST, user=USER, version="15.0")
    assert text.startswith("CUCM answered in an unexpected way (xxx") and len(text) < 400
    assert "(KeyError)" in explain.explain(KeyError(), PHONES, host=HOST, user=USER, version="15.0")
