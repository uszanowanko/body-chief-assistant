# Body Chief for Home Assistant

Home Assistant integration for [Body Chief](https://bodychief.pl), a Polish diet-catering
service. It surfaces your running diet order, what is being delivered each day, and — for
"Wybór Menu" diets, where you pick each meal yourself — which upcoming days still need
choices, plus an action to make those choices from an automation.

> Body Chief publishes no API. This integration talks to the private API used by
> bodychief.pl, reverse-engineered from a browser session. It can break without notice.

## Entities

| Entity | Description |
| --- | --- |
| `sensor.body_chief_diet_end_date` | Last delivery day of the current order. Attributes: diet name, start date, days remaining, status, order number, price per day, concurrent diets. |
| `sensor.body_chief_next_unplanned_day` | Next delivery day that still has meals left to pick, `unknown` when everything is chosen. Attributes: all unplanned days, which meals are missing. |
| `sensor.body_chief_today_menu` | Today's main course. Attributes: all five meals with a `is_default` flag marking meals you did not pick. |
| `binary_sensor.body_chief_menu_choice_available` | On while any day is still open for choosing and has meals left to pick. Attributes: which days, how many. |
| `binary_sensor.body_chief_menu_choice_last_day` | On during the final day to pick, before the default meal is sent. Attributes: delivery date, exact deadline, missing meals. |
| `sensor.body_chief_menu_choice_deadline` | Timestamp when the next outstanding choice closes, so Home Assistant shows it as a relative time. |
| `calendar.body_chief_menu` | One all-day event per delivery day; the description lists all five meals. |

Entities become unavailable between diet periods, when the account has no running or
upcoming order.

## Installation

### HACS

Add this repository as a custom repository of type *Integration*, install **Body Chief**,
then restart Home Assistant.

### Manual

Copy `custom_components/bodychief` into your Home Assistant `config/custom_components/`
directory and restart.

## Configuration

*Settings → Devices & Services → Add Integration → Body Chief*, then sign in with your
bodychief.pl email and password. Credentials are stored in the config entry and used to
re-login when the hour-long API token expires.

If the password changes, Home Assistant starts a reauth flow automatically.

## Data updates

This is an undocumented API on someone else's servers, so the integration is deliberately
gentle with it:

- **Polls every 3 hours**, with up to 20 minutes of random jitter so requests never arrive
  on an exact schedule. Diet data changes at most a few times a day and menu cutoffs are
  day-grained, so nothing is gained by polling harder.
- **The menu document is cached.** It is rendered server-side on every request, which
  makes it the most expensive call by far. It is only refetched when it can actually have
  changed: when the order revision id rotates (which happens on every saved menu choice)
  or when the date rolls over. In practice that is one or two fetches a day instead of one
  per poll.
- **Failures back off exponentially**, up to 8× the base interval, instead of retrying at
  full rate against a service that is already struggling.
- **Rejected credentials stop polling immediately** and open a reauth prompt. Repeated
  failed logins are what make bodychief.pl demand a captcha, so the integration never
  retries a password the server has refused.
- **Requests identify themselves** with a `HomeAssistant-BodyChief/…` user agent rather
  than impersonating a browser.

A normal day is roughly 8 polls totalling under 20 requests — less traffic than opening
the website a couple of times. Use the *Reload* action or the `homeassistant.update_entity`
action if you want fresh data sooner; changes made through `bodychief.select_dish` refresh
automatically.

## Action: `bodychief.select_dish`

Picks a dish for one meal of one delivery day.

```yaml
action: bodychief.select_dish
data:
  date: "2026-08-26"
  meal: Obiad
  dish_id: "12345"
```

`dish_id` values come from the day's options in the Body Chief catalog. The action
validates that the day is still editable and that the dish is offered for that meal on
that date, and it preserves your other choices when saving.

### Example automation

Nudge yourself three hours before the choice closes. Because
`sensor.body_chief_menu_choice_deadline` is a timestamp entity, a `time` trigger can fire
at a fixed offset from it, so the reminder tracks Body Chief's cutoff instead of a
hardcoded hour:

```yaml
automation:
  - alias: Body Chief menu reminder
    triggers:
      - trigger: time
        at:
          entity_id: sensor.body_chief_menu_choice_deadline
          offset: "-03:00:00"
    conditions:
      - condition: state
        entity_id: binary_sensor.body_chief_menu_choice_available
        state: "on"
    actions:
      - action: notify.mobile_app
        data:
          message: >-
            Body Chief: pick meals for
            {{ state_attr('sensor.body_chief_menu_choice_deadline', 'delivery_date') }} -
            {{ state_attr('sensor.body_chief_menu_choice_deadline', 'missing_meals')
               | join(', ') }}
```

`binary_sensor.body_chief_menu_choice_last_day` is the simpler trigger if you would rather
be reminded once at some point during the closing day.

## Known limitations

- **Concurrent orders are merged.** Every order running now is polled and their delivery
  days are combined into one timeline; an order bought more than ten days ahead is picked
  up once it starts within that window. The single-value "current diet" sensors follow the
  earliest running order and roll over to the next one when it ends
  (`concurrent_diets` attribute shows how many are active).
- **Meals for past days come from a PDF.** The API exposes structured data only for days
  still inside the edit window; everything else (including today) is parsed out of the
  order's menu document, so a layout change upstream can break those dish titles.
- **No captcha handling.** After a few failed logins bodychief.pl demands a captcha; sign
  in on the website once and the integration will work again.
- **Polish only.** All API text — meal names, dish titles, order status — is Polish, and
  the integration passes it through unchanged.

## Troubleshooting

Enable debug logging:

```yaml
logger:
  logs:
    custom_components.bodychief: debug
```

`Endpoint ... does not exist` means the API changed shape. `... failed: 404` usually means
an order revision id went stale — the next poll re-reads it and recovers.

## Removal

*Settings → Devices & Services → Body Chief → Delete*. Nothing is left behind, and
removing the integration does not touch your Body Chief account or orders.

## Development

`scripts/smoke_test.py` exercises the API client outside Home Assistant, read-only:

```bash
python -m venv .venv && .venv/bin/pip install aiohttp pypdf
BODYCHIEF_USERNAME=... BODYCHIEF_PASSWORD=... .venv/bin/python scripts/smoke_test.py
```

Credentials are read from the environment and are never written to the repository.
