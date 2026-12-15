import asyncio
import re

import httpx
import pytest

from ciscoprc.cucm import soap
from ciscoprc.cucm.risport import RisClient


def device(name, status="Registered", ip="198.51.100.234", ts=1794900000):
    ip_xml = f"<IPAddress><item><IP>{ip}</IP><IPAddrType>ipv4</IPAddrType></item></IPAddress>" if ip else "<IPAddress/>"
    return (
        f"<item><Name>{name}</Name><DirNumber>7115-Registered</DirNumber><DeviceClass>Phone</DeviceClass>"
        f"<Model>36670</Model><Status>{status}</Status><TimeStamp>{ts}</TimeStamp>{ip_xml}"
        "<LinesStatus><item><DirectoryNumber>7115</DirectoryNumber><Status>Registered</Status></item></LinesStatus>"
        "<LoginUserId></LoginUserId></item>"
    )


def response(nodes, codes=None):
    """nodes: {node name: [device xml, ...]}; codes: {node name: ReturnCode}"""
    codes = codes or {}
    total = sum(len(devs) for devs in nodes.values())
    node_xml = "".join(
        f"<item><ReturnCode>{codes.get(n, 'Ok')}</ReturnCode><Name>{n}</Name><NoChange>false</NoChange>"
        f"<CmDevices>{''.join(devs)}</CmDevices></item>"
        for n, devs in nodes.items()
    )
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        '<ns1:selectCmDeviceResponse xmlns:ns1="http://schemas.cisco.com/ast/soap"><selectCmDeviceReturn>'
        f"<SelectCmDeviceResult><TotalDevicesFound>{total}</TotalDevicesFound><CmNodes>{node_xml}</CmNodes>"
        "</SelectCmDeviceResult><StateInfo>x</StateInfo></selectCmDeviceReturn></ns1:selectCmDeviceResponse>"
        "</soapenv:Body></soapenv:Envelope>"
    ).encode()


def names_in(request):
    return re.findall(r"<soap:Item>([^<]+)</soap:Item>", request.content.decode())


def run(client_kwargs, handler, names):
    async def go():
        async with RisClient(transport=httpx.MockTransport(handler), **client_kwargs) as ris:
            return await ris.select(names)

    return asyncio.run(go())


BASE = {"nodes": ["pub.test"], "user": "u", "password": "p"}


def test_request_and_parse():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["action"] = request.headers["SOAPAction"]
        seen["names"] = names_in(request)
        seen["max"] = re.search(r"<soap:MaxReturnedDevices>(\d+)<", request.content.decode()).group(1)
        return httpx.Response(200, content=response({"pub": [device("SEP00AA00000001")]}))

    sel = run(BASE, handler, ["SEP00AA00000001", "sep00aa00000001", "SEPFFFFFFFFFFFF"])
    assert seen["url"] == "https://pub.test:8443/realtimeservice2/services/RISService70"
    assert seen["action"] == "selectCmDeviceExt"
    assert seen["names"] == ["SEP00AA00000001", "SEPFFFFFFFFFFFF"]  # case duplicates dropped
    assert seen["max"] == "2000"
    reg = sel.devices["SEP00AA00000001"]
    assert reg.registered and reg.ips == ("198.51.100.234",) and reg.node == "pub"
    assert "SEPFFFFFFFFFFFF" not in sel.devices  # unknown phones are absent
    assert sel.complete and sel.problems == []


def test_mixed_case_names_are_keyed_in_upper_case():
    def handler(request):
        return httpx.Response(200, content=response({"pub": [device("CSFjdoe")]}))

    sel = run(BASE, handler, ["CSFjdoe"])
    assert list(sel.devices) == ["CSFJDOE"] and sel.devices["CSFJDOE"].name == "CSFjdoe"


def test_registered_entry_wins_over_stale_one():
    def handler(request):
        return httpx.Response(
            200,
            content=response(
                {
                    "sub1": [device("SEPA", status="UnRegistered", ip="10.0.0.1", ts=2000)],
                    "pub": [device("SEPA", status="Registered", ip="10.0.0.2", ts=1000)],
                }
            ),
        )

    reg = run(BASE, handler, ["SEPA"]).devices["SEPA"]
    assert reg.status == "Registered" and reg.ips == ("10.0.0.2",)


def test_partially_registered_counts_as_registered():
    def handler(request):
        return httpx.Response(200, content=response({"pub": [device("SEPA", status="PartiallyRegistered")]}))

    assert run(BASE, handler, ["SEPA"]).devices["SEPA"].registered


def test_failed_node_makes_the_answer_partial():
    def handler(request):
        return httpx.Response(200, content=response({"pub": [device("SEPA")], "sub2": []}, {"sub2": "NodeNotResponding"}))

    sel = run(BASE, handler, ["SEPA", "SEPB"])
    assert not sel.complete and "sub2 (NodeNotResponding)" in sel.problems[0]
    assert set(sel.devices) == {"SEPA"}


def test_batches_and_partial_failure():
    batches = []

    def handler(request):
        names = names_in(request)
        batches.append(names)
        if "SEPC" in names:
            return httpx.Response(500, content=b"<html>oops</html>")
        return httpx.Response(200, content=response({"pub": [device(n) for n in names]}))

    sel = run({**BASE, "batch_size": 2}, handler, ["SEPC", "SEPA", "SEPB"])
    assert batches == [["SEPA", "SEPB"], ["SEPC"]]
    assert set(sel.devices) == {"SEPA", "SEPB"}  # the good batch is kept
    assert not sel.complete


def test_everything_failing_raises():
    with pytest.raises(soap.CucmError):
        run(BASE, lambda r: httpx.Response(500, content=b"<html>oops</html>"), ["SEPA"])


def test_batch_size_is_checked():
    with pytest.raises(ValueError):
        RisClient(["pub"], "u", "p", batch_size=2001)


def test_next_node_when_first_is_down():
    def handler(request):
        if request.url.host == "pub.test":
            raise httpx.ConnectError("down")
        return httpx.Response(200, content=response({"sub": [device("SEPA")]}))

    sel = run({**BASE, "nodes": ["pub.test", "sub.test"]}, handler, ["SEPA"])
    assert sel.devices["SEPA"].node == "sub"


def test_rate_limit_is_not_retried_on_other_nodes():
    hosts = []
    fault = (
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body><soapenv:Fault>'
        b"<faultcode>Server.RateControl</faultcode><faultstring>Exceeded allowed rate for Reatime information</faultstring>"
        b"</soapenv:Fault></soapenv:Body></soapenv:Envelope>"
    )

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(500, content=fault)

    with pytest.raises(soap.CucmRateLimited):
        run({**BASE, "nodes": ["pub.test", "sub.test"]}, handler, ["SEPA"])
    assert hosts == ["pub.test"]


def test_full_batch_is_flagged_only_when_phones_are_missing():
    def all_returned(request):
        return httpx.Response(200, content=response({"pub": [device(n) for n in names_in(request)]}))

    assert run({**BASE, "batch_size": 2}, all_returned, ["SEPA", "SEPB"]).complete

    def capped(request):  # two entries for SEPA (two nodes) fill the batch; SEPB is cut off
        return httpx.Response(200, content=response({"pub": [device("SEPA")], "sub": [device("SEPA", ts=1)]}))

    sel = run({**BASE, "batch_size": 2}, capped, ["SEPA", "SEPB"])
    assert not sel.complete and "cut short" in sel.problems[0]


def test_soap_fault_is_not_retried_on_other_nodes():
    hosts = []
    fault = (
        b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body><soapenv:Fault>'
        b"<faultcode>soapenv:Client</faultcode><faultstring>Invalid request</faultstring>"
        b"</soapenv:Fault></soapenv:Body></soapenv:Envelope>"
    )

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(500, content=fault)

    with pytest.raises(soap.CucmError, match="Invalid request"):
        run({**BASE, "nodes": ["pub.test", "sub.test"]}, handler, ["SEPA"])
    assert hosts == ["pub.test"]


def test_ipv6_node_is_bracketed():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, content=response({"pub": [device("SEPA")]}))

    run({**BASE, "nodes": ["fd00::10"]}, handler, ["SEPA"])
    assert seen == ["https://[fd00::10]:8443/realtimeservice2/services/RISService70"]
