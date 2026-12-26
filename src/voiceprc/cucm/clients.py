"""PRC's access to CUCM, made from the settings that voice-apps shares: the publisher, its
certificate, and the CUCM account of the host's applications (voice-apps gives its password to those
whose product file says cucm_password).

These settings may change at any moment on Voice Apps Administration: server.State then makes new
clients and closes the old ones once unused. What must outlive them is the memory of a refused
password (Guards): new clients with the same account and password go on with the same pause.
"""

from __future__ import annotations

import hashlib
import json

from voiceapps_client import Settings

from voiceprc.cucm.axl import AxlClient
from voiceprc.cucm.risport import RisClient
from voiceprc.cucm.soap import AuthGuard


class CucmClients:
    """AXL and RisPort70 (on the publisher, which answers for the whole cluster) with the same
    account. They share one AuthGuard: once CUCM refuses the password, neither sends it again
    before the guard's pause has passed."""

    def __init__(self, settings: Settings, guard: AuthGuard) -> None:
        """Raises ssl.SSLError or ValueError when the certificate cannot be loaded."""
        self.publisher = settings.publisher
        self.user = settings.api_user
        self.version = settings.axl_version
        self.tls = settings.tls_context()
        self.guard = guard
        self.axl = AxlClient(settings.publisher, settings.api_user, settings.password, version=settings.axl_version,
                             verify=self.tls, guard=guard)
        self.ris = RisClient((settings.publisher,), settings.api_user, settings.password, verify=self.tls, guard=guard)

    async def aclose(self) -> None:
        await self.axl.aclose()
        await self.ris.aclose()


def digest(*parts: str) -> str:
    """To compare passwords without keeping a copy of them."""
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def connection(settings: Settings) -> tuple[str, ...]:
    """What the clients are made of: while it is the same, they stay (the time zone may have changed)."""
    return (settings.publisher, settings.axl_version, settings.ca_pem, settings.renewed_pem, credentials(settings))


def credentials(settings: Settings) -> str:
    return digest(settings.publisher.casefold(), settings.api_user.casefold(), settings.password)


class Guards:
    """One AuthGuard per publisher, account and password. Clients made again for another reason (a new
    certificate), or for a password that CUCM refused a while ago, do not send it before its pause has passed."""

    def __init__(self) -> None:
        self._guards: dict[str, AuthGuard] = {}

    def of(self, settings: Settings) -> AuthGuard:
        key = credentials(settings)
        self._guards = {k: guard for k, guard in self._guards.items() if k == key or guard.retry_in()}
        return self._guards.setdefault(key, AuthGuard())


# Why there are no clients.
NOT_TOLD = ("PRC does not know CUCM's settings yet: voice-apps, which has them, has not answered since PRC "
            "was installed (on the server: systemctl status voice-apps).")
NOT_SET_UP = ("CUCM is not set up yet: set it up on Voice Apps Administration (the “Navigation” menu). PRC then "
              "reads the phones at once.")
NO_ACCOUNT = ("voice-apps gives PRC no CUCM account to read the phones with: its setup is not finished (Voice Apps "
              "Administration, in the “Navigation” menu), or cucm_password is not true for PRC on the server "
              "(/etc/voice-apps.d/voice-prc.toml).")
BAD_CERTIFICATE = ("The CUCM certificate set on Voice Apps Administration cannot be loaded ({reason}): correct it there "
                   "(CUCM Settings).")


def missing(settings: Settings) -> str:
    """What lacks to talk to CUCM (one of the texts above), "" when nothing does."""
    if not settings.version:
        return NOT_TOLD
    if not settings.publisher:
        return NOT_SET_UP
    if not settings.api_user or not settings.password:
        return NO_ACCOUNT
    return ""


class CucmNotSet(Exception):
    """CUCM cannot be asked with voice-apps' settings as they are; its text says why. Nothing is wrong
    with PRC, and nothing is to be tried again before they change."""
