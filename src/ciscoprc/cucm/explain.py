"""What a request to CUCM that failed means, and what to do about it: for the pages and "cisco-prc check".

The connection is set, and tested, on Cisco Apps Administration. But only Cisco PRC reads the phones (SQL
through AXL) and RisPort70, which need roles that cisco-apps' own test does not look at: these texts name them.
"""

from __future__ import annotations

import ssl

import httpx

from ciscoprc.cucm import soap

# What Cisco PRC was doing.
CONNECTION = "connection"  # AXL, getCCMVersion
PHONES = "phones"  # AXL, SQL
REGISTRATIONS = "registrations"  # RisPort70
NO_NODE = "no RisPort70 node answered"  # risport.RisClient, after an error of the connection
WHERE = "on Cisco Apps Administration (CUCM Settings)"

REFUSED = ("CUCM refuses the account {user} or its password (HTTP 401): it is locked, or its password was changed in "
           f"CUCM. Set it {WHERE}. Until then, Cisco PRC sends it once every 35 minutes at most, so that CUCM does not "
           "lock it.")
NO_AXL_ROLE = ("CUCM accepts the account {user} and its password, but refuses AXL (HTTP 403): give the account the "
               "roles “Standard AXL API Users” and “Standard AXL API Access” (see the documentation, “CUCM setup”).")
NO_SQL_ROLE = ("CUCM accepts the account {user}, but refuses its reading of the phones ({reason}): give it “Standard "
               "AXL API Access” instead of “Standard AXL Read Only API Access” (see the documentation, “CUCM setup”).")
NO_RISPORT_ROLE = ("CUCM accepts the account {user} and its password, but refuses RisPort70 (HTTP 403): give the account "
                   "the roles “Standard CCM Admin Users” and “Standard SERVICEABILITY Read Only” (see the "
                   "documentation, “CUCM setup”).")
UNTRUSTED = ("The certificate presented by {host} is not recognized ({reason}): set CUCM's certificate, or the one of "
             f"the authority that signed it, {WHERE}.")
NAME_MISMATCH = ("The certificate of {host} is not issued for this name ({reason}): the CUCM publisher set "
                 f"{WHERE} must be the exact name of CUCM's Tomcat certificate (its FQDN), rather than an IP address or a "
                 "short name.")
EXPIRED = "The certificate presented by {host} has expired ({reason}): renew CUCM's Tomcat certificate."
UNREACHABLE = f"Cisco PRC cannot reach {{host}} on port 8443 ({{reason}}): check the CUCM publisher set {WHERE}."
NO_ANSWER = "{host} does not answer on port 8443 (timeout): check the network and the firewall."
AXL_INACTIVE = ("{host} does not answer AXL (HTTP 404): activate “Cisco AXL Web Service” on the publisher (Cisco "
                "Unified Serviceability > Tools > Service Activation).")
RISPORT_INACTIVE = ("{host} does not answer RisPort70 (HTTP 404): start “SOAP - Real-Time Service APIs” on the publisher "
                    "(Cisco Unified Serviceability > Tools > Control Center - Network Services).")
NO_RISPORT = (f"{{host}} does not answer RisPort70 on port 8443 ({{reason}}): check the network, the firewall and the CUCM "
              f"publisher set {WHERE}.")
AXL_FAULT = ("CUCM refuses the AXL request ({reason}): is the AXL version {version}, set "
             f"{WHERE}, CUCM's (15.0 for CUCM 15) or an older one?")
RATE_LIMITED = "CUCM is limiting requests right now ({reason}): Cisco PRC tries again in a moment."
UNEXPECTED = "CUCM answered in an unexpected way ({reason})."


def _verify_failure(exc: BaseException) -> str | None:
    """The certificate check's reason, when that is why the connection failed."""
    seen: BaseException | None = exc
    for _hop in range(6):
        if seen is None:
            break
        if isinstance(seen, ssl.SSLCertVerificationError):
            return str(seen.verify_message or seen.reason or seen)
        seen = seen.__cause__ or seen.__context__
    text = str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return text.split("certificate verify failed:", 1)[-1].split("(_ssl.c", 1)[0].strip(" :") or text
    return None


def explain(exc: BaseException, doing: str, *, host: str, user: str, version: str) -> str:
    """The text for `exc`, met on the CUCM `host` with the account `user` and the AXL version `version`."""
    reason = (str(exc) or type(exc).__name__)[:300]
    said = {"host": host, "user": user, "version": version, "reason": reason}
    if isinstance(exc, soap.CucmAuthError):
        return REFUSED.format(**said)
    if isinstance(exc, soap.CucmForbidden):
        return (NO_RISPORT_ROLE if doing == REGISTRATIONS else NO_AXL_ROLE).format(**said)
    verify = _verify_failure(exc)
    if verify is not None:
        said["reason"] = verify
        lowered = verify.lower()
        if "mismatch" in lowered or "not valid for" in lowered:
            return NAME_MISMATCH.format(**said)
        return (EXPIRED if "expired" in lowered else UNTRUSTED).format(**said)
    if isinstance(exc, httpx.TimeoutException):
        return NO_ANSWER.format(**said)
    if isinstance(exc, (httpx.TransportError, httpx.InvalidURL)):
        return UNREACHABLE.format(**said)
    if isinstance(exc, soap.CucmRateLimited):
        return RATE_LIMITED.format(**said)
    if isinstance(exc, soap.CucmFault) and doing != REGISTRATIONS:
        return (AXL_FAULT if doing == CONNECTION else NO_SQL_ROLE).format(**said)
    if isinstance(exc, soap.CucmError) and "HTTP 404" in reason:
        return (RISPORT_INACTIVE if doing == REGISTRATIONS else AXL_INACTIVE).format(**said)
    if isinstance(exc, soap.CucmError) and NO_NODE in reason:
        said["reason"] = reason.split(NO_NODE, 1)[1].strip(" :") or "timeout"  # a timeout has no text
        return NO_RISPORT.format(**said)
    return UNEXPECTED.format(**said)
