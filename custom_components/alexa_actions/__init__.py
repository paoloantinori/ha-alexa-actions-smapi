"""Alexa Actionable Notifications integration."""
from __future__ import annotations

import json
import logging
import time
import uuid

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_LOCALES,
    CONF_REFRESH_TOKEN,
    CONF_SKILL_ID,
    DOMAIN,
    EVENT_ALEXA_ACTIONABLE_NOTIFICATION,
    INPUT_TEXT_ENTITY,
    QUEUE_ITEM_TTL_S,
    QUEUE_STATE_MAX_LEN,
    SCOPE_PROACTIVE,
    SCOPE_SMAPI,
    SERVICE_SEND,
    SERVICE_SEND_PROACTIVE,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_SEND_SCHEMA = vol.Schema(
    {
        vol.Required("text"): str,
        vol.Optional("alexa_device"): str,
        vol.Optional("event_id"): str,
        vol.Optional("reprompt"): str,
        vol.Optional("suppress_confirmation", default=False): bool,
        vol.Optional("options"): [str],
        vol.Optional("dialog"): dict,
        vol.Optional("display_title"): str,
        vol.Optional("display_body"): str,
        vol.Optional("display_confirm_buttons", default=False): bool,
        # HA UI may inject entity_id into data; tolerate it silently.
        vol.Optional("entity_id"): str,
    }
)

SERVICE_SEND_PROACTIVE_SCHEMA = vol.Schema(
    {
        vol.Required("text"): str,
        vol.Optional("event_type", default="AMAZON.MessageAlert.Activated"): str,
        vol.Optional("locale"): str,
        vol.Optional("reference_id"): str,
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Alexa Actions from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = entry.data

    # TASK-161 migration: stamp any pre-fix queue items (no ``_ts``) with
    # the current time once, at setup, so the expiry purge can manage them.
    # Without this, items written before the fix would never expire.
    # The write is fits-guarded: stamping ~20 chars/item onto a legacy
    # list already near the 255-char cap must never break setup.
    decoded = _read_queue_state(hass)
    if isinstance(decoded, list) and any(
        isinstance(item, dict) and "_ts" not in item for item in decoded
    ):
        for item in decoded:
            if isinstance(item, dict):
                item.setdefault("_ts", int(time.time()))
        migrated = json.dumps(decoded)
        if _queue_state_fits(migrated):
            await _async_set_input_text_state(hass, migrated)
            _LOGGER.info(
                "Queue migration: stamped %d legacy item(s) with _ts",
                len(decoded),
            )
        else:
            # Cannot stamp without overflowing: stamp nothing (items stay
            # kept, expiry-managed after the next natural queue turnover).
            _LOGGER.warning(
                "Queue migration skipped: stamped state would exceed %d chars",
                QUEUE_STATE_MAX_LEN,
            )

    async def async_send_notification(call: ServiceCall) -> None:
        """Handle the alexa_actions.send service call.

        Appends the notification to a JSON-array queue stored in the
        input_text entity.  The first element is the "active" notification;
        additional elements are queued and delivered sequentially after the
        active one receives a response.

        Backward compatible: if the existing entity state is a single dict
        (pre-queue format), it is wrapped into a one-element array before
        appending.
        """
        text = call.data["text"]
        # Support both: data.alexa_device (direct YAML) and
        # target.entity_id (blueprints / HA UI service calls).
        alexa_device = call.data.get("alexa_device") or ""
        if not alexa_device and call.target and call.target.entity_id:
            alexa_device = next(iter(call.target.entity_id), "")
        if not alexa_device:
            _LOGGER.error("alexa_device is required — pass via data or target")
            return

        event_id = call.data.get("event_id", str(uuid.uuid4()))
        suppress_confirmation = call.data["suppress_confirmation"]
        options = call.data.get("options", [])

        # Validate skill_id early, before writing state.
        skill_id = entry.data.get(CONF_SKILL_ID, "")
        if not skill_id:
            _LOGGER.error("No skill_id configured — cannot invoke skill")
            return

        payload = {
            "text": text,
            "event": event_id,
            "alexa_device": alexa_device,
        }
        # TASK-161: the queue lives in a 255-char input_text state, so the
        # payload stays lean. suppress_confirmation is stored only when it
        # differs from the reader's default (skill_handler's _string_to_bool
        # returns False for a missing key), saving ~33 chars per item.
        if suppress_confirmation:
            payload["suppress_confirmation"] = "true"
        # TASK-190: bool come "true" stringa, stessa convenzione di lettura
        if call.data.get("display_confirm_buttons"):
            payload["display_confirm_buttons"] = "true"
        if options:
            payload["options"] = options

        # Conditionally include optional payload fields.
        # Each field is read from the validated service call data and
        # added to the payload only when truthy (keeps payload lean
        # and avoids storing empty strings / empty dicts in the entity).
        for _key in ("reprompt", "dialog", "display_title", "display_body"):
            _val = call.data.get(_key)
            if _val:
                payload[_key] = _val

        # --- Queue-based storage ---
        # Read the current entity state and parse it as a JSON array.
        # Backward compat: a single dict (pre-queue format) is wrapped.
        queue: list[dict] = []
        decoded = _read_queue_state(hass)
        if isinstance(decoded, list):
            queue = decoded
        elif isinstance(decoded, dict):
            # Legacy single-notification format: wrap in array.
            # Inject alexa_device if missing so it can be used for
            # auto-trigger when this notification is eventually
            # processed after the new one completes. Stamp _ts too,
            # or the wrapped item is immortal for the purge (finding
            # QUALITY-1: the entity's initial state IS a legacy dict).
            decoded.setdefault("alexa_device", alexa_device)
            decoded.setdefault("_ts", int(time.time()))
            queue = [decoded]

        # TASK-161: purge zombies BEFORE computing was_empty, so a stale
        # unanswered item does not wedge the queue and the new notification
        # is delivered immediately when it replaces the expired one.
        queue = _purge_expired_queue_items(queue, time.time())

        was_empty = len(queue) == 0
        payload["_ts"] = int(time.time())  # int: 10 chars instead of 18
        queue.append(payload)
        new_state = json.dumps(queue)
        if not _queue_state_fits(new_state):
            # Raise (not silent return): a caller like the pastiglia loop
            # must SEE the failure in its trace instead of waiting 15 min
            # for an answer that never comes. continue_on_error: true in
            # the caller keeps the sequence alive.
            raise HomeAssistantError(
                f"Queue state too long for {INPUT_TEXT_ENTITY} "
                f"({len(new_state)} > {QUEUE_STATE_MAX_LEN} chars) even "
                f"after purge; dropping new notification event_id={event_id}"
            )
        await _async_set_input_text_state(hass, new_state)

        # Dynamic slot update: fire-and-forget SMAPI call to update the
        # Selections slot type with the provided options.  The model build
        # on Amazon's side takes 30-180 s; we do NOT wait for it.  If the
        # build completes before the user speaks, Alexa matches exactly.
        # Otherwise, skill_handler falls back to text matching.
        if options:
            try:
                from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET

                from .api import LWAClient
                from .smapi import SMAPI

                refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
                locales = entry.data.get(CONF_LOCALES, ["en-US"])
                client_id = entry.data.get(CONF_CLIENT_ID)
                client_secret = entry.data.get(CONF_CLIENT_SECRET)

                if refresh_token and client_id and client_secret and locales:
                    lwa = LWAClient(hass, client_id, client_secret)
                    lwa.set_refresh_token(SCOPE_SMAPI, refresh_token)
                    smapi_client = SMAPI(lwa)
                    # Update first locale only (all locales share the slot type)
                    hass.async_create_task(
                        smapi_client.async_update_slot_type(
                            skill_id, locales[0], options,
                        )
                    )
                    _LOGGER.debug(
                        "Triggered SMAPI slot update for %d options", len(options),
                    )
            except Exception:
                _LOGGER.warning(
                    "SMAPI slot update failed (non-fatal)", exc_info=True,
                )

        # Only trigger play_media when the queue was empty (this is the
        # first / only notification).  When items are already queued, the
        # auto-trigger in handle_response will invoke subsequent ones.
        if was_empty:
            await hass.services.async_call(
                "media_player",
                "play_media",
                {
                    "entity_id": alexa_device,
                    "media_content_id": skill_id,
                    "media_content_type": "skill",
                },
                blocking=False,
            )
            _LOGGER.info(
                "Sent actionable notification: event_id=%s, device=%s",
                event_id, alexa_device,
            )
        else:
            _LOGGER.info(
                "Queued notification (position %d): event_id=%s, device=%s",
                len(queue), event_id, alexa_device,
            )

    hass.services.async_register(
        DOMAIN, SERVICE_SEND, async_send_notification, schema=SERVICE_SEND_SCHEMA
    )

    # ------------------------------------------------------------------
    # Proactive Events service
    # ------------------------------------------------------------------

    async def async_send_proactive(call: ServiceCall) -> None:
        """Handle the alexa_actions.send_proactive service call.

        Sends a proactive notification via the Alexa Proactive Events API.
        This does NOT require ``play_media`` or ``alexa_media`` — Amazon
        pushes the event directly to the user's devices.
        """
        text = call.data["text"]
        event_type = call.data["event_type"]
        locale = call.data.get(
            "locale",
            entry.data.get(CONF_LOCALES, ["en-US"])[0],
        )
        reference_id = call.data.get("reference_id")

        try:
            from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET

            from .api import LWAClient
            from .proactive_events import ProactiveEventsClient

            refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
            client_id = entry.data.get(CONF_CLIENT_ID)
            client_secret = entry.data.get(CONF_CLIENT_SECRET)

            if not all([refresh_token, client_id, client_secret]):
                _LOGGER.error(
                    "Cannot send proactive event — missing LWA credentials. "
                    "Re-configure the integration."
                )
                return

            lwa = LWAClient(hass, client_id, client_secret)
            # Register refresh token for both scopes so the client can try
            # the proactive-events scope first, then fall back to SMAPI.
            lwa.set_refresh_token(SCOPE_SMAPI, refresh_token)
            lwa.set_refresh_token(SCOPE_PROACTIVE, refresh_token)

            client = ProactiveEventsClient(lwa)
            result = await client.async_send_notification(
                text=text,
                event_type=event_type,
                locale=locale,
                reference_id=reference_id,
            )
            _LOGGER.info(
                "Proactive event sent: event_type=%s, result=%s",
                event_type,
                result,
            )
        except Exception:
            _LOGGER.error(
                "Failed to send proactive event", exc_info=True,
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_PROACTIVE,
        async_send_proactive,
        schema=SERVICE_SEND_PROACTIVE_SCHEMA,
    )

    # Register the Alexa skill webhook view.
    from .views import AlexaSkillView
    hass.http.register_view(AlexaSkillView(hass))

    @callback
    def handle_response(event) -> None:
        """Handle response events from the skill handler.

        After a notification receives its response, check whether more
        notifications remain in the queue and trigger the next one.
        """
        _LOGGER.info(
            "Received Alexa response: event_id=%s, type=%s, response=%s",
            event.data.get("event_id"),
            event.data.get("event_response_type"),
            str(event.data.get("event_response", ""))[:100],
        )

        # Auto-trigger next queued notification.
        # After _advance_queue removes the completed item, the new first
        # element (if any) is the next notification to deliver.
        current = hass.states.get(INPUT_TEXT_ENTITY)
        if not current or not current.state:
            return
        try:
            queue = json.loads(current.state)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(queue, list) or len(queue) < 2:
            # AUTO_TRIGGER_GUARD: 0 items = nothing queued; 1 item = only the
            # just-answered notification (still head of the queue until
            # _advance_queue pops it, because this listener fires inside the
            # response event BEFORE the advance). Only auto-trigger when an
            # ADDITIONAL notification is genuinely queued beyond the one just
            # answered; otherwise we re-launch the answered skill and it speaks
            # "No pending notifications" on the now-empty queue.
            return

        next_item = queue[1]
        device = next_item.get("alexa_device", "")
        skill_id = entry.data.get(CONF_SKILL_ID, "")
        if device and skill_id:
            hass.async_create_task(
                hass.services.async_call(
                    "media_player",
                    "play_media",
                    {
                        "entity_id": device,
                        "media_content_id": skill_id,
                        "media_content_type": "skill",
                    },
                    blocking=False,
                )
            )
            _LOGGER.info(
                "Auto-triggering next queued notification: event_id=%s, device=%s",
                next_item.get("event"), device,
            )

    remove_listener = hass.bus.async_listen(EVENT_ALEXA_ACTIONABLE_NOTIFICATION, handle_response)

    hass.data[DOMAIN][f"{entry.entry_id}_unload"] = [
        lambda: hass.services.async_remove(DOMAIN, SERVICE_SEND),
        lambda: hass.services.async_remove(DOMAIN, SERVICE_SEND_PROACTIVE),
        remove_listener,
    ]

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_funcs = hass.data[DOMAIN].pop(f"{entry.entry_id}_unload", [])
    for func in unload_funcs:
        func()

    hass.data[DOMAIN].pop(entry.entry_id, None)

    # Remove service if no more entries
    if not hass.data[DOMAIN]:
        hass.services.async_remove(DOMAIN, SERVICE_SEND)
        hass.services.async_remove(DOMAIN, SERVICE_SEND_PROACTIVE)

    return True


async def _async_set_input_text_state(hass: HomeAssistant, value: str) -> None:
    """Set the state of the input_text entity."""
    hass.states.async_set(INPUT_TEXT_ENTITY, value)


def _read_queue_state(hass: HomeAssistant) -> list[dict] | dict | None:
    """Parse the input_text queue entity state (single source of truth).

    Returns the decoded JSON (list, or a legacy pre-queue dict), or None
    for a missing/unparseable state. Callers own the wrapping policy.
    """
    current_state = hass.states.get(INPUT_TEXT_ENTITY)
    if not current_state or not current_state.state:
        return None
    try:
        return json.loads(current_state.state)
    except (json.JSONDecodeError, TypeError):
        _LOGGER.warning("Could not parse existing queue state, overwriting")
        return None


def _purge_expired_queue_items(queue: list[dict], now: float) -> list[dict]:
    """TASK-161: drop queue items older than the TTL.

    An active notification that never receives a response is a zombie:
    Alexa sessions die after their reprompts in under a minute, so an item
    still queued after QUEUE_ITEM_TTL_S was simply never answered. Items
    without a readable ``_ts`` are KEPT (unknown age beats losing a live
    notification; the setup-time migration stamps legacy items so every
    post-restart item carries a timestamp).
    """
    kept: list[dict] = []
    for item in queue:
        try:
            age = now - float(item["_ts"])
        except (KeyError, TypeError, ValueError):
            age = 0.0
        if age > QUEUE_ITEM_TTL_S:
            _LOGGER.warning(
                "Purging expired queue item (age %.0fs > %ds TTL): event_id=%s",
                age,
                QUEUE_ITEM_TTL_S,
                item.get("event", "?"),
            )
        else:
            kept.append(item)
    return kept


def _queue_state_fits(state: str) -> bool:
    """TASK-161: the queue lives in an input_text capped at 255 chars."""
    return len(state) <= QUEUE_STATE_MAX_LEN
