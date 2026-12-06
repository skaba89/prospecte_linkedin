"""Bounded, read-only health load test for an explicitly selected local REC stack."""
import argparse
import concurrent.futures
import json
import math
import time
import urllib.parse
import urllib.request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--p95-ms", type=float, default=1000)
    args = parser.parse_args()
    parsed = urllib.parse.urlsplit(args.url)
    if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        parser.error("Use an isolated local HTTP origin")
    if not 1 <= args.requests <= 1000 or not 1 <= args.workers <= 20 or not math.isfinite(args.p95_ms) or args.p95_ms <= 0:
        parser.error("Invalid bounded load parameters")
    endpoint = args.url.rstrip("/") + "/api/health"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    def request(_):
        start = time.perf_counter()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
            with opener.open(endpoint, timeout=5) as response:
                payload = json.loads(response.read())
                ok = response.status == 200 and payload.get("db_ok") is True
        except Exception:
            ok = False
        return ok, (time.perf_counter() - start) * 1000

    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(request, range(args.requests)))
    elapsed = time.perf_counter() - started
    latencies = sorted(ms for _, ms in results)
    failures = sum(not ok for ok, _ in results)
    p95 = latencies[math.ceil(0.95 * len(latencies)) - 1]
    p99 = latencies[math.ceil(0.99 * len(latencies)) - 1]
    print(json.dumps({"requests": len(results), "failures": failures, "p95_ms": round(p95, 2),
                      "p99_ms": round(p99, 2), "requests_per_second": round(len(results) / elapsed, 2)}))
    return int(failures > 0 or p95 > args.p95_ms)


if __name__ == "__main__":
    raise SystemExit(main())
