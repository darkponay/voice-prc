"""The phones' own web server: their screen (/CGI/Screenshot) and their keys (/CGI/Execute).

Every Cisco desk phone with "Web Access" enabled answers on port 80 (Cisco Unified IP Phone
Services Application Development Notes):
- GET /CGI/Screenshot: the screen, a BMP (most models) or a PNG (phone/image.py reads both), or
  a CiscoIPPhoneError (Number 4: authentication error) instead of a picture;
- POST /CGI/Execute, the form field XML holding a CiscoIPPhoneExecute: up to 3 ExecuteItems,
  each an Internal URI ("Key:Soft1", "Dial:1234"; phone/keys.py). The phone answers a
  CiscoIPPhoneResponse (one ResponseItem per URI, Status 0 when done) or a CiscoIPPhoneError
  (Number 4: authentication error).
Both need HTTP Basic credentials, which the phone checks with CUCM (the enterprise parameter
"URL Authentication": CUCM's authenticate.jsp): a CUCM account whose Controlled Devices include
the phone. CUCM counts a wrong password as a failed logon of that account (remote.py makes
sure that PRC alone can never lock it).

The phones speak plain HTTP only, so the account's password crosses the network in clear, as
for every push application: that account gets no role at all (docs/setup.md, "CUCM setup"). The
phone's address comes only from CUCM (cucm/common.py), never from a request, and must be an IP address.

Errors (PhoneError) say, in English, what the page and the log say:
- PhoneUnreachable: no connection, or no answer in time (the password may not have left);
- PhoneRefused: the phone refused the credentials (HTTP 401, or CiscoIPPhoneError 4);
- PhoneFailed: any other answer (Web Access disabled, a key the model lacks, a busy phone...).
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from xml.sax.saxutils import quoteattr

import httpx
from defusedxml import ElementTree as ET

from voiceprc.net import parse_ip

CONNECT_TIMEOUT = 3.0
SCREENSHOT_TIMEOUT = 12.0  # an older phone takes a few seconds to make its screenshot
EXECUTE_TIMEOUT = 6.0
MAX_ANSWER = 8 * 1024 * 1024  # a 1280x720 screen in 32 bits, with room to spare
MAX_ITEMS = 3  # CiscoIPPhoneExecute takes at most 3 ExecuteItems
USER_AGENT = "voice-prc"

# CiscoIPPhoneError's numbers (Development Notes, "CiscoIPPhoneError").
ERRORS = {
    "1": "the phone could not read the request (error 1: XML parsing)",
    "2": "the phone could not answer (error 2: framing the CiscoIPPhoneResponse)",
    "3": "the phone had an internal file error (error 3)",
    "4": "the phone refused the remote control account (error 4: authentication)",
    "6": "the phone refused the request (error 6: not supported or not allowed by this model)",
}


class PhoneError(Exception):
    """A phone did not do what was asked."""

    def __init__(self, message: str, *, sent: bool = True) -> None:
        super().__init__(message)
        self.sent = sent  # False only when the credentials certainly never left PRC


class PhoneUnreachable(PhoneError):
    """No connection to the phone, or no answer in time."""


class PhoneRefused(PhoneError):
    """The phone refused the remote control account (its user ID or its password, as CUCM told it)."""


class PhoneFailed(PhoneError):
    """The phone answered, but did not do it."""


@dataclass(frozen=True)
class ItemResult:
    uri: str
    status: int  # 0: done
    data: str = ""  # the phone's own word ("Success", "URI not found"...)

    @property
    def done(self) -> bool:
        return self.status == 0


def basic_auth(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")


def phone_url(ip: str, path: str) -> str:
    """http://<ip><path>, for an IP address only (never a name, nor anything else)."""
    parsed = parse_ip(ip)
    if parsed is None:
        raise PhoneUnreachable(f"no usable IP address for the phone ({ip!r})", sent=False)
    host = f"[{parsed}]" if parsed.version == 6 else str(parsed)
    return f"http://{host}{path}"


def execute_xml(uris: list[str]) -> str:
    """The CiscoIPPhoneExecute that sends these URIs (each one checked by phone/keys.py first)."""
    if not 1 <= len(uris) <= MAX_ITEMS:
        raise ValueError(f"1 to {MAX_ITEMS} URIs at a time")
    items = "".join(f"<ExecuteItem Priority=\"0\" URL={quoteattr(uri)}/>" for uri in uris)
    return f"<CiscoIPPhoneExecute>{items}</CiscoIPPhoneExecute>"


def _xml(content: bytes):
    try:
        return ET.fromstring(content)
    except (ET.ParseError, ValueError, LookupError):  # defusedxml's refusals (entities, DTDs) are ValueErrors
        raise PhoneFailed("the phone answered something that is not XML") from None


def _raise_if_error(root) -> str:
    """The root's tag; PhoneRefused (Number 4) or PhoneFailed for a CiscoIPPhoneError."""
    tag = root.tag.rsplit("}", 1)[-1]
    if tag == "CiscoIPPhoneError":
        number = (root.get("Number") or "").strip()
        text = ERRORS.get(number, f"the phone answered error {number or '?'}")
        if number == "4":
            raise PhoneRefused(text)
        raise PhoneFailed(text)
    return tag


def parse_execute_answer(content: bytes, uris: list[str]) -> list[ItemResult]:
    """The phone's answer to a CiscoIPPhoneExecute: one ItemResult per URI sent. PhoneRefused or
    PhoneFailed for a CiscoIPPhoneError, PhoneFailed for anything unclear."""
    root = _xml(content)
    tag = _raise_if_error(root)
    if tag != "CiscoIPPhoneResponse":
        raise PhoneFailed(f"the phone answered an unexpected {tag[:40]}")
    results = []
    for item in root:
        if item.tag.rsplit("}", 1)[-1] != "ResponseItem":
            continue
        try:
            status = int((item.get("Status") or "").strip())
        except ValueError:
            status = -1
        results.append(ItemResult((item.get("URL") or "").strip(), status, (item.get("Data") or "").strip()[:200]))
    if not results:
        raise PhoneFailed("the phone answered without saying what it did")
    return results


class PhoneClient:
    """HTTP to the phones, as the remote control account. One request per call: never resent
    (a key pressed twice is two presses, and a refused password must not be sent again)."""

    def __init__(self, user: str, password: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.user = user
        self._auth = basic_auth(user, password)
        # No cookies, no redirects, no proxy from the environment: straight to the phone.
        self._http = httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(EXECUTE_TIMEOUT, connect=CONNECT_TIMEOUT),
            headers={"User-Agent": USER_AGENT},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, url: str, *, timeout: float, **kwargs) -> tuple[int, str, bytes]:
        """One request: (HTTP status, Content-Type, the body read in full, within MAX_ANSWER), in
        `timeout` seconds at most once connected (a phone sending its answer slowly included)."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT + timeout):
                return await self._exchange(method, url, timeout=timeout, **kwargs)
        except TimeoutError:
            raise PhoneUnreachable("the phone did not answer in time") from None

    async def _exchange(self, method: str, url: str, *, timeout: float, **kwargs) -> tuple[int, str, bytes]:
        try:
            async with self._http.stream(
                method, url, headers={"Authorization": self._auth},
                timeout=httpx.Timeout(timeout, connect=CONNECT_TIMEOUT), **kwargs,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_ANSWER:
                        raise PhoneFailed("the phone's answer is too large")
                return response.status_code, response.headers.get("content-type", ""), bytes(body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise PhoneUnreachable(f"the phone does not answer on port 80 ({_reason(exc)})", sent=False) from None
        except httpx.TimeoutException:
            raise PhoneUnreachable("the phone did not answer in time") from None
        except httpx.HTTPError as exc:
            raise PhoneUnreachable(f"the connection to the phone failed ({_reason(exc)})") from None

    async def screenshot(self, ip: str) -> tuple[bytes, str]:
        """The phone's screen as it sent it, and its Content-Type. A CiscoIPPhoneError instead of a
        picture raises (Number 4: PhoneRefused, as an HTTP 401)."""
        status, kind, body = await self._send("GET", phone_url(ip, "/CGI/Screenshot"), timeout=SCREENSHOT_TIMEOUT)
        _check_status(status, "screenshots", body)
        if body.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"<":
            _raise_if_error(_xml(body))
            raise PhoneFailed("the phone answered text (XML or HTML) instead of a picture")
        return body, kind

    async def execute(self, ip: str, uris: list[str]) -> list[ItemResult]:
        """Send these URIs (keys, a number to dial) and return what the phone did with each."""
        form = {"XML": execute_xml(uris)}
        status, _kind, body = await self._send("POST", phone_url(ip, "/CGI/Execute"), timeout=EXECUTE_TIMEOUT,
                                               data=form)
        _check_status(status, "remote keys", body)
        return parse_execute_answer(body, uris)


def _check_status(status: int, what: str, body: bytes = b"") -> None:
    if status != 200 and body.lstrip()[:1] == b"<":
        try:
            _raise_if_error(_xml(body))  # an error the phone named (Number 4: a refusal, whatever the status)
        except PhoneFailed:
            pass
    if status == 401:
        raise PhoneRefused("the phone refused the remote control account (HTTP 401)")
    if status in (403, 404):
        raise PhoneFailed(f"the phone refuses {what} (HTTP {status}): check that Web Access is enabled on it in CUCM")
    if status != 200:
        raise PhoneFailed(f"the phone answered HTTP {status} ({what})")


def _reason(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__)[:200]
