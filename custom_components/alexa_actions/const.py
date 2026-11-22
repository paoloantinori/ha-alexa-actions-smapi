"""Constants for the Alexa Actions SMAPI integration."""

DOMAIN = "alexa_actions"

LWA_AUTH_URL = "https://www.amazon.com/ap/oa"
LWA_TOKEN_URL = "https://api.amazon.com/auth/O2/token"

SCOPE_SMAPI = "alexa::ask:skills:readwrite alexa::ask:models:readwrite"
SCOPE_PROACTIVE = "alexa::proactive_events"

SMAPI_BASE_URL = "https://api.amazonalexa.com"
PROACTIVE_EVENTS_URL_LIVE = "/v1/proactiveEvents"
PROACTIVE_EVENTS_URL_DEV = "/v1/proactiveEvents/stages/development"

DEFAULT_SKILL_NAME = "actionable notifications"

CONF_HA_URL = "ha_url"
CONF_HA_TOKEN = "ha_token"
CONF_INVOCATION_NAME = "invocation_name"
CONF_LOCALES = "locales"
CONF_SKILL_ID = "skill_id"
CONF_VENDOR_ID = "vendor_id"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_AWS_ACCESS_KEY_ID = "aws_access_key_id"
CONF_AWS_SECRET_ACCESS_KEY = "aws_secret_access_key"
CONF_AWS_REGION = "aws_region"
CONF_PERSON_MAP = "person_map"

SERVICE_SEND = "send"
SERVICE_SEND_PROACTIVE = "send_proactive"
INPUT_TEXT_ENTITY = "input_text.alexa_actionable_notification"

# TASK-161: an active notification that never receives a response is a
# zombie. Alexa sessions die after their reprompts in well under a minute,
# so an item still sitting here after this TTL was simply never answered;
# the caller's own retry loop (e.g. pastiglia's 15-min repeat) sends a
# fresh item. Without the purge the queue wedges: every later send grows
# the input_text state until the 255-char limit rejects the write with an
# opaque 500 and ALL actionable notifications stop working.
QUEUE_ITEM_TTL_S = 600
QUEUE_STATE_MAX_LEN = 255
EVENT_ALEXA_ACTIONABLE_NOTIFICATION = "alexa_actionable_notification"

# Response type constants (used by skill_handler and __init__)
RESPONSE_YES = "ResponseYes"
RESPONSE_NO = "ResponseNo"
RESPONSE_NONE = "ResponseNone"
RESPONSE_SELECT = "ResponseSelect"
RESPONSE_NUMERIC = "ResponseNumeric"
RESPONSE_DURATION = "ResponseDuration"
RESPONSE_STRING = "ResponseString"
RESPONSE_DATE_TIME = "ResponseDateTime"
RESPONSE_DIALOG = "ResponseDialog"
RESPONSE_FREEFORM = "ResponseFreeForm"
