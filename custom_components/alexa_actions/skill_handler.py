"""Alexa skill request handler — runs inside Home Assistant.

Replaces the AWS Lambda function.  Receives Alexa POST requests directly
via the ``AlexaSkillView`` webhook, processes them using HA's internal
APIs (no HTTP roundtrips), and returns Alexa-format JSON responses.

Business logic is ported from ``lambda/lambda_function.py``.  The
``ask_sdk_core`` framework is replaced with plain JSON dispatch.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    EVENT_ALEXA_ACTIONABLE_NOTIFICATION,
    INPUT_TEXT_ENTITY,
    RESPONSE_DATE_TIME,
    RESPONSE_DIALOG,
    RESPONSE_DURATION,
    RESPONSE_FREEFORM,
    RESPONSE_NO,
    RESPONSE_NONE,
    RESPONSE_NUMERIC,
    RESPONSE_SELECT,
    RESPONSE_STRING,
    RESPONSE_YES,
)
_COMPONENT_DIR = Path(__file__).resolve().parent
_APL_DIR = _COMPONENT_DIR / "apl"

_LOGGER = logging.getLogger(__name__)

# 13/12/2026: reprompt di default quando il mittente non ne passa uno.
# Prima era ha_state.text: al primo silenzio Alexa rileggeva la domanda
# INTERA, percepita come notifica doppia (segnalazione maintainer, ricorrente).
# Spinta corta e diversa, dottrina pastiglia; costruita qui perche' il
# reprompt nel payload della coda costerebbe caratteri sul cap di 255.
# I cinque handler di mis-route continuano a ripetere la domanda di proposito
# (slot non capito = la domanda va ridetta, non e' silenzio).
DEFAULT_REPROMPT = "Puoi rispondere quando vuoi, o toccare lo schermo."

# ---------------------------------------------------------------------------
# Lambda module loading (lazy, zero ask_sdk deps)
# ---------------------------------------------------------------------------

_language_strings: dict[str, dict[str, str]] | None = None

# Prompt key constants (inlined from lambda/prompts.py to avoid import dance)
ERROR_ACOUSTIC = "ERROR_ACOUSTIC"
ERROR_CONFIG = "ERROR_CONFIG"
OKAY = "OKAY"
SELECTED = "SELECTED"
STOP_MESSAGE = "STOP_MESSAGE"
NO_NOTIFICATIONS = "NO_NOTIFICATIONS"
LABEL_YES = "LABEL_YES"
LABEL_NO = "LABEL_NO"


class HaState:
    """Parsed state from the actionable-notification entity."""

    __slots__ = (
        "event_id",
        "reprompt",
        "suppress_confirmation",
        "text",
        "dialog",
        "options",
        "display_title",
        "display_body",
        "display_confirm_buttons",
    )

    def __init__(
        self,
        event_id: str | None,
        suppress_confirmation: bool,
        text: str | None,
        reprompt: str | None = None,
        dialog: DialogDefinition | None = None,
        options: list[str] | None = None,
        display_title: str | None = None,
        display_body: str | None = None,
        display_confirm_buttons: bool = False,
    ) -> None:
        self.event_id = event_id
        self.reprompt = reprompt
        self.suppress_confirmation = suppress_confirmation
        self.text = text
        self.dialog = dialog
        self.options = options
        self.display_title = display_title
        self.display_body = display_body
        self.display_confirm_buttons = display_confirm_buttons


@dataclasses.dataclass
class DialogSlot:
    """A single slot definition within a multi-turn dialog."""

    name: str
    type: str
    prompt: str


@dataclasses.dataclass
class DialogDefinition:
    """Defines a multi-turn dialog with slots and optional confirmation.

    Schema for the ``dialog`` key in the notification payload::

        {
            "intent": "String",            # Alexa intent name to use
            "slots": [                      # Ordered list of slots to collect
                {
                    "name": "reminder_text",# Slot name (dynamic, mapped at runtime)
                    "type": "AMAZON.Person",# Alexa slot type (AMAZON.Person, AMAZON.TIME, etc.)
                    "prompt": "What do you want to be reminded of?"
                },
                ...
            ],
            "confirm": true,                # Whether to ask for confirmation
            "confirm_prompt": "I'll remind you to {reminder_text} at {reminder_time}. Correct?"
        }
    """

    intent: str
    slots: list[DialogSlot]
    confirm: bool = False
    confirm_prompt: str | None = None


def _string_to_bool(value: Any, default: bool = False) -> bool:
    """Convert a string/bool value to a boolean."""
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return default
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return default


def _load_language_strings() -> dict[str, dict[str, str]]:
    """Load language_strings.json from the component directory (cached)."""
    global _language_strings
    if _language_strings is None:
        path = _COMPONENT_DIR / "language_strings.json"
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
            # Pre-compute merged locale strings (two-tier: language prefix + exact).
            merged: dict[str, dict[str, str]] = {}
            for key, strings in raw.items():
                base = key[:2]
                # Start with language-prefix base (e.g. "en" from "en-US").
                if base not in merged:
                    merged[base] = dict(strings)
                else:
                    merged[base].update(strings)
                # Then overlay the exact locale on top.
                if key != base:
                    merged[key] = dict(merged[base])
                    merged[key].update(strings)
                elif key not in merged:
                    merged[key] = dict(strings)
            _language_strings = merged
    return _language_strings


def _get_locale_strings(locale: str) -> dict[str, str]:
    """Resolve locale-specific strings (pre-computed at load time)."""
    all_strings = _load_language_strings()
    return all_strings.get(locale) or all_strings.get(locale[:2], {})


# ---------------------------------------------------------------------------
# Slot extraction helpers (replace ask_sdk_core.utils)
# ---------------------------------------------------------------------------


def _get_slot_value(request_body: dict, slot_name: str) -> str | None:
    """Extract raw slot value from an intent request."""
    slots = (
        request_body.get("request", {})
        .get("intent", {})
        .get("slots", {})
    )
    return slots.get(slot_name, {}).get("value")


def _get_resolved_slot_value(request_body: dict, slot_name: str) -> str | None:
    """Extract first ER_SUCCESS_MATCH resolution value name."""
    slot = (
        request_body.get("request", {})
        .get("intent", {})
        .get("slots", {})
        .get(slot_name, {})
    )
    resolutions = slot.get("resolutions", {}).get("resolutionsPerAuthority", [])
    for authority in resolutions:
        if authority.get("status", {}).get("code") == "ER_SUCCESS_MATCH":
            for value in authority.get("values", []):
                name = value.get("value", {}).get("name")
                if name:
                    return name
    return None


def _get_person_id(request_body: dict) -> str | None:
    """Extract Alexa person ID from request context (voice profiles)."""
    person = request_body.get("context", {}).get("System", {}).get("person")
    return person.get("personId") if person else None


def _resolve_person_name(
    request_body: dict, person_map: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve person ID to friendly name.

    Returns:
        (person_id, person_name) tuple.
        person_name is None if person_id is not in the mapping.
    """
    person_id = _get_person_id(request_body)
    if not person_id:
        return None, None
    person_name = None
    if person_map:
        person_name = person_map.get(person_id)
    return person_id, person_name


def _get_locale(request_body: dict) -> str:
    """Extract locale from the Alexa request."""
    return request_body.get("request", {}).get("locale", "en-US")


def _get_device_id(request_body: dict) -> str | None:
    """Extract Echo device ID from request context."""
    return (
        request_body.get("context", {})
        .get("System", {})
        .get("device", {})
        .get("deviceId")
    )


def _get_transcript(request_body: dict) -> str | None:
    """Extract the raw spoken text from the Alexa request.

    Attempts, in order:
      1. ``request.intent.spokenText`` (newer Alexa API)
      2. Concatenation of all non-None slot values from ``request.intent.slots``

    Returns None when no transcript can be derived.
    """
    req = request_body.get("request", {})

    # 1. Check for native spokenText field (available in newer Alexa requests)
    spoken = req.get("intent", {}).get("spokenText")
    if spoken:
        return spoken

    # 2. Fallback: join all non-None slot values
    slots = req.get("intent", {}).get("slots", {})
    if slots:
        values = [s.get("value") for s in slots.values() if s.get("value")]
        if values:
            return " ".join(values)

    return None


# ---------------------------------------------------------------------------
# ISO 8601 duration parser (replaces isodate dependency)
# ---------------------------------------------------------------------------

_DURATION_RE = re.compile(
    r"PT(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?"
)


def _parse_iso_duration(duration: str) -> float:
    """Parse ISO 8601 duration (PT[nH][nM][nS]) to total seconds."""
    m = _DURATION_RE.fullmatch(duration)
    if not m:
        raise ValueError(f"Cannot parse duration: {duration}")
    hours = float(m.group(1) or 0)
    minutes = float(m.group(2) or 0)
    seconds = float(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


# ---------------------------------------------------------------------------
# HA state access (replaces the HomeAssistant HTTP client class)
# ---------------------------------------------------------------------------


def _get_ha_state(hass: HomeAssistant) -> HaState | None:
    """Read the actionable-notification state directly from HA.

    Supports both queue (JSON array) and legacy single-dict formats.
    When the state is an array, the first element is the active
    notification; the rest are queued for sequential delivery.
    """
    state = hass.states.get(INPUT_TEXT_ENTITY)
    if state is None:
        _LOGGER.warning("Entity %s not found", INPUT_TEXT_ENTITY)
        return None
    try:
        decoded = json.loads(state.state)
    except (json.JSONDecodeError, TypeError):
        _LOGGER.error("Cannot parse state of %s: %s", INPUT_TEXT_ENTITY, state.state)
        return None

    # Unwrap queue format: first element is the active notification.
    if isinstance(decoded, list):
        if not decoded:
            return None
        notification = decoded[0]
    elif isinstance(decoded, dict):
        notification = decoded  # backward compat
    else:
        return None

    dialog = None
    if notification.get("dialog"):
        raw = notification["dialog"]
        dialog = DialogDefinition(
            intent=raw.get("intent", "String"),
            slots=[DialogSlot(**s) for s in raw.get("slots", [])],
            confirm=raw.get("confirm", False),
            confirm_prompt=raw.get("confirm_prompt"),
        )

    return HaState(
        event_id=notification.get("event"),
        reprompt=notification.get("reprompt"),
        suppress_confirmation=_string_to_bool(notification.get("suppress_confirmation")),
        text=notification.get("text"),
        dialog=dialog,
        options=notification.get("options"),
        display_title=notification.get("display_title"),
        display_body=notification.get("display_body"),
        display_confirm_buttons=_string_to_bool(notification.get("display_confirm_buttons")),
    )


async def _advance_queue(hass: HomeAssistant) -> None:
    """Remove the completed notification and advance the queue.

    Pops the first element from the JSON array stored in the input_text
    entity, making the next queued notification (if any) the active one.
    Falls back to clearing a legacy single-dict state.
    """
    state = hass.states.get(INPUT_TEXT_ENTITY)
    if state is None:
        return
    try:
        decoded = json.loads(state.state)
    except (json.JSONDecodeError, TypeError):
        return
    if isinstance(decoded, list) and decoded:
        decoded.pop(0)
        hass.states.async_set(INPUT_TEXT_ENTITY, json.dumps(decoded))
        _LOGGER.debug(
            "Queue advanced, %d notification(s) remaining", len(decoded),
        )
    elif isinstance(decoded, dict):
        # Legacy single-notification format — clear it.
        hass.states.async_set(INPUT_TEXT_ENTITY, "[]")


def _post_ha_event(
    hass: HomeAssistant,
    ha_state: HaState,
    response: Any,
    response_type: str,
    locale_strings: dict[str, str],
    request_body: dict,
    person_map: dict[str, str] | None = None,
    event_source: str | None = None,
) -> str:
    """Fire the response event on the HA event bus.  Returns speak output."""
    body: dict[str, Any] = {
        "event_id": ha_state.event_id,
        "event_response": response,
        "event_response_type": response_type,
    }
    person_id, person_name = _resolve_person_name(request_body, person_map)
    if person_id:
        body["event_person_id"] = person_id
    if person_name:
        body["event_person_name"] = person_name
    # 2026-12-08 (TASK-190): il tocco non ha person_id ne' transcript: le
    # automazioni che leggono event_person_name devono poterlo distinguere.
    if event_source:
        body["event_source"] = event_source

    # Rich event data for automation context
    body["locale"] = _get_locale(request_body)
    device_id = _get_device_id(request_body)
    if device_id:
        body["device_id"] = device_id
    transcript = _get_transcript(request_body)
    if transcript:
        body["transcript"] = transcript
    body["timestamp"] = datetime.now(timezone.utc).isoformat()

    hass.bus.async_fire(EVENT_ALEXA_ACTIONABLE_NOTIFICATION, body)

    if not ha_state.suppress_confirmation:
        return locale_strings.get(OKAY, "Okay")
    return ""


# ---------------------------------------------------------------------------
# Response builder (replaces handler_input.response_builder)
# ---------------------------------------------------------------------------


def _is_ssml(text: str) -> bool:
    """Return True if *text* starts with ``<speak>`` after stripping whitespace."""
    return text.lstrip().startswith("<speak>")


def _build_speech(text: str) -> dict:
    """Return an Alexa outputSpeech dict, using SSML or PlainText as appropriate."""
    if _is_ssml(text):
        return {"type": "SSML", "ssml": text}
    return {"type": "PlainText", "text": text}


def _build_card(ha_state: HaState) -> dict | None:
    """Build an Alexa Simple card dict if display fields are present.

    Returns None when no display fields are provided (backward compatible).
    """
    if ha_state.display_title or ha_state.display_body:
        return {
            "type": "Simple",
            "title": ha_state.display_title or "",
            "content": ha_state.display_body or "",
        }
    return None


# ---------------------------------------------------------------------------
# APL template helpers
# ---------------------------------------------------------------------------


def _load_apl_template(name: str) -> dict:
    """Load an APL template JSON file by name (without .json extension)."""
    path = _APL_DIR / f"{name}.json"
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _strip_ssml(text: str) -> str:
    """Remove SSML tags from text for visual display."""
    return re.sub(r"<[^>]+>", "", text).strip()


def _build_apl_datasource(ha_state: HaState, locale_strings: dict | None = None) -> dict:
    """Build the APL datasource from notification state."""
    ls = locale_strings or {}
    # display_body vince sul testo vocale (e' il campo pensato per lo schermo);
    # il fallback vocale va spogliato dell'SSML, il display_body no.
    display_text = ha_state.display_body or (ha_state.text or "")
    if not ha_state.display_body and display_text.lstrip().startswith("<speak>"):
        display_text = _strip_ssml(display_text)

    return {
        "notificationData": {
            "type": "object",
            "properties": {
                "title": ha_state.display_title or "",
                "body": display_text,
                # 2026-12-08 (TASK-190 design fable): i bottoni Si'/No sono
                # opt-in esplicito del payload (display_confirm_buttons), NON
                # il negato di suppress_confirmation (quel flag significa
                # "non dire Okay", non "e' una domanda si/no").
                "hasConfirmButton": bool(ha_state.display_confirm_buttons),
                "confirmLabel": ls.get(LABEL_YES, "Yes"),
                "cancelLabel": ls.get(LABEL_NO, "No"),
                "options": ha_state.options or [],
            },
        },
    }


def _apl_token(event_id: str | None) -> str:
    """Token del RenderDocument: contratto condiviso da builder (produttore)
    e _handle_user_event (consumatore). Una sola casa per il formato."""
    return f"alexa_actions_{event_id or 'default'}"


def _supports_apl(request_body: dict) -> bool:
    """Check if the requesting device supports APL."""
    supported = (
        request_body.get("context", {})
        .get("System", {})
        .get("device", {})
        .get("supportedInterfaces", {})
    )
    return "Alexa.Presentation.APL" in supported


def _build_apl_directive(ha_state: HaState, locale_strings: dict | None = None) -> dict | None:
    """Build an APL RenderDocument directive if appropriate.

    2026-12-08 (TASK-190 design fable): la schermata e' OPT-IN per notifica:
    serve display_title o display_body nel payload. Il testo vocale da solo
    NON basta (al flip del manifest ogni actionable non deve cambiare aspetto).
    Template selection:
    - notification template: when options are NOT provided
    - selection template: when options ARE provided
    """
    if not ha_state.display_title and not ha_state.display_body:
        return None

    template_name = "selection" if ha_state.options else "notification"
    template = _load_apl_template(template_name)
    datasource = _build_apl_datasource(ha_state, locale_strings)

    return {
        "type": "Alexa.Presentation.APL.RenderDocument",
        "token": _apl_token(ha_state.event_id),
        "document": template,
        "datasources": datasource,
    }


def _build_response(
    speak_output: str | None = None,
    reprompt: str | None = None,
    should_end_session: bool = True,
    card: dict | None = None,
    directives: list[dict] | None = None,
) -> dict:
    """Build a standard Alexa skill response JSON envelope."""
    response: dict[str, Any] = {}
    if speak_output:
        response["outputSpeech"] = _build_speech(speak_output)
    if reprompt:
        response["reprompt"] = {"outputSpeech": _build_speech(reprompt)}
    if card:
        response["card"] = card
    response["shouldEndSession"] = should_end_session
    if directives:
        response.setdefault("directives", []).extend(directives)
    return {"version": "1.0", "response": response}


def _build_elicit_slot_response(
    intent_name: str,
    slot_name: str,
    speak_output: str,
    reprompt: str | None = None,
) -> dict:
    """Build an ElicitSlot directive response to ask for a specific missing slot."""
    result = _build_response(
        speak_output=speak_output,
        reprompt=reprompt or speak_output,
        should_end_session=False,
    )
    result["response"]["directives"] = [{
        "type": "Dialog.ElicitSlot",
        "slotToElicit": slot_name,
        "updatedIntent": {
            "name": intent_name,
            "confirmationStatus": "NONE",
            "slots": {},
        },
    }]
    return result


def _build_confirm_intent_response(
    intent_name: str,
    slots: dict,
    speak_output: str,
) -> dict:
    """Build a ConfirmIntent directive response for final confirmation."""
    result = _build_response(speak_output=speak_output, should_end_session=False)
    result["response"]["directives"] = [{
        "type": "Dialog.ConfirmIntent",
        "updatedIntent": {
            "name": intent_name,
            "confirmationStatus": "NONE",
            "slots": slots,
        },
    }]
    return result


# ---------------------------------------------------------------------------
# Dialog state tracking helpers
# ---------------------------------------------------------------------------


def _get_session_attributes(request_body: dict) -> dict:
    """Extract session attributes from the Alexa request."""
    return request_body.get("session", {}).get("attributes", {})


def _get_next_missing_slot(
    dialog: DialogDefinition, collected: dict[str, str],
) -> DialogSlot | None:
    """Find the first slot in the dialog definition that hasn't been collected."""
    for slot in dialog.slots:
        if slot.name not in collected or collected[slot.name] is None:
            return slot
    return None


# ---------------------------------------------------------------------------
# Intent handlers
# ---------------------------------------------------------------------------


async def _handle_launch(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """LaunchRequest — speak the notification text or start a multi-turn dialog."""
    ha_state = _get_ha_state(hass)
    if not ha_state or not ha_state.event_id:
        speak = ls.get(NO_NOTIFICATIONS, "No pending notifications")
        return _build_response(speak_output=speak)

    # Multi-turn dialog: start by eliciting the first slot
    if ha_state.dialog and ha_state.dialog.slots:
        first_slot = ha_state.dialog.slots[0]
        response = _build_elicit_slot_response(
            intent_name=ha_state.dialog.intent,
            slot_name=first_slot.name,
            speak_output=first_slot.prompt,
        )
        response["sessionAttributes"] = {"_dialog_slots": {}}
        return response

    # Single-turn: reprompt di default corto (non la domanda intera, vedi DEFAULT_REPROMPT)
    reprompt = ha_state.reprompt or DEFAULT_REPROMPT
    card = _build_card(ha_state)

    # Build APL directive for screen-capable devices
    apl_directives: list[dict] = []
    if _supports_apl(body):
        apl_directive = _build_apl_directive(ha_state, ls)
        if apl_directive:
            apl_directives.append(apl_directive)

    return _build_response(
        speak_output=ha_state.text, reprompt=reprompt, should_end_session=False,
        card=card,
        directives=apl_directives or None,
    )


def _make_simple_response_handler(response_const: str):
    """Create a handler that reads state, posts an event, and responds."""

    async def _handler(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
        ha_state = _get_ha_state(hass)
        if not ha_state:
            return _build_response()
        speak = _post_ha_event(hass, ha_state, response_const, response_const, ls, body, person_map)
        return _build_response(speak_output=speak)

    return _handler


_handle_yes = _make_simple_response_handler(RESPONSE_YES)
_handle_no = _make_simple_response_handler(RESPONSE_NO)

# TASK-190: azioni SendEvent dei template APL -> costante risposta (stesso
# posting delle voci Yes/No, coda avanzata dall'handler touch)
_TOUCH_ACTIONS = {"confirmAction": RESPONSE_YES, "cancelAction": RESPONSE_NO}


async def _handle_number(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Number intent — extract numeric slot, fire ResponseNumeric."""
    ha_state = _get_ha_state(hass)
    if not ha_state:
        return _build_response()
    number = _get_slot_value(body, "Numbers")
    if number == "?" or not number:
        _LOGGER.warning("Number intent fired with unresolvable numeric slot; re-asking (possible mis-route)")
        reprompt = ha_state.reprompt or ha_state.text
        return _build_response(speak_output=reprompt, reprompt=reprompt, should_end_session=False)
    speak = _post_ha_event(hass, ha_state, number, RESPONSE_NUMERIC, ls, body, person_map)
    return _build_response(speak_output=speak)


async def _handle_string(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """String intent — extract string slot, fire ResponseString."""
    ha_state = _get_ha_state(hass)
    if not ha_state:
        return _build_response()
    strings = _get_slot_value(body, "Strings")
    speak = _post_ha_event(hass, ha_state, strings, RESPONSE_STRING, ls, body, person_map)
    return _build_response(speak_output=speak)


async def _handle_freeform(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """FreeForm intent — extract SearchQuery slot, fire ResponseFreeForm."""
    ha_state = _get_ha_state(hass)
    if not ha_state:
        return _build_response()
    text = _get_slot_value(body, "FreeFormText")
    speak = _post_ha_event(hass, ha_state, text, RESPONSE_FREEFORM, ls, body, person_map)
    return _build_response(speak_output=speak)


async def _handle_select(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Select intent — resolve slot, fire ResponseSelect, speak selection.

    Resolution strategy:
    1. ER_SUCCESS_MATCH from Alexa (slot resolved via interaction model).
    2. Fallback: case-insensitive match of the raw slot value against the
       ``options`` list from the notification payload (covers the case
       where the SMAPI model build has not completed yet).
    """
    ha_state = _get_ha_state(hass)
    if not ha_state:
        return _build_response()
    selection = _get_resolved_slot_value(body, "Selections")
    if not selection:
        # Fallback: match raw slot value against provided options
        raw = _get_slot_value(body, "Selections")
        if raw and ha_state.options:
            for opt in ha_state.options:
                if opt.lower() == raw.lower():
                    selection = opt
                    break
    if not selection:
        _LOGGER.warning("Select intent fired with unresolvable selection slot; re-asking (possible mis-route)")
        reprompt = ha_state.reprompt or ha_state.text
        return _build_response(speak_output=reprompt, reprompt=reprompt, should_end_session=False)
    _post_ha_event(hass, ha_state, selection, RESPONSE_SELECT, ls, body, person_map)
    template = ls.get(SELECTED, "You selected {}")
    speak = template.format(selection)
    return _build_response(speak_output=speak)


async def _handle_duration(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Duration intent — parse ISO 8601, fire ResponseDuration with seconds."""
    ha_state = _get_ha_state(hass)
    if not ha_state:
        return _build_response()
    duration = _get_slot_value(body, "Durations")
    try:
        seconds = _parse_iso_duration(duration)
    except ValueError:
        _LOGGER.warning("Duration intent fired with unparseable duration; re-asking (possible mis-route)")
        reprompt = ha_state.reprompt or ha_state.text
        return _build_response(speak_output=reprompt, reprompt=reprompt, should_end_session=False)
    speak = _post_ha_event(hass, ha_state, seconds, RESPONSE_DURATION, ls, body, person_map)
    return _build_response(speak_output=speak)


async def _handle_date(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Date intent — parse date/time slots, fire ResponseDateTime."""
    ha_state = _get_ha_state(hass)
    if not ha_state:
        return _build_response()
    date_val = _get_slot_value(body, "Dates")
    time_val = _get_slot_value(body, "Times")
    if not date_val and not time_val:
        _LOGGER.warning("Date intent fired with empty date/time slots; re-asking (possible mis-route)")
        reprompt = ha_state.reprompt or ha_state.text
        return _build_response(speak_output=reprompt, reprompt=reprompt, should_end_session=False)
    result = {**_parse_date(date_val), **_parse_time(time_val)}
    speak = _post_ha_event(
        hass, ha_state, json.dumps(result), RESPONSE_DATE_TIME, ls, body, person_map,
    )
    return _build_response(speak_output=speak)


async def _handle_cancel_stop(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Cancel/Stop intents — speak stop message."""
    return _build_response(speak_output=ls.get(STOP_MESSAGE, "Goodbye"))


async def _handle_dialog_turn(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Handle a multi-turn dialog intent — collect slots until complete.

    This handler is invoked when session attributes indicate an active
    multi-turn dialog (``_dialog_slots`` key present).  It collects slot
    values from each turn, persists them in session attributes, and fires
    the HA event once all slots are filled (and optionally confirmed).
    """
    ha_state = _get_ha_state(hass)
    if not ha_state or not ha_state.dialog:
        return _build_response()

    dialog = ha_state.dialog
    session_attrs = _get_session_attributes(body)
    collected: dict[str, str] = dict(session_attrs.get("_dialog_slots", {}))

    # Collect slot values from this turn
    for slot in dialog.slots:
        val = _get_slot_value(body, slot.name)
        if val and val != "?":
            collected[slot.name] = val

    # Check for confirmation response (YES/NO after ConfirmIntent)
    intent_name = body.get("request", {}).get("intent", {}).get("name", "")
    if intent_name == "AMAZON.YesIntent" and session_attrs.get("_awaiting_confirm"):
        # All slots collected and confirmed — fire event
        _post_ha_event(
            hass, ha_state, json.dumps(collected), RESPONSE_DIALOG, ls, body, person_map,
        )
        speak = ls.get(OKAY, "Okay")
        return _build_response(speak_output=speak, should_end_session=True)

    if intent_name == "AMAZON.NoIntent" and session_attrs.get("_awaiting_confirm"):
        # User rejected confirmation — re-elicit first slot to start over
        collected.clear()
        if not dialog.slots:
            return _build_response()
        first_slot = dialog.slots[0]
        response = _build_elicit_slot_response(
            intent_name=dialog.intent,
            slot_name=first_slot.name,
            speak_output=first_slot.prompt,
        )
        response["sessionAttributes"] = {"_dialog_slots": {}}
        return response

    # Check if more slots are needed
    next_slot = _get_next_missing_slot(dialog, collected)
    if next_slot:
        response = _build_elicit_slot_response(
            intent_name=dialog.intent,
            slot_name=next_slot.name,
            speak_output=next_slot.prompt,
        )
        response["sessionAttributes"] = {"_dialog_slots": collected}
        return response

    # All slots collected
    if dialog.confirm and dialog.confirm_prompt:
        # Build confirmation prompt with slot values substituted (single-pass)
        prompt = dialog.confirm_prompt.format_map(
            {k: str(v) for k, v in collected.items()}
        )
        response = _build_confirm_intent_response(
            intent_name=dialog.intent,
            slots={
                s.name: {"name": s.name, "value": collected.get(s.name)}
                for s in dialog.slots
            },
            speak_output=prompt,
        )
        response["sessionAttributes"] = {
            "_dialog_slots": collected,
            "_awaiting_confirm": True,
        }
        return response

    # No confirmation needed — fire event immediately
    _post_ha_event(
        hass, ha_state, json.dumps(collected), RESPONSE_DIALOG, ls, body, person_map,
    )
    speak = "" if ha_state.suppress_confirmation else ls.get(OKAY, "Okay")
    return _build_response(speak_output=speak, should_end_session=True)


async def _handle_fallback(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Fallback intent — fire ResponseNone."""
    ha_state = _get_ha_state(hass)
    if ha_state:
        _post_ha_event(hass, ha_state, RESPONSE_NONE, RESPONSE_NONE, ls, body, person_map)
    return _build_response()


async def _handle_session_ended(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """SessionEndedRequest — fire ResponseNone only on a genuine reprompt timeout.

    USER_INITIATED almost always means the session was killed by a newer launch
    (a long-lived zombie session), NOT that the active notification was answered.
    Firing/popping on it misattributes the end to whatever notification is now at
    queue[0] (often a brand-new one), popping it and making the new LaunchRequest
    speak "No pending notifications". So USER_INITIATED is ignored; re-asking is
    handled by the reminder's staleness logic, and the queue advances only on
    real IntentResponses.
    """
    reason = body.get("request", {}).get("reason", "")
    if reason == "EXCEEDED_MAX_REPROMPTS":
        ha_state = _get_ha_state(hass)
        if ha_state:
            # TASK-161: fire ResponseNone FIRST (the handle_response
            # auto-trigger listener reads the pre-advance queue and
            # launches queue[1], the genuine next item), THEN pop the
            # timed-out head. Without the advance, the expired item stayed
            # at queue[0] forever: the auto-trigger spoke the stale item
            # and a queued new notification stayed buried.
            _post_ha_event(hass, ha_state, RESPONSE_NONE, RESPONSE_NONE, ls, body, person_map)
            await _advance_queue(hass)
    return _build_response()


async def _handle_user_event(hass: HomeAssistant, body: dict, ls: dict, person_map: dict[str, str] | None = None) -> dict:
    """Alexa.Presentation.APL.UserEvent: a touch on the notification screen.

    2026-12-08 (TASK-190, design fable): handler PARALLELO, mai intent
    sintetico (fingerrebbe slot/resolutions e passerebbe dal routing dialog).
    Il pop NON avviene per qualunque request type: _REQUEST_TYPE_HANDLERS non
    avanza mai la coda, quindi qui l'avanzamento e' ESPLICITO e segue il
    pattern TASK-161: evento PRIMA, pop DOPO.

    Guardia token: il RenderDocument porta token "alexa_actions_{event_id}";
    agiamo solo se coincide con l'event_id di queue[0]. Uno schermo vecchio
    rimasto su, o un doppio tocco a coda gia' avanzata, risponderebbero a una
    notifica successiva: la voce non puo' avere questa protezione, il tocco si'.
    """
    ha_state = _get_ha_state(hass)
    # review 8/12 (important): un tocco orfano (schermo stantio, doppio tocco
    # dopo il pop) arriva in una sessione NUOVA: non c'e' niente di vivo da
    # proteggere e CHIUDERLA evita che il timeout EXCEEDED_MAX_REPROMPTS
    # spari ResponseNone sulla notifica sbagliata (classe zombie d9c4a0f).
    # La sessione resta aperta solo se il tocco cavalca quella viva.
    orphan = not ha_state or not ha_state.event_id or (
        body.get("session", {}).get("new") is True
    )
    if not ha_state or not ha_state.event_id:
        return _build_response(should_end_session=orphan)

    req = body.get("request", {})
    token = req.get("token", "")
    if token != _apl_token(ha_state.event_id):
        _LOGGER.debug(
            "UserEvent token mismatch (got %r, active %s): touch ignorato, nessun evento, nessun pop",
            token, ha_state.event_id,
        )
        return _build_response(should_end_session=orphan)

    # Il touch non e' supportato sulle notifiche dialog multi-turn (v1):
    # quelle hanno la loro contabilita' in session attrs.
    if ha_state.dialog:
        _LOGGER.debug("UserEvent su notifica dialog (%s): touch ignorato", ha_state.event_id)
        return _build_response(should_end_session=False)

    arguments = req.get("arguments") or []
    action = arguments[0] if arguments else ""

    confirmation = _TOUCH_ACTIONS.get(action)
    if confirmation:
        speak = _post_ha_event(
            hass, ha_state, confirmation, confirmation, ls, body, person_map,
            event_source="touch",
        )
        await _advance_queue(hass)
        return _build_response(speak_output=speak)

    if action == "optionSelected":
        value = arguments[1] if len(arguments) > 1 else ""
        # match ESATTO, non case-insensitive come la voce (_handle_select):
        # il template APL manda la stringa dell'opzione letterale; senza
        # opzioni nella notifica, nessuna selezione e' valida (webhook pubblico)
        if not value or value not in (ha_state.options or []):
            _LOGGER.warning(
                "UserEvent optionSelected con valore non valido (%r): re-asking, nessun pop",
                value,
            )
            reprompt = ha_state.reprompt or ha_state.text
            return _build_response(speak_output=reprompt, reprompt=reprompt, should_end_session=False)
        _post_ha_event(
            hass, ha_state, value, RESPONSE_SELECT, ls, body, person_map,
            event_source="touch",
        )
        await _advance_queue(hass)
        speak = ls.get(SELECTED, "You selected {}").format(value)
        return _build_response(speak_output=speak)

    _LOGGER.warning("UserEvent con action sconosciuta %r: ignorato", action)
    return _build_response(should_end_session=False)


# ---------------------------------------------------------------------------
# Date/time parsing helpers
# ---------------------------------------------------------------------------


def _parse_date(date: str | None) -> dict[str, str | None]:
    """Parse an Alexa date string ``YYYY-MM-DD`` into components."""
    result: dict[str, str | None] = {"day": None, "month": None, "year": None}
    if not date:
        return result
    parts = date.split("-")
    result["year"] = parts[0] if len(parts) >= 1 else None
    result["month"] = parts[1] if len(parts) >= 2 else None
    result["day"] = parts[2] if len(parts) >= 3 else None
    return result


def _parse_time(time: str | None) -> dict[str, str | None]:
    """Parse an Alexa time string (``HH:MM`` or suffixed) into components."""
    result: dict[str, str | None] = {"seconds": None, "minute": None, "hour": None}
    if not time:
        return result
    lower = time.lower()
    if "s" in lower:
        result["seconds"] = lower.replace("s", "")
        return result
    if "m" in lower:
        result["minute"] = lower.replace("m", "")
        return result
    if "h" in lower:
        result["hour"] = lower.replace("h", "")
        return result
    parts = time.split(":")
    result["hour"] = parts[0] if len(parts) >= 1 else None
    result["minute"] = parts[1] if len(parts) >= 2 else None
    result["seconds"] = parts[2] if len(parts) >= 3 else None
    return result


# ---------------------------------------------------------------------------
# Top-level dispatcher
# ---------------------------------------------------------------------------

_INTENT_HANDLERS: dict[str, Any] = {
    "AMAZON.YesIntent": _handle_yes,
    "AMAZON.NoIntent": _handle_no,
    "Number": _handle_number,
    "String": _handle_string,
    "FreeForm": _handle_freeform,
    "Select": _handle_select,
    "Duration": _handle_duration,
    "Date": _handle_date,
    "AMAZON.CancelIntent": _handle_cancel_stop,
    "AMAZON.StopIntent": _handle_cancel_stop,
    "AMAZON.FallbackIntent": _handle_fallback,
}

_REQUEST_TYPE_HANDLERS: dict[str, Any] = {
    "LaunchRequest": _handle_launch,
    "SessionEndedRequest": _handle_session_ended,
    "Alexa.Presentation.APL.UserEvent": _handle_user_event,
}


async def handle_alexa_request(
    hass: HomeAssistant,
    request_body: dict,
    person_map: dict[str, str] | None = None,
) -> dict:
    """Main entry point — dispatch an incoming Alexa request.

    Args:
        hass: Home Assistant instance for state access and event firing.
        request_body: The raw JSON body of the Alexa POST request.
        person_map: Optional mapping of Alexa personId → friendly name.

    Returns:
        Alexa-format response dict.
    """
    locale_strings = _get_locale_strings(_get_locale(request_body))

    try:
        req = request_body.get("request", {})
        req_type = req.get("type", "")

        if req_type == "IntentRequest":
            intent_name = req.get("intent", {}).get("name", "")

            # Check if a multi-turn dialog is active via session attributes.
            # When _dialog_slots is present in session, the request is part of
            # an ongoing dialog and must be routed to _handle_dialog_turn
            # regardless of the intent name.
            session_attrs = _get_session_attributes(request_body)
            if session_attrs.get("_dialog_slots") is not None:
                result = await _handle_dialog_turn(hass, request_body, locale_strings, person_map)
            elif intent_name in ("AMAZON.YesIntent", "AMAZON.NoIntent"):
                if session_attrs.get("_awaiting_confirm"):
                    result = await _handle_dialog_turn(hass, request_body, locale_strings, person_map)
                else:
                    handler = _INTENT_HANDLERS.get(intent_name)
                    if handler:
                        result = await handler(hass, request_body, locale_strings, person_map)
                    else:
                        _LOGGER.warning("Unhandled intent: %s", intent_name)
                        result = _build_response()
            else:
                # Standard single-turn intent dispatch
                handler = _INTENT_HANDLERS.get(intent_name)
                if handler:
                    result = await handler(hass, request_body, locale_strings, person_map)
                else:
                    _LOGGER.warning("Unhandled intent: %s", intent_name)
                    result = _build_response()

            # Advance queue when session ends (notification answered).
            if result.get("response", {}).get("shouldEndSession", False):
                await _advance_queue(hass)
            return result

        handler = _REQUEST_TYPE_HANDLERS.get(req_type)
        if handler:
            result = await handler(hass, request_body, locale_strings, person_map)
            # Do NOT advance the queue on SessionEndedRequest: it is frequently a
            # zombie session killed by a newer launch, and popping here
            # misattributes the end to the new notification at queue[0]. The queue
            # advances on real IntentResponses instead.
            return result

        _LOGGER.warning("Unhandled request type: %s", req_type)
        return _build_response()

    except Exception:  # noqa: BLE001
        _LOGGER.exception("Error processing Alexa request")
        try:
            ha_state = _get_ha_state(hass)
            if ha_state and ha_state.text:
                speak = locale_strings.get(
                    ERROR_ACOUSTIC,
                    "There was an error with the acoustic request: {text}",
                ).format(text=ha_state.text)
                return _build_response(
                    speak_output=speak, reprompt="", should_end_session=False,
                )
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Could not read HA state for error recovery")
        speak = locale_strings.get(
            ERROR_CONFIG, "There was an error with the skill configuration.",
        )
        return _build_response(speak_output=speak)
