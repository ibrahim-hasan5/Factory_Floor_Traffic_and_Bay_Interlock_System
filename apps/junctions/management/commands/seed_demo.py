"""Seed a clearly-labelled demo junction.

No traffic is fabricated. Only Junction A (and its four signals) is created so
the console has somewhere to operate; every vehicle event and controller ACK in
the UI is an explicit API call.
"""

from django.core.management.base import BaseCommand

from apps.controllers.services import record_controller_heartbeat
from apps.junctions.constants import ControllerStatus, JunctionMode
from apps.junctions.models import Junction
from apps.junctions.services import create_junction


class Command(BaseCommand):
    help = "Create the seeded simulation junction (Junction A) if missing."

    def add_arguments(self, parser):
        parser.add_argument("--code", default="A")
        parser.add_argument("--name", default="Assembly Line North (seeded simulation)")
        parser.add_argument("--location", default="Plant 1 - Main corridor")

    def handle(self, *args, **options):
        code = options["code"].upper()
        existing = Junction.objects.filter(code__iexact=code).first()
        if existing:
            self.stdout.write(
                self.style.WARNING(f"Junction {existing.code} already exists (id={existing.pk}).")
            )
            junction = existing
        else:
            junction = create_junction(
                code=code,
                name=options["name"],
                location=options["location"],
                actor="seed_demo",
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Created seeded simulation Junction {junction.code} (id={junction.pk})."
                )
            )
        if junction.controller_status != ControllerStatus.ONLINE:
            record_controller_heartbeat(
                junction.pk,
                status=ControllerStatus.ONLINE,
                controller_id="PLC-SIM-1",
                reason="seed_demo marks the simulated controller as online.",
                actor="seed_demo",
            )
            junction.refresh_from_db()
        if junction.mode != JunctionMode.AUTOMATIC:
            junction.mode = JunctionMode.AUTOMATIC
            junction.save(update_fields=["mode", "updated_at"])
        self.stdout.write(
            f"Junction {junction.code} ready. Open /?junction={junction.pk}"
        )
