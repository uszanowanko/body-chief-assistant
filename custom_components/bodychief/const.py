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
