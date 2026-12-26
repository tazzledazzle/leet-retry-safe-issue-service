# Retry-Safe Issue Service

An issue tracker API and web UI that stays correct when clients retry requests and people edit the same issue at once.
A Go adapter faces the network, a Python service holds the rules, and PostgreSQL holds the data.

## Contents
[Features](#features) · [Architecture](#architecture) · [Quick start](#quick-start) · [Configuration](#configuration) ·
[Usage](#usage) · [Testing](#testing) · [Load testing](#load-testing) · [Operations](#operations) ·
[Project layout](#project-layout) · [Security](#security) · [Future improvements](#future-improvements) ·
[Contributing](#contributing) · [License](#license) · [Project brief](#project-brief)

## Features
- Idempotent issue creation, safe under concurrent retries
- Optimistic locking on status changes with `ETag` and `If-Match`
- Signed cursor pagination that does not skip issues during concurrent creates
- Project-level authorization with `member` and `viewer` roles
- `done` is final: a regression is a new issue linked to the completed one
- Two interchangeable storage approaches: mutable rows or an append-only event log
- TLS, per-user rate limiting, load shedding, Prometheus metrics, versioned migrations
- Server-rendered web UI (Jinja2, no JavaScript)

## Architecture
    browser / API client --TLS--> Go adapter --> Python service --> PostgreSQL

| Tier | Responsibility |
|---|---|
| Adapter | TLS, authentication, sessions, rate limits, size limits, timeouts |
| Service | Authorization, validation, business rules, transactions, HTML |

Both tiers are stateless. See [DESIGN.md](DESIGN.md) for the storage approaches and guarantees.

## Quick start
Requires Docker with Compose, OpenSSL and Python 3.

```sh
./scripts/dev_cert.sh      # self-signed certificate, local use only
export DB_PASSWORD=$(openssl rand -hex 16) INTERNAL_TOKEN=$(openssl rand -hex 32) \
       CURSOR_SECRET=$(openssl rand -hex 32) JWT_SECRET=$(openssl rand -hex 32)
docker compose up --build -d
docker compose exec db psql -U postgres -c \
  "INSERT INTO projects (id) VALUES ('demo'); INSERT INTO memberships VALUES ('demo','alice','member')"
scripts/mint_token.py alice      # a one-hour token
```

Open <https://localhost:8443/ui/>, accept the self-signed certificate warning and paste the token.
Keep the same shell, or save the secrets, for later `docker compose` commands.

## Configuration
| Variable | Used by | Default | Purpose |
|---|---|---|---|
| `JWT_SECRET` | adapter | required | verifies access tokens (32+ characters) |
| `INTERNAL_TOKEN` | both | required | authenticates the adapter to the service (32+) |
| `CURSOR_SECRET` | service | required | signs pagination cursors (32+) |
| `DATABASE_URL` | service | required | PostgreSQL connection string; add `sslmode=verify-full` remotely |
| `ISSUE_STORE` | service | `relational` | `relational` or `eventlog` |
| `DB_POOL_SIZE` | service | `10` | connections per worker |
| `LISTEN_ADDR` | adapter | `:8080` | public listener |
| `METRICS_ADDR` | adapter | `127.0.0.1:9090` | private metrics listener |
| `SERVICE_URL` | adapter | `http://127.0.0.1:8000` | service location |
| `TLS_CERT_FILE`, `TLS_KEY_FILE` | adapter | unset (plain HTTP) | enable TLS |
| `UPSTREAM_CA_FILE` | adapter | system roots | trust a private CA for an HTTPS service |
| `SECURE_COOKIES` | adapter | `false` | set `true` when a proxy terminates TLS |
| `RATE_LIMIT_RPS`, `RATE_LIMIT_BURST` | adapter | `20`, `40` | per user, per adapter instance |
| `MAX_IN_FLIGHT` | adapter | `256` | concurrent requests before returning 503 |

The default Compose stack uses plain HTTP between adapter and service on its private network.
To encrypt that hop, give gunicorn `--certfile` and `--keyfile` and use an `https` `SERVICE_URL`.

## Usage
API calls need `Authorization: Bearer <token>`.

```sh
TOKEN=$(scripts/mint_token.py alice)
curl --cacert certs/tls.crt https://localhost:8443/v1/projects/demo/issues \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: my-first-issue" -d '{"title":"Login page times out"}'
```

The full route and error reference is in [DESIGN.md](DESIGN.md#http-api).

## Testing
Requires PostgreSQL server binaries, Go 1.25+, [uv](https://docs.astral.sh/uv/) and OpenSSL. The scripts
create a temporary database and remove it afterwards.

```sh
./scripts/test.sh
```

This runs the contract tests against both storage approaches, the adapter tests with the race detector,
and an end-to-end run with two instances of each tier over TLS.

The script fails if unit and contract test coverage drops below 86% for either language (Python
includes branches). End-to-end runs are not counted.

## Load testing
```sh
./scripts/loadtest.sh --duration 20 --concurrency 32
```

One run on a 12-core Mac, with client, two instances of each tier and database all on that machine,
rate limits raised and every request in a single project (no failed requests):

| Operation | A: p50 / p99 ms | B: p50 / p99 ms |
|---|---|---|
| get | 7.1 / 16.0 | 3.0 / 24.1 |
| list | 7.4 / 16.4 | 3.1 / 25.3 |
| create | 21.1 / 91.1 | 51.0 / 426.6 |
| status change | 8.1 / 18.1 | 5.0 / 23.4 |
| **total throughput** | **3,432 req/s** | **2,747 req/s** |

Creates in one project queue on its sequence counter, and B holds that lock across more statements,
hence its slower creates. These figures compare the two approaches; they are not capacity estimates.
To test a deployment: `python scripts/loadtest.py --url https://host --token TOKEN --project demo`.

## Operations
- **Migrations:** `python -m issue_service.migrate`. Add `NNNN_name.sql` to
  `service/issue_service/migrations`; never edit an applied file. The service will not start with pending
  migrations. There are no down migrations, so keep changes compatible with the previous release.
- **Metrics:** `/metrics` on the adapter's `METRICS_ADDR` and on the service port. Keep both private.
  `docker compose --profile monitoring up -d` adds Prometheus at <http://localhost:9091>.
- **Health:** `/healthz` for liveness, `/readyz` for readiness. The UI has a status page.
- **Cleanup:** schedule `python -m issue_service.purge` to remove expired idempotency keys.

## Project layout
    adapter/             Go HTTP adapter
    service/             Python service, templates, migrations and tests
    scripts/             tests, load test, dev certificate and token
    deploy/              Prometheus configuration
    docker-compose.yml   local stack
    LICENSE              MIT

## Security
- The service trusts the adapter's identity header. Never expose the service port.
- `dev_cert.sh` and `mint_token.py` are for local development. In production use an identity provider,
  real certificates and a secret manager.
- Rate limits are per instance and keyed by the socket address before login, so behind a proxy all
  anonymous clients share one limit.
- Signing out clears the cookie but does not revoke the token; it stays valid until it expires.
- Report vulnerabilities privately to the maintainer rather than in a public issue.

## Future improvements
**Product**
- Edit, assign, comment on, label and search issues
- Link types beyond regressions, such as duplicates and blockers, and chains of regressions
- Project and membership management in the API and UI
- Configurable status workflows per project
- Webhooks and notifications, fed by a transactional outbox from the event log

**Security**
- OIDC sign-in with asymmetric keys, key rotation and token revocation
- Shared rate limiting (Redis or the gateway) and certificate reload without restart

**Scale and operations**
- Shorter create transactions for approach B; read replicas; partitioning by project
- Event snapshots and read-model rebuild tooling
- A supported way to move data between the two storage approaches
- Distributed tracing, dashboards and alerts
- CI pipeline, published images, an OpenAPI specification and Kubernetes manifests

## Contributing
1. Open an issue describing the change.
2. Add tests; storage behavior must pass for both approaches.
3. Run `./scripts/test.sh` and `gofmt -l adapter` before opening a pull request.

## License
Released under the [MIT License](LICENSE).

## Project brief
The original task this project implements.

### Background
IssueHub is a project issue management service. It must remain consistent when clients retry creation requests and team members concurrently update issues, while keeping data and access isolated across projects.

### Task
Implement an issue service supporting issue creation, retrieval, status transitions, and paginated listing. The service must enforce authorization and input validation, safely handle duplicate creation requests through idempotency keys, and use version checks to coordinate concurrent updates. Expose the service through the provided HTTP adapter while preserving atomicity for failed operations and isolation of inputs and returned data.

### What this problem tests
- Authorization and access control
- Idempotency and retry safety
- Concurrency control and race-condition handling
- Optimistic locking / version control
- Atomic operations and state consistency
- Pagination and cursor-based queries
- HTTP APIs and request handling
- Input validation and error handling
- Snapshot and state isolation
- In-memory data modeling and data-structure design
