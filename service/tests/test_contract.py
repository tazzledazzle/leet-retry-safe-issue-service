"""One contract, run against both storage approaches on a real PostgreSQL."""

import io
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from issue_service import domain
from issue_service.app import Application
from issue_service.cursor import CursorCodec
from issue_service.errors import (
    Forbidden, Invalid, InvalidTransition, KeyReused, NotFound, VersionConflict,
)


def create(store, project, key="k1", title="Bug", user="alice"):
    return store.create_issue(project, user, key, domain.fingerprint(title, ""), title, "")


def parallel(fn, count=20):
    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(fn, range(count)))


def test_retry_replays_original(store, project):
    first, replayed = create(store, project)
    again, replayed_again = create(store, project)
    assert (replayed, replayed_again) == (False, True)
    assert again == first


def test_concurrent_duplicates_create_one_issue(store, project):
    results = parallel(lambda _: create(store, project))
    assert len({issue["id"] for issue, _ in results}) == 1
    assert sum(not replayed for _, replayed in results) == 1
    assert len(store.list_issues(project, "alice", 0, 100)[0]) == 1


def test_key_reuse_with_other_body_is_rejected(store, project):
    create(store, project)
    with pytest.raises(KeyReused):
        create(store, project, title="Different")


def test_one_concurrent_transition_wins(store, project):
    issue, _ = create(store, project)

    def attempt(_):
        try:
            return store.transition(project, "alice", issue["id"], "in_progress", 1)
        except VersionConflict:
            return None

    assert len([r for r in parallel(attempt) if r]) == 1
    assert store.get_issue(project, "alice", issue["id"])["version"] == 2


def test_failed_transition_changes_nothing(store, project):
    issue, _ = create(store, project)
    with pytest.raises(InvalidTransition):
        store.transition(project, "alice", issue["id"], "done", 1)
    assert store.get_issue(project, "alice", issue["id"]) == issue


def test_failure_midway_rolls_back_key_and_sequence(store, project, monkeypatch):
    def boom(*args):
        raise RuntimeError("crash before commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "save_response", boom)
        with pytest.raises(RuntimeError):
            create(store, project)
    assert store.list_issues(project, "alice", 0, 10)[0] == []
    assert create(store, project)[1] is False


def test_authorization_and_isolation(store, project):
    issue, _ = create(store, project)
    with pytest.raises(NotFound):
        store.get_issue(project, "mallory", issue["id"])
    with pytest.raises(Forbidden):
        create(store, project, key="k2", user="vic")
    assert store.get_issue(project, "vic", issue["id"]) == issue


def test_issue_is_invisible_through_another_project(store, project):
    issue, _ = create(store, project)
    other = f"{project}-b"
    with store.transaction() as conn:
        conn.execute("INSERT INTO projects (id) VALUES (%s)", (other,))
        conn.execute("INSERT INTO memberships VALUES (%s, 'alice', 'member')", (other,))
    with pytest.raises(NotFound):
        store.get_issue(other, "alice", issue["id"])
    with pytest.raises(NotFound):
        store.transition(other, "alice", issue["id"], "closed", 1)


def test_pagination_covers_concurrent_creates_once(store, project):
    parallel(lambda n: create(store, project, key=f"k{n}", title=f"t{n}"), 25)
    seen, after = [], 0
    while after is not None:
        items, after = store.list_issues(project, "alice", after, 10)
        seen += [i["id"] for i in items]
    assert len(seen) == len(set(seen)) == 25


@pytest.mark.parametrize("body", [None, [], {}, {"title": " "}, {"title": 1}, {"title": "a\x00"},
                                  {"title": "a\ud800"}, {"title": "a", "extra": 1}, {"title": "a" * 201}])
def test_bad_input(body):
    with pytest.raises(Invalid):
        domain.new_issue(body)


def test_cursor_is_bound_to_project():
    codec = CursorCodec("s" * 32)
    assert codec.decode("a", codec.encode("a", 7)) == 7
    for bad in (codec.encode("b", 7), "nonsense", "é"):
        with pytest.raises(Invalid):
            codec.decode("a", bad)


def test_internal_api_rejects_callers_without_the_token(store, project):
    app = Application(store, "t" * 32, CursorCodec("s" * 32))
    statuses = []
    environ = {"REQUEST_METHOD": "GET", "PATH_INFO": f"/internal/projects/{project}/issues",
               "HTTP_X_USER_ID": "alice", "wsgi.input": io.BytesIO()}
    body = app(environ, lambda status, headers: statuses.append(status))
    assert statuses == ["404 Not Found"]
    assert json.loads(body[0])["error"]["code"] == "not_found"
