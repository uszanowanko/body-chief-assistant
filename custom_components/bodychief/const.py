"""Constants for the Body Chief integration."""

from datetime import timedelta

DOMAIN = "bodychief"

# Diet data changes at most a few times a day and menu cutoffs are day-grained,
# so there is nothing to gain from polling hard - and a lot to lose, since this
# is an undocumented API on someone else's servers.
DEFAULT_SCAN_INTERVAL = timedelta(hours=3)

# Spread requests out so they never arrive as a metronome on the hour.
SCAN_INTERVAL_JITTER = timedelta(minutes=20)

# Back off on repeated failures instead of retrying at full rate.
MAX_BACKOFF_MULTIPLIER = 8

SERVICE_SELECT_DISH = "select_dish"

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DATE = "date"
ATTR_MEAL = "meal"
ATTR_DISH_ID = "dish_id"

# Promotions change at midnight boundaries and nutrition follows the menu.
PUBLIC_SCAN_INTERVAL = timedelta(hours=1)

SERVICE_GET_MENU_OPTIONS = "get_menu_options"
SERVICE_SELECT_DISHES = "select_dishes"
SERVICE_AUTO_SELECT = "auto_select"
SERVICE_ADD_ADDON_MEAL = "add_addon_meal"
SERVICE_RATE_DISH = "rate_dish"
SERVICE_PREPARE_ORDER = "prepare_order"

CONF_LEGACY_PASSWORD = "legacy_password"
CONF_CLERK_CLIENT_TOKEN = "clerk_client_token"
CONF_CLERK_SESSION_ID = "clerk_session_id"

CONF_AUTO_PICK = "auto_pick"
CONF_AUTO_PICK_LEAD = "auto_pick_lead_minutes"
CONF_EXCLUDE_ALLERGENS = "exclude_allergens"
CONF_EXCLUDE_WORDS = "exclude_words"
CONF_PREFER_WORDS = "prefer_words"
DEFAULT_AUTO_PICK_LEAD = 10

EVENT_AUTO_SELECTED = "bodychief_auto_selected"
