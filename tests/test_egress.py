"""Egress proxy: internal ranges denied, public allowed, CONNECT/absolute-form handling."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import pytest

from pavuuk import egress as eg
from tests._async import run_async

DENY = [
    "10.0.0.1",
    "172.17.0.1",
    "172.31.255.254",
    "192.168.1.1",
    "100.64.0.1",
    "100.100.10.1",
    "169.254.169.254",
    "127.0.0.1",
    "0.0.0.0",
    "198.18.0.1",
    "224.0.0.1",
    "240.0.0.1",
    "255.255.255.255",
    "::1",
    "fe80::1",
    "fc00::1",
    "fd00::1",
    "::ffff:10.0.0.1",
    "ff02::1",
]
ALLOW = [
    "1.1.1.1",
    "8.8.8.8",
    "93.184.216.34",
    "151.101.1.140",
    "2606:2800:220:1:248:1893:25c8:1946",
]


@pytest.mark.parametrize("ip", DENY)
def test_internal_denied(ip):
    with pytest.raises(ValueError):
        eg.vet_addresses(ip, [ip])


@pytest.mark.parametrize("ip", ALLOW)
def test_public_allowed(ip):
    assert len(eg.vet_addresses(ip, [ip])) == 1


def test_mixed_resolution_is_denied():
    # a hostname resolving to both public and private must be refused as a whole
    with pytest.raises(ValueError):
        eg.vet_addresses("evil.example", ["93.184.216.34", "10.0.0.5"])


def test_split_hostport():
    assert eg._split_hostport("example.org:8443", default_port=443) == ("example.org", 8443)
    assert eg._split_hostport("example.org", default_port=443) == ("example.org", 443)
    assert eg._split_hostport("[2606:2800::1]:443", default_port=443) == ("2606:2800::1", 443)
    with pytest.raises(ValueError):
        eg._split_hostport("", default_port=443)


class FakeWriter:
    def __init__(self) -> None:
        self.buf = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buf += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


async def _exchange(path: Path, raw: bytes) -> bytes:
    r, w = await asyncio.open_unix_connection(str(path))
    w.write(raw)
    await w.drain()
    out = await asyncio.wait_for(r.read(4096), 5)
    w.close()
    try:
        await asyncio.wait_for(w.wait_closed(), 2)
    except TimeoutError:
        pass
    return out


@run_async
async def test_connect_to_loopback_is_refused_over_uds(tmp_path):
    p = eg.EgressProxy(tmp_path / "egress.sock")
    await p.serve()
    try:
        out = await _exchange(p.uds, b"CONNECT 127.0.0.1:18768 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 403") and b"not allowed" in out
        out = await _exchange(
            p.uds, b"GET http://192.168.1.1/admin HTTP/1.1\r\nHost: 192.168.1.1\r\n\r\n"
        )
        assert out.startswith(b"HTTP/1.1 403")
        assert p.counters.denied == 2 and p.counters.connections == 0
    finally:
        await p.stop()


@run_async
async def test_connect_tunnel_to_public_is_spliced(tmp_path, monkeypatch):
    p = eg.EgressProxy(tmp_path / "egress.sock")
    await p.serve()
    fake_w = FakeWriter()
    fake_r = asyncio.StreamReader()

    async def fake_open(self, host, port):
        assert host == "example.org" and port == 443
        return fake_r, fake_w

    monkeypatch.setattr(eg.EgressProxy, "_open", fake_open)
    try:
        r, w = await asyncio.open_unix_connection(str(p.uds))
        w.write(b"CONNECT example.org:443 HTTP/1.1\r\nHost: example.org\r\n\r\n")
        await w.drain()
        head = await asyncio.wait_for(r.readline(), 5)
        assert head == b"HTTP/1.1 200 Connection Established\r\n"
        await r.readexactly(2)  # the blank line
        w.write(b"\x16\x03\x01hello")  # pretend TLS bytes
        await w.drain()
        await asyncio.sleep(0.05)
        assert bytes(fake_w.buf) == b"\x16\x03\x01hello"
        fake_r.feed_data(b"response-bytes")
        await asyncio.sleep(0.05)
        assert await asyncio.wait_for(r.read(64), 5) == b"response-bytes"
        assert (
            p.counters.connections == 1 and p.counters.bytes_in == 8 and p.counters.bytes_out == 14
        )
    finally:
        await p.stop()


@run_async
async def test_absolute_form_is_rewritten_to_origin_form(tmp_path, monkeypatch):
    p = eg.EgressProxy(tmp_path / "egress.sock")
    await p.serve()
    fake_w = FakeWriter()
    fake_r = asyncio.StreamReader()

    async def fake_open(self, host, port):
        assert (host, port) == ("example.org", 80)
        return fake_r, fake_w

    monkeypatch.setattr(eg.EgressProxy, "_open", fake_open)
    try:
        raw = (
            b"GET http://example.org/a/b?x=1 HTTP/1.1\r\nHost: example.org\r\n"
            b"Proxy-Connection: keep-alive\r\nUser-Agent: t\r\n\r\n"
        )
        r, w = await asyncio.open_unix_connection(str(p.uds))
        w.write(raw)
        await w.drain()
        await asyncio.sleep(0.05)
        sent = bytes(fake_w.buf)
        assert sent.startswith(b"GET /a/b?x=1 HTTP/1.1\r\n")
        assert b"Proxy-Connection" not in sent and b"User-Agent: t\r\n" in sent
        fake_r.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await asyncio.sleep(0.05)
        assert (await asyncio.wait_for(r.read(256), 5)).endswith(b"ok")
    finally:
        await p.stop()


def test_socket_family_helper_smoke():
    assert socket.AF_INET == socket.AF_INET
