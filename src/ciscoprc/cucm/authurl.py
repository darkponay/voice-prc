"""Check the remote control account as the phones do: CUCM's Authentication URL.

A phone that receives a request with a user ID and password (a screenshot, a key) asks CUCM's
authentication service (Enterprise Parameters > "URL Authentication",
http(s)://<CUCM>/ccmcip/authenticate.jsp) whether that user may control it. Cisco PRC asks the
same thing before it saves the remote control account's password (System > Remote Control
Settings), but over HTTPS (port 8443, with CUCM's certificate as the other CUCM requests) and
with one of the account's Controlled Devices: the answer then covers the password AND the
association, and the account needs no role at all.

CUCM answers in plain text:
- AUTHORIZED: the password is right and the account controls the device;
- UN-AUTHORIZED: the password is wrong (counted as a failed logon of the account by CUCM's
  Credential Policy), the account is locked or expired, or it does not control the device;
- ERROR: anything else (an unknown device, say).

As cucm/logins.py: one request, never retried, from a new HTTP client without cookies; a value
CUCM cannot take is refused before anything is sent; the password goes in the POST body (never in
the URL, which CUCM's access log keeps).
"""

from __future__ import annotations

import ssl

import httpx

from ciscoprc.cucm.logins import valid_password
from ciscoprc.cucm.soap import url_host
from ciscoprc.cucm.uds import valid_userid

PATH = "/ccmcip/authenticate.jsp"
AUTHORIZED = "authorized"
UNAUTHORIZED = "unauthorized"
ERROR = "error"
INVALID = "invalid"  # not sent: the user ID or password cannot be a CUCM one
MAX_ANSWER = 4096


class AuthUrlError(Exception):
    """No clear answer. `delivered` is False only when the password certainly never reached CUCM."""

    def __init__(self, message: str, *, delivered: bool = True) -> None:
        super().__init__(message)
        self.delivered = delivered


async def check(
    publisher: str, userid: str, password: str, device: str, *, verify: ssl.SSLContext | bool = True,
    timeout: float = 8.0, transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """AUTHORIZED, UNAUTHORIZED, ERROR (what CUCM answered) or INVALID (nothing sent)."""
    if not valid_userid(userid) or not valid_password(password) or not device:
        return INVALID
    async with httpx.AsyncClient(verify=verify, timeout=timeout, transport=transport,
                                 follow_redirects=False) as http:
        try:
            answer = await http.post(f"https://{url_host(publisher)}:8443{PATH}",
                                     data={"UserID": userid, "Password": password, "devicename": device},
                                     headers={"User-Agent": "Cisco PRC"})
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:  # no connection: the password never left
            raise AuthUrlError(f"{publisher}: {exc or type(exc).__name__}", delivered=False) from None
        except httpx.HTTPError as exc:
            raise AuthUrlError(f"{publisher}: {exc}") from None
    if answer.status_code == 404:
        raise AuthUrlError(f"{publisher} has no {PATH} (HTTP 404)")
    if answer.status_code != 200:
        raise AuthUrlError(f"{publisher} answered HTTP {answer.status_code}")
    text = answer.text[:MAX_ANSWER].strip().upper()
    if text.startswith("AUTHORIZED"):
        return AUTHORIZED
    if text.startswith("UN-AUTHORIZED") or text.startswith("UNAUTHORIZED"):
        return UNAUTHORIZED
    return ERROR
