"""Scheduled job that deletes expired idempotency keys: python -m issue_service.purge"""

import os

from .relational import RelationalStore

if __name__ == "__main__":
    store = RelationalStore(os.environ["DATABASE_URL"], pool_size=1)
    try:
        print(f"purged {store.purge_expired_keys()} expired keys")
    finally:
        store.close()
