# Deploying Factory Floor Traffic & Bay Interlock to Render

This document walks you through deploying the assessment system to Render.com. It covers the free-plan "demo mode" that runs everything in one container, and the paid-mode upgrade where the worker runs on a separate Background Worker dyno.

## 1. Prerequisites

- A GitHub repository with this project's files committed and pushed.
- A Render account (free tier available).
- `git` installed locally.

## 2. Quick push-and-deploy (free plan, demo mode)

Run these commands from your local machine:

```powershell
git init
git add .
git commit -m "initial commit"

# Optional: create the Render service manually via the dashboard, or use the Render CLI:
# render create

# Or the one-shot Render CLI (requires Render account login):
render init   # creates render.yaml (already included)
render services create
```

The included `render.yaml` creates:

- **One PostgreSQL database** (`factory-traffic-db`, free plan).
- **One Web service** (`factory-traffic-console`, free plan) that runs the app, the traffic worker, and seeds Junction A.
- **Automatic HTTPS** via Render's TLS termination.

## 3. What the `render.yaml` does

```yaml
services:
  - type: web
    name: factory-traffic-console
    runtime: python
    plan: free
    buildCommand: bash scripts/render_build.sh
    startCommand: bash scripts/render_start.sh
    healthCheckPath: /api/health
    envVars:
      - key: DJANGO_DEBUG          value: "0"
      - key: DJANGO_SECRET_KEY     generateValue: true
      - key: DJANGO_ALLOWED_HOSTS  value: ".onrender.com,localhost,127.0.0.1"
      - key: DJANGO_SECURE_SSL_REDIRECT  value: "1"
      - key: DJANGO_SECURE_HSTS_SECONDS  value: "31536000"
      - key: SEED_DEMO               value: "1"          # create Junction A if missing
      - key: RUN_WORKER_IN_WEB       value: "1"        # embedded worker (demo mode)
      - key: WORKER_INTERVAL         value: "1"        # worker tick interval (seconds)
      - key: DATABASE_URL            fromDatabase:     # Render injects this
          name: factory-traffic-db
          property: connectionString
      - key: WEB_CONCURRENCY         value: "1"
      - key: WEB_THREADS             value: "4"
```

### Build script (`scripts/render_build.sh`)

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
python manage.py collectstatic --noinput   # copies static/ to staticfiles/
python manage.py migrate --noinput           # creates DB tables (free plan only)
```

### Start script (`scripts/render_start.sh`)

```bash
# Optional: seed Junction A (idempotent)
if [ "${SEED_DEMO:-0}" = "1" ]; then
  python manage.py seed_demo
fi

# If RUN_WORKER_IN_WEB=1 (default in render.yaml):
#   starts one supervised traffic worker process that runs forever.
#   The worker never handles HTTP; it only polls DB deadlines.

# Then starts Gunicorn on Render's $PORT:
gunicorn config.wsgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers "${WEB_CONCURRENCY:-1}" \
  --threads "${WEB_THREADS:-4}" \
  --timeout "${GUNICORN_TIMEOUT:-120}" \
  --access-logfile - --error-logfile -
```

## 4. Access after deploy

| URL | What you see |
|---|---|
| `https://factory-traffic-console.onrender.com/` | Live SCADA console with Junction A selected |
| `https://factory-traffic-console.onrender.com/audit/` | Immutable audit history |
| `https://factory-traffic-console.onrender.com/junctions/` | Junction management |
| `https://factory-traffic-console.onrender.com/api/health` | JSON: DB liveness + worker online status |

The console polls `GET /console/partials/dashboard/?junction=1` every 1000 ms.
The first time the dashboard opens, Junction A is selected and the worker is online.

## 5. Demo data

- `SEED_DEMO=1` creates Junction A (`code=A`) if it does not already exist.
- Junction A starts `AUTOMATIC` mode, controller ONLINE, all directions RED, no active traffic.
- No telemetry or controller ACKs are fabricated; every vehicle and ACK must be sent via the API or Postman collection.

## 6. Paid upgrade: separate Background Worker

When you move to a paid Render plan and want the worker **outside** the web container:

### Step A — Web service

Set these envVars on the web service (render dashboard → Service → Environment):

```text
RUN_WORKER_IN_WEB=0          # <-- disable embedded worker
```

This stops the worker from starting inside the web process.

### Step B — Add a Background Worker service

In the Render dashboard: **New Service → Background Worker**.

Use these settings:

| Field | Value |
|---|---|
| **Name** | `factory-traffic-worker` |
| **Runtime** | `python` |
| **Plan** | `starter` or higher (free plan does not support Background Workers) |
| **Start Command** | `python manage.py run_traffic_worker --interval 1` |
| **Environment** | Inherit from web service **or** add: |
| | `DATABASE_URL` (Render injects this automatically from the shared Postgres) |
| | `DJANGO_SECRET_KEY` |
| | `DJANGO_DEBUG=0` |
| | `DJANGO_ALLOWED_HOSTS=.onrender.com,localhost,127.0.0.1` |
| | `DJANGO_SECURE_SSL_REDIRECT=1` |

Render will provision a second PostgreSQL instance by default. **Do not** use a second DB; instead, share the existing database:

- In the worker service's **Environment**, add: `DATABASE_URL` as a **User-defined variable** and set its value to the connection string from the web service's DB (Render shows it under *Service → Environment variables → DATABASE_URL*). Or simply leave it blank; Render Background Workers auto-inject the shared `DATABASE_URL`.

### Step C — Scale the web service

Once the worker is separate, you can increase `WEB_CONCURRENCY` on the web service (e.g., to 2 or 3) if you need more Gunicorn workers.

### Step D — Migrations on paid plan

On a paid compute plan, **move** the migration step out of the build script and into a `preDeployCommand`:

1. Edit `render.yaml`: change `buildCommand` to `bash scripts/render_build_no_mig.sh` (or just install + collectstatic).
2. Add to the web service: `preDeployCommand: python manage.py migrate --noinput`.

## 7. Production hardening checklist

Before moving from free to paid or from demo to real traffic, add these:

| Check | Command / Action |
|---|---|
| `manage.py check` clean | `.\.venv\Scripts\python.exe manage.py check` |
| Run test suite | `.\.venv\Scripts\python.exe manage.py test tests` |
| Confirm HTTPS | Visit `https://<your-name>.onrender.com/` — the padlock should be valid. |
| Set `ALLOWED_HOSTS` | Already in `render.yaml` as `.onrender.com,localhost,127.0.0.1`. Add your custom domain if needed. |
| CSRF trusted origins | Already in `render.yaml` via `RENDER_EXTERNAL_URL`. |
| Static files served via WhiteNoise | Already configured; `collectstatic` runs on every deploy. |
| Worker heartbeat visible | Dashboard shows `WORKER: ONLINE`. If separate worker, check its logs. |
| Manual override / emergency / ACK | Use the console or Postman collection against the live URL. |
| Database backups | Render automatically backs up managed Postgres (free plan: manual export; paid: automatic). |
| TLS/SSL | Render provides it by default. If `SECURE_SSL_REDIRECT=1`, the app redirects HTTP→HTTPS. |

## 8. Rolling back / troubleshooting

- **Worker not starting:** check the web service logs for `run_traffic_worker` exceptions. The common bug was `KeyError: 'verbose'` — fixed; ensure you use the latest `render_start.sh`.
- **Database migrations fail on free plan:** the build script runs `migrate --noinput`. If you get "already applied" errors, remove the `migrate` line from `render_build.sh` and use `preDeployCommand` instead (paid plan).
- **404 on unknown junction IDs:** the console returns HTTP 404 for `?junction=` IDs that don't exist; this is expected behaviour.
- **Postman collection fails:** import `Factory_Floor_Traffic.postman_collection.json`; it auto-saves `junction_id` and `command_uid`. The happy‑path order is: create junction → telemetry arrival → outstanding commands → ACK.
- **Console shows `WORKER: NOT DETECTED`:** ensure the worker process is running. On the free plan it runs embedded; on paid, it must be the separate Background Worker.

## 9. Repository file layout after deployment prep

```
.
├── README.md                # assessment documentation (119 tests)
├── ENGINEERING_REPORT.md    # this engineering report
├── render.yaml              # Render blueprint
├── requirements.txt         # pinned deps + dj-database-url, gunicorn, whitenoise, psycopg
├── manage.py
├── config/
│   ├── settings.py          # DJANGO_SECRET_KEY, DEBUG, ALLOWED_HOSTS, DATABASE_URL, etc.
│   ├── urls.py
│   ├── wsgi.py
│   └── ...
├── apps/
├── static/                  # CSS/JS for the console
├── templates/console/       # HTMX/vanilla JS SCADA UI
├── scripts/
│   ├── render_build.sh      # pip install + collectstatic + migrate
│   └── render_start.sh      # demo seed + embedded worker + gunicorn
├── db.sqlite3               # created by migrate; replaced by Render Postgres at runtime
└── Factory_Floor_Traffic.postman_collection.json
```

## 10. Common pitfalls

| Pitfall | Fix |
|---|---|
| `--once` flag missing from worker start command | The start script runs the worker in a `while true` loop so it stays alive; do not add `--once`. |
| `DJANGO_SECRET_KEY` not set | Render can generate it (`generateValue: true`) or you set it manually. |
| `ALLOWED_HOSTS` empty → runtime 500 error | Always include `.onrender.com` or your custom domain. |
| Forgetting `collectstatic` | The build script runs it; on paid plan move it to `preDeployCommand`. |
| Worker crashes on `KeyError: 'verbose'` | Already fixed in `render_start.sh` / `run_traffic_worker.py`. Use the latest code. |
| `DATABASE_URL` not injected when using separate Background Worker | Render injects it automatically from the shared PostgreSQL; verify in the worker service's env vars. |
