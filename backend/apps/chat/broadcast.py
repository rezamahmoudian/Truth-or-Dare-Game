"""Channel-layer fan-out.

Two group families, and the split matters:

  user.<id>   every conversation the person belongs to. Durable events go here,
              so a new message updates their chat list whether or not that
              conversation is on screen.
  conv.<uuid> only while the conversation's screen is open. Ephemeral traffic
              (typing, presence) that is never persisted and is worthless to
              someone who is not looking.

Sending durable events to the conversation group instead would mean a message
arriving while the user is on another screen never reaches their unread badge.
"""

import asyncio
from itertools import batched

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer


def user_group(user_id: int) -> str:
    return f"user.{user_id}"


def conversation_group(conversation_id) -> str:
    return f"conv.{conversation_id}"


async def _dispatch(layer, deliveries):
    # Bound outstanding Redis operations even for a mass queue transition.
    for batch in batched(deliveries, 32):
        await asyncio.gather(*(layer.group_send(group, frame) for group, frame in batch))


def _deliver(deliveries):
    layer = get_channel_layer()
    if layer is not None:
        async_to_sync(_dispatch)(layer, deliveries)


def to_many(updates):
    """Send distinct per-user payloads in one sync/async crossing."""
    if updates:
        _deliver((user_group(uid), {"type": "fanout", "event": event, "data": data})
                 for uid, event, data in updates)


def to_users(user_ids, event_type: str, payload: dict, *, follow_up=None) -> None:
    frame = {"type": "fanout", "event": event_type, "data": payload}
    if follow_up:
        frame["follow_up"] = follow_up
    _deliver((user_group(uid), frame) for uid in set(user_ids))


def to_conversation(conversation_id, event_type: str, payload: dict) -> None:
    _deliver([(conversation_group(conversation_id), {"type": "fanout", "event": event_type, "data": payload})])
