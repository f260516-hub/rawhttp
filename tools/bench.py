"""Load generator: N keep-alive connections hammering one URL, measuring requests/second.

    python tools/bench.py http://127.0.0.1:8000/api/notes -c 50 -d 5
"""
import argparse
import selectors
import socket
import time
from urllib.parse import urlsplit


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("-c", type=int, default=50, help="connections")
    ap.add_argument("-d", type=float, default=5, help="seconds")
    a = ap.parse_args()
    u = urlsplit(a.url)
    req = f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.hostname}\r\n\r\n".encode()
    sel = selectors.DefaultSelector()
    done, latencies = 0, []
    for _ in range(a.c):
        s = socket.create_connection((u.hostname, u.port or 80))
        s.setblocking(False)
        s.send(req)
        sel.register(s, selectors.EVENT_READ, {"buf": b"", "t": time.perf_counter()})
    end = time.perf_counter() + a.d
    while time.perf_counter() < end:
        for key, _ in sel.select(0.1):
            st = key.data
            st["buf"] += key.fileobj.recv(65536)
            while True:
                head_end = st["buf"].find(b"\r\n\r\n")
                if head_end < 0:
                    break
                head = st["buf"][:head_end].decode("latin-1").lower()
                length = 0
                for line in head.split("\r\n"):
                    if line.startswith("content-length:"):
                        length = int(line.split(":")[1])
                if len(st["buf"]) < head_end + 4 + length:
                    break
                st["buf"] = st["buf"][head_end + 4 + length:]
                done += 1
                now = time.perf_counter()
                latencies.append(now - st["t"])
                st["t"] = now
                key.fileobj.send(req)
    latencies.sort()
    p = lambda q: latencies[int(q * (len(latencies) - 1))] * 1000 if latencies else 0
    print(f"{done / a.d:,.0f} requests/s over {a.c} connections; latency p50 {p(0.5):.2f} ms, p99 {p(0.99):.2f} ms")


if __name__ == "__main__":
    main()
