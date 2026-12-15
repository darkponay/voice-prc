"""RisPort70 client: where each phone is registered and from which IP.

RisPort70 is rate-limited cluster-wide (Enterprise Parameter "Allowed Device
Queries Per Minute", 15 by default, shared with every other RisPort user), so the
service asks for all phones in one request, once a minute, and keeps the answer in
memory (server.py, the "registrations" job): Cisco PRC uses 1 of the 15 (one more
per 2000 phones). selectCmDeviceExt does not accept wildcards: we send explicit
device names, at most 2000 per request (the CUCM 15 maximum).

A query can succeed only in part (a node that does not answer, a failed batch).
The result says so, so that the cache keeps its older data for the missing phones.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import httpx

from ciscoprc.cucm import soap

RIS_NS = "http://schemas.cisco.com/ast/soap"
MAX_BATCH = 2000

# A PartiallyRegistered phone (some lines failed, e.g. more DNs than buttons) still works.
_STATUS_RANK = {"Registered": 2, "PartiallyRegistered": 1}
# Per-node answers that do not mean "this node failed".
_NODE_OK = ("Ok", "NotFound")


@dataclass(frozen=True)
class Registration:
    name: str
    status: str  # Registered, PartiallyRegistered, UnRegistered, Rejected, Unknown
    ips: tuple[str, ...]
    node: str | None
    timestamp: int
    model: str | None = None
    login_user: str | None = None

    @property
    def registered(self) -> bool:
        return self.status in _STATUS_RANK


@dataclass
class Selection:
    devices: dict[str, Registration] = field(default_factory=dict)  # key: device name in upper case
    complete: bool = True
    problems: list[str] = field(default_factory=list)


class RisClient:
    def __init__(
        self,
        nodes: Iterable[str],
        user: str,
        password: str,
        *,
        verify: ssl.SSLContext | bool = True,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        batch_size: int = MAX_BATCH,
        guard: soap.AuthGuard | None = None,
    ) -> None:
        self._guard = guard or soap.AuthGuard()
        self.nodes = tuple(nodes)
        if not self.nodes:
            raise ValueError("at least one RisPort70 node is needed")
        if not 1 <= batch_size <= MAX_BATCH:
            raise ValueError(f"batch_size must be between 1 and {MAX_BATCH}")
        self.batch_size = batch_size
        self._http = httpx.AsyncClient(
            auth=httpx.BasicAuth(user, password),
            verify=verify,
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> RisClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def select(self, names: Iterable[str]) -> Selection:
        """Registration state of the given phones, one request per batch.

        Phones CUCM does not know about are absent from the result. Raises only
        if nothing at all could be read.
        """
        unique: dict[str, str] = {}
        for name in names:
            unique.setdefault(name.upper(), name)  # keep CUCM's spelling, drop case duplicates
        wanted = [unique[k] for k in sorted(unique)]

        result = Selection()
        succeeded = 0
        for start in range(0, len(wanted), self.batch_size):
            batch = wanted[start : start + self.batch_size]
            try:
                body = await self._post_any_node(_request(batch, self.batch_size))
            except (soap.CucmAuthError, soap.CucmForbidden):
                raise
            except soap.CucmRateLimited as exc:
                if succeeded == 0:
                    raise
                result.complete = False
                result.problems.append(f"rate limited, remaining batches skipped: {exc}")
                break
            except (httpx.TransportError, soap.CucmError) as exc:
                result.complete = False
                result.problems.append(f"batch of {len(batch)} phones failed: {exc}")
                continue
            succeeded += 1
            registrations, failed_nodes, total_found = parse_response(body)
            if failed_nodes:
                result.complete = False
                result.problems.append("node(s) did not answer: " + ", ".join(failed_nodes))
            returned = {r.name.upper() for r in registrations}
            full_and_missing = len(registrations) >= self.batch_size and any(n.upper() not in returned for n in batch)
            if full_and_missing or (total_found or 0) > len(registrations):
                result.complete = False
                result.problems.append(
                    f"answer may be cut short ({len(registrations)} entries returned, {total_found} found)"
                )
            for reg in registrations:
                key = reg.name.upper()
                result.devices[key] = _better(result.devices.get(key), reg)
        if wanted and succeeded == 0:
            raise soap.CucmError("; ".join(result.problems))
        return result

    async def _post_any_node(self, body: bytes) -> Element:
        """Try each node in order, moving on only when a node is unreachable or
        broken. Credential errors, rate limits and SOAP faults are not retried:
        another node would give the same answer and it would cost another query."""
        last_error: Exception | None = None
        for node in self.nodes:
            url = f"https://{soap.url_host(node)}:8443/realtimeservice2/services/RISService70"
            try:
                return await self._guard.post(self._http, url, "selectCmDeviceExt", body)
            except (soap.CucmAuthError, soap.CucmForbidden, soap.CucmRateLimited, soap.CucmFault):
                raise
            except (httpx.TransportError, soap.CucmError) as exc:
                last_error = exc
        raise soap.CucmError(f"no RisPort70 node answered: {last_error}")


def _request(names: list[str], max_devices: int) -> bytes:
    items = "".join(f"<soap:item><soap:Item>{escape(n)}</soap:Item></soap:item>" for n in names)
    body = (
        "<soap:selectCmDeviceExt>"
        "<soap:StateInfo></soap:StateInfo>"
        "<soap:CmSelectionCriteria>"
        f"<soap:MaxReturnedDevices>{max_devices}</soap:MaxReturnedDevices>"
        "<soap:DeviceClass>Phone</soap:DeviceClass>"
        "<soap:Model>255</soap:Model>"
        "<soap:Status>Any</soap:Status>"
        "<soap:NodeName></soap:NodeName>"
        "<soap:SelectBy>Name</soap:SelectBy>"
        f"<soap:SelectItems>{items}</soap:SelectItems>"
        "<soap:Protocol>Any</soap:Protocol>"
        "<soap:DownloadStatus>Any</soap:DownloadStatus>"
        "</soap:CmSelectionCriteria>"
        "</soap:selectCmDeviceExt>"
    )
    return soap.envelope(body, {"soap": RIS_NS})


def parse_response(body: Element) -> tuple[list[Registration], list[str], int | None]:
    """Every CmDevice entry of a selectCmDeviceExt response, the nodes that
    failed, and TotalDevicesFound."""
    total = soap.find(body, "TotalDevicesFound")
    total_found = _int(total.text) if total is not None and total.text else None
    cm_nodes = soap.find(body, "CmNodes")
    if cm_nodes is None:
        return [], [], total_found
    found: list[Registration] = []
    failed: list[str] = []
    for node in soap.children(cm_nodes, "item"):
        node_name = soap.child_text(node, "Name")
        code = soap.child_text(node, "ReturnCode") or "Ok"
        if code not in _NODE_OK:
            failed.append(f"{node_name or '?'} ({code})")
        devices = soap.child(node, "CmDevices")
        if devices is None:
            continue
        for dev in soap.children(devices, "item"):
            name = soap.child_text(dev, "Name")
            if not name:
                continue
            found.append(
                Registration(
                    name=name,
                    status=soap.child_text(dev, "Status") or "Unknown",
                    ips=_ips(soap.child(dev, "IPAddress")),
                    node=node_name,
                    timestamp=_int(soap.child_text(dev, "TimeStamp")),
                    model=soap.child_text(dev, "Model"),
                    login_user=soap.child_text(dev, "LoginUserId"),
                )
            )
    return found, failed, total_found


def _ips(el: Element | None) -> tuple[str, ...]:
    """IPAddress is a list of items (RisPort70); very old formats put the IP as text."""
    if el is None:
        return ()
    ips = [soap.child_text(item, "IP") for item in soap.children(el, "item")]
    ips = [ip for ip in ips if ip]
    if not ips and el.text and el.text.strip():
        ips = [el.text.strip()]
    return tuple(ips)


def _int(value: str | None) -> int:
    try:
        return int(value) if value else 0
    except ValueError:
        return 0


def _better(current: Registration | None, new: Registration) -> Registration:
    """If a phone is listed twice, prefer Registered, then PartiallyRegistered, then the most recent."""
    if current is None:
        return new
    return max(current, new, key=lambda r: (_STATUS_RANK.get(r.status, 0), r.timestamp))
