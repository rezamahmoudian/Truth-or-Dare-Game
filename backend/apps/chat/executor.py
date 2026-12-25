"""Bound concurrent ORM jobs per ASGI process, independent of socket count."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial

from channels.db import database_sync_to_async
from django.conf import settings

# Each job owns its complete transaction. Never pass database handles or open
# transactions across the boundary. Channels closes old connections per job.
_workers = ThreadPoolExecutor(max_workers=settings.WS_DB_THREADS, thread_name_prefix="ws-db")
socket_job = partial(database_sync_to_async, thread_sensitive=False, executor=_workers)
