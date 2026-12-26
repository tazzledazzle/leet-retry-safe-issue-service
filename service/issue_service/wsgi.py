"""Production entry point: gunicorn issue_service.wsgi:application"""

import atexit
import logging
import os

from .app import Application
from .cursor import CursorCodec
from .db import migrate
from .eventlog import EventLogStore
from .relational import RelationalStore

STORES = {"relational": RelationalStore, "eventlog": EventLogStore}


def _secret(name: str) -> str:
    value = os.environ.get(name, "")
    if len(value) < 32:
        raise RuntimeError(f"{name} must be set to at least 32 characters")
    return value


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
_dsn = os.environ["DATABASE_URL"]
migrate(_dsn)
_store = STORES[os.environ.get("ISSUE_STORE", "relational")](_dsn, int(os.environ.get("DB_POOL_SIZE", "10")))
# Without this, pool threads stall worker shutdown during deploys.
atexit.register(_store.close)
application = Application(
    _store,
    _secret("INTERNAL_TOKEN"),
    CursorCodec(_secret("CURSOR_SECRET")),
)
