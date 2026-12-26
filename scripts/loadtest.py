"""Closed-loop load test: 60% get, 20% list, 10% create, 10% status change.

Local (starts its own stack):  scripts/loadtest.sh --duration 30
Against a deployment:          loadtest.py --url https://host --token JWT --project demo
"""

import argparse
import http.client
import json
import os
import random
import ssl
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "service")]


def worker(url, context, token, project, deadline, samples, issues):
    target = urlsplit(url)
    connect = lambda: (http.client.HTTPSConnection(target.netloc, context=context, timeout=15)
                       if target.scheme == "https" else http.client.HTTPConnection(target.netloc, timeout=15))
    connection = connect()
    base = f"/v1/projects/{project}/issues"

    def send(name, method, path, body=None, **headers):
        nonlocal connection
        headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        started = time.perf_counter()
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            raw, status = response.read(), response.status
        except (OSError, http.client.HTTPException):
            connection.close()
            connection = connect()
            raw, status = b"", 0
        samples.append((name, status, time.perf_counter() - started))
        return status, json.loads(raw) if status in (200, 201) else None

    def create():
        status, issue = send("create", "POST", base, {"title": "load"}, **{"Idempotency-Key": uuid.uuid4().hex})
        if status == 201:
            issues.append(issue["id"])

    create()
    while time.monotonic() < deadline:
        roll = random.random()
        if roll < 0.10 or not issues:
            create()
        elif roll < 0.30:
            send("list", "GET", f"{base}?limit=25")
        else:
            status, issue = send("get", "GET", f"{base}/{random.choice(issues)}")
            if roll < 0.40 and status == 200:
                new = {"open": "in_progress", "in_progress": "open"}.get(issue["status"])
                if new:
                    send("status", "PATCH", f"{base}/{issue['id']}/status", {"status": new},
                         **{"If-Match": f'"{issue["version"]}"'})
    connection.close()


def drive(urls, ca, token, project, concurrency, duration) -> int:
    context = ssl.create_default_context(cafile=ca)
    samples, issues = [], []
    deadline = time.monotonic() + duration
    threads = [threading.Thread(target=worker, args=(urls[n % len(urls)], context, token, project,
                                                    deadline, samples, issues))
               for n in range(concurrency)]
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - started

    # 412 is a correct answer when two workers race for one issue.
    failures = [s for s in samples if s[1] not in (200, 201, 412)]
    print(f"{len(samples)} requests, {len(samples) / elapsed:.0f} req/s, {len(failures)} failures")
    print(f"{'operation':<10}{'count':>8}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}")
    for name in ("get", "list", "create", "status"):
        times = [s[2] * 1000 for s in samples if s[0] == name]
        if len(times) > 1:
            q = statistics.quantiles(times, n=100)
            print(f"{name:<10}{len(times):>8}{q[49]:>9.1f}{q[94]:>9.1f}{q[98]:>9.1f}")
    if failures:
        print("failure codes:", sorted({s[1] for s in failures}))
    return 1 if len(failures) > len(samples) * 0.01 else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url")
    parser.add_argument("--token")
    parser.add_argument("--project")
    parser.add_argument("--ca")
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--duration", type=int, default=20)
    args = parser.parse_args()
    if args.url:
        if not (args.token and args.project):
            parser.error("--url needs --token and --project")
        return drive([args.url], args.ca, args.token, args.project, args.concurrency, args.duration)

    from mint_token import mint
    from stack import SECRET, seed, stack

    tmp, result = Path(os.environ["TEST_TMP"]), 0
    for approach in ("relational", "eventlog"):
        with stack(approach, tmp, RATE_LIMIT_RPS="1000000", RATE_LIMIT_BURST="1000000") as (adapters, _, _):
            project = f"load-{approach}"
            seed(os.environ["TEST_DATABASE_URL"], project, ["alice"])
            print(f"\n== {approach}: {args.concurrency} clients, {args.duration}s ==")
            result |= drive(adapters, str(tmp / "certs/tls.crt"), mint("alice", SECRET), project,
                            args.concurrency, args.duration)
    return result


if __name__ == "__main__":
    sys.exit(main())
