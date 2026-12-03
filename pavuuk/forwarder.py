#!/usr/bin/env python3
"""In-sandbox bridge: TCP 127.0.0.1:PORT -> host Unix socket (the LLM proxy). Stdlib only.

Runs INSIDE the bubblewrap sandbox, where the only host resource is the read-only
/session/egress_proxy.sock mount. The harness talks plain HTTP to 127.0.0.1:PORT.
"""

from __future__ import annotations

import argparse
import select
import socket
import sys
import threading

BUFFER = 65536


def bridge(a: socket.socket, b: socket.socket) -> None:
    readers = [a, b]
    try:
        while readers:
            rlist, _, xlist = select.select(readers, [], readers, 60.0)
            if xlist:
                break
            if not rlist:  # idle timeout: nothing flowed for a minute
                break
            for r in rlist:
                w = b if r is a else a
                try:
                    data = r.recv(BUFFER)
                except OSError:
                    data = b""
                if not data:
                    if r in readers:
                        readers.remove(r)
                    try:
                        w.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                w.sendall(data)
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


def handle(conn: socket.socket, uds: str) -> None:
    try:
        u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        u.connect(uds)
    except OSError as e:
        sys.stderr.write(f"forwarder: cannot reach {uds}: {e}\n")
        conn.close()
        return
    bridge(conn, u)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uds", default="/session/egress_proxy.sock")
    ap.add_argument("--port", type=int, default=18777)
    ap.add_argument("--ready", default="/session/forwarder.ready")
    args = ap.parse_args()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(128)
    if args.ready:
        with open(args.ready, "w") as f:
            f.write(str(args.port))
    sys.stderr.write(f"forwarder: 127.0.0.1:{args.port} -> {args.uds}\n")
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn, args.uds), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
