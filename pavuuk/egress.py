"""Host-side egress proxy for the sandbox: full internet, nothing internal.

Speaks the minimal HTTP forward-proxy protocol over a Unix socket (bridged by the in-sandbox
forwarder): `CONNECT host:port` for HTTPS/TLS, absolute-form request lines for plain HTTP.

Policy (docs/architecture.md §6): every resolved address of the target must be globally routable
(`ipaddress.ip_address(...).is_global`), which excludes RFC1918, loopback, link-local (cloud
metadata included), CGNAT 100.64.0.0/10 (Tailscale), Docker 172.16.0.0/12, benchmarking,
multicast, reserved, and the IPv6 ULA/link-local ranges. The connection is made to the vetted IP,
never to the hostname, so DNS rebinding cannot slip past. Bytes are counted for /stats.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("pavuuk.egress")

IDLE_TIMEOUT = 300.0
HEADER_LIMIT = 32 * 1024
DENY_BODY = "pavuuk egress: {host} is not allowed (private, loopback or internal address)\n"


class Denied(ValueError):
    def __init__(self, host: str, detail: str) -> None:
        super().__init__(detail)
        self.host = host


def _allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Globally routable unicast only (is_global alone lets multicast through)."""
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def vet_addresses(host: str, ips: list[str]) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return the vetted addresses, or raise ValueError if any of them is not globally routable."""
    parsed = [ipaddress.ip_address(ip) for ip in ips]
    bad = [ip for ip in parsed if not _allowed(ip)]
    if bad:
        raise Denied(host, f"{host} resolves to non-global {bad[0]}")
    if not parsed:
        raise Denied(host, f"{host} has no addresses")
    return parsed


async def resolve(host: str, port: int) -> list[tuple[int, str, int]]:
    """All (family, ip, port) for the host; raises ValueError when vetting fails."""
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), 15)
    except (OSError, TimeoutError) as e:
        raise Denied(host, f"{host}: DNS lookup failed ({e})") from e
    found: list[tuple[int, str, int]] = []
    for fam, _, _, _, sockaddr in infos:
        found.append((fam, sockaddr[0], sockaddr[1]))
    vet_addresses(host, [ip for _, ip, _ in found])
    return found


@dataclass
class EgressCounters:
    connections: int = 0
    denied: int = 0
    failed: int = 0
    bytes_in: int = 0  # sandbox -> internet
    bytes_out: int = 0  # internet -> sandbox
    recent: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "connections": self.connections,
            "denied": self.denied,
            "failed": self.failed,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "recent": self.recent[-30:],
        }

    def note(self, **entry: Any) -> None:
        self.recent.append({"ts": time.strftime("%H:%M:%S"), **entry})
        del self.recent[:-30]


class EgressProxy:
    def __init__(self, uds: Path) -> None:
        self.uds = Path(uds)
        self.counters = EgressCounters()
        self._server: asyncio.AbstractServer | None = None

    async def serve(self) -> None:
        self.uds.parent.mkdir(parents=True, exist_ok=True)
        if self.uds.exists():
            self.uds.unlink()
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.uds))
        self.uds.chmod(0o660)
        log.info("egress proxy on %s (internet only, internal ranges denied)", self.uds)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except TimeoutError:  # a sandboxed client may still hold a connection open
                pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        c = self.counters
        try:
            head = await asyncio.wait_for(reader.readline(), 60)
            if not head:
                return
            headers = await asyncio.wait_for(_read_headers(reader), 30)
            parts = head.decode("latin-1").split()
            if len(parts) < 3:
                return await _reply(writer, 400, "bad request line")
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                await self._connect_tunnel(reader, writer, target)
            elif "://" in target:
                await self._absolute(reader, writer, method, target, headers)
            else:
                await _reply(writer, 400, "not a proxy request")
        except ValueError as e:
            c.denied += 1
            host = e.host if isinstance(e, Denied) else "?"
            c.note(status="denied", host=host, detail=str(e)[:120])
            log.warning("egress denied: %s", e)
            try:
                await _reply(writer, 403, DENY_BODY.format(host=host))
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            c.failed += 1
            log.warning("egress failed: %r", e)
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 2)
            except Exception:  # noqa: BLE001
                pass

    async def _open(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to a vetted address of `host` (never to the hostname itself)."""
        found = await resolve(host, port)
        last: Exception | None = None
        for fam, ip, p in found[:3]:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(ip, p, family=fam, server_hostname=None), 20
                )
            except (OSError, TimeoutError) as e:
                last = e
        raise ConnectionError(f"{host}:{port} unreachable ({last})")

    async def _connect_tunnel(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str
    ) -> None:
        host, port = _split_hostport(target, default_port=443)
        try:
            remote_r, remote_w = await self._open(host, port)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            self.counters.failed += 1
            self.counters.note(status="failed", host=host, port=port, detail=str(e)[:80])
            await _reply(writer, 502, f"pavuuk egress: {e}\n")
            return
        self.counters.connections += 1
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        self.counters.note(status="ok", host=host, port=port)
        await _splice(reader, writer, remote_r, remote_w, self.counters)

    async def _absolute(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        target: str,
        headers: bytes,
    ) -> None:
        # http://host[:port]/path?query  ->  origin-form to the vetted host
        rest = target.split("://", 1)[1]
        hostport, slash, pathq = rest.partition("/")
        host, port = _split_hostport(hostport, default_port=80)
        pathq = "/" + pathq if slash else "/"
        try:
            remote_r, remote_w = await self._open(host, port)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            self.counters.failed += 1
            self.counters.note(status="failed", host=host, port=port, detail=str(e)[:80])
            await _reply(writer, 502, f"pavuuk egress: {e}\n")
            return
        self.counters.connections += 1
        kept = [
            line
            for line in headers.split(b"\r\n")
            if line and not line.lower().startswith((b"proxy-connection", b"proxy-authorization"))
        ]
        remote_w.write(
            f"{method} {pathq} HTTP/1.1\r\n".encode("latin-1") + b"\r\n".join(kept) + b"\r\n\r\n"
        )
        await remote_w.drain()
        self.counters.note(status="ok", host=host, port=port, method=method)
        await _splice(reader, writer, remote_r, remote_w, self.counters)


def _split_hostport(target: str, *, default_port: int) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("["):  # [v6]:port
        host, _, rest = target[1:].partition("]")
        port = int(rest.lstrip(":") or default_port)
    elif ":" in target:
        host, _, p = target.rpartition(":")
        port = int(p or default_port)
    else:
        host, port = target, default_port
    if not host:
        raise Denied(target, "empty host")
    return host, port


async def _read_headers(reader: asyncio.StreamReader) -> bytes:
    buf = b""
    while True:
        line = await reader.readline()
        if not line or line in (b"\r\n", b"\n") or len(buf) > HEADER_LIMIT:
            return buf
        buf += line


async def _reply(writer: asyncio.StreamWriter, status: int, body: str) -> None:
    data = body.encode("utf-8")
    writer.write(
        f"HTTP/1.1 {status} X\r\nContent-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
        + data
    )
    await writer.drain()


async def _pump(
    src: asyncio.StreamReader, dst: asyncio.StreamWriter, c: EgressCounters, up: bool
) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(src.read(65536), IDLE_TIMEOUT)
            if not chunk:
                break
            if up:
                c.bytes_in += len(chunk)
            else:
                c.bytes_out += len(chunk)
            dst.write(chunk)
            await dst.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            dst.close()
        except Exception:  # noqa: BLE001
            pass


async def _splice(
    cr: asyncio.StreamReader,
    cw: asyncio.StreamWriter,
    rr: asyncio.StreamReader,
    rw: asyncio.StreamWriter,
    c: EgressCounters,
) -> None:
    await asyncio.gather(
        asyncio.create_task(_pump(cr, rw, c, up=True)),
        asyncio.create_task(_pump(rr, cw, c, up=False)),
        return_exceptions=True,
    )
