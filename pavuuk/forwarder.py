#!/usr/bin/env python3
"""In-sandbox bridges (stdlib only, runs INSIDE the bubblewrap sandbox).

  127.0.0.1:PORT        -> /session/llm_proxy.sock   (the LLM proxy: model calls)
  127.0.0.1:PORT_NET   -> /session/egress_net.sock   (the egress proxy: internet, internal denied)

The egress bridge counts bytes and cuts the connection once the run's quota is exceeded.
"""

from __future__ import annotations

import argparse
import select
import socket
import sys
import threading

BUFFER = 65536
IDLE_TIMEOUT = 300.0


class Quota:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self.lock = threading.Lock()

    def take(self, n: int) -> bool:
        with self.lock:
            self.used += n
            return self.used <= self.limit


def bridge(a: socket.socket, b: socket.socket, quota: Quota | None = None) -> str:
    """Shuttle bytes both ways until EOF/error. Returns 'eof' | 'quota' | 'error'."""
    readers = [a, b]
    outcome = "eof"
    try:
        while readers:
            rlist, _, xlist = select.select(readers, [], readers, IDLE_TIMEOUT)
            if xlist or not rlist:
                break
            for r in rlist:
                w = b if r is a else a
                try:
                    data = r.recv(BUFFER)
                except OSError:
                    data = b""
                if not data:
                    readers.remove(r)
                    try:
                        w.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                if quota is not None and not quota.take(len(data)):
                    outcome = "quota"
                    sys.stderr.write(
                        f"forwarder: egress quota exceeded ({quota.used} > {quota.limit} bytes)\n"
                    )
                    return outcome
                w.sendall(data)
    except OSError:
        outcome = "error"
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass
    return outcome


def handle(conn: socket.socket, uds: str, quota: Quota | None) -> None:
    try:
        u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        u.connect(uds)
    except OSError as e:
        sys.stderr.write(f"forwarder: cannot reach {uds}: {e}\n")
        conn.close()
        return
    bridge(conn, u, quota)


def serve(port: int, uds: str, quota: Quota | None) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(128)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn, uds, quota), daemon=True).start()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uds", default="/session/llm_proxy.sock")
    ap.add_argument("--port", type=int, default=18777)
    ap.add_argument("--uds-net", default="/session/egress_net.sock")
    ap.add_argument("--port-net", type=int, default=18778)
    ap.add_argument(
        "--quota-bytes", type=int, default=0, help="egress bytes per run; 0 = unlimited"
    )
    ap.add_argument("--ready", default="/session/forwarder.ready")
    args = ap.parse_args()
    quota = Quota(args.quota_bytes) if args.quota_bytes else None
    threading.Thread(target=serve, args=(args.port_net, args.uds_net, quota), daemon=True).start()
    threading.Thread(target=serve, args=(args.port, args.uds, None), daemon=True).start()
    if args.ready:
        with open(args.ready, "w") as f:
            f.write(f"{args.port} {args.port_net}")
    sys.stderr.write(
        f"forwarder: 127.0.0.1:{args.port} -> {args.uds}; "
        f"127.0.0.1:{args.port_net} -> {args.uds_net} (quota {args.quota_bytes or 'unlimited'} B)\n"
    )
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
