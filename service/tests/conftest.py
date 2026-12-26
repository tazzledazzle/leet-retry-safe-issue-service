import os
import uuid

import psycopg
import pytest

from issue_service.eventlog import EventLogStore
from issue_service.migrate import migrate
from issue_service.relational import RelationalStore

DSN = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(scope="session", params=[RelationalStore, EventLogStore], ids=["relational", "eventlog"])
def store(request):
    if not DSN:
        pytest.fail("set TEST_DATABASE_URL (or run scripts/test.sh)")
    migrate(DSN)
    instance = request.param(DSN, pool_size=20)
    yield instance
    instance.close()


@pytest.fixture
def project():
    """A fresh project with a member 'alice' and a viewer 'vic'."""
    name = f"p-{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN) as conn:
        conn.execute("INSERT INTO projects (id) VALUES (%s)", (name,))
        conn.execute(
            "INSERT INTO memberships VALUES (%s, 'alice', 'member'), (%s, 'vic', 'viewer')", (name, name)
        )
    return name
