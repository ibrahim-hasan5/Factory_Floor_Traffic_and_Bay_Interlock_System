"""Database-backed transition worker.

Usage:
    python manage.py run_traffic_worker --interval 0.5
    python manage.py run_traffic_worker --once

The HTTP application never starts this loop implicitly. The console reports
worker liveness honestly so an operator can tell when scheduled transitions
are not being advanced.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.traffic.scheduler import recover, run_tick

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run the non-blocking traffic transition worker."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=0.5, help="Seconds between ticks.")
        parser.add_argument("--once", action="store_true", help="Run one recovery + tick, then exit.")
        parser.add_argument(
            "--worker-id",
            default=f"{socket.gethostname()}-{os.getpid()}",
            help="Heartbeat identity for this worker.",
        )
        parser.add_argument(
            "--no-recovery",
            action="store_true",
            help="Skip startup recovery (not recommended).",
        )

    def handle(self, *args, **options):
        worker_id = options["worker_id"]
        interval = max(0.05, float(options["interval"]))
        stop = {"requested": False}

        def request_stop(signum, frame):
            stop["requested"] = True

        try:
            signal.signal(signal.SIGINT, request_stop)
            signal.signal(signal.SIGTERM, request_stop)
        except (ValueError, AttributeError):  # pragma: no cover - Windows quirks
            pass

        if not options["no_recovery"]:
            report = recover(worker_id=worker_id)
            self.stdout.write(
                self.style.WARNING(
                    "Recovery: junctions={junctions} stale_cancelled={stale_transitions_cancelled} "
                    "timed_out={timed_out_commands} unsafe={unsafe_states}".format(**report)
                )
            )

        self.stdout.write(
            self.style.SUCCESS(f"Traffic worker {worker_id} started (interval={interval}s).")
        )
        while not stop["requested"]:
            started = time.monotonic()
            close_old_connections()
            try:
                report = run_tick(worker_id=worker_id)
                if options.get("verbosity", 1) >= 2:
                    self.stdout.write(
                        f"tick actions={report['actions']} duration={report['tick_ms']}ms"
                    )
            except Exception:  # keep the safety worker alive
                logger.exception("Worker tick failed; continuing after backoff.")
            if options["once"]:
                break
            elapsed = time.monotonic() - started
            time.sleep(max(0.02, interval - elapsed))
        close_old_connections()
        self.stdout.write(self.style.SUCCESS("Traffic worker stopped."))
