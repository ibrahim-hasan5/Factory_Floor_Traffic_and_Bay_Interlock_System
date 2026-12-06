# Engineering Report

**Factory Floor Traffic & Bay Interlock System**

| | |
|---|---|
| **Assessment** | CSI Smart Tech backend internship assessment (V3) |
| **Stack** | Python 3.13.2, Django 6.1.4, Django REST Framework 3.18.3, SQLite (PostgreSQL-ready), Django Templates, HTMX, vanilla JavaScript |
| **Repository** | `D:\Factory Floor Traffic & Bay Interlock System` |
| **Primary documentation** | [`README.md`](README.md) |
| **Verification date** | 7 December 2026 |
| **Final test result** | **119 tests passed**, `manage.py check` clean |
| **Final end-to-end result** | **PASS** — real HTTP telemetry, real worker, 3 ACK-confirmed clearance phases, 12.373 s |

---

## 1. Executive summary

This submission implements a production-minded traffic controller for a four-way factory junction. The design separates five concerns that are often mixed together in assessment projects:

1. **Transport** — Django REST Framework endpoints receive facts (telemetry) and intents (operator commands), never raw signal writes.
2. **Application services** — transactions, locks, idempotency, validation, audit records and fail-safe policy.
3. **Framework-free domain engine** — a pure safety state machine, deterministic scoring and a database-driven scheduler.
4. **Controller boundary** — a simulated PLC that acknowledges commands and is the only source of confirmed *actual* signal state.
5. **Presentation** — an HTMX/vanilla-JS SCADA console that calls the same public API a real client would use.

The central safety rule is intentionally strict:

> A direction may only be commanded GREEN after the PLC has confirmed that **all four directions are actually RED**. Every GREEN phase is preceded by YELLOW, then ALL RED, then GREEN. No HTTP request ever sleeps or executes a timer.

The system was verified at three levels:

- **Unit and integration tests** — 119 tests, including real threaded SQLite concurrency tests.
- **Management-command smoke test** — `run_traffic_worker --once` was executed as a real process and produced a heartbeat and a tick.
- **End-to-end HTTP test** — a real Django server plus a real worker accepted telemetry, dispatched all clearance commands, acknowledged them, and finished with confirmed NS GREEN / EW RED, no conflicting greens.

During final verification a real defect was found: the worker command referenced a non-existent `verbose` option and raised `KeyError` on every tick. The exception was swallowed by the worker's safety backoff, so the process stayed alive but did not advance any transition. This was fixed, covered by two new regression tests, and re-verified end to end. The defect and fix are documented in section 12 rather than hidden.

---

## 2. Scope and requirement interpretation

### Implemented

- Dynamic junction creation with four directions, per-direction enable flags and validated timings.
- Separate **desired** and **actual** signal state.
- Mandatory `GREEN → YELLOW (5 s) → ALL RED (2 s) → GREEN` clearance sequence.
- Deterministic scheduling with documented scoring, priority, wait time, starvation protection, minimum/maximum green and hysteresis.
- No client-authored signal state; commands are intents only.
- Idempotent telemetry ingestion, duplicate detection and out-of-order sequence handling.
- Non-negative queue counts and one active presence per vehicle.
- Controller ACK, NACK, OFFLINE, DELAYED ACK, timeout, ACK mismatch and unsafe-readback handling.
- Fail-safe behaviour that never introduces a conflicting green.
- Per-junction serialization, fixed lock ordering and optimistic version checks.
- Database-backed scheduled transitions; no `time.sleep()` in HTTP handlers.
- Crash recovery that rejects stale scheduled transitions and orphaned ACK waits.
- Append-only audit history with API and console filtering.
- Industrial SCADA console with junction selector, visual intersection, telemetry simulation, controller simulation, concurrent stress panel, audit and junction management.
- Migrations, test suite, README, Postman collection and this report.

### Deliberately out of scope

- Authentication, RBAC and controller credentials.
- A real MQTT/OPC-UA/Modbus PLC driver.
- Multi-worker leader election.
- A production PostgreSQL load test.
- Telemetry/audit retention jobs, signed audit export and metrics infrastructure.

These are documented as production hardening items, not presented as completed features.

---

## 3. Architecture

```text
HTTP clients / console / Postman
              │
              ▼
      DRF views & serializers
              │  validation + response envelope
              ▼
      Application services
  telemetry / operator / controller
              │  transactions + locks + audit
              ▼
      Domain engine (no Django imports)
  state_machine.py   priority.py   scheduler.py
              │
              ▼
      ORM models / SQLite or PostgreSQL
              ▲
              │  database-backed deadlines
      run_traffic_worker (separate process)
              │
              ▼
      Controller command boundary
              ▲
              │  ACK / NACK / OFFLINE / DELAYED
      PLC simulator / run_controller_simulator
```

### Repository map

| Path | Responsibility |
|---|---|
| `apps/traffic/state_machine.py` | Legal signal edges, clearance plan, safety validation |
| `apps/traffic/priority.py` | Pure deterministic scoring and scheduling decision |
| `apps/traffic/scheduler.py` | Worker tick order, recovery, phase advancement |
| `apps/traffic/services.py` | Mutating services: transitions, ACK, fail-safe, operator arbitration |
| `apps/telemetry/services.py` | Idempotent ingestion and queue mutation |
| `apps/junctions/` | Junction/direction/signal models, creation, read models, APIs, console views |
| `apps/controllers/` | Heartbeat, command queue, ACK API and simulator command |
| `apps/audit/` | Immutable audit model, filters and history API |
| `apps/common/` | Envelopes, errors, locking, SQLite hardening, health |
| `templates/console/`, `static/` | Console UI, HTMX polling and SCADA styling |
| `tests/` | 119 tests across 11 modules |

The domain engine is deliberately importable without Django. This makes safety and scoring logic testable as pure functions and prevents the UI or transport layer from becoming a second state machine.

---

## 4. Safety design

### 4.1 Invariants

| Invariant | Enforcement |
|---|---|
| NS and EW can never both be non-RED | `validate_signal_states`, `SafetyStateMachine`, fail-safe on unsafe readback |
| GREEN is never followed directly by GREEN | Clearance plan always includes YELLOW and ALL RED |
| GREEN requires confirmed actual ALL RED | `ACTIVATE_GREEN` dispatch validates actual states under lock |
| Clients never write signals directly | Public writes are telemetry, intents and ACK payloads only |
| HTTP requests never advance timers | Deadlines are persisted; worker performs all time-based work |
| Desired ≠ actual is visible, not hidden | Separate database columns and separate console lamp rows |
| Fail-safe never silently rewrites actual state | Desired becomes ALL RED; actual remains PLC-confirmed |

### 4.2 Desired versus actual

`desired_state` is what the controller *should* display. `actual_state` is what the PLC has *confirmed*. An ACK is the only path that writes actual state. Omitting `actual_signals` in the ACK endpoint is an explicit simulator convenience that means “the simulator applied the commanded state”; an explicit payload is validated for completeness, conflicting greens and equality with the command.

This distinction makes divergence observable. If the PLC is slow, the console shows REQ and ACT separately rather than pretending the change happened.

### 4.3 Phase lifecycle

| Phase | Desired command | On valid ACK |
|---|---|---|
| `CLEAR_YELLOW` | YELLOW on the axis being cleared | `IN_PROGRESS`, due after `yellow_seconds` |
| `ALL_RED` | All four RED | `IN_PROGRESS`, due after `all_red_seconds` |
| `ACTIVATE_GREEN` | GREEN on target axis, only if actual is all RED | `COMPLETED`; active axis derived from actual GREEN |

The transition starts as `PENDING`, moves to `WAITING_ACK` when a controller command is dispatched, and only starts its dwell timer when the ACK is received. A process restart cannot forget the deadline because `phase_due_at` is stored in the database.

### 4.4 Fail-safe matrix

| Event | Desired | Actual | Mode | Scheduling |
|---|---|---|---|---|
| Valid ACK | Command states | ACK payload | unchanged | Continues |
| ACK mismatch | ALL RED | unchanged | `DEGRADED` | Blocked until recovery |
| Unsafe ACK (conflicting greens) | ALL RED | unchanged | `FAIL_SAFE` | Blocked |
| NACK | ALL RED | unchanged | `DEGRADED` | Blocked |
| Controller OFFLINE | ALL RED | unchanged | `DEGRADED` | Blocked |
| Command timeout | ALL RED | unchanged | `DEGRADED` | Blocked |
| DELAYED | unchanged | unchanged | unchanged | Wait for final ACK |
| Heartbeat ONLINE | unchanged | unchanged | unchanged | Does not unblock alone |
| `RETURN_TO_AUTOMATIC` | ALL RED if unsafe | unchanged | `AUTOMATIC` or `MANUAL` policy | Resumes only when allowed |

Recovery requires two explicit steps: the controller must be ONLINE, and an operator must submit `RETURN_TO_AUTOMATIC`. A heartbeat alone never fabricates actual signal state or clears a degradation reason.

---

## 5. Deterministic scheduling

The scoring formula is integer-only so identical inputs produce identical decisions:

```text
S(d) = 20 * Q(d)
     + sum(priority(v) for v in waiting(d))
     + 2 * oldest_wait(d)
     + starvation_bonus(d)

starvation_bonus(d) = 15 * max(0, oldest_wait(d) - 60)
oldest_wait(d)      = now - arrived_at of the oldest waiting vehicle (s)
Q(d)                = active queue count on direction d
```

Vehicle priorities:

| Vehicle type | Priority |
|---|---:|
| EMERGENCY | 1000 |
| TRUCK | 300 |
| FORKLIFT | 150 |
| EMPLOYEE_VEHICLE | 50 |

An axis score is the sum of its two directions because both approaches on an axis can legally move together. Ties are resolved by fixed order (score, emergency count, NS before EW, then NORTH, SOUTH, EAST, WEST), never by database ordering.

Starvation protection is structural:

- A wait-time bonus makes a starved axis competitive before 60 s.
- Once the active axis reaches `max_green_seconds`, the scheduler yields to any waiting vehicle on the other axis regardless of score.
- Hysteresis (150 points) prevents rapid flip-flopping when scores are close.
- Emergency vehicles are an absolute preemption trigger but still use the full clearance sequence.

The pure decision function returns `START`, `SWITCH`, `HOLD`, `PREEMPT` or `NONE` with the reason and score details, which are persisted in audit metadata for explainability.

---

## 6. Concurrency and transactional design

### Locking protocol

Every state-changing operation runs inside `transaction.atomic()` and locks rows in one fixed order:

```text
Junction row  →  Transition / ControllerCommand / OperatorCommand row
```

The junction row is the serialization point for one intersection. This avoids the classic PostgreSQL deadlock where transaction A locks a command then a junction while transaction B does the reverse.

Additional protections:

- Partial unique constraint: at most one active transition per junction.
- Partial unique constraint: at most one active presence per `(junction, vehicle)`.
- Globally unique `event_id` for idempotent telemetry.
- Optimistic `version` on `Junction`; optional `expected_version` rejects stale commands with HTTP 409.
- Re-checking invariants after acquiring the lock to close time-of-check/time-of-use windows.
- No in-memory scheduler state; deadlines are database rows.

### SQLite honesty

SQLite is a single-writer database. `select_for_update()` is a no-op there; serialization comes from `BEGIN IMMEDIATE`, WAL mode and `busy_timeout=20000`. This is acceptable for a self-contained assessment and is documented rather than disguised.

The threaded tests use a real SQLite file (`test_db.sqlite3`) and `TransactionTestCase` with `threading.Barrier`, so they exercise actual file locking rather than a fake in-memory lock. PostgreSQL is supported through `DJANGO_DB=postgres`, where the same code uses real row-level locks, but it was not load-tested against a live PostgreSQL server in this submission.

---

## 7. Telemetry ingestion

`POST /api/telemetry/events` guarantees:

| Case | HTTP | Queue effect |
|---|---:|---|
| New valid arrival | 201 | Adds active presence |
| Duplicate `event_id` | 200 | None; `meta.duplicate=true` |
| Stale/equal `sequence_no` | 409 | None |
| Clear with no matching vehicle | 200 | None; `NO_MATCHING_VEHICLE` |
| Clear on wrong direction | 409 | None |
| Duplicate active arrival | 200 | None; `VEHICLE_ALREADY_PRESENT` |
| Invalid payload or disabled direction | 400 | None |

Every event is persisted, including rejected and duplicate outcomes, with its status and detail. Queue counters are derived from active presence rows rather than decremented, so a duplicate clear can never drive a queue negative.

The duplicate check is repeated while holding the junction lock, closing the race between the optimistic lookup and insert.

---

## 8. Operator commands and arbitration

Clients submit intents, not signals:

- `MANUAL_GREEN_REQUEST` — requires a direction.
- `EMERGENCY_REQUEST` — requires a direction.
- `RETURN_TO_AUTOMATIC` — no direction.

Arbitration policy:

- A non-conflicting manual request starts a normal clearance transition and enters `MANUAL`.
- A conflicting request while a transition is active is `QUEUED`, not applied immediately.
- A newer queued manual request supersedes the older queued one.
- `RETURN_TO_AUTOMATIC` supersedes queued manual commands.
- Manual expiry is handled by the worker, which cancels the manual transition and returns to `AUTOMATIC`.
- Emergency preempts automatic/manual but never skips YELLOW or ALL RED.
- `mode_before_emergency` is restored only after the emergency presence clears.
- Rejected commands are persisted with a reason and appear in audit history.
- `expected_version` conflicts return HTTP 409 and are audited.

This gives operators deterministic behaviour without allowing them to bypass the interlock.

---

## 9. Crash recovery

`run_traffic_worker` calls `recover()` before its first tick. Recovery is idempotent and testable directly.

Recovery steps:

1. Expire overdue controller commands using the normal timeout/fail-safe path.
2. Validate desired and actual snapshots; unsafe stored state engages `FAIL_SAFE`.
3. Cancel `WAITING_ACK` transitions with no outstanding command.
4. Reject stale phase deadlines instead of applying them late. GREEN activation has a stricter 5 s grace; other phases use `TRAFFIC_RECOVERY_GRACE_SECONDS` (default 30 s).
5. Reconcile `active_axis` from confirmed actual greens only.
6. Degrade dormant desired/actual divergence rather than silently rewriting actual state.
7. Write a `RECOVERY` audit row and store the report on the worker heartbeat.

The safe outcome after a crash is to stop scheduling, request ALL RED, and require operator recovery — not to “catch up” by applying stale timer work.

---

## 10. Controller simulation and console

### Controller boundary

`POST /api/controller/ack` is the simulated PLC interface. It supports ACK, NACK, OFFLINE and DELAYED, optional explicit `actual_signals`, and reasons. The console and Postman use the convenient omitted-payload form; a real integration should require explicit readback.

`run_controller_simulator` is a separate management command that polls outstanding commands, acknowledges them and can emit NACK/OFFLINE/DELAYED behaviour for demonstration. The HTTP process itself remains timer-free.

### Operator console

- Industrial dark SCADA styling, responsive layout, no React/Node.
- Junction selector populated from the API; unknown junction IDs return 404.
- Separate REQ and ACT lamp rows for every direction.
- Mode, controller status, active release, queue counts, oldest wait, worker heartbeat and version.
- Clearance phase track, transition origin/target, command expiry countdown.
- Emergency, degraded and safety-violation banners.
- HTMX polling every 1000 ms into `#dashboard-panel`.
- Telemetry simulation sends real API calls and logs method, status and latency.
- Stress panel fires four concurrent writes, then polls for an outstanding command and ACKs it through the real API.
- Audit page with HTMX filters and immutable rows.
- Junction management page with inventory and server-side validation errors.

The console never writes signal state directly and never keeps a shadow state machine.

---

## 11. Verification evidence

### 11.1 Static checks and tests

```powershell
.\.venv\Scripts\python.exe manage.py check
# System check identified no issues (0 silenced).

.\.venv\Scripts\python.exe manage.py test tests
# Ran 119 tests in 34.714s (wall-clock varies with the threaded SQLite tests)
# OK
```

Coverage includes:

| Module | Focus |
|---|---|
| `test_state_machine.py` | Illegal greens, clearance plans, legal/illegal edges |
| `test_scheduler.py` | Determinism, scoring, hysteresis, starvation, start/switch/hold, phase timing |
| `test_telemetry.py` | Dedupe, stale sequence, no negative queue, validation |
| `test_controller.py` | ACK, NACK, OFFLINE, delayed, mismatch, unsafe payload, timeout |
| `test_commands.py` | Manual arbitration, queueing, supersede, expiry, return-auto, worker command regression |
| `test_audit.py` | Immutability, filtering, aliases |
| `test_recovery.py` | Stale transitions, orphaned ACK, unsafe state, reconciliation |
| `test_concurrency.py` | Threaded duplicate ingestion, clears, commands, scheduler races |
| `test_api.py` | Envelopes, status codes, health, filters |
| `test_junctions.py` | Dynamic creation and validation |
| `test_console.py` | Console pages, partials, filters, 404s, UI filters |

The concurrency tests assert:

- simultaneous duplicate events apply exactly once;
- concurrent clears never drive the queue negative;
- concurrent same-vehicle arrivals keep one presence;
- conflicting manual commands serialize into one accepted plus one queued;
- identical `expected_version` allows exactly one command;
- simultaneous scheduler ticks create exactly one transition.

### 11.2 Management-command verification

```powershell
.\.venv\Scripts\python.exe manage.py run_traffic_worker --once --verbosity 2
# Recovery: junctions=1 stale_cancelled=0 timed_out=0 unsafe=0
# Traffic worker ... started (interval=0.5s).
# tick actions=0 duration=27ms
# Traffic worker stopped.
```

This confirms the worker executes a real recovery, a real tick and a real heartbeat.

### 11.3 End-to-end HTTP verification

A real Django server and a real worker were started, then a truck was ingested through the public API and driven through the full clearance sequence:

```text
POST /api/telemetry/events      → 201 arrival
POST /api/telemetry/events      → 200 duplicate, meta.duplicate=true
POST /api/telemetry/events      → 409 stale sequence
worker dispatches SET_SIGNALS   → YELLOW ACK
worker dispatches SET_SIGNALS   → ALL RED ACK
worker dispatches SET_SIGNALS   → GREEN ACK
GET  /api/junctions/1           → NS GREEN, EW RED, no conflicts
POST /api/telemetry/events      → 201 clear
POST /api/telemetry/events      → 200 NO_MATCHING_VEHICLE (queue cannot go negative)
```

Result:

```json
{
  "status": "OK",
  "elapsed_seconds": 12.373,
  "phases_acked": ["SET_SIGNALS", "SET_SIGNALS", "SET_SIGNALS"],
  "desired": {"NORTH": "GREEN", "SOUTH": "GREEN", "EAST": "RED", "WEST": "RED"},
  "actual":  {"NORTH": "GREEN", "SOUTH": "GREEN", "EAST": "RED", "WEST": "RED"},
  "active_axis": "NS",
  "safety": {"desired_conflict": false, "actual_conflict": false},
  "duplicate_http": 200,
  "stale_sequence_http": 409,
  "second_clear": "NO_MATCHING_VEHICLE",
  "final_queue_north": 0
}
```

No 500 responses, tracebacks or worker errors appeared in the server/worker logs during this run.

### 11.4 Browser verification

The console was exercised in a live browser during development: dashboard rendering, junction selector, HTMX polling, UTC clock/countdowns, controller heartbeat recovery, return-to-automatic, arrival/clear actions, stress panel, audit filters and duplicate-junction validation. Screenshots are not part of the repository; the runtime behaviour is reproducible with the quick-start commands.

### 11.5 Postman collection

`Factory_Floor_Traffic.postman_collection.json` is valid JSON v2.1.0 with **6 folders and 24 requests**. It auto-saves `junction_id` and `command_uid`. It was structurally validated in this environment; it was not executed with Newman because Node.js is intentionally outside this project's toolchain.

---

## 12. Defect found and fixed during final verification

### Symptom

After stopping the background processes, their logs showed repeated:

```text
KeyError: 'verbose'
  File "...run_traffic_worker.py", line 76, in handle
    if options["verbose"]:
```

The exception was caught by the worker's safety backoff and logged, so the process appeared to run indefinitely while advancing no deadlines.

### Root cause

Django's `BaseCommand` exposes `--verbosity` (`options["verbosity"]`), not `--verbose`. The command read a key that never existed.

### Fix

```python
if options.get("verbosity", 1) >= 2:
    self.stdout.write(...)
```

Two regression tests were added in `tests/test_commands.py` under `WorkerCommandTests`:

- `--once` at default verbosity creates a heartbeat and does not raise;
- `--once` at verbosity 2 prints the tick line.

The tests use `TransactionTestCase` because the worker calls `close_old_connections()`, which is incompatible with the open atomic block of a standard `TestCase`.

### Re-verification

- `manage.py run_traffic_worker --once --verbosity 2` printed a real tick.
- The full 119-test suite passed.
- The end-to-end HTTP test completed all three ACK phases in 12.373 s.

This defect is included here because it demonstrates why process-level and end-to-end verification matters beyond mocked scheduler tests. A unit test of `run_tick` would not have caught it; only invoking the real command did.

---

## 13. Security, operations and production gaps

The submission is assessment-ready, not production-certified.

### Must add before production

- TLS, a real `DJANGO_SECRET_KEY`, `DEBUG=0` and explicit `ALLOWED_HOSTS`.
- Authentication and RBAC for operators, viewers and controllers; network isolation for the controller API.
- PostgreSQL with CI migrations, backups and point-in-time recovery.
- A supervised singleton scheduler or leader election.
- Rate limiting, request-size limits and telemetry authentication.
- Structured logs, metrics (fail-safe count, ACK timeout rate, transition latency, queue age) and alerting.
- Retention/archival for telemetry, controller commands and audit rows.
- A real PLC adapter (MQTT/OPC-UA/Modbus) with explicit readback.
- Failure-injection testing against real hardware interlocks.

### Known limitations

- PostgreSQL support is implemented but not load-tested here.
- SQLite serializes writers; `select_for_update()` is a no-op on SQLite.
- The controller simulator is HTTP-based, not a real PLC driver.
- The UI polls at 1 s rather than using SSE/WebSocket.
- No browser automation suite is included.
- Emergency detection is presence-based; a stuck emergency presence must be cleared or escalated.

The physical interlock must remain authoritative. Software should never be the only layer preventing conflicting greens.

---

## 14. Deliverables checklist

| Deliverable | Status |
|---|---|
| Working Django/DRF application | ✅ |
| Migrations for all models | ✅ |
| Framework-free safety state machine | ✅ |
| Deterministic scheduler and scoring documentation | ✅ |
| Idempotent telemetry ingestion | ✅ |
| Operator command arbitration and emergency handling | ✅ |
| Controller ACK/NACK/OFFLINE/DELAYED/timeout and fail-safe | ✅ |
| Per-junction locking and optimistic versioning | ✅ |
| Crash recovery rejecting stale transitions | ✅ |
| Immutable audit history and filters | ✅ |
| Industrial console with polling/simulation/stress/audit/management | ✅ |
| 119-test suite | ✅ |
| `requirements.txt` | ✅ |
| README with mandated sections | ✅ |
| Postman collection (6 folders, 24 requests) | ✅ |
| Engineering report (this file) | ✅ |
| Seeded demo data only, no fabricated live telemetry | ✅ |
| Clean `db.sqlite3` with one seeded junction and two seed audit rows | ✅ |

Quick start:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo
python manage.py run_traffic_worker --interval 1
# second terminal
python manage.py runserver 127.0.0.1:8000
```

Open <http://127.0.0.1:8000/>, <http://127.0.0.1:8000/audit/> and <http://127.0.0.1:8000/junctions/>.

---

## 15. AI / tool usage

An AI coding assistant (**DeepSeek V4.1 Flash via OpenCode**) was used for scaffolding, drafting code and documentation, generating test cases, and reviewing edge cases. The author reviewed the architecture, safety rules, lock ordering, API contracts and all final verification. Test results and the end-to-end run in this report were produced by executing the code in this repository, not fabricated.

Tools used for verification: PowerShell, Django test runner, `manage.py check`, the real worker command, the Django development server, a Python stdlib HTTP client for the end-to-end test, and browser developer tools during console verification.

---

## 16. Conclusion

The system meets the assessment's safety, determinism, concurrency, idempotency, recovery, auditability and console requirements. Its strongest properties are the strict ACK-confirmed ALL-RED precondition for GREEN, the separation of desired and actual state, the database-backed non-blocking transition lifecycle, the fixed lock order, and the honest treatment of failure and recovery.

The final verification also surfaced and fixed a worker command defect that mocked scheduler tests could not detect. The submission therefore includes both the corrected implementation and the process-level evidence that the correction works. Remaining gaps are explicitly production-hardening items rather than hidden assumptions.
