"""Explicit, separately-run PLC/controller simulator.

It polls outstanding controller commands and reports ACKs after a configurable
latency. This is deliberately a separate process/command: the API never
fabricates ACKs, and killing this simulator leaves commands waiting for their
real timeout, which is the fault behaviour the system must survive.
"""

from __future__ import annotations

import logging
import random
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from apps.traffic.models import ControllerCommand
from apps.traffic.services import handle_controller_ack

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Simulate a PLC: acknowledge outstanding controller commands."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=0.5)
        parser.add_argument("--ack-delay", type=float, default=0.8)
        parser.add_argument(
            "--failure-rate",
            type=float,
            default=0.0,
            help="Fraction of commands to NACK (fault injection).",
        )
        parser.add_argument(
            "--offline-rate",
            type=float,
            default=0.0,
            help="Fraction of commands to report OFFLINE (fault injection).",
        )
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        interval = max(0.1, options["interval"])
        delay = max(0.0, options["ack_delay"])
        self.stdout.write(
            self.style.SUCCESS(
                f"Controller simulator started (ack_delay={delay}s, "
                f"failure_rate={options['failure_rate']}, offline_rate={options['offline_rate']})."
            )
        )
        while True:
            close_old_connections()
            cutoff = timezone.now() - timedelta(seconds=delay)
            outstanding = list(
                ControllerCommand.objects.filter(
                    status__in=["SENT", "DELAYED"],
                    created_at__lte=cutoff,
                ).order_by("created_at")[:20]
            )
            for command in outstanding:
                roll = random.random()
                try:
                    if roll < options["offline_rate"]:
                        handle_controller_ack(
                            command.command_uid,
                            "OFFLINE",
                            reason="Simulated PLC link loss.",
                            controller_id="PLC-SIM-1",
                        )
                    elif roll < options["offline_rate"] + options["failure_rate"]:
                        handle_controller_ack(
                            command.command_uid,
                            "NACK",
                            reason="Simulated PLC rejection.",
                            controller_id="PLC-SIM-1",
                        )
                    else:
                        handle_controller_ack(
                            command.command_uid,
                            "ACK",
                            reason="Simulated PLC applied command.",
                            controller_id="PLC-SIM-1",
                        )
                    self.stdout.write(f"Processed {command.command_uid} ({command.command_type})")
                except Exception:
                    logger.exception("Simulator failed to process %s", command.command_uid)
            if options["once"]:
                break
            time.sleep(interval)
