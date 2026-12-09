"""p95 latency check: latency_check.py <base-url> <path> <samples> <max-p95-ms>

Issues sequential GETs over one persistent connection after one warm-up request (which
pays for DNS, TCP, TLS and lazy caches), prints min/p50/p95/max in ms and exits 1 when
p95 exceeds the budget. When every response carries `Server-Timing: app;dur=<ms>`, the
budget applies to that server time, so runner-to-edge network jitter cannot fail the
probe; otherwise it applies to the client round trip.
"""

import math
import re
import sys
import time
import http.client
import urllib.parse


def connect(base):
    parts = urllib.parse.urlsplit(base)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    return cls(parts.netloc, timeout=30)


SERVER_TIMING_APP = re.compile(r"(?:^|,)\s*app\s*;\s*dur=([0-9.]+)")


def server_ms(header):
    match = SERVER_TIMING_APP.search(header or "")
    return float(match.group(1)) if match else None


def sample(conn, path):
    """Returns (client round-trip ms, server-reported app ms or None)."""
    start = time.perf_counter()
    conn.request("GET", path)
    response = conn.getresponse()
    response.read()
    if response.status != 200:
        raise RuntimeError(f"{path} returned {response.status}")
    return (time.perf_counter() - start) * 1000, server_ms(response.getheader("server-timing"))


def p95_of(values):
    values = sorted(values)
    return values[min(len(values) - 1, math.ceil(0.95 * len(values)) - 1)]


def main(argv):
    if len(argv) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    base, path, samples, budget = argv[1].rstrip("/"), argv[2], int(argv[3]), float(argv[4])
    conn = connect(base)
    sample(conn, path)  # warm-up: TLS, connection, lazy caches
    results = [sample(conn, path) for _ in range(samples)]
    conn.close()
    times = sorted(client for client, _ in results)
    servers = [server for _, server in results]
    client_p95 = p95_of(times)
    print(
        f"GET {path}: n={samples} min={times[0]:.0f}ms p50={times[len(times) // 2]:.0f}ms "
        f"p95={client_p95:.0f}ms max={times[-1]:.0f}ms (budget p95 <= {budget:.0f}ms)"
    )
    if all(server is not None for server in servers):
        p95 = p95_of(servers)
        print(f"GET {path}: server p95={p95:.1f}ms from Server-Timing (budget applies to server time)")
    else:
        p95 = client_p95
    if p95 > budget:
        print(f"::error::p95 {p95:.0f}ms for {path} exceeds {budget:.0f}ms", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
