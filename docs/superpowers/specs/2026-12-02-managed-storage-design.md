# Managed storage: Neon and object storage

Date: 2 December 2026. Status: approved by the user in conversation; design doc pending review.

## Why

The app will be hosted on an Oracle Cloud Always Free ARM server. Oracle stops Always Free
servers it considers idle (under 20% CPU, network and memory over 7 days), and ResearchPilot is
idle most of the time. Today the server holds everything: the Postgres database, Redis, and every
uploaded PDF on Docker volumes. Losing or rebuilding that server would lose all user data.

The goal is a **stateless application server**. All data the user would miss lives with managed
providers on their free tiers. If Oracle reclaims the server, a new one runs `docker compose up`
with the same `.env` and nothing is lost. The user also wants a clear architecture that is easy
to grow later.

## Goals

- User and research data in **Neon** (managed Postgres 17 + pgvector), including all vectors.
- Redis (Celery queue, identity rate limits, daily answer budget, dispatcher wake signal) **stays
  on the server** as a container. It holds only losable data, so it does not break statelessness.
- Uploaded PDFs in an **S3-compatible object store** (Cloudflare R2 or Oracle Object Storage).
- A nightly database backup written to the object store.
- One-time migration of the existing local data, verified before anything switches over.
- Clear separation between the application and where data is kept, so a provider can be
  replaced by changing configuration, not code.

## Non-goals

- Chroma or any separate vector database. pgvector on Neon keeps hybrid search as one SQL query.
- Quantizing or changing the embedder. It stays local Qwen3-Embedding-0.6B, unchanged.
- Deploying to Oracle. This work makes deployment safe; the deployment itself is separate.
- Presigned/direct browser downloads from the bucket. PDFs keep streaming through FastAPI.
- Moving export file bodies out of Postgres (see Constraints).

## Anti-goals (failure even if it works)

- Any loss or modification of current local data or Docker volumes during migration.
- Authorization moving out of FastAPI. The bucket is private; only the API and worker hold keys.
- Tests that hit real cloud providers, or test setup that touches a non-disposable database.
- Two places that can disagree about vectors or ownership (the reason Chroma was rejected).

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| **A. Neon + pgvector for all tables and vectors; object store for PDFs** | Search code unchanged; one source of truth; HNSW available later. Adds network latency per query and Neon cold starts. | **Chosen** |
| B. Neon for app data, Chroma for vectors | Hybrid search (one SQL query fusing vector rank, keyword rank, ownership and index state) would be rewritten in Python across two systems; partial indexing failures could leave them inconsistent. Saves nothing: vectors are 10 MB. | Rejected |
| C. Keep everything on the server, add backups | Simplest, but a reclaimed or lost server still means downtime and restore work, and the server stays stateful. | Rejected |

For Redis, managed options were rejected and **Redis stays on the server** (user's decision):

- Redis Cloud's free plan does not support TLS, so traffic would cross the internet unencrypted.
- Upstash supports TLS, but its free tier counts every command, and Celery polls constantly.
- Everything in Redis is losable: job rows in Postgres are the durable record, and losing Redis
  only resets today's answer counters and rate limits. A local container (~10 MB RAM) costs
  nothing and adds no network hop.

## Architecture

```
                         Browser
                            │  same-origin /api/v1
          ┌─────────────────▼──────────────────────────────────┐
          │  Oracle server — no durable data                   │
          │  (code, model weights, losable Redis)              │
          │                                                    │
          │  web (Nginx) ──► api (FastAPI) ◄── authorization   │
          │                    │      ▲                        │
          │  dispatcher ───────┤      │                        │
          │  worker (Celery) ──┤   embedder (Qwen3, local)     │
          │  backup (nightly) ─┤                               │
          │                    ├──► redis: queue, wake signal, │
          │                    │    rate limits, budget        │
          └────────────────────┼───────────────────────────────┘
                               │ TLS
              ┌────────────────┴──────────────────┐
              ▼                                   ▼
        Neon Postgres 17                 Object store (S3 API, R2)
        + pgvector                       papers/{document_id}.pdf
        users, projects, jobs,           backups/db-YYYY-MM-DD.dump
        chunks, vectors, chat, exports
        (source of truth)
```

### Layers and boundaries

- **Domain/services** (`app/modules/*`) never know which provider holds data. They receive a
  SQLAlchemy session and an `ObjectStore`.
- **Infrastructure adapters** (`app/infrastructure/*`) are the only code that knows providers:
  - `infrastructure/database`: engine creation, shared by api, dispatcher, worker, migrations.
  - `infrastructure/storage` (new): the `ObjectStore` protocol and two adapters.
  - `infrastructure/queue`: Celery/Redis, unchanged apart from TLS settings.
- **Configuration** (`app/core/config.py`) selects adapters from `RP_*` environment variables.
  Changing provider means changing `.env`, not code.

### ObjectStore contract

Replaces direct use of `LocalStorage` in `documents/router.py`, `documents/service.py`,
`documents/processing.py` and `workers/document_tasks.py`.

```python
class ObjectStore(Protocol):
    def put_pdf(self, document_id: UUID, staged: Path) -> None: ...      # durable when it returns
    def open_pdf(self, document_id: UUID) -> Iterator[bytes]: ...        # streamed download
    @contextmanager
    def local_copy(self, document_id: UUID) -> Iterator[Path]: ...       # temp file for the parser, deleted after
    def exists(self, document_id: UUID) -> bool: ...
```

- `FilesystemStore`: the current `LocalStorage` behaviour (atomic rename, fsync). Used for local
  development and tests.
- `S3Store`: any S3-compatible endpoint (R2, Oracle Object Storage, MinIO), via `boto3`. Object
  key `papers/{document_id}.pdf`; the key is derived from the ID only, never from user input.
- Selected by `RP_STORAGE_BACKEND=filesystem|s3`, with `RP_S3_ENDPOINT`, `RP_S3_BUCKET`,
  `RP_S3_REGION`, `RP_S3_ACCESS_KEY_ID`, `RP_S3_SECRET_ACCESS_KEY` (secrets as `SecretStr`).

Flows keep their existing guarantees:

- **Upload**: the API still streams to a local staging file while checking size, signature and
  SHA-256 (unchanged). `store()` then calls `put_pdf` before the database commit, exactly where
  `publish` is called today. If the commit fails, the object is retained, matching the current
  "retain on ambiguous commit" rule (ADR 0004). Orphan reconciliation stays future work.
- **Download**: the API checks ownership, then streams `open_pdf` as a `StreamingResponse` with
  the same headers. A missing object stays a 503 "temporarily unavailable".
- **Extraction**: the worker uses `local_copy` to get a temporary file for the sandboxed parser
  subprocess, which keeps reading a path. The temp file is deleted when the task finishes.

### Database (Neon)

- `RP_DATABASE_URL` points at Neon with `sslmode=require`. Use Neon's **direct** (non-pooled)
  endpoint: total connections are small (api, dispatcher, 2 worker processes, migrations).
- Engines already use `pool_pre_ping=True`; add `pool_recycle` (about 5 minutes) because Neon
  closes connections when compute scales to zero. Engine creation is centralised in
  `infrastructure/database` instead of being repeated in five places.
- `CREATE EXTENSION vector` is run on Neon before migrations; Alembic migrations then run as today.
- Neon's region should be the one nearest the Oracle server's region.

### Quiet when idle (required by Neon's free compute allowance)

Neon Free includes about **100 CU-hours per month** and scales compute to zero after 5 idle
minutes (fixed on Free). Running 0.25 CU all month is about 182 CU-hours, so a database that never
sleeps would exhaust the allowance mid-month and Neon would suspend it until the next month:
the whole app would go down.

Today the app never lets Postgres sleep: the dispatcher polls job rows and writes a heartbeat
every 3 s, `dispatcher_health` queries Postgres every 15 s, and the API readiness healthcheck
checks dependencies every 10 s. This work therefore includes making the app quiet when idle:

- **Dispatcher wakes on a signal.** After the API or worker commits a job row (extraction,
  indexing, retry), it sends a wake message through Redis. The dispatcher blocks on that signal
  and only then reads Postgres. Job rows stay the durable source of truth (ADR 0005 unchanged).
- **Safety sweep every 60 minutes** catches lost wake messages and expired leases. Trade-off: a job
  whose wake message is lost waits up to an hour instead of seconds. Expected cost: one 5-minute
  wake per hour ≈ 30 CU-hours per month, plus real usage.
- **Heartbeats and container healthchecks stop touching Postgres.** The dispatcher heartbeat moves
  to Redis; `/health/live` (process only) is used by Docker; `/health/ready` with the database
  check remains for manual and deployment checks.
- The deployment runbook records how to see Neon's CU-hour usage, and the Neon setting that alerts
  near the limit, if one exists on Free.

### Redis (on the server)

- Unchanged container and `RP_REDIS_URL`; no TLS needed because it never leaves the private
  compose network. Its volume holds only losable data.
- Losing Redis resets today's answer counters and drops queued messages and wake signals; the
  hourly safety sweep re-publishes pending work from durable Postgres job rows.

### Backups

- A `backup` compose service (image `postgres:17`, so `pg_dump` matches the server version) runs
  once a day: `pg_dump --format=custom` from Neon, upload to `backups/db-YYYY-MM-DD.dump` in the
  object store, keep the newest 14 (builder's call on mechanism: a sleep loop or supercronic).
- Restore is documented as a short runbook and rehearsed once against a disposable database.

### Compose layout

- `compose.yaml`: api, dispatcher, worker, web, embedder, backup, migrate and redis. No db and
  no `papers` volume. Production uses this file alone.
- `compose.local-data.yaml` (new): adds the existing `db` service and the `papers` volume, and
  points `RP_DATABASE_URL` and `RP_STORAGE_BACKEND=filesystem` at them, for working offline.
  Development keeps working by adding it to `COMPOSE_FILE` in `.env`. **Volume names stay
  identical** (`postgres`, `redis`, `papers` under project `researchpilot_greenfield`) so local
  data is reused, never recreated.
- `compose.test.yaml` keeps its disposable `rp_greenfield_test` database and Redis, and adds a
  **MinIO** container so `S3Store` is tested against a real S3 API without cloud calls.
- `.env.example` documents both modes.

## Migration of existing data

A script under `backend/scripts/` (dry-run by default):

1. `pg_dump` the local database; `pg_restore` into Neon (after `CREATE EXTENSION vector`).
2. Copy every `papers/*.pdf` to the bucket, then verify each object's SHA-256 against
   `documents.sha256`.
3. Compare row counts per table between local and Neon.
4. Report. Switching `.env` to managed services is a manual step after a clean report.

Cutover rules:

- **The app is stopped during migration** (`docker compose stop`, never `down -v`). With 33 MB of
  data and 37 MB of PDFs this takes minutes, and it avoids missing uploads made mid-copy.
- **The script refuses to write to a non-empty Neon database** and never deletes anything there.
  If a run fails halfway, the user resets the Neon branch in Neon's console and reruns. This keeps
  the AGENTS.md rule that only `rp_greenfield_test` may be wiped by our tooling.
- **After cutover, Neon is the only live copy.** This machine's stack, including `compose.dev.yaml`
  live reload, points at the managed services until the Oracle server takes over. The local
  `postgres` and `papers` volumes become a frozen pre-migration snapshot, kept and never removed,
  but **not** a fallback: switching `.env` back would lose everything written since cutover.
  Automated tests keep using the disposable `rp_greenfield_test` stack only.

## Constraints

- **Neon free storage (0.5–1 GB; Neon's own pages disagree, so check at setup).** Today the database is 33 MB. Each
  chunk costs roughly 3 KB of vector plus its text and page data, so the limit arrives at a few
  hundred papers. Export bodies (up to 100 MB per project) are also stored in Postgres and count
  toward it. Moving them to the object store is the first follow-up when storage gets tight.
- **Latency.** Each search makes several queries; Neon in a distant region multiplies that.
  Neon cold starts add a delay to the first request after idle minutes.
- **Privacy.** Paper text, chunks and vectors are stored at Neon; PDFs at the object store
  provider. Embeddings still never leave the server. ADR 0010's "paper text never leaves the
  server" wording, the Evidence page disclosure and `SECURITY.md` must be updated to say this.
- AGENTS.md rules apply: FastAPI stays authoritative; no Docker volume is removed; destructive
  test setup only on `rp_greenfield_test`; backend and frontend checks run for affected changes.

## Decided in conversation

- Neon for Postgres and vectors; no Chroma.
- Redis stays on the server (Redis Cloud free has no TLS; Upstash counts commands).
- PDFs in object storage; nightly backups to it.
- The user creates Neon and Cloudflare R2 accounts during the build. The plan builds and tests
  everything locally first, then pauses for credentials, then runs the migration, backup upload
  and a restore rehearsal against the real services before the work is called done.
- Embedder unchanged and kept on the server.
- Keep a clear, layered architecture (this document's Architecture section).

## Calls made by Claude (correct if wrong)

- Provider-agnostic S3 adapter; the user chooses R2 or Oracle Object Storage at setup.
  Recommendation: R2, so data does not depend on the same provider as the server.
- PDFs stream through FastAPI rather than presigned URLs (keeps same-origin, CSP and auth unchanged).
- Neon direct endpoint, not the pooled one.
- Quiet-when-idle dispatcher with a 60-minute safety sweep, to stay within Neon's compute allowance.
- Cutover: app stopped during copy; script refuses a non-empty Neon target; local volumes kept as
  a frozen snapshot, not a fallback.
- Backup retention of 14 days; backup runs on the server.
- MinIO in the test compose file for adapter tests.
- New ADR 0011 records the move.

## Left to the builder

- Library details (`boto3` vs. a slimmer S3 client), chunk sizes for streaming, temp-file location.
- Exact backup scheduling mechanism.
- How the migration script is packaged and run (container vs. host).
- Ordering of tasks within the plan.
