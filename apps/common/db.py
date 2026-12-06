"""SQLite connection hardening.

``transaction_mode=IMMEDIATE`` is configured in settings and removes the
read-then-write upgrade deadlock that otherwise produces "database is locked".
WAL plus a busy timeout further reduce writer starvation. None of this makes
SQLite a multi-writer database; the README states that limitation explicitly.
"""

from django.db.backends.signals import connection_created
from django.dispatch import receiver


@receiver(connection_created)
def configure_sqlite(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    from django.db import OperationalError

    with connection.cursor() as cursor:
        try:
            # WAL is persistent per database file; concurrent first-time
            # connections may race while switching journal mode. Ignore that
            # benign race and ensure per-connection settings still apply.
            cursor.execute("PRAGMA journal_mode=WAL;")
        except OperationalError:
            pass
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=20000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
