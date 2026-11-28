# Body Chief for Home Assistant

Home Assistant integration for [Body Chief](https://bodychief.pl), a Polish diet-catering
service. It surfaces your running diet order, what is being delivered each day, and — for
"Wybór Menu" diets, where you pick each meal yourself — which upcoming days still need
choices, plus actions to plan the menu, add meals from other diets and prepare a new
order (up to the cart: paying always stays with you).

Since November 2026 bodychief.pl runs on a new shop. The integration signs in to the new
shop and, while orders bought earlier are still running, also to the old system, and
merges both into one timeline.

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
| `calendar.body_chief_menu` | One all-day event per delivery day; the description lists the meals, add-ons, daily kcal/protein/fat/carbs and the choice deadline if a choice is still open. |
| `sensor.body_chief_today_calories`, `_today_protein`, `_today_fat`, `_today_carbohydrates` | Nutrition of today's delivery at your calorie level; tomorrow's values are in the attributes. |
| `sensor.body_chief_best_promotion` | Best current discount (%). Attributes: code, end date, all active and announced promotions. |
| `sensor.body_chief_next_promotion` | Start of the next announced promotion. |
| `sensor.body_chief_automatic_menu_choice` | When the auto-pick runs next (see below). Attributes: enabled, lead time, history size. |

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
bodychief.pl email and password. When the shop sees a new device it e-mails a one-time
code; the flow asks for it. The session is kept in the config entry, so the password is
only re-sent when the session can no longer be renewed.

If the password changes, Home Assistant starts a reauth flow automatically. Entries
created before the new shop are migrated: the stored password keeps serving the old
system's remaining orders.

**Options** (*Configure*): automatic choice on/off, how many minutes before the deadline
(default 10), allergens and words to avoid, and words to prefer. These rules, together
with the history of what you ate (imported once from the old system's last year), drive
every suggestion.

### Automatic choice

If a day still has meals without a choice shortly before its deadline, the integration
picks them the same way the menu suggestion does: your history (favourites, recent
repeats) plus healthy-eating rules (protein, vegetables, variety, calorie balance across
the day). Only empty slots are filled, never your own choices. A persistent notification
and the `bodychief_auto_selected` event report what was chosen.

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

## Actions

| Action | What it does |
| --- | --- |
| `bodychief.get_menu_options` | For each day and meal: your diet's dishes with macros, meals of other diets you can add (price, macros) and a suggestion with day totals. Returns data. |
| `bodychief.select_dishes` | Picks several dishes at once (`selections: [{date, meal, dish_id}]`), across days; `dry_run` checks only. |
| `bodychief.select_dish` | Picks one dish for one meal of one day. |
| `bodychief.auto_select` | Applies the suggestion to days still without a choice. |
| `bodychief.add_addon_meal` | Adds a paid meal from another diet. Without `confirm` it only returns the price; confirmed changes wait for payment on the website. |
| `bodychief.rate_dish` | Stores a 1–5 rating that steers future suggestions. |
| `bodychief.prepare_order` | "20 days, Tue–Fri": picks the variant and the delivery days, returns the price, and with `confirm` creates a cart. It never pays. |
| `bodychief.get_promotions` | Current and announced promotions. |

```yaml
action: bodychief.select_dish
data:
  date: "2026-08-26"
  meal: Obiad
  dish_id: "12345"
```

`dish_id` values come from `get_menu_options`. Changes are validated (the day is still
editable, the dish is on offer) and sent to whichever system owns the day; your other
choices are kept.

### Ordering in natural language with Claude

`skills/bodychief/SKILL.md` is a Claude skill that turns "wybieramy 3 dni" into tables of
options with macros plus a proposal, and "dodaj mi dietę na 20 dni, wt-pt" into a cart.
Copy it to `~/.claude/skills/bodychief/` and give Claude a Home Assistant MCP server.

The new shop keeps the cart id only in the browser, so `prepare_order` returns a
`browser_snippet` that makes a signed-in bodychief.pl tab adopt the cart and open
`/koszyk`. Address, consents and payment stay with you.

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
- **New orders have no menu yet.** A cart from `prepare_order` leaves every meal open
  (the shop's default); choose later or let the automatic choice do it.
- **Old-system meals for past days come from a PDF.** The API exposes structured data only for days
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
