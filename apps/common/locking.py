"""Small, dependency-free helpers shared by services."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from apps.common.exceptions import NotFoundError
from apps.junctions.models import Junction


def now():
    return timezone.now()


def lock_junction(junction_id: int, *, include_signals: bool = False) -> Junction:
    """Serialize all state-changing work for one junction.

    On PostgreSQL ``select_for_update`` takes a row lock that blocks other
    transactions until commit. On SQLite it is a no-op, but the configured
    ``BEGIN IMMEDIATE`` transaction takes the database write lock up front,
    which serializes writers. Callers MUST be inside ``transaction.atomic``.
    """
    queryset = Junction.objects.select_for_update()
    if include_signals:
        queryset = queryset.prefetch_related("signals", "direction_configs")
    try:
        return queryset.get(pk=junction_id)
    except Junction.DoesNotExist as exc:
        raise NotFoundError(
            f"Junction {junction_id} does not exist.",
            details={"junction_id": junction_id},
        ) from exc


def get_junction(junction_id: int) -> Junction:
    try:
        return Junction.objects.get(pk=junction_id)
    except Junction.DoesNotExist as exc:
        raise NotFoundError(
            f"Junction {junction_id} does not exist.",
            details={"junction_id": junction_id},
        ) from exc


def in_atomic_block() -> bool:
    return transaction.get_connection().in_atomic_block
