# Mizan on Cloudflare — migration runbook

This directory contains the Cloudflare Worker/Container gateway for the Mizan
backend. The existing FastAPI + Celery Docker image runs unchanged inside
Cloudflare Containers; Cloudflare replaces DNS/TLS/WAF, reverse proxy, file
storage (R2), secrets, scheduling (Cron Triggers) and CI/CD.

## Current state (2026-12-24)

| Resource | Status |
|---|---|
| Cloudflare account | `Devspark015@gmail.com's Account` — `8954046b088e945db776a085eff8f33b` |
| Workers Paid plan | Active ($5/mo) |
| R2 bucket | `mizan-books` (read/write token verified; CORS policy set via `wrangler r2 bucket cors set` for `https://sad-aqah.app` + `https://www.sad-aqah.app`, GET/HEAD, verified with a presigned GET) |
| Worker + container deployment | **Live** — Worker `mizan-api` version `06eb8e92` deployed with production secrets, 5 cron schedules and route `api.sad-aqah.app/*`. API and worker containers both running (`container instances`: 2 active); `/health` → 200, `/readiness` → `{"status":"ready","checks":{"database":"ok","redis":"ok","celery":"not_checked","push":"ok"}}`, Celery `inspect ping` → 1 node pong. |
| Backend changes | R2 SigV4, FCM JSON env, `/internal/cron/*`, proxy headers, Celery TLS (`ssl_cert_reqs`) fix, queue routing (`task_default_queue=default` + backup route), nightly pg_dump backup, auto container rollout on image change — ruff/tsc clean, tests pass |
| `sad-aqah.app` zone in Cloudflare | **Active** (`candy`/`gannon` nameservers); apex/www proxy to Vercel (frontend), `api.sad-aqah.app/*` now served by the Worker (was 522) |
| R2 S3 API token | **Done** — keys in `.env`, verified against `mizan-books` (list + presign + upload/backup OK) |
| PostgreSQL target | **Done** — PlanetScale Postgres (`aws-eu-central-1-1.pg.psdb.cloud`, ARM64, PostgreSQL 18.7), `DATABASE_URL` in `.env` with `sslmode=require`; Alembic head `d6e7f8a9b0c1`, 61 tables. Starts empty by user's decision (old droplet data not recoverable) |
| Redis target | **Done** — Upstash Redis TLS (`rediss://...upstash.io:6379`), ping verified |
| FCM service-account JSON | **Done** — `secrets/firebase-service-account.json` (project `mizan-97a67`); `.env` points `FCM_SERVICE_ACCOUNT_PATH` at it and push reports `ok` |
| CORS origins | `https://sad-aqah.app,https://www.sad-aqah.app` (frontend is a Flutter web app served by Vercel behind Cloudflare) |
| Nightly DB backups | **Verified** — `backup_database` via worker (`pg_dump` 18.7 → `backups/postgres/mizan-<UTC>.dump` in R2, 30-day retention); two 540 KB archives present in R2 |
| Droplet / legacy data | Old droplet `178.62.88.34` was unreachable on SSH/HTTP/HTTPS; user approved starting with an empty database. Old MinIO files were not migrated |
| Live endpoint sweep (2026-12-24) | **Passed** — 228/228 OpenAPI operations reachable, all admin routes 200 with an admin token, auth flows, upload → presigned download → R2 CORS, WebSocket connect. Three bugs found and fixed: journey history `UNION ALL` types, shadowed literal routes (`/family/invitations`, `/books/bookmarks`), and presigned URLs pointing at the non-browser S3 API host. See *Verification* below |
| Fresh database state | Only the owner account `maya <sumayah4ever@gmail.com>` and the 10 `notification_templates` rows; all test users, families, books and their R2 objects removed |

### Verification notes

- **Presigned URLs** now use the public bucket host
  `mizan-books.<account>.r2.cloudflarestorage.com` with
  `response-content-disposition=inline`. It is public over HTTPS and honours the
  bucket CORS policy (verified: header only for `sad-aqah.app`, absent for other
  origins). Do **not** enable the `r2.dev` URL: while enabled, R2 serves
  `<r2.dev>/<key>` **unsigned and publicly**, which would expose the Postgres
  dumps in `backups/postgres/`. Only set `S3_PUBLIC_ENDPOINT_URL` for a custom
  domain.
- **DB latency**: PlanetScale is remote, so a new connection costs 1.2–4.5 s
  (TCP + TLS + pg handshake) versus ~150 ms for a pooled one. The API warms
  `DB_POOL_WARMUP_CONNECTIONS` (5) connections at startup and reuses LIFO. The
  per-minute keep-alive cron keeps containers up; each container start still
  pays one warm-up.
- **WebSockets**: `wss://api.sad-aqah.app/api/v1/websock/ws/jar/<id>?token=…`
  connects (verified with a fresh token; invalid tokens get 403). `family-jar`
  requires a live family id.

Cloudflare has no managed PostgreSQL or Redis. The Cloudflare-billed choices are
**PlanetScale Postgres** (Cloudflare dashboard → Storage & databases → Postgres &
MySQL / Hyperdrive → Create PlanetScale database) and **Upstash Redis** (Workers
→ Integrations, or Upstash console). Containers connect directly over TLS to
both; Hyperdrive is not required (and does not run inside Containers).

## Architecture

```
Flutter app ──HTTPS/WSS──► Cloudflare edge (DNS, TLS, WAF)
                                │
                       Worker `mizan-api`
                                │  getByName("api") / getByName("worker")
                     Durable Object `MizanContainer`
                    ┌───────────┴────────────┐
                    ▼                        ▼
          Container "api"           Container "worker"
          uvicorn :8000             celery worker (4 queues)
          │  Postgres TLS           │  Postgres TLS
          │  Redis TLS              │  Redis TLS
          │  R2 (SigV4)             │  R2 (SigV4)
          │  Resend / FCM / Aladhan
          ▼
   /internal/cron/* endpoints  ◄── Worker Cron Triggers
```

- One Docker image from the existing `Dockerfile`, started with different
  commands by the same Durable Object class (`api` and `worker` names).
- Celery beat is replaced by five Cloudflare Cron Triggers:
  - `* * * * *` — keep both containers warm (and recreate after a host restart)
  - `*/5 * * * *` — `monitor-celery-queues`
  - `5 0 * * *` — `schedule-daily-prayer-reminders`
  - `0 0 * * 1` — `aggregate-weekly-stats`
  - `17 3 * * *` — `backup-database`: `pg_dump` to `backups/postgres/` in
    `mizan-books`, keeping `BACKUP_RETENTION_DAYS` (default 30) days
- Cron triggers call `/internal/cron/{job}` with `X-Internal-Cron-Secret`
  (`INTERNAL_CRON_SECRET`). The Worker blocks `/internal/*` and `/__internal/*`
  from all public traffic.
- Container env values are passed from Worker bindings/secrets at `start()`.
  Non-secret vars are in `wrangler.jsonc`; everything else must be uploaded as
  Worker secrets.

## Required secrets

Create them in `.env` (or with Wrangler directly), then run:

```bash
python scripts/prepare_cloudflare_secrets.py
npx wrangler secret bulk secrets/cloudflare-secrets.json
rm secrets/cloudflare-secrets.json
```

The script validates that `DATABASE_URL`/`REDIS_URL` are not Docker-internal
hosts, converts an FCM credential file into `FCM_SERVICE_ACCOUNT_JSON`, and
generates `INTERNAL_CRON_SECRET` once and saves it to `.env`.

Worker secrets used by the container:

- `DATABASE_URL` — hosted Postgres TLS URL (e.g. `...?sslmode=require`)
- `REDIS_URL` — Upstash TLS URL (`rediss://...`)
- `JWT_SECRET`, `ACCESS_TOKEN_EXPIRE_MINUTES` (the latter in `wrangler.jsonc`)
- `CORS_ORIGINS` — Flutter web origins (`https://sad-aqah.app,https://www.sad-aqah.app` in local `.env`)
- `APP_URL`, `RESEND_API_KEY`, `FROM_EMAIL`
- `GOOGLE_CLIENT_ID` (and `GOOGLE_CLIENT_SECRET` if set)
- `FCM_SERVICE_ACCOUNT_JSON` — full service-account JSON as one string
- `QF_CLIENT_ID`, `QF_CLIENT_SECRET`, `QF_ENV` (optional, importer only)
- `S3_ACCESS_KEY`, `S3_SECRET_KEY` — R2 S3 API token for `mizan-books`
- `INTERNAL_CRON_SECRET`

Non-secret container env vars already configured in `wrangler.jsonc`:
`APP_NAME`, `ENV`, `ACCESS_TOKEN_EXPIRE_MINUTES`, `APP_URL`, `S3_BUCKET`,
`S3_REGION=auto`, `S3_USE_SSL=true`,
`S3_ENDPOINT_URL=https://8954046b088e945db776a085eff8f33b.r2.cloudflarestorage.com`,
`CONTAINER_INSTANCE_TYPE=basic`, inactivity timeouts.

## Data migration runbook

### 1. R2 (from MinIO)

Create an R2 API token scoped to `mizan-books` with Object Read & Write.
Update `.env`:

```dotenv
S3_ENDPOINT_URL=https://8954046b088e945db776a085eff8f33b.r2.cloudflarestorage.com
S3_ACCESS_KEY=<R2 access key id>
S3_SECRET_KEY=<R2 secret access key>
S3_BUCKET=mizan-books
S3_REGION=auto
S3_USE_SSL=true
```

Copy all objects preserving keys. From the VPS with `rclone` configured:

```bash
rclone copy minio:mizan-books r2:mizan-books --checksum --progress
```

(Or use `mc mirror`, or any S3 sync tool: source endpoint
`http://127.0.0.1:9000`, destination endpoint
`https://8954046b088e945db776a085eff8f33b.r2.cloudflarestorage.com`.)

Stored DB URLs such as `http://minio:9000/mizan-books/<key>` still work because
the app extracts the key after `/mizan-books/` and generates presigned URLs
from the configured S3 client. Verify a sample book download after the switch.
Note: R2 presigned URLs only work on the `*.r2.cloudflarestorage.com` endpoint,
not on custom domains.

If Flutter web loads signed book/page images through CanvasKit/fetch (rather
than plain image tags), add an R2 bucket CORS policy allowing `GET`/`HEAD` from
`https://sad-aqah.app` and `https://www.sad-aqah.app` (R2 → bucket `mizan-books`
→ Settings → CORS Policy, or `s3.put_bucket_cors`). Server-side uploads through
the API do not need CORS.

### 2. PostgreSQL

Create the hosted database and set `DATABASE_URL` in `.env` to its TLS URL.
On the VPS take a dump and restore it:

```bash
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  --format=custom --no-owner --no-privileges > mizan.dump

# from a machine with network access to the new database
docker run --rm -i -e PGPASSWORD='<password>' postgres:17-alpine \
  pg_restore --no-owner --no-privileges --clean --if-exists \
  --dbname "$NEW_DATABASE_URL" < mizan.dump

DATABASE_URL="$NEW_DATABASE_URL" uv run alembic upgrade head
```

Confirm `alembic current` matches `alembic heads` (24 migrations). Run the API
test suite against a copied database if possible.

### 3. Redis (Upstash)

Create the Upstash database with TLS and set `REDIS_URL` to the `rediss://` URL
(include query params if Upstash shows them). Redis holds cache, rate limits,
Celery broker/results, WebSocket pub/sub and monitor counters — no data needs
to be carried over. Queued Celery tasks are discarded on cutover, so drain the
old worker first.

### 4. Deploy

```bash
npm ci
npx wrangler deploy
```

First deploy takes several minutes while Cloudflare provisions the container
image. Check:

```bash
npx wrangler containers list
curl https://mizan-api.devspark015.workers.dev/health
curl https://mizan-api.devspark015.workers.dev/readiness
```

On `workers.dev` you can test auth, uploads, presigned URLs, WebSockets
(`wss://mizan-api.devspark015.workers.dev/api/v1/...`) and run k6 against the
staging URL before touching DNS.

The Durable Object compares `container.inspect().image` with the newly deployed
`container.images.base` on each cron/keepalive and restarts a container whose
image changed, so `wrangler deploy` rolls API and worker containers within about
a minute without any manual restart.

### 5. Cutover

`sad-aqah.app` is already an active Cloudflare zone with proxied DNS records
(apex/www -> Vercel frontend; `api` -> old droplet, currently 522). The Worker
route `api.sad-aqah.app/*` is declared in `wrangler.jsonc`, so the first real
`npx wrangler deploy` switches `api.sad-aqah.app` from the dead droplet to the
Worker without editing DNS.

1. Upload the real secrets (`prepare_cloudflare_secrets.py` + `wrangler secret
   bulk`) before deploying the routed Worker.
2. Run `npx wrangler deploy` (uses `wrangler.jsonc` including the route).
3. Verify `/health`, `/readiness`, login, Google OAuth redirect
   (`https://api.sad-aqah.app`), FCM push, booking/pages upload, family events
   and WebSockets. Watch Worker/Container logs in the dashboard.
4. If the old beat process ever comes back online, stop it before kicking off
   Cloudflare crons so reminders are not dispatched twice.
5. Optional later: move the Flutter web frontend from Vercel to Cloudflare
   Pages (needs a Pages build/deploy job and DNS changes via dashboard because
   the current OAuth token has `zone` read only).

### 6. Rollback

Keep the VPS and its Postgres/Redis/MinIO data intact (stopped or still
running) for at least 1–2 weeks. Rollback = point `api.sad-aqah.app` back to
the droplet (proxied A record `178.62.88.34` or remove the Worker custom
domain and restore Name.com DNS). Writes made to the new Postgres after cutover
must be merged back if you roll back for long.

## CI/CD

`.github/workflows/deploy-cloudflare.yaml` is `workflow_dispatch` for now. It
runs tests, applies Alembic migrations with the `DATABASE_URL` GitHub secret,
runs `npx wrangler deploy`, and smoke-tests the Worker URL. Required GitHub
secrets: `CLOUDFLARE_API_TOKEN` (from the "Edit Cloudflare Workers" template
plus **Account → Containers → Edit**; the token must have Account: Workers
Scripts/Containers edit, Account Settings read, Zone: Workers Routes edit,
User: User Details/Memberships read), `CLOUDFLARE_ACCOUNT_ID`
(`8954046b088e945db776a085eff8f33b`), `DATABASE_URL` (the PlanetScale
`postgresql://...sslmode=require` URL). `CLOUDFLARE_ACCOUNT_ID` and
`DATABASE_URL` were added on 2026-12-24; `CLOUDFLARE_API_TOKEN` still has to be
created in the Cloudflare dashboard. The workflow file and `cloudflare/` /
`wrangler.jsonc` / `package*.json` are not committed yet, so they must be
committed and pushed before GitHub can run it. After cutover, uncomment the
`push: main` trigger and remove/disable the old SSH deploy in `cd.yaml`.

## Cost / operations notes

- Containers bill while running; the keepalive cron keeps both `basic`
  (1 GiB) containers warm 24/7. Lower `CONTAINER_INSTANCE_TYPE` to `lite` for
  the worker if memory permits, or remove it from the keepalive cron to use
  scale-to-zero with cold-start latency.
- A container host restart stops containers; the every-minute cron recreates
  them automatically. In-flight WebSockets reconnect after restart.
- Upstash pay-per-command pricing can get expensive with Celery polling; use a
  fixed plan and watch command counts.
- Cloudflare Workers logs (Observability) replace `docker compose logs`;
  `/metrics` and `/readiness` remain available on the API container.
- Wrangler OAuth tokens expire after about one hour. A container deploy that
  pushes a large image can outlive the token and fail with `Unauthorized` at
  `containers/image-preparations`; run `npx wrangler whoami` first to refresh
  the token, or use a scoped API token in CI. If the registry push fails with
  `broken pipe` through Docker Desktop's proxy, simply re-run `wrangler deploy`
  (already-pushed layers are reused).
