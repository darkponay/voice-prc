"""The phones' own web server (phone/client.py) and the keys PRC may send (phone/keys.py)."""

from __future__ import annotations

import asyncio
import base64
from urllib.parse import parse_qs

import httpx
import pytest
from defusedxml import ElementTree

from voiceprc.phone import client as phone_client
from voiceprc.phone import keys
from voiceprc.phone.client import PhoneClient, PhoneFailed, PhoneRefused, PhoneUnreachable

IP = "192.0.2.50"
OK = (b'<?xml version="1.0" encoding="utf-8"?><CiscoIPPhoneResponse>'
      b'<ResponseItem Status="0" Data="Success" URL="Key:Soft1"/></CiscoIPPhoneResponse>')


class Phone:
    """A phone's web server: what it was asked, and what it answers."""

    def __init__(self, status=200, body=OK, content_type="text/xml", error=None):
        self.status, self.body, self.content_type, self.error = status, body, content_type, error
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, content=self.body, headers={"Content-Type": self.content_type})


def run(phone, call):
    async def go():
        client = PhoneClient("voice-prc-remote", "Remote-Secret!", transport=httpx.MockTransport(phone.handler))
        try:
            return await call(client)
        finally:
            await client.aclose()

    return asyncio.run(go())


def test_a_screenshot_is_one_get_with_the_accounts_credentials():
    phone = Phone(body=b"BM....", content_type="image/bmp")
    data, kind = run(phone, lambda c: c.screenshot(IP))
    assert (data, kind) == (b"BM....", "image/bmp")
    (request,) = phone.requests
    assert request.method == "GET" and str(request.url) == f"http://{IP}/CGI/Screenshot"
    expected = "Basic " + base64.b64encode(b"voice-prc-remote:Remote-Secret!").decode()
    assert request.headers["Authorization"] == expected and request.headers["User-Agent"] == "voice-prc"
    assert "cookie" not in request.headers


def test_keys_are_one_post_of_a_cisco_ip_phone_execute():
    phone = Phone()
    results = run(phone, lambda c: c.execute(IP, ["Key:Soft1"]))
    assert [(r.uri, r.status, r.data, r.done) for r in results] == [("Key:Soft1", 0, "Success", True)]
    (request,) = phone.requests
    assert request.method == "POST" and str(request.url) == f"http://{IP}/CGI/Execute"
    form = parse_qs(request.content.decode())
    assert form == {"XML": ['<CiscoIPPhoneExecute><ExecuteItem Priority="0" URL="Key:Soft1"/></CiscoIPPhoneExecute>']}


def test_the_xml_quotes_what_it_carries_and_takes_three_items_at_most():
    xml = phone_client.execute_xml(['Dial:"1<2', "Key:Soft1"])
    assert [item.get("URL") for item in ElementTree.fromstring(xml)] == ['Dial:"1<2', "Key:Soft1"]
    assert "<2" not in xml
    with pytest.raises(ValueError):
        phone_client.execute_xml(["Key:Soft1"] * 4)
    with pytest.raises(ValueError):
        phone_client.execute_xml([])


def test_only_an_ip_address_is_ever_called():
    assert phone_client.phone_url("2001:db8::5", "/CGI/Screenshot") == "http://[2001:db8::5]/CGI/Screenshot"
    for bad in ("phone.example.net", "192.0.2.50:8080", "192.0.2.50/x", "", "http://192.0.2.50"):
        phone = Phone()
        with pytest.raises(PhoneUnreachable) as caught:
            run(phone, lambda c, bad=bad: c.screenshot(bad))
        assert not caught.value.sent and phone.requests == []


@pytest.mark.parametrize("status, error, text", [
    (401, PhoneRefused, "refused the remote control account (HTTP 401)"),
    (403, PhoneFailed, "check that Web Access is enabled on it in CUCM"),
    (404, PhoneFailed, "check that Web Access is enabled on it in CUCM"),
    (500, PhoneFailed, "HTTP 500"),
    (302, PhoneFailed, "HTTP 302"),  # never followed
])
def test_http_errors(status, error, text):
    phone = Phone(status=status, body=b"", content_type="text/html")
    with pytest.raises(error, match=text.replace("?", r"\?").replace("(", r"\(").replace(")", r"\)")):
        run(phone, lambda c: c.screenshot(IP))
    assert len(phone.requests) == 1


def test_cisco_ip_phone_errors():
    refused = Phone(body=b'<CiscoIPPhoneError Number="4"/>')
    with pytest.raises(PhoneRefused, match="error 4: authentication"):
        run(refused, lambda c: c.execute(IP, ["Key:Soft1"]))
    for number, text in (("1", "XML parsing"), ("6", "not supported"), ("9", "error 9")):
        with pytest.raises(PhoneFailed, match=text):
            run(Phone(body=f'<CiscoIPPhoneError Number="{number}"/>'.encode()), lambda c: c.execute(IP, ["Key:Info"]))
    with pytest.raises(PhoneFailed, match="not XML"):
        run(Phone(body=b"<html"), lambda c: c.execute(IP, ["Key:Info"]))
    with pytest.raises(PhoneFailed, match="without saying"):
        run(Phone(body=b"<CiscoIPPhoneResponse/>"), lambda c: c.execute(IP, ["Key:Info"]))
    with pytest.raises(PhoneFailed):  # no entity expansion (defusedxml)
        run(Phone(body=b'<!DOCTYPE x [<!ENTITY a "aaaa">]><CiscoIPPhoneResponse>&a;</CiscoIPPhoneResponse>'),
            lambda c: c.execute(IP, ["Key:Info"]))


def test_a_key_the_phone_does_not_have_is_said():
    body = b'<CiscoIPPhoneResponse><ResponseItem Status="6" Data="URI not found" URL="Key:NavBack"/></CiscoIPPhoneResponse>'
    (result,) = run(Phone(body=body), lambda c: c.execute(IP, ["Key:NavBack"]))
    assert not result.done and result.data == "URI not found"


def test_no_answer():
    refused = Phone(error=httpx.ConnectError("refused"))
    with pytest.raises(PhoneUnreachable, match="does not answer on port 80") as caught:
        run(refused, lambda c: c.screenshot(IP))
    assert not caught.value.sent
    slow = Phone(error=httpx.ReadTimeout("slow"))
    with pytest.raises(PhoneUnreachable, match="in time") as caught:
        run(slow, lambda c: c.screenshot(IP))
    assert caught.value.sent  # the credentials may have left


def test_an_answer_too_large_is_cut(monkeypatch):
    monkeypatch.setattr(phone_client, "MAX_ANSWER", 10)
    with pytest.raises(PhoneFailed, match="too large"):
        run(Phone(body=b"x" * 11), lambda c: c.screenshot(IP))


def test_the_environment_proxy_is_never_used(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.net:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example.net:3128")
    phone = Phone(body=b"BM")
    run(phone, lambda c: c.screenshot(IP))
    assert phone.requests[0].url.host == IP


# ----- the keys and numbers (phone/keys.py) ---------------------------------------------------------


def test_only_known_keys_become_uris():
    assert keys.key_uri("Soft1") == "Key:Soft1" and keys.key_uri("NavSelect") == "Key:NavSelect"
    assert keys.key_uri("KeyPadPound") == "Key:KeyPadPound" and keys.key_uri("Line16") == "Key:Line16"
    for bad in ("soft1", "Soft6", "Line17", "Key:Soft1", "", "Soft1\n", "Init:Services"):
        assert keys.key_uri(bad) is None, bad
    assert keys.key_uri("FixedFeature1") == "Key:FixedFeature1" and keys.key_uri("Hold") == "Key:Hold"
    assert len(keys.KEYS) == 5 + 6 + 12 + 7 + 5 + 5 + 16


@pytest.mark.parametrize("model, names", [
    ("Cisco 8845", ["FixedFeature1", "FixedFeature2", "FixedFeature3", "Release"]),
    ("Cisco 9971", ["FixedFeature1", "FixedFeature2", "FixedFeature3", "Release"]),
    ("Cisco 8811", ["FixedFeature1", "FixedFeature2", "FixedFeature3", "Release"]),
    ("Cisco 7841", ["Hold", "Release"]),
    ("Cisco 6941", ["Hold", "Release"]),
    ("", ["Hold", "Release"]),
])
def test_the_call_keys_follow_the_model(model, names):
    """Transfer, Conference and Hold are Key:FixedFeature1 to 3 on the 8800, 8900, 9900 and 9800
    phones (Cisco's notes); elsewhere Hold only (Transfer and Conference are softkeys)."""
    assert [k.name for k in keys.call_keys(model)] == names
    assert [k.label for k in keys.KEYPAD] == ["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#"]


@pytest.mark.parametrize("typed, uri", [
    ("1234", "Dial:1234"),
    ("+33 1 99 00 01 01", "Dial:+33199000101"),
    ("(01) 99.00-01/01", "Dial:0199000101"),
    ("*65#", "Dial:*65#"),
    ("", None), ("12a4", None), ("1+2", None), ("++1", None), ("1" * 33, None), ("Key:Soft1", None),
    ("1234\nKey:Soft1", None),
])
def test_numbers_to_dial(typed, uri):
    assert keys.dial_uri(typed) == uri


# ----- a screenshot answered with an error (phone/client.py) ------------------------------------


@pytest.mark.parametrize("status", [200, 401])
def test_a_screenshot_answered_with_error_4_is_a_refusal(status):
    """Some phones answer a refused account with HTTP 200 and a CiscoIPPhoneError, not a picture."""
    phone = Phone(status=status, body=b'<?xml version="1.0"?>\n<CiscoIPPhoneError Number="4"/>')
    with pytest.raises(PhoneRefused):
        run(phone, lambda c: c.screenshot(IP))


def test_a_screenshot_answered_with_another_error_or_text_is_a_failure():
    with pytest.raises(PhoneFailed, match="error 1|Error"):
        run(Phone(body=b'<CiscoIPPhoneError Number="1"/>'), lambda c: c.screenshot(IP))
    with pytest.raises(PhoneFailed, match="instead of a picture"):
        run(Phone(body=b"<html><body>Web Access disabled</body></html>", content_type="text/html"),
            lambda c: c.screenshot(IP))
    with pytest.raises(PhoneFailed, match="not XML"):
        run(Phone(body=b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'), lambda c: c.screenshot(IP))


def test_a_phone_that_answers_too_slowly_is_given_up(monkeypatch):
    """The whole request is bounded (a phone sending its answer a byte at a time included)."""
    monkeypatch.setattr(phone_client, "CONNECT_TIMEOUT", 0)
    monkeypatch.setattr(phone_client, "SCREENSHOT_TIMEOUT", 0.05)

    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            async def drip():
                while True:
                    await asyncio.sleep(0.01)
                    yield b"B"

            return httpx.Response(200, content=drip(), headers={"Content-Type": "image/bmp"})

    async def go():
        client = PhoneClient("voice-prc-remote", "Remote-Secret!", transport=Slow())
        try:
            return await client.screenshot(IP)
        finally:
            await client.aclose()

    with pytest.raises(PhoneUnreachable, match="in time"):
        asyncio.run(go())
