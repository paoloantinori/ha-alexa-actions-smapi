"""Queue-expiry tests. TASK-161: zombie items must not wedge the queue.

Reproduces the 2026-11-22 incident shape: an unanswered notification stays
the active queue item forever, every later send grows the input_text state
past the 255-char cap and the write fails with an opaque 500.
"""

import json

from custom_components.alexa_actions import (
    QUEUE_ITEM_TTL_S,
    QUEUE_STATE_MAX_LEN,
    _purge_expired_queue_items,
    _queue_state_fits,
)


def _item(event: str, ts=None, text="x" * 40) -> dict:
    it = {"text": text, "event": event}
    if ts is not None:
        it["_ts"] = ts
    return it


def test_fresh_item_is_kept():
    now = 1_000_000.0
    queue = [_item("fresh", ts=now - 10)]
    assert _purge_expired_queue_items(queue, now) == queue


def test_expired_item_is_purged():
    now = 1_000_000.0
    queue = [_item("zombie", ts=now - QUEUE_ITEM_TTL_S - 1)]
    assert _purge_expired_queue_items(queue, now) == []


def test_item_at_exact_ttl_is_kept():
    # TTL boundary is inclusive: age == TTL survives (only > TTL expires)
    now = 1_000_000.0
    queue = [_item("edge", ts=now - QUEUE_ITEM_TTL_S)]
    assert _purge_expired_queue_items(queue, now) == queue


def test_legacy_item_without_ts_is_kept():
    # Unknown age beats losing a live notification: the setup-time
    # migration stamps legacy items so they become purgeable after a restart.
    queue = [_item("legacy")]  # no _ts key
    assert _purge_expired_queue_items(queue, 1_000_000.0) == queue


def test_malformed_ts_is_kept():
    # Same conservative rule: unreadable timestamp = unknown age = keep.
    queue = [_item("broken", ts="not-a-number")]
    assert _purge_expired_queue_items(queue, 1_000_000.0) == queue


def test_mixed_queue_purges_only_expired():
    now = 1_000_000.0
    fresh = _item("fresh", ts=now - 30)
    zombie = _item("zombie", ts=now - QUEUE_ITEM_TTL_S - 60)
    result = _purge_expired_queue_items([zombie, fresh], now)
    assert result == [fresh]


def test_state_fits_boundaries():
    assert _queue_state_fits("x" * QUEUE_STATE_MAX_LEN)
    assert not _queue_state_fits("x" * (QUEUE_STATE_MAX_LEN + 1))


def test_real_world_single_item_with_ts_fits():
    # The 2026-11-22 pastiglia payload + the new _ts field must still fit
    # the input_text cap on its own (queue of one).
    payload = {
        "text": "Paolo, hai preso la pastiglia oggi?",
        "event": "actionable_notification_pastiglia",
        "suppress_confirmation": "false",
        "alexa_device": "media_player.cucina",
        "_ts": 1795340000,
    }
    assert _queue_state_fits(json.dumps(payload))
