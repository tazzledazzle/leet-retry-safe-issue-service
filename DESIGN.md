# Design

## Architecture
    client -> Go adapter -> Python service -> PostgreSQL
Both tiers are stateless, so add instances behind a load balancer. PostgreSQL holds all shared state.
The service port must stay private: it trusts the adapter's `X-User-ID` header.

## HTTP API
All `/v1` routes need `Authorization: Bearer <HS256 JWT>` with `sub`, `iss=issuehub`, `aud=issue-api`, `exp`.

| Route | Needs | Success |
|---|---|---|
| `POST /v1/projects/{p}/issues` `{title, description?}` | `Idempotency-Key` | 201 |
| `GET /v1/projects/{p}/issues?limit=&cursor=` | | 200 `{items, nextCursor}` |
| `GET /v1/projects/{p}/issues/{id}` | | 200 + `ETag` |
| `PATCH /v1/projects/{p}/issues/{id}/status` `{status}` | `If-Match: "<version>"` | 200 + `ETag` |

Errors are `{"error": {"code", "message"}}`: 400 invalid, 401, 403 read-only, 404 (also for non-members),
409 illegal transition, 412 stale version, 413, 415, 422 key reused with another body, 428 no `If-Match`,
502/503/504 retry later. `/healthz` is liveness, `/readyz` checks the database.

## Retry rules
- Keys are scoped to project and user and kept 24 hours. A replay returns the original response
  with `Idempotent-Replayed: true`, even if the issue has changed since.
- Failed requests do not consume a key.
- After a 502/503/504 the outcome is unknown. Retry a create with the same key. Retry a status
  change with the same `If-Match`; a 412 means read the issue to see whether it applied.

## Status transitions
open -> in_progress, closed; in_progress -> open, done, closed; done -> open, closed; closed -> open.
Defined in `service/issue_service/domain.py`.

## Storage approaches (`ISSUE_STORE`)
| | `relational` (A) | `eventlog` (B) |
|---|---|---|
| Writes | update the row where version matches | append event `(issue_id, version)`, update read model |
| Conflict detection | zero rows updated | primary key violation |
| History | none | complete |
| Cost | lowest | extra write and storage per change |

They use separate tables. Switching does not migrate existing issues.

## Scale limits
- Creates within one project are serialized by its sequence counter, which keeps pagination from
  skipping issues. Different projects do not contend.
- Keep `instances x workers x DB_POOL_SIZE` below PostgreSQL's connection limit (the compose
  defaults allow 40 per service instance), or add PgBouncer.
- Schedule `python -m issue_service.purge` to delete expired keys.

## Not included
Rate limiting and TLS (gateway), project and membership management, metrics and tracing, versioned
schema migrations, JWT key rotation or asymmetric keys, and load testing.

## Run
    ./scripts/test.sh                      # needs PostgreSQL binaries, Go and uv
    export DB_PASSWORD=$(openssl rand -hex 16) INTERNAL_TOKEN=$(openssl rand -hex 32) \
           CURSOR_SECRET=$(openssl rand -hex 32) JWT_SECRET=$(openssl rand -hex 32)
    docker compose up --build
    docker compose exec db psql -U postgres -c "INSERT INTO projects (id) VALUES ('demo'); INSERT INTO memberships VALUES ('demo','alice','member')"
    curl -X POST localhost:8080/v1/projects/demo/issues -H "Authorization: Bearer $(scripts/mint_token.py alice)" \
         -H "Content-Type: application/json" -H "Idempotency-Key: first" -d '{"title":"Bug"}'
