<p align="center">
  <!-- Absolute URLs, and the dark variant as the <img> fallback.
       HACS renders this README inside Home Assistant, where a relative path
       resolves against nothing and <picture>/<source> are stripped by the
       sanitiser — so the fallback is the only thing that survives, and it has
       to be the one that reads on a dark background. logo.png is dark ink on
       transparency: correct on GitHub in light mode, invisible in HACS. -->
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/svenger87/tiedenwerk-homeassistant/main/custom_components/tiedenwerk/brand/logo.png">
    <img src="https://raw.githubusercontent.com/svenger87/tiedenwerk-homeassistant/main/custom_components/tiedenwerk/brand/dark_logo.png" alt="Tiedenwerk for Home Assistant" width="420">
  </picture>
</p>

<p align="center">
  Connects <a href="https://github.com/svenger87/tiedenwerk">Tiedenwerk</a> — a self-hosted family dashboard — to Home Assistant.
</p>

<p align="center"><sub>Tiedenwerk was called Kinboard until December 2026.</sub></p>

<p align="center">
  <!-- Absolute URL for the same reason as the logo above. The banner is dark,
       so it reads on GitHub in either theme and in HACS. -->
  <img src="https://raw.githubusercontent.com/svenger87/tiedenwerk-homeassistant/main/assets/tiedenwerk-homeassistant-banner.png" alt="" width="640">
</p>

---

Most integrations point one way: Tiedenwerk already *reads* Home Assistant, showing lights, sensors and cameras on the kitchen display. This is the other direction.

Home Assistant gains what the family has on today, the family calendar, and the shopping and task lists as real to-do lists you can tick. Tiedenwerk gains a way for automations to put something on the shopping list or create a task — and when the doorbell rings, its camera on the wall displays.

```yaml
- alias: "Say who has a birthday when the kitchen light comes on"
  triggers:
    - trigger: state
      entity_id: light.kitchen
      to: "on"
  conditions:
    - condition: numeric_state
      entity_id: sensor.tiedenwerk_next_birthday
      attribute: days_remaining
      below: 1
  actions:
    - action: tts.speak
      data:
        message: "It's {{ states('sensor.tiedenwerk_next_birthday') }}'s birthday today."
```

Eleven more, ready to paste, in **[`examples/`](https://github.com/svenger87/tiedenwerk-homeassistant/tree/main/examples)** — each one loaded
into a real Home Assistant by the test suite on every CI run.

## Requirements

- **Tiedenwerk 1.9.0 or newer**, reachable from Home Assistant — **1.13.0-rc.1 or newer** for `add_pocket_money`, `dismiss_attention` and the attention sensor's `top_key`/`items`; **1.13.0-rc.6** for `show_camera`; **1.13.0-rc.7** for [doorbells](#doorbells); a release **newer than 1.13.0-rc.14** for [points, creatures and rewards](#points-creatures-and-rewards).
- Home Assistant 2024.10 or newer.

## Install

Not yet in HACS's default list. Add it as a custom repository:

**HACS → ⋮ → Custom repositories** → `svenger87/tiedenwerk-homeassistant`, category **Integration** → install → restart Home Assistant.

Then **Settings → Devices & Services → Add Integration → Tiedenwerk**, and give it:

| | |
|---|---|
| **Address** | the URL Home Assistant can reach Tiedenwerk on — `http://tiedenwerk.local:3000`, not `localhost` |
| **Token** | created in Tiedenwerk under **Settings → Smart home & connections → Integration tokens** |

The token is shown once and stored only as a fingerprint. If you lose it, make another; if you suspect it, revoke it — each token is revoked on its own without disturbing the others.

## Permissions

Tick only what the integration needs. Nothing is granted by default, and **no permission implies another** — a token that may add shopping items cannot create tasks, and a read-only token cannot write at all.

| Scope | Needed for |
|---|---|
| `family:read` | every sensor, and the calendar — the minimum |
| `events:read` | the events on the Home Assistant bus |
| `shopping:write` | the shopping to-do list, `tiedenwerk.add_shopping_item` |
| `tasks:write` | the task to-do list, `tiedenwerk.create_task`, `tiedenwerk.dismiss_attention` |
| `notes:write` | `tiedenwerk.create_note` |
| `announcements:write` | `tiedenwerk.show_camera` and [doorbells](#doorbells) — shown in Tiedenwerk as *send messages* |
| `pocket_money:write` | `tiedenwerk.request_reward` — it only asks; a parent approves on Tiedenwerk with the PIN |
| `pocket_money:manage` | `tiedenwerk.add_pocket_money` — books at once, with no parent confirming. Needs Tiedenwerk 1.52 or newer; before that the service used `tasks:write` |

A call made without the matching scope fails with a message that says so, rather than a bare `403`.

### Coming from Kinboard

Version 2.0 is the same integration under Tiedenwerk's name, and the names in Home Assistant follow: `sensor.kinboard_next_birthday` becomes `sensor.tiedenwerk_next_birthday`, the action `kinboard.add_shopping_item` becomes `tiedenwerk.add_shopping_item`, and the event `kinboard_task_completed` becomes `tiedenwerk_task_completed`. The same goes for every other entity, action and event.

1. Update in HACS and restart Home Assistant. Until the next step the old integration keeps running as before.
2. **Settings → Devices & services → Add integration → Tiedenwerk**, then **Take over the Kinboard setup**. One click takes over every family: the address and token, your entities with their history, names, areas and settings. The old integration and its folder are removed.
3. **Settings → Repairs** lists every entity id that changed and each automation, script and dashboard that still uses an old name. Change `kinboard` to `tiedenwerk` there. Template sensors, Node-RED and other add-ons are not checked, so search those yourself.

If you choose a different address and token for a family you had set up before, that family is taken over all the same.

## What you get

### Sensors

| Entity | Shows | Also carries |
|---|---|---|
| `sensor.tiedenwerk_next_family_event` | the next appointment's title | `start_at`, `location`, `person_id`, `minutes_remaining` |
| `sensor.tiedenwerk_events_today` | how many events today | the list of them |
| `sensor.tiedenwerk_next_birthday` | **whose** birthday is next | `days_remaining`, `date` |
| `sensor.tiedenwerk_school_tomorrow` | **which children** have school | `children`, `count`, `first_lesson` |
| `sensor.tiedenwerk_shopping_items` | open items | |
| `sensor.tiedenwerk_tasks_due` | open tasks | open, overdue |
| `sensor.tiedenwerk_tasks_overdue` | overdue tasks | |
| `sensor.tiedenwerk_meal_today` | what's for dinner | recipe reference |
| `sensor.tiedenwerk_meal_tomorrow` | tomorrow's dinner | recipe reference |
| `sensor.tiedenwerk_next_waste_collection` | **which bin** goes out next | `type`, `date`, `days_until`, the next few |
| `sensor.tiedenwerk_<child>_pocket_money` | one per child, their balance | currency as the unit |
| `sensor.tiedenwerk_<child>_<goal>` | one per active saving goal, as a percentage | `saved`, `target`, `currency` |
| `sensor.tiedenwerk_<child>_points` | one per child with a creature, their points to spend | `earned`, `owed`, `pending`, `available`, `purchased` (with Tiedenwerk's shop), `next_stage_threshold`, `next_stage_unit` |
| `sensor.tiedenwerk_<child>_creature` | the stage their creature has reached, by name ("Hatchling") | `species`, `stage` (1–8), `grows_with`, `next_stage` |
| `sensor.tiedenwerk_reward_requests` | how many reward requests wait for a parent | `requests` (child, reward, cost, when — at most twenty) |
| `binary_sensor.tiedenwerk_attention_required` | whether the board has something outstanding | `count`, `top` (its title), `top_key`, `items` (key and title, at most ten) |
| `sensor.tiedenwerk_display_mode` | which part of the day it is | `morning` · `afternoon` · `evening` · `quiet` |

The state is deliberately the **human answer**, not a count — Home Assistant shows the state on a card and hides attributes, so "Next birthday: 0" told nobody it was Nora's. The counts are still there as attributes.

Entity ids do **not** contain your family name. The device is called Tiedenwerk, not after your family, so that `sensor.tiedenwerk_next_birthday` means the same thing on every install and an example automation can be copied verbatim; your family name is on the device instead. A second family in one household gets the usual `_2` suffix.

### Calendar

`calendar.tiedenwerk_family_calendar` — the household's calendar, including events that merely *overlap* the window you're looking at, so a week's holiday shows on every day of it rather than only its first.

It is `on` from an event's start until its end. An all-day event counts too: during a week's holiday entered in the calendar it is `on` the whole week. Its attributes show the event that is running, the one that began first if there are several, and otherwise the next one within two weeks. For the next appointment whatever is running, use `sensor.tiedenwerk_next_family_event`; to act on every single event, use a [calendar trigger](https://www.home-assistant.io/integrations/calendar/#automation).

The birthdays and school holidays Tiedenwerk keeps in lists of their own are not in this calendar, so it stays `off` for them. The next birthday is in `sensor.tiedenwerk_next_birthday`.

### To-do lists

`todo.tiedenwerk_shopping_list` and `todo.tiedenwerk_tasks` — real to-do entities. Tick an item in Home Assistant and it ticks in Tiedenwerk; add one in Tiedenwerk and it appears here.

Each list keeps **Tiedenwerk's own meaning** for deletion rather than inventing a third: a deleted task goes to Tiedenwerk's recycle bin and can be restored, a deleted shopping item is gone, because the shopping list deletes on one tap by design and has Undo in the app.

### Services

`tiedenwerk.add_shopping_item` · `create_task` · `create_note` · `add_pocket_money` · `dismiss_attention` · `refresh_integration` · `show_camera` · `request_reward`.

Each service shows its fields with a description under **Developer tools → Actions**.

**`add_pocket_money`** — pick the child with `entity_id`, their pocket money sensor; the picker lists only those sensors. Automations that already know the child's Tiedenwerk `person_id` can pass that instead. Give exactly one of the two. `amount` is in currency units — `2.50` means €2.50, negative takes money away — and `reason` shows up in the child's history. It follows Tiedenwerk's own deposit path, so the balance moves and the child's avatar tier is credited, not just a transaction row.

```yaml
action: tiedenwerk.add_pocket_money
data:
  entity_id: sensor.tiedenwerk_mia_pocket_money
  amount: 2.50
  reason: Rasen gemäht
```

**`dismiss_attention`** — with no `attention_id` it dismisses the item on top, the one `binary_sensor.tiedenwerk_attention_required` names in `top` and `top_key`. To dismiss a specific one, pass its key from the sensor's `items`. If nothing is outstanding the call says so rather than silently doing nothing.

```yaml
# A button by the door says "seen it" to whatever the board is showing.
triggers:
  - trigger: state
    entity_id: input_button.gesehen
conditions:
  - condition: state
    entity_id: binary_sensor.tiedenwerk_attention_required
    state: "on"
actions:
  - action: tiedenwerk.dismiss_attention
```

Both need **Tiedenwerk 1.13.0-rc.1 or newer**, the first release with the fix for [svenger87/tiedenwerk#309](https://github.com/svenger87/tiedenwerk/issues/309). Earlier versions read different field names and refuse every call from Home Assistant; the error now says that it is Tiedenwerk that needs updating. The attention sensor's `top_key` and `items` likewise appear only once Tiedenwerk sends them — an older one gives you `count` and `top`.

**`show_camera`** — puts a camera full screen on the wall displays, live and muted, and pushes it to the family's phones; the displays go back on their own. `camera` is the camera's id or its exact name from Tiedenwerk's **Settings → Cameras**. `duration` is 5 to 300 seconds, 60 when left out. `target_devices` — screen ids or exact names — picks other screens than the wall displays. Tiedenwerk allows five calls in ten minutes per token, so an automation stuck in a loop cannot keep taking over the walls. Needs `announcements:write` and **Tiedenwerk 1.13.0-rc.6 or newer**.

```yaml
# Someone in the garden at night: show it in the kitchen for half a minute.
action: tiedenwerk.show_camera
data:
  camera: Garden
  duration: 30
  target_devices: [Kitchen]
```

Two more are declared and answer *"not implemented yet"* rather than *"unknown"*, so you can tell a typo from a feature that hasn't shipped: `show_announcement` and `activate_context`. Both wait on Tiedenwerk features that do not exist yet.

### Points, creatures and rewards

For each child with a creature in Tiedenwerk (**Settings → Creatures & rewards**), a **points** sensor and a **creature** sensor, and one family sensor counting the **reward requests** waiting for a parent. The points sensor's state is what the child can spend; `pending` is held by requests that are waiting, `available` is what is left for a new one, and `owed` is what was spent beyond what was earned (a task un-ticked after its points were spent). `next_stage_threshold` is in points earned, or for a creature that grows with saved money, in the account's currency (`next_stage_unit`). The creature sensor's state is the stage's name in Tiedenwerk's language.

The name a child gave their creature, and how they dressed it, stay on Tiedenwerk's own screens: Tiedenwerk never sends them.

**`request_reward`** — asks for a reward for a child, exactly as the child's own *Redeem* does. It **only asks**: nothing is spent until a parent approves it on Tiedenwerk with the settings PIN, and a parent may decline it. The family's phones are told. `child` is the child's name as Tiedenwerk shows it, or their person id; `reward` the reward's title, or its id. Tiedenwerk refuses a child without a creature, or without enough points left over after what is already waiting, and the error says which. Needs `pocket_money:write`.

```yaml
# The homework button: Mia asks for her Minecraft hour; a parent decides.
action: tiedenwerk.request_reward
data:
  child: Mia
  reward: An hour of Minecraft
```

Needs a Tiedenwerk release **newer than 1.13.0-rc.14**. An older Tiedenwerk has none of this: the sensors simply don't appear, and nothing complains. No reload is needed when that changes: a child given a creature later gets their sensors on the next poll, and a Tiedenwerk updated in place is noticed within an hour.

### Doorbells

Pick a doorbell for a camera in Tiedenwerk (**Settings → Cameras**), and when it rings, that camera is on the wall displays for a minute. Nothing to set up here and no automation to write: the integration reads which doorbell belongs to which camera from Tiedenwerk every five minutes and listens to exactly those entities. Needs **Tiedenwerk 1.13.0-rc.7 or newer** and `announcements:write`; an older Tiedenwerk simply has no doorbells, and nothing complains.

A doorbell can be any of these, and rings when:

| Doorbell entity | Rings when |
|---|---|
| `binary_sensor` | it turns from off to on |
| `event` | it fires (its state, the time of the last event, moves on) |
| `button`, `input_button` | it is pressed |

What does **not** ring, so a restart never takes over every screen in the house with nobody at the door: the state a doorbell has when Home Assistant starts or restores it, and a doorbell coming back from `unavailable`. A doorbell that bounces shows its camera once per ten seconds — Tiedenwerk's limit is five in ten minutes, and a sticky contact would otherwise use it up before the visitor gives up.

If the token lacks `announcements:write`, the first ring says so under **Settings → Repairs**; that clears itself on the next ring that works.

### Events

Fired on the Home Assistant bus, so an automation can trigger on `platform: event`:

`tiedenwerk_task_completed` · `tiedenwerk_shopping_item_added` · `tiedenwerk_family_event_created` · `tiedenwerk_device_joined` · `tiedenwerk_saving_goal_reached` · `tiedenwerk_context_changed`

These come from **database triggers in Tiedenwerk**, not from its API layer — so a task ticked on the kitchen tablet fires one exactly as an API call does. Most of Tiedenwerk's screens write straight to the database, and events raised in the API layer would have missed nearly all of them.

Delivery is resumable: the integration remembers the last event it processed, so a restart of either system loses nothing. A newly added integration starts with what happens from then on, not with the events Tiedenwerk still keeps from the last weeks. After you restore an older Tiedenwerk backup it goes on in the same way: nothing old fires again, and new events arrive from the next minute.

If the token lacks `events:read`, **Settings → Repairs** says so, and no events are asked for until you enter another token.

## Troubleshooting

Setup tells you which of four things went wrong, because they need different fixes:

| Message | Means |
|---|---|
| *Could not reach Tiedenwerk* | wrong address, or Tiedenwerk is down. Use the address **Home Assistant** can reach. |
| *Tiedenwerk rejected this token* | the token was mistyped, revoked, or has expired |
| *This Tiedenwerk is older than 1.9.0* | upgrade Tiedenwerk; the integration API does not exist in earlier versions |
| *This token cannot read family data* | recreate it with at least `family:read` |

A brief *"could not verify the token — try again"* is Tiedenwerk restarting, not a bad token: it answers `503` and the integration retries rather than asking you to reconfigure.

Every Tiedenwerk response also carries a short reference, repeated on every log line for that request:

```bash
docker logs tiedenwerk-webapp 2>&1 | grep <reference>
```

**Diagnostics** (⋮ on the integration → Download diagnostics) reports shapes and counts, never your family's data — no names, no titles, no token. It does list which doorbell entity shows which camera id, the first thing to check when a doorbell does nothing.

## Contributing

The entity, service and event names are a published contract, frozen in [`const.py`](https://github.com/svenger87/tiedenwerk-homeassistant/tree/main/custom_components/tiedenwerk/const.py) and mirrored by Tiedenwerk's OpenAPI spec, which is checked against its implementation on every CI run. Add freely; never repurpose a name that exists — somebody's automation depends on it.

The tests check the answers they make up against that spec, at a pinned commit. `scripts/api_description.py` fetches it before you run them, `--update` moves the pin to the newest one, and a weekly check says when it is out of date.

## Licence

MIT. Tiedenwerk itself is licensed under the GNU AGPL 3.0 (earlier releases keep their original licences: MIT up to v1.12.1-rc.3, PolyForm Noncommercial 1.0.0 after that); this integration talks to it only over its HTTP API and stays MIT.
