"""Two instances of each tier over TLS, sharing one database, for both approaches."""

import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "service")]

from mint_token import mint  # noqa: E402
from stack import SECRET, seed, stack  # noqa: E402


def run(approach: str) -> None:
    tmp = Path(os.environ["TEST_TMP"])
    with stack(approach, tmp, RATE_LIMIT_RPS="1000", RATE_LIMIT_BURST="1000") as (adapters, metrics, call):
        project = f"e2e-{approach}"
        seed(os.environ["TEST_DATABASE_URL"], project, ["alice"])
        token = mint("alice", SECRET)
        auth = {"Authorization": f"Bearer {token}"}
        issues = f"/v1/projects/{project}/issues"

        with ThreadPoolExecutor(30) as pool:
            results = list(pool.map(lambda n: call(adapters[n % 2], "POST", issues, {"title": "Bug"},
                                                   {**auth, "Idempotency-Key": "same"}), range(60)))
        assert {r[0] for r in results} == {201}, results
        assert len({r[1]["id"] for r in results}) == 1
        assert sum(r[2].get("Idempotent-Replayed") is None for r in results) == 1
        issue = results[0][1]
        status_url = f"{issues}/{issue['id']}/status"

        with ThreadPoolExecutor(20) as pool:
            codes = list(pool.map(lambda n: call(adapters[n % 2], "PATCH", status_url, {"status": "in_progress"},
                                                 {**auth, "If-Match": '"1"'})[0], range(20)))
        assert sorted(codes) == [200] + [412] * 19, codes
        assert call(adapters[0], "PATCH", status_url, {"status": "done"}, {**auth, "If-Match": '"2"'})[0] == 200
        assert call(adapters[0], "PATCH", status_url, {"status": "open"}, {**auth, "If-Match": '"3"'})[0] == 409
        status, linked, _ = call(adapters[1], "POST", issues, {"title": "Back", "regressionOf": issue["id"]},
                                 {**auth, "Idempotency-Key": "reg"})
        assert (status, linked["regressionOf"]) == (201, issue["id"])

        for n in range(3):
            call(adapters[0], "POST", issues, {"title": f"t{n}"}, {**auth, "Idempotency-Key": f"k{n}"})
        seen, cursor = [], ""
        while cursor is not None:
            status, page, _ = call(adapters[0], "GET", f"{issues}?limit=2{'&cursor=' + cursor if cursor else ''}",
                                   headers=auth)
            assert status == 200, page
            seen += [i["id"] for i in page["items"]]
            cursor = page["nextCursor"]
        assert len(seen) == len(set(seen)) == 5

        # Browser flow: log in, use the cookie, submit a form, sign out.
        ui = adapters[0]
        assert call(ui, "GET", "/ui/")[0] == 303
        assert "Access token" in call(ui, "GET", "/ui/login")[1]
        assert "--accent" in call(ui, "GET", "/ui/static/style.css")[1]
        status, _, headers = call(ui, "POST", "/ui/login", form={"token": token})
        assert status == 303 and "Secure" in headers["Set-Cookie"] and headers["Strict-Transport-Security"]
        cookie = {"Cookie": headers["Set-Cookie"].split(";")[0]}
        status, page, headers = call(ui, "GET", "/ui/", headers=cookie)
        assert status == 200 and project in page and "default-src 'none'" in headers["Content-Security-Policy"]
        page = call(ui, "GET", f"/ui/projects/{project}/issues", headers=cookie)[1]
        key = re.search(r'name="key" value="([0-9a-f]+)"', page)[1]
        status, _, headers = call(ui, "POST", f"/ui/projects/{project}/issues", headers=cookie,
                                  form={"key": key, "title": "From the browser", "description": ""})
        assert status == 303, status
        assert "From the browser" in call(ui, "GET", headers["Location"], headers=cookie)[1]
        status, page, _ = call(ui, "GET", "/ui/status", headers=cookie)
        assert status == 200 and "Adapter" in page and "reachable" in page
        status, _, headers = call(ui, "POST", "/ui/logout", headers=cookie, form={})
        assert status == 303 and "Max-Age=0" in headers["Set-Cookie"]

        assert "adapter_requests_total" in call(metrics[0], "GET", "/metrics")[1]
        assert "issue_idempotent_replays_total" in call(metrics[1], "GET", "/metrics")[1]
    print(f"e2e {approach}: ok")

    with stack(approach, tmp, instances=1, RATE_LIMIT_RPS="1", RATE_LIMIT_BURST="3") as (adapters, _, call):
        codes = [call(adapters[0], "GET", f"/v1/projects/e2e-{approach}/issues", headers=auth)[0] for _ in range(6)]
        assert codes[:3] == [200] * 3 and 429 in codes, codes
    print(f"e2e {approach} rate limit: ok")


for name in ("relational", "eventlog"):
    run(name)
