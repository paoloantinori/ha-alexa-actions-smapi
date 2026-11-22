# Alexa Actionable Notifications via SMAPI

A Home Assistant custom integration that enables bidirectional communication with Alexa through actionable notifications. Users hear a question on their Echo device and respond by voice — Yes/No, text, a number, a selection, a duration, or a date/time — all without writing AWS Lambda code or managing cloud infrastructure.

Based on [keatontaylor/alexa-actions](https://github.com/keatontaylor/alexa-actions).

## How It Works

The integration runs entirely inside Home Assistant. No AWS Lambda, no external hosting.

1. Your automation calls the `alexa_actions.send` service
2. The integration writes the notification payload to an `input_text` entity
3. It triggers the Alexa skill directly via `media_player.play_media` (SkillConnections.Launch API)
4. Alexa speaks the question on your Echo device
5. You respond by voice (yes, no, a number, etc.)
6. Amazon POSTs the response to an HTTPS webhook on your HA instance
7. The native skill handler fires an event on the HA event bus
8. Your automation branches on the response type

```
HA automation → alexa_actions.send → play_media("skill") → Alexa
                                                          ↓
HA event bus ← skill_handler ← HTTPS webhook ← Amazon POST
```

## Prerequisites

- **Home Assistant** with an external HTTPS URL (Nabu Casa, DuckDNS, etc.)
- **Amazon Developer Account** (free)
- **LWA Security Profile** (Login with Amazon — created in the Amazon Developer Console)
- **Alexa Media Player integration** installed and configured with at least one Echo device — *required only for actionable (HA → Alexa) notifications*
- **Proactive Events (optional)**: for Alexa-initiated notifications ([ACT-24](#proactive-events-alexa-initiated-act-24)), reconfigure the integration to add the `alexa::proactive_events` OAuth scope. The `alexa_media` integration is **not** required for proactive events.

## Setup

### 1. Create an LWA Security Profile

1. Go to the [Amazon Developer Console](https://developer.amazon.com/alexa/console/ask) → Security Profiles → Create
2. Set the **Redirect URI** to: `https://YOUR-HA-URL/auth/alexa_actions/callback`
3. Note the **Client ID** and **Client Secret**

### 2. Add the Integration in Home Assistant

1. Install via HACS (or copy `custom_components/alexa_actions/` to your HA config)
2. Go to **Settings → Devices & Services → Add Integration**
3. Search for **"Alexa Actionable Notifications"**
4. Follow the config flow:
   - **Step 1**: Enter your LWA Client ID, Client Secret, and HA URL
   - **Step 2**: Click the link to authorize with Amazon (opens LWA consent screen)
   - **Step 3**: The integration automatically creates the Alexa skill and uploads the interaction model via SMAPI
   - **Step 4**: Confirm — done!

The integration handles skill creation, model upload, and enabling automatically. No manual Alexa Developer Console work required.

## Configuration

| Key | Required | Description |
|-----|----------|-------------|
| LWA Client ID | Yes | Security Profile ID from Amazon Developer Console |
| LWA Client Secret | Yes | Security Profile Secret |
| Home Assistant URL | Yes | External HTTPS URL of your HA instance |
| Long-Lived Access Token | Yes | HA token for the skill handler to read entity state |
| Invocation Name | No | Alexa skill invocation name (default: "actionable notifications") |
| Locales | No | Languages to support (auto-detected from HA config) |

## Usage

### Basic Yes/No Notification

```yaml
service: alexa_actions.send
data:
  text: "The front door has been opened. Did you open it?"
  event_id: "front_door_001"
target:
  entity_id: media_player.cucina
```

### With Predefined Options

```yaml
service: alexa_actions.send
data:
  text: "Which room should I turn on the lights in?"
  event_id: "lights_choice"
  options:
    - "Living Room"
    - "Bedroom"
    - "Kitchen"
target:
  entity_id: media_player.living_room
```

### With Suppressed Confirmation

```yaml
service: alexa_actions.send
data:
  text: "Your timer is done."
  event_id: "timer_done"
  suppress_confirmation: true
target:
  entity_id: media_player.kitchen
```

### With Custom Reprompt

Specify what Alexa says when the user doesn't respond clearly. If omitted, Alexa repeats the question.

```yaml
service: alexa_actions.send
data:
  text: "Did you take your medication today?"
  reprompt: "Sorry, I didn't catch that. Please say yes or no."
  event_id: "medication_reminder"
target:
  entity_id: media_player.bedroom
```

### With SSML (Rich Voice Formatting)

Wrap text in `<speak>` tags to use pauses, emphasis, whispers, and sound effects. See [Alexa SSML Reference](https://developer.amazon.com/en-US/docs/alexa/custom-skills/speech-synthesis-markup-language-ssml-reference.html).

```yaml
service: alexa_actions.send
data:
  text: "<speak>Paolo<break time='1s'/>hai preso la pastiglia?</speak>"
  reprompt: "<speak>Scusa<break time='500ms'/>rispondi sì o no.</speak>"
  event_id: "pastiglia"
target:
  entity_id: media_player.cucina
```

### Using the Blueprint (Wait-for-Response Pattern)

The included blueprint handles the full send → wait → branch flow:

1. Import `blueprints/alexa_actions_notification.yaml` in HA
2. Create a new automation from the blueprint
3. Choose a trigger entity, notification text, and target Alexa device
4. Add actions for each response type (Yes, No, Select, etc.)

The blueprint automatically:
- Generates a unique event ID
- Sends the notification
- Waits for the voice response (with configurable timeout)
- Branches based on `event_response_type`

### Handling Responses in Automations (Manual)

```yaml
automation:
  - trigger:
      - platform: event
        event_type: alexa_actionable_notification
        event_data:
          event_id: "front_door_001"
    action:
      - choose:
          - conditions:
              - condition: template
                value_template: "{{ trigger.event.data.event_response_type == 'ResponseYes' }}"
            sequence:
              - action: notify.mobile_app
                data:
                  message: "User confirmed they opened the door"
          - conditions:
              - condition: template
                value_template: "{{ trigger.event.data.event_response_type == 'ResponseNo' }}"
            sequence:
              - action: notify.mobile_app
                data:
                  message: "ALERT! User did NOT open the door!"
```

### Display Cards (Echo Show/Spot) (ACT-18/ACT-22)

On devices with a screen (Echo Show, Echo Spot), pass `display_title` and `display_body` to render an APL card alongside the spoken prompt. Audio-only devices simply speak `text` and ignore these fields.

```yaml
service: alexa_actions.send
data:
  text: "The washing machine has finished."
  display_title: "Washer complete"
  display_body: "Cycle finished — clothes are ready to move."
  event_id: "washer_done"
target:
  entity_id: media_player.laundry
```

### Multi-turn Dialog (ACT-21)

Collect several pieces of information in one notification by passing a `dialog` definition. Alexa drives the conversation using its own `Dialog.ElicitSlot` directives and calls back to HA on each turn until all slots are collected (and optionally confirmed).

```yaml
service: alexa_actions.send
data:
  text: "Let's set up a reminder."
  event_id: "reminder_setup"
  dialog:
    intent: "ReminderCapture"      # Alexa intent name (mapped at runtime)
    slots:
      - name: reminder_text
        type: "AMAZON.SearchQuery" # built-in Alexa slot type
        prompt: "What do you want to be reminded of?"
      - name: reminder_time
        type: "AMAZON.TIME"
        prompt: "When should I remind you?"
    confirm: true
    confirm_prompt: >-
      I'll remind you to {reminder_text} at {reminder_time}. Correct?
target:
  entity_id: media_player.kitchen
```

The completed dialog fires a `ResponseDialog` event whose `event_response` contains the collected slot values. Slot `type` values must be Alexa built-in slot types (declared in the interaction model); slot `name`s are mapped dynamically at runtime.

### Proactive Events (Alexa-initiated) (ACT-24)

Push a notification directly to Alexa devices **without** `play_media` or the `alexa_media` integration. Amazon delivers the event to the user's devices over the Proactive Events API.

```yaml
service: alexa_actions.send_proactive
data:
  text: "Your front door has been opened."
  event_type: "AMAZON.MessageAlert.Activated"
  locale: en-US
  reference_id: "front_door_{{ now().timestamp() }}"
```

| Parameter | Required | Description |
|-----------|----------|-------------|
| `text` | Yes | The message content |
| `event_type` | No | Alexa proactive event schema (default: `AMAZON.MessageAlert.Activated`) |
| `locale` | No | Locale; defaults to the first configured locale |
| `reference_id` | No | Deduplication ID (should be unique per event) |

**Requirements**: the OAuth scope must include `alexa::proactive_events` (reconfigure the integration if your token predates ACT-24). For live events the skill **must be published**; during development the `/stages/development` endpoint is used. The user must have enabled the skill in the Alexa app.

### Notification Queue (Multiple Pending) (ACT-19)

No special call needed — simply invoke `alexa_actions.send` multiple times. Each notification is appended to an internal queue; the first is spoken immediately and the rest are delivered automatically after each response. Backward compatible: legacy single-notification payloads are wrapped into the queue automatically.

### Person Recognition (ACT-23)

If household members have Alexa voice profiles, the integration resolves who answered. Map Alexa `personId`s to friendly names in the config flow (one `personId: Friendly Name` per line). When a recognized person responds, the event includes `event_person_id` and `event_person_name`.

```yaml
automation:
  - trigger:
      - platform: event
        event_type: alexa_actionable_notification
    action:
      - action: notify.mobile_app
        data:
          message: >-
            {{ trigger.event.data.event_person_name or "Unknown person" }}
            answered: {{ trigger.event.data.event_response }}
```

### Free-form and Dynamic-slot Responses (ACT-15, ACT-17)

- **Free-form capture (ACT-15)**: a spoken free-text response surfaces as `ResponseFreeForm` (captured via an `AMAZON.SearchQuery` slot).
- **Dynamic slots (ACT-17)**: when you pass `options`, the integration triggers a background SMAPI update of the Selections slot type so Alexa can match choices exactly. Amazon's model build takes 30–180s; if the user answers before it completes, the handler falls back to text matching — so the Select intent works regardless.

## Service Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `text` | Yes | The question or statement Alexa will speak. Supports SSML (wrap in `<speak>...</speak>`) |
| `alexa_device` | No* | `media_player` entity ID for the target Echo device |
| `event_id` | No | Unique ID for correlating responses (auto-generated if omitted) |
| `reprompt` | No | What Alexa says when the user hesitates (falls back to `text` if omitted) |
| `suppress_confirmation` | No | When true, Alexa skips "Okay" after the response (default: false) |
| `options` | No | List of predefined choices for the Select intent. Also triggers a background SMAPI slot-type update (30–180s on Amazon's side); if not ready in time, the handler falls back to text matching ([dynamic slots, ACT-17](#free-form-and-dynamic-slot-responses-act-15-act-17)) |
| `dialog` | No | Multi-turn dialog definition dict ([ACT-21](#multi-turn-dialog-act-21)) |
| `display_title` | No | Title for the display card shown on Echo Show/Spot ([ACT-18/22](#display-cards-echo-showspot-act-18act-22)) |
| `display_body` | No | Body text for the display card shown on Echo Show/Spot |

*\*Either `alexa_device` in data or `target.entity_id` must be specified.*

## Response Types

| Type | Key | Description |
|------|-----|-------------|
| Yes | `ResponseYes` | User said yes |
| No | `ResponseNo` | User said no |
| String | `ResponseString` | Free-text response |
| Select | `ResponseSelect` | User chose from predefined options |
| Number | `ResponseNumeric` | Numeric value |
| Duration | `ResponseDuration` | Duration in seconds |
| DateTime | `ResponseDateTime` | JSON with day/month/year/hour/minute/seconds |
| Dialog | `ResponseDialog` | Completed multi-turn dialog — slot values collected via Alexa directives (ACT-21) |
| FreeForm | `ResponseFreeForm` | Free-text spoken response captured via `AMAZON.SearchQuery` (ACT-15) |
| None | `ResponseNone` | Timeout or fallback |

## Event Data

Every response is fired on the `alexa_actionable_notification` event bus. Alongside `event_id` / `event_response` / `event_response_type`, the handler includes rich context (ACT-20) and person recognition (ACT-23):

| Field | Description |
|-------|-------------|
| `event_id` | The correlation ID from the original notification |
| `event_response` | The raw response (string, number, JSON object, etc.) |
| `event_response_type` | One of the Response Types above |
| `event_person_id` | Alexa voice-profile `personId` — present only if the speaker is recognized (ACT-23) |
| `event_person_name` | Friendly name mapped from your person map — present only if the `personId` is mapped (ACT-23) |
| `locale` | The locale of the request (e.g. `en-US`) |
| `device_id` | The Echo device ID that handled the response |
| `transcript` | What the user actually said |
| `timestamp` | UTC ISO-8601 timestamp of the response |

## Supported Locales

de-DE, en-GB, en-US, es-ES, fr-CA, fr-FR, it-IT, pt-BR

## Troubleshooting

- **"No skill_id configured"**: The config flow did not complete successfully. Remove and re-add the integration.
- **"LWA error: invalid_client"**: Verify Client ID and Secret from the Amazon Developer Console.
- **"Skill not responding"**: Ensure your HA URL is externally accessible via HTTPS. Check that the `alexa_media` integration is configured with the target Echo device.
- **Alexa says something but no response event in HA**: Check HA logs for errors from `skill_handler`. Verify the long-lived access token is valid.
- **"alexa_device is required"**: Pass the Echo device either via `data.alexa_device` or `target.entity_id` in the service call.

## Development

```bash
# Run all tests
python -m pytest tests/ -v

# Run only unit tests
python -m pytest tests/test_skill_handler.py -v

# Run integration tests
python -m pytest tests/test_integration.py -v

# Run contract tests (service ↔ handler field agreement)
python -m pytest tests/test_config_contract.py -v
```

The integration has no external dependencies for testing — all HA modules are mocked via `conftest.py`.

## Credits

- Original Lambda handler: [keatontaylor/alexa-actions](https://github.com/keatontaylor/alexa-actions)

## License

GPL-3.0 — see [LICENSE](LICENSE)
