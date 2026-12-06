# Factory Floor Traffic & Bay Interlock System

Live link - https://factory-floor-traffic-and-bay-interlock.onrender.com
Production-minded reference implementation for the **CSI Smart Tech backend internship assessment (V3)**. It combines a framework-agnostic traffic state machine, deterministic scheduling, idempotent telemetry ingestion, a simulated PLC controller boundary, append-only audit history, crash recovery and an industrial operator console.

| | |
|---|---|
| **Stack** | Python 3.12+ · Django 6 · Django REST Framework · SQLite (PostgreSQL-ready) · Django Templates + HTMX + vanilla JS |
| **Architecture** | Transport → services → framework-free domain engine → ORM |
| **Tests** | 119 Django tests, including real threaded SQLite concurrency tests |
| **Console** | `/` live SCADA view · `/audit/` filterable history · `/junctions/` dynamic junction management |
| **API collection** | [`Factory_Floor_Traffic.postman_collection.json`](Factory_Floor_Traffic.postman_collection.json) |

> **Simulation disclaimer.** `seed_demo` creates a clearly labelled demo junction. No telemetry, ACK or signal change is fabricated by the UI. Every button in the console calls the same public HTTP API documented here.

---

## Contents

1. [Quick start](#1-quick-start)
2. [Architecture & separation](#2-architecture--separation)
3. [Technology & repository map](#3-technology--repository-map)
4. [Persistence model](#4-persistence-model)
5. [Safety invariants & state machine](#5-safety-invariants--state-machine)
6. [Deterministic scheduling & scoring](#6-deterministic-scheduling--scoring)
7. [Non-blocking transition lifecycle](#7-non-blocking-transition-lifecycle)
8. [Idempotent telemetry ingestion](#8-idempotent-telemetry-ingestion)
9. [Operator commands, emergency & manual arbitration](#9-operator-commands-emergency--manual-arbitration)
10. [Controller adapter & fail-safe matrix](#10-controller-adapter--fail-safe-matrix)
11. [Concurrency strategy & limits](#11-concurrency-strategy--limits)
12. [Crash recovery protocol](#12-crash-recovery-protocol)
13. [Audit history](#13-audit-history)
14. [HTTP API reference](#14-http-api-reference)
15. [Operator console](#15-operator-console)
16. [Testing](#16-testing)
17. [Assumptions, questions & trade-offs](#17-assumptions-questions--trade-offs)
18. [Implementation status & next steps](#18-implementation-status--next-steps)
19. [AI / tool usage](#19-ai--tool-usage)
20. [Limitations & production hardening](#20-limitations--production-hardening)

The six mandated assessment sections map to **2 + 11** (architecture/concurrency), **5 + 6** (scheduling/state machine), **12** (crash recovery), **17** (assumptions), **18** (status), and **19** (AI usage).

---

## 1. Quick start

### Prerequisites
- Python **3.12+** (tested on 3.13.2)
- No Node.js, no build step, no external services

### Install and run

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

python manage.py migrate
python manage.py seed_demo

# Terminal A — database-backed transition worker (required for progress)
python manage.py run_traffic_worker --interval 1

# Terminal B — web application
python manage.py runserver 127.0.0.1:8000
```

Open:

- **Operator console:** <http://127.0.0.1:8000/>
- **Audit history:** <http://127.0.0.1:8000/audit/>
- **Junction management:** <http://127.0.0.1:8000/junctions/>
- **Health:** <http://127.0.0.1:8000/api/health>

The HTTP process never advances timers. Without `run_traffic_worker`, the console honestly shows `WORKER: NOT DETECTED` and transitions do not advance.

### Tests

```powershell
.\.venv\Scripts\python.exe manage.py test tests
```

The suite uses `tests/test_db.sqlite3`, not an in-memory database, so the threaded `TransactionTestCase` tests exercise real SQLite file locking.

### Useful commands

```powershell
python manage.py run_traffic_worker --once            # recovery + one tick
python manage.py run_controller_simulator --help      # separate PLC simulator process
python manage.py seed_demo --code B --name "Bay B"    # another explicitly seeded junction
```

---

## 2. Architecture & separation

```
┌─────────────────────────────┐        ┌──────────────────────────────┐
│ Operator console             │        │ PLC / controller simulator    │
│ Django templates + HTMX      │        │ separate process or Postman  │
│ HTML polling every 1 s       │        │ POST /api/controller/ack     │
└──────────────┬───────────────┘        └──────────────┬───────────────┘
               │ HTTPS/JSON, no direct signal writes   │
               ▼                                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Transport layer — DRF APIViews + Django console views                │
│ Validation, response envelope, no domain mutation                     │
└──────────────────────────────┬───────────────────────────────────────┘
                               ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Application services — apps/traffic/services.py, telemetry/services  │
│ Transactions, row-lock acquisition, audit records, fail-safe         │
└──────────────────────────────┬───────────────────────────────────────┘
                               ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Domain engine — framework-free                                       │
│ state_machine.py · priority.py · scheduler.py                        │
│ Safety invariants, clearance plan, deterministic score, decisions    │
└──────────────────────────────┬───────────────────────────────────────┘
                               ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Persistence — Django ORM · SQLite (dev) / PostgreSQL (switchable)    │
│ Junction, Signal, presence, transitions, commands, append-only audit │
└──────────────────────────────────────────────────────────────────────┘
```

**Rules enforced by the code layout**

- Domain modules import only the standard library and shared constants. They are importable and testable without HTTP, templates or a browser.
- HTTP handlers never call `time.sleep()`. They only persist facts/intents and return. All timer advancement is performed by the worker against database deadlines.
- Clients cannot write signal states. The only public signal-changing endpoints are:
  - telemetry facts (`VEHICLE_ARRIVED`, `VEHICLE_CLEARED`);
  - operator intents (`MANUAL_GREEN_REQUEST`, `RETURN_TO_AUTOMATIC`, `EMERGENCY_REQUEST`);
  - controller ACK payloads from the PLC boundary.
- `desired_state` and `actual_state` are separate database columns and are displayed independently. Desired changes are worker decisions; actual changes only come from an ACK payload.
- The console is a client of the same API used by Postman. It contains no shadow state machine.

---

## 3. Technology & repository map

```
apps/
  common/        response envelope, domain errors, locking helpers, SQLite hardening, health
  junctions/     Junction/Direction/Signal models, create service, read models, API + console views
  telemetry/     idempotent event models + ingestion service
  traffic/       state_machine.py, priority.py, scheduler.py, services.py, models, worker command
  controllers/   heartbeat service, ACK API, standalone simulator command
  audit/         immutable audit model + query views
config/          settings, URL wiring, WSGI/ASGI
templates/console/
  base.html, dashboard.html, _dashboard.html
  audit.html, _audit_table.html, junctions.html
static/
  css/console.css, js/console.js, js/htmx.min.js
tests/           119 tests across 11 modules
Factory_Floor_Traffic.postman_collection.json
requirements.txt
ENGINEERING_REPORT.md
```

Dependency choice is deliberately minimal: Django, DRF and the standard library. HTMX is vendored as a single static file. Chart.js is not needed; the intersection is rendered with accessible HTML/CSS so it works without JavaScript charting.

---

## 4. Persistence model

| Model | Purpose | Important constraints |
|---|---|---|
| `Junction` | Mode, controller status, active axis, timings, optimistic `version` | Dynamic creation; no hardcoded Junction A |
| `JunctionDirection` | Per-direction axis and enabled flag | Four rows per junction |
| `Signal` | Independent `desired_state` / `actual_state` | Unique `(junction, direction)` |
| `TelemetryEvent` | Every received telemetry fact and its outcome | Globally unique `event_id` |
| `VehiclePresence` | One active queue presence per vehicle | Partial unique `(junction, vehicle_id)` where `is_active` |
| `VehicleSequence` | Last accepted sequence per vehicle | Used for out-of-order rejection |
| `Transition` | Clearance lifecycle | **Partial unique one active transition per junction** |
| `OperatorCommand` | Operator intent + arbitration outcome | Persisted even when rejected |
| `ControllerCommand` | Immutable-ish command envelope to PLC | `command_uid` UUID, expiry, response payload |
| `AuditEvent` | Append-only operational history | Model/queryset reject update/delete |
| `WorkerHeartbeat` | Worker liveness and recovery report | Console marks online only if ≤ 5 s old |

Queues are **never stored as mutable counters**. They are derived from active `VehiclePresence` rows. This is why concurrent or duplicate clears can never produce a negative queue.

Migrations are committed for every app. `python manage.py migrate` is the only schema setup required.

### SQLite and PostgreSQL

- Development uses SQLite with `transaction_mode=IMMEDIATE`, WAL, `busy_timeout=20000`, `synchronous=NORMAL`.
- `DJANGO_DB=postgres` switches to PostgreSQL using `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`.
- All locking code uses Django's `select_for_update()` and `transaction.atomic()`; no SQLite-only locking primitive is used by the domain. See [§11](#11-concurrency-strategy--limits) for the honest differences.

---

## 5. Safety invariants & state machine

`apps/traffic/state_machine.py` is the single authority. Every desired snapshot, actual snapshot and controller ACK passes through it before persistence.

### Hard invariants

1. **No conflicting green.** NORTH/SOUTH and EAST/WEST can never be GREEN simultaneously.
2. **At most one non-RED axis.** A RED/YELLOW diagonal release is also forbidden. Only one axis may be GREEN or YELLOW at a time.
3. **No direct GREEN → GREEN.** Changing release axis requires `YELLOW → ALL_RED → GREEN`.
4. **GREEN only after confirmed ALL_RED.** The `ACTIVATE_GREEN` phase refuses to issue GREEN unless the PLC-confirmed actual state is all RED. A desired all-red is not enough.
5. **No partial axis green.** Both directions on the released axis must be GREEN; a single-direction green is rejected.
6. **Actual state is never fabricated.** A controller timeout, NACK, OFFLINE, mismatch or unsafe readback cancels intent and demands ALL_RED; it does not copy desired into actual.

### Legal desired-state edges

| Previous | Next | Allowed |
|---|---|---|
| Anything | Same state | Yes |
| Anything | ALL_RED | Yes |
| GREEN axis X | YELLOW on X | Yes |
| ALL_RED | YELLOW on target | Yes |
| ALL_RED | GREEN on target | Yes (worker only after YELLOW + ALL_RED dwell) |
| GREEN/YELLOW axis X | GREEN axis Y | **No** |
| YELLOW axis X | YELLOW axis Y | **No** |
| Partial green on one axis | — | **No** |
| Conflicting greens | — | **No** |

The clearance plan is built from the current **desired** snapshot:

```text
current release (or target if idle)
        │
        ▼
YELLOW on current axis (all other directions RED)
        │  yellow_seconds
        ▼
ALL RED
        │  all_red_seconds
        ▼
GREEN on target axis
```

Even an idle all-RED junction receives an amber pre-warning before its first GREEN. This is intentionally more conservative than starting directly from RED and gives a uniform observable sequence.

---

## 6. Deterministic scheduling & scoring

`apps/traffic/priority.py` uses integer arithmetic only, so identical inputs produce identical decisions independent of database ordering.

### Formula

For a direction `d` with active queued vehicles:

```text
Q(d)                 = number of active vehicles on direction d
priority(v)          = EMERGENCY 1000 · TRUCK 300 · FORKLIFT 150 · EMPLOYEE_VEHICLE 50
oldest_wait(d)       = now − arrived_at of the oldest vehicle on d, in seconds
starvation_bonus(d)  = 15 × max(0, oldest_wait(d) − 60)

S(d) = 20·Q(d)
     + Σ priority(v) for v on d
     + 2·oldest_wait(d)
     + starvation_bonus(d)
```

Because both directions on an axis can legally move together, the axis score is:

```text
S(axis) = Σ S(d) for d on that axis
```

### Worked example

North has 2 trucks and 1 forklift, oldest wait 90 s:

```text
S(NORTH) = 20·3 + (300 + 300 + 150) + 2·90 + 15·(90 − 60)
         = 60 + 750 + 180 + 450
         = 1440
```

### Decision policy

1. **Emergency first.** Any active `EMERGENCY` vehicle on a non-active axis produces `PREEMPT`. Emergency bypasses minimum-green and hysteresis but **never bypasses YELLOW → ALL_RED → GREEN**.
2. **No traffic** → `NONE`.
3. **Idle with traffic** → `START` on the highest-scoring waiting axis.
4. **Active axis empty** → switch after `min_green_seconds`.
5. **Maximum green starvation guard** → after `max_green_seconds`, yield if any vehicle waits on the other axis, regardless of score.
6. **Hysteresis** → a challenger must beat the active axis by at least **150 points** after minimum green. This avoids flapping between similar queues.
7. **Tie-breaks** are fixed: higher axis score, then more emergency vehicles, then `NS` before `EW`; within an axis, higher direction score, then more emergencies, then `NORTH, SOUTH, EAST, WEST`.

Starvation protection is structural, not probabilistic: the maximum-green guard eventually forces a yield, and the wait-time bonus makes a long-waiting low-priority axis win ordinary comparisons earlier.

---

## 7. Non-blocking transition lifecycle

No HTTP request advances time. The worker (`apps/traffic/scheduler.py`) polls database deadlines.

### Transition states

```text
PENDING ──dispatch phase──▶ WAITING_ACK ──ACK──▶ IN_PROGRESS
   ▲                                                  │
   └──────────── phase_due_at reached ◀───────────────┘
                                                       │
                                       ACTIVATE_GREEN ACK
                                                       ▼
                                                  COMPLETED
```

Terminal failure states: `CANCELLED`, `FAILED`, `EXPIRED`.

### Phase mechanics

| Phase | Worker writes desired | Command | On ACK |
|---|---|---|---|
| `CLEAR_YELLOW` | YELLOW on the axis being cleared (or target from idle) | `SET_SIGNALS` | `IN_PROGRESS`, due at `now + yellow_seconds` |
| `ALL_RED` | All four RED | `SET_SIGNALS` | `IN_PROGRESS`, due at `now + all_red_seconds` |
| `ACTIVATE_GREEN` | GREEN on target axis if **actual is all RED** | `SET_SIGNALS` | `COMPLETED`, `active_axis` set from actual |

Key details:

- `phase_due_at` is persisted. A process restart cannot "forget" a deadline, but see [§12](#12-crash-recovery-protocol) for stale rejection.
- The ACK is what starts the dwell timer. Sending a command does not start it.
- A GREEN command is never dispatched while the controller still reports YELLOW/GREEN on any direction; the service cancels, fails safe and records the interlock.
- `active_axis` is derived from confirmed actual GREEN, never from desired.

### Worker tick order

`run_tick()` performs, in order:

1. Manual override expiry.
2. Controller command deadline expiry → TIMEOUT + fail-safe.
3. Due transition phases (ordered by `phase_due_at`, bounded to 100).
4. Apply the next queued manual command after a transition completes.
5. Automatic/emergency scheduling per active junction.

The worker writes a heartbeat with tick duration and action count. The console considers it online only if the heartbeat is at most 5 seconds old.

---

## 8. Idempotent telemetry ingestion

`POST /api/telemetry/events`

Required payload:

```json
{
  "event_id": "globally-unique-id",
  "vehicle_id": "TRUCK-17",
  "vehicle_type": "EMERGENCY | TRUCK | FORKLIFT | EMPLOYEE_VEHICLE",
  "sequence_no": 1,
  "timestamp": "2026-12-07T10:00:00Z",
  "junction_id": 1,
  "direction": "NORTH | SOUTH | EAST | WEST",
  "event_type": "VEHICLE_ARRIVED | VEHICLE_CLEARED"
}
```

### Processing guarantees

- **Idempotency:** `event_id` is globally unique. A duplicate is returned with HTTP 200, `meta.duplicate=true`, and no state change. The check is repeated while holding the per-junction lock to close the race between the optimistic lookup and insert.
- **Out-of-order sequence:** the last accepted `sequence_no` is stored per `(junction, vehicle_id)`. A lower/equal sequence is persisted with status `STALE_SEQUENCE`, returns HTTP 409, and does not mutate the queue.
- **No negative queues:** clears deactivate an active presence row; a second clear finds nothing and returns `NO_MATCHING_VEHICLE` (HTTP 200). Counters are never decremented.
- **No duplicate active presence:** a partial unique constraint plus locked lookup allows at most one active presence per `(junction, vehicle_id)`. A duplicate arrival returns `VEHICLE_ALREADY_PRESENT`.
- **Direction safety:** telemetry for a disabled direction is rejected with HTTP 400. A clear for a vehicle queued on a different direction returns `DIRECTION_MISMATCH` (HTTP 409).
- **Atomicity:** event persistence, sequence update, presence mutation, queue audit and outcome status are one transaction under the junction lock.
- **Every event is persisted**, including rejected and duplicate outcomes.

| Outcome | HTTP | Queue changed |
|---|---|---|
| `APPLIED` | 201 | Yes |
| duplicate `event_id` | 200 | No |
| `STALE_SEQUENCE` | 409 | No |
| `DIRECTION_MISMATCH` | 409 | No |
| `NO_MATCHING_VEHICLE` | 200 | No |
| `VEHICLE_ALREADY_PRESENT` | 200 | No |
| malformed / unknown values | 400 | No |

---

## 9. Operator commands, emergency & manual arbitration

`POST /api/junctions/{id}/commands` accepts **intents**, never raw signal states.

### Command types

- `MANUAL_GREEN_REQUEST` (`direction` required)
- `EMERGENCY_REQUEST` (`direction` required)
- `RETURN_TO_AUTOMATIC` (no direction)

### Manual arbitration policy

| Situation | Result |
|---|---|
| No active transition, axis not green | `ACCEPTED`, creates `MANUAL_GREEN_REQUEST` clearance, mode `MANUAL` |
| Axis already confirmed green | `COMPLETED`, mode `MANUAL`, expiry set |
| Active transition already targets this axis | `ACCEPTED`, no second transition |
| Active transition targets the other axis | `QUEUED`, mode `MANUAL`; applied after the safe transition |
| Newer conflicting manual request arrives | New command `QUEUED`; older queued manual becomes `SUPERSEDED` |
| Junction is `DEGRADED`/`FAIL_SAFE` | `REJECTED` with `RECOVERY_REQUIRED` |
| Controller `OFFLINE` | `REJECTED` with `CONTROLLER_OFFLINE` |
| Emergency mode active | `REJECTED` with `EMERGENCY_ACTIVE` |
| `expected_version` does not match | `REJECTED` with HTTP 409 and an audit record; optimistic concurrency |
| Manual override expires | Worker cancels the active manual transition, sets mode `AUTOMATIC`, records `MANUAL_EXPIRED` |

`RETURN_TO_AUTOMATIC` supersedes queued manual commands. From `DEGRADED`/`FAIL_SAFE` it additionally requires the controller to be `ONLINE`, but a heartbeat alone does not change actual signals or clear the reason.

### Emergency policy

- Emergency outranks automatic and manual scheduling.
- A conflicting in-flight transition is cancelled and replaced by a normal `YELLOW → ALL_RED → GREEN` sequence. Clearance is never skipped.
- Mode becomes `EMERGENCY`; `mode_before_emergency` is stored.
- Manual green is rejected while emergency mode is active.
- When the emergency presence clears, the worker restores the prior mode only after the emergency service/clearance has completed. If the prior mode was `AUTOMATIC`, normal scheduling resumes.
- Emergency can be triggered by telemetry (`vehicle_type=EMERGENCY`) or an explicit `EMERGENCY_REQUEST` intent.

All commands are persisted, including rejected ones, so operators and auditors can see what was attempted.

---

## 10. Controller adapter & fail-safe matrix

`POST /api/controller/ack` is the simulated PLC boundary.

```json
{
  "command_uid": "UUID",
  "outcome": "ACK | NACK | OFFLINE | DELAYED",
  "actual_signals": {"NORTH": "RED", "SOUTH": "RED", "EAST": "YELLOW", "WEST": "YELLOW"},
  "reason": "optional",
  "delay_seconds": 3,
  "controller_id": "PLC-SIM-1"
}
```

### ACK semantics

- If `actual_signals` is **omitted**, the endpoint interprets this as “the simulator applied the commanded state”. This is explicitly a simulation convenience, used by the console and Postman.
- If `actual_signals` is supplied, all four directions are required. The payload is validated for conflicting greens and compared with the command's desired signals.
- A mismatch is not accepted silently. The command becomes `NACKED`, the transition fails, desired becomes ALL_RED and the junction degrades/fails safe.
- A conflicting GREEN readback engages `FAIL_SAFE` and records `SAFETY_VIOLATION`.
- A valid ACK is the **only** path that writes `actual_state`.
- Repeated/terminal ACKs are idempotent: they return the command with `meta.already_processed=true` and do not mutate state.

### Failure matrix

| Event | Desired | Actual | Mode | Scheduling |
|---|---|---|---|---|
| Valid ACK | Command states | ACK payload | unchanged | Continues |
| ACK mismatch | ALL_RED | unchanged | `DEGRADED` | Blocked until recovery |
| Unsafe ACK (conflicting greens) | ALL_RED | unchanged (reported payload audited) | `FAIL_SAFE` | Blocked |
| `NACK` | ALL_RED | unchanged | `DEGRADED` | Blocked |
| `OFFLINE` | ALL_RED | unchanged | `DEGRADED`, controller `OFFLINE` | Blocked |
| Command timeout | ALL_RED | unchanged | `DEGRADED` | Blocked |
| `DELAYED` | unchanged | unchanged | unchanged | Waits for final ACK; new expiry |
| Heartbeat `ONLINE` | unchanged | unchanged | unchanged | Does not unblock until `RETURN_TO_AUTOMATIC` |
| Heartbeat `OFFLINE` | unchanged | unchanged | unchanged | Scheduler refuses new transitions |

Recovery sequence: heartbeat `ONLINE` → `RETURN_TO_AUTOMATIC`. Fail-safe cancellation always persists desired ALL_RED and a `FAIL_SAFE_ALL_RED` controller command. Actual state remains whatever the PLC last confirmed; this is deliberate.

---

## 11. Concurrency strategy & limits

### Locking protocol

Every state-changing operation runs inside `transaction.atomic()` and acquires locks in this fixed order:

```text
Junction row  →  Transition / ControllerCommand / OperatorCommand row
```

The junction row is the serialization point for one intersection. This avoids the classic PostgreSQL deadlock where one transaction locks a command then a junction while another does the reverse.

### Additional protections

- **Partial unique constraint** on active transitions prevents two simultaneous clearance plans for one junction.
- **Partial unique constraint** on active vehicle presence prevents duplicate queue entries.
- **Unique `event_id`** makes ingestion idempotent under concurrency.
- **Optimistic versioning** on `Junction` (`version` + optional `expected_version`) rejects stale operator commands with HTTP 409.
- **Locked re-checks** after acquiring the junction lock close time-of-check/time-of-use windows.
- **No in-memory scheduler state.** Two worker processes cannot each hold a private copy of the phase timer; deadlines live in the database.

### SQLite honesty

SQLite is a single-writer database. `select_for_update()` is a no-op there; serialization is provided by `BEGIN IMMEDIATE` plus `busy_timeout=20s`. WAL improves read concurrency but does not create multi-writer capacity. The trade-off is accepted for a self-contained assessment deployment.

The threaded tests use `tests/test_db.sqlite3` to exercise real file locking. On PostgreSQL, the same code uses real row-level locks and scales to concurrent writers. This design has not been load-tested against a production PostgreSQL instance in this submission.

### Multiple workers

The code is safe against duplicate scheduling due to locks and constraints, but production should run **one active scheduler worker** per deployment (or use leader election). The heartbeat table shows the latest worker; it is not a distributed lock.

---

## 12. Crash recovery protocol

`python manage.py run_traffic_worker` calls `recover()` before its first tick. `recover()` is also directly testable and idempotent.

### What persists

- Mode, controller status, active axis/since, timings and optimistic version.
- Desired and actual signals in separate rows.
- Queues as active vehicle presences.
- Transition phase and `phase_due_at`.
- Controller commands with expiry and response payloads.
- Operator commands and append-only audit history.
- Worker heartbeat and the latest recovery report.

### Recovery steps

1. **Expire overdue controller commands** using the same timeout path as normal operation → `CONTROLLER_TIMEOUT` + failed transition + desired ALL_RED + DEGRADED.
2. For each junction, validate desired and actual snapshots.
   - Unsafe stored state → `FAIL_SAFE`, desired ALL_RED, audit record.
3. Inspect active transitions:
   - `WAITING_ACK` with no outstanding command → fail the transition, engage fail-safe.
   - Any phase whose deadline is overdue beyond the grace window → **cancel/expire, never apply late**.
   - GREEN activation uses a stricter **5-second** grace; other phases use `TRAFFIC_RECOVERY_GRACE_SECONDS` (default 30 s).
4. Reconcile `active_axis` from **actual** greens only. If actual is all RED, active axis becomes `None`.
5. Dormant divergence (desired ≠ actual, no active transition, no outstanding command) → degrade rather than silently rewriting actual.
6. Write a `RECOVERY` audit row containing before/after states and issues, and store the report on the worker heartbeat.

This means a crash during GREEN does not cause the system to “finish” an overdue yellow/all-red step blindly. The safe outcome is to stop scheduling, demand ALL_RED, and require an operator recovery.

---

## 13. Audit history

`AuditEvent` is append-only by construction:

- No update or delete API exists.
- `AuditEvent.save()` rejects updates once the row exists.
- `AuditEvent.delete()` and queryset `update()`/`delete()`/`bulk_update()` raise `ImmutableAuditError`.
- Rows record `previous_state`, `new_state`, actor, direction, mode, transition id, operator command id, controller command UUID and free-form metadata.

History is filterable by `event_type`, `direction`, `mode`, `since`, with `limit`/`offset`:

- `GET /api/junctions/{id}/history`
- `GET /api/audit/junctions/{id}/history` (module-boundary alias)
- Console: `/audit/?junction=...`

The console renders the newest 200 rows and filters through an HTMX partial, so the result table updates without a page reload. Invalid filter values are ignored (or rejected by the API serializer with a 400 envelope), never used raw in a query.

---

## 14. HTTP API reference

All JSON responses use one of these envelopes:

```json
{ "data": ..., "meta": { ... } }
```

```json
{ "error": { "code": "VALIDATION_ERROR", "message": "...", "details": {} } }
```

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | DB liveness + worker heartbeat |
| `GET` | `/api/junctions` | Junction overview list |
| `POST` | `/api/junctions` | Create/configure a junction dynamically |
| `GET` | `/api/junctions/{id}` | Full console snapshot |
| `GET` | `/api/junctions/{id}/commands` | Operator command log (`status`, `limit`) |
| `POST` | `/api/junctions/{id}/commands` | Submit an operator intent |
| `GET` | `/api/junctions/{id}/history` | Filterable immutable audit history |
| `GET` | `/api/junctions/{id}/transitions` | Transition list (`active=true`) |
| `POST` | `/api/telemetry/events` | Idempotent telemetry ingestion |
| `POST` | `/api/controller/ack` | ACK / NACK / OFFLINE / DELAYED |
| `POST` | `/api/controller/heartbeat` | Controller availability |
| `GET` | `/api/controller/commands` | PLC command queue (`status=OUTSTANDING`) |
| `GET` | `/api/audit/junctions/{id}/history` | History alias |

### Create junction

```json
{
  "code": "JCT-B2",
  "name": "Bay 2 cross-aisle",
  "location": "Plant 1",
  "actor": "operator",
  "enabled_directions": ["NORTH", "SOUTH", "EAST", "WEST"],
  "timings": {
    "yellow_seconds": 5,
    "all_red_seconds": 2,
    "min_green_seconds": 8,
    "max_green_seconds": 45,
    "manual_override_seconds": 120,
    "command_timeout_seconds": 15
  }
}
```

Validation bounds: yellow/all-red 1–30 s; min green 1–120 s; max green 5–600 s; manual expiry 10–3600 s; ACK timeout 3–120 s; `min_green_seconds < max_green_seconds`. Codes are 1–20 characters (`A-Z`, `0-9`, space, `_`, `-`) and must start alphanumeric.

### Postman

Import `Factory_Floor_Traffic.postman_collection.json`. It contains 24 requests in six folders:

1. Health
2. Junctions (create/list/detail/transitions/commands)
3. Telemetry (arrival/clear/duplicate)
4. Operator commands (manual/emergency/return/version conflict)
5. Controller simulation (heartbeat, outstanding list, ACK/NACK/OFFLINE/DELAYED)
6. Audit/history

Test scripts save `junction_id` and `command_uid` automatically. The intended happy-path order is: **Create junction → Telemetry arrival → Outstanding commands → ACK**. The worker must be running for a command to be dispatched.

---

## 15. Operator console

### Live dashboard (`/`)

- Industrial dark SCADA aesthetic, responsive down to mobile widths.
- Junction selector (dynamic; no hardcoded Junction A).
- Status strip: mode, controller status/id, active release, queued vehicles, worker heartbeat, junction version.
- Visual four-way intersection with **separate REQ (desired) and ACT (PLC-confirmed)** lamp rows per approach.
- Queue counts, oldest wait, vehicle-type mix, queue summary table.
- Clearance phase track, transition origin/target/next deadline, last controller command and expiry countdown.
- Emergency, degraded and safety-violation banners.
- Recent audit activity.

Polling: HTMX fetches `/console/partials/dashboard/?junction={id}` every 1000 ms into `#dashboard-panel`. Network failures show a dismissible global banner and automatically retry.

### Simulation panel

All buttons perform real API calls and log method, status and latency:

- Simulate arrival / clearance (session remembers arrived vehicle IDs per direction).
- Emergency arrival (`EMERGENCY` vehicle type).
- Manual GREEN request / return to automatic.
- Controller ACK pending / NACK / OFFLINE / DELAYED ACK / ONLINE heartbeat.
- **Concurrent stress test:** fires truck arrival, emergency arrival, manual override and forklift arrival concurrently, then polls for an outstanding command (up to 1.6 s) and ACKs it. The request log shows the real statuses and total elapsed time. No frontend state is faked.

### Audit (`/audit/`)

- Immutable table with time, event type, direction, mode, state change, actor, links and JSON metadata.
- Filters by event type, direction and mode; HTMX updates the table without a reload.
- 200-row cap with a clear notice.

### Junction management (`/junctions/`)

- Inventory cards with mode, controller, active release, queue and confirmed actual greens.
- Create form posting to `POST /api/junctions`, with per-field validation errors rendered from the server envelope.
- Redirects to the new junction’s console on success.

### Error handling

- Buttons enter `aria-busy`/disabled state while a request is in flight.
- Rejected commands show a toast with the server message; the console never optimistically writes signal state.
- HTMX polling errors surface a global banner; validation errors remain inline on the form.

---

## 16. Testing

Run all tests:

```powershell
.\.venv\Scripts\python.exe manage.py test tests
```

**119 tests** across:

| Module | Focus |
|---|---|
| `test_state_machine.py` | Illegal greens, clearance plans, legal/illegal edges |
| `test_scheduler.py` | Determinism, scoring, hysteresis, starvation, start/switch/hold, phase timing |
| `test_telemetry.py` | Dedupe, stale sequence, no negative queue, validation |
| `test_controller.py` | ACK, NACK, OFFLINE, delayed, mismatch, unsafe payload, timeout |
| `test_commands.py` | Manual arbitration, queueing, supersede, expiry, return-auto, worker command `--once` regression |
| `test_audit.py` | Immutability, filtering, aliases |
| `test_recovery.py` | Stale transitions, orphaned ACK, unsafe state, reconciliation |
| `test_concurrency.py` | Threaded duplicate ingestion, clears, commands, scheduler races |
| `test_api.py` | Envelopes, status codes, health, filters |
| `test_junctions.py` | Dynamic creation and validation |
| `test_console.py` | Console pages, partials, filters, 404s, UI filters |

The concurrency tests use `TransactionTestCase` + `threading.Barrier` against a real SQLite file. They assert:
- simultaneous duplicate events apply exactly once;
- concurrent clears never drive the queue negative;
- concurrent same-vehicle arrivals keep one presence;
- conflicting manual commands serialize into one accepted + one queued;
- identical `expected_version` allows exactly one command;
- simultaneous scheduler ticks create exactly one transition.

---

## 17. Assumptions, questions & trade-offs

1. **Authentication was not specified.** The API is open for the assessment. Production must add authentication/RBAC and separate operator, viewer and controller identities.
2. **The controller ACK endpoint is both API and simulator.** Omitting `actual_signals` means “simulator applied desired”. A real integration should require an explicit readback and remove that convenience.
3. **Single worker assumption.** DB locks make duplicate ticks safe, but a production deployment should run one scheduler leader or add advisory leader election.
4. **SQLite is a development database.** It serializes writers; it is not a multi-writer production store. PostgreSQL is supported by configuration but was not load-tested here.
5. **Emergency detection is presence-based.** An EMERGENCY vehicle remains an emergency until its clear event arrives. A stuck presence will keep requesting emergency mode; operators must clear or escalate it.
6. **Green requires actual ALL_RED.** This is stricter than checking desired state and can delay a release if the PLC is slow, which is the intended safety trade-off.
7. **A YELLOW pre-warning is emitted even from idle all-RED.** This adds a few seconds before the first green but keeps one observable sequence for every activation.
8. **Manual expiry begins when the request is accepted/queued.** An expired manual request is cancelled by the worker; it is not silently retried.
9. **No MQTT.** REST is the transport. MQTT would be an adapter around the same ingestion/command services, not a second state machine.
10. **Clock/UTC.** All timestamps are stored timezone-aware and displayed in UTC. The browser clock is display-only; scheduling uses the server clock.
11. **No charts library.** The intersection and phase track are HTML/CSS; Chart.js was unnecessary for the required clarity.
12. **Junction A is seeded, not hardcoded.** `seed_demo` is an explicit developer command; the console and engine work with zero or many junctions.

Open questions a product owner should answer: retention period for telemetry and audit rows; whether manual override may ever preempt an emergency; allowable ACK timeout per PLC model; whether disabled directions should reject or silently ignore telemetry; and whether multiple workers should be supported with leader election.

---

## 18. Implementation status & next steps

### Completed

- Framework-free safety state machine, clearance plans and legal-edge validation.
- Deterministic scoring with priority, wait, starvation bonus, min/max green and hysteresis.
- Dynamic junction creation with four signals/direction configs and validation.
- Idempotent telemetry ingestion with sequence handling and non-negative queues.
- DB-backed transition lifecycle and non-blocking worker.
- Emergency preemption and manual arbitration/expiry.
- Controller ACK/NACK/OFFLINE/DELAYED, timeout, mismatch and fail-safe handling.
- Heartbeat/online recovery and explicit return-to-automatic.
- Optimistic versioning and per-junction locking.
- Immutable audit model, filters, API and console.
- Crash recovery rejecting stale scheduled phases.
- Industrial responsive console with polling, simulation, stress test, audit and junction management.
- 119 tests, migrations, requirements, Postman collection, this README and [`ENGINEERING_REPORT.md`](ENGINEERING_REPORT.md).

### Partial / honest gaps

- PostgreSQL path is implemented and documented but not exercised against a live PostgreSQL server in this submission.
- The controller simulator is an HTTP process, not a real PLC/MQTT/Modbus driver.
- Role-based access control, audit export/signing and telemetry retention jobs are not implemented.
- Load/soak testing beyond the threaded concurrency suite was not performed.
- The UI polls at 1 s; it does not use SSE/WebSocket.

### Next steps

1. Add authentication, operator roles and controller credentials.
2. Add PostgreSQL CI, migrations check and a load test with multiple API workers.
3. Add a real controller adapter (MQTT/OPC-UA/Modbus) behind the existing ACK boundary.
4. Add leader election / advisory locks for multi-worker scheduling.
5. Add metrics (transition latency, fail-safe count, queue age, ACK timeout rate) and alerting.
6. Add retention/archival for telemetry and audit, plus signed audit export.
7. Replace polling with SSE while keeping the same read model.
8. Add Playwright browser tests for the console interactions.

---

## 19. AI / tool usage

An AI coding assistant (**DeepSeek V4.1 Flash via OpenCode**) was used as a pair-programming and review tool for:

- scaffolding Django apps, serializers, templates and CSS;
- drafting the domain state machine and scheduler, then reviewing edge cases;
- generating test cases and this documentation;
- iterating on the console JavaScript and responsive layout.

All architectural decisions, safety rules, lock ordering, API contracts and final verification were reviewed and executed by the author. The test suite, live browser checks and real API calls were used to validate behaviour; no test result or audit row in the submission is fabricated. The controller ACK endpoint's “omitted payload means simulator applied desired” convenience is explicitly documented and confined to the simulation boundary.

Tools used during verification: PowerShell, Django test runner, `manage.py check`, Django development server, the traffic worker, the browser console/network tools and the Postman collection.

---

## 20. Limitations & production hardening

Before using this outside an assessment/demo:

- Put the app behind TLS and a reverse proxy; set a real `DJANGO_SECRET_KEY`, `DEBUG=0` and explicit `ALLOWED_HOSTS`.
- Move to PostgreSQL; run migrations in CI; configure backups and point-in-time recovery.
- Add authentication/authorization and network isolation for the controller API.
- Run the scheduler as a supervised singleton (systemd/Windows service/Kubernetes leader).
- Add rate limiting and request size limits to telemetry.
- Add structured logs, metrics, traces and alerting for fail-safe/degraded transitions.
- Add retention policies for telemetry, controller commands and audit rows.
- Perform failure-injection testing against the real controller protocol and hardware interlocks.
- Keep the physical interlock authoritative: software must never be the only layer preventing conflicting greens.

---

**Assessment focus honoured:** safety first, deterministic and explainable scheduling, idempotent ingestion, honest desired-vs-actual handling, concurrency control, append-only auditability, crash recovery, and a usable operator console built without a frontend framework or Node.js.
