"""Postgres transaction locks for per-player queue/pair coordination.

Separate from User row locks: game statistics update User while holding a
conversation lock. Using that row as the queue mutex would invert lock order.
All pair creators and queue state writers must use this guard before rooms.
"""
from django.db import connection


def lock_players(user_ids):
    if not connection.in_atomic_block:
        raise RuntimeError("Player locks require an atomic transaction")
    with connection.cursor() as cursor:
        # Materialize all keys in numeric player order. One round trip also
        # covers a batch of simultaneous queue expirations.
        keys = [f"ft:player:{user_id}" for user_id in sorted(set(user_ids))]
        if keys:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(player_key, 0)) "
                "FROM unnest(%s::text[]) WITH ORDINALITY AS players(player_key, position) "
                "ORDER BY position",
                [keys],
            )
