# ha-batocera

Your [Batocera](https://batocera.org) retro-gaming box in
[Home Assistant](https://www.home-assistant.io): search its games from your
phone and launch them on the TV, see what gets played and for how long, watch
the TV live, quit a stuck game, and set daily playtime limits.

<p>
  <img src="docs/page-live.webp" width="300" alt="The Batocera page on a phone: Super Mario Bros. Wonder playing, the TV shown live at about one frame a second">
  <img src="docs/page-home.jpg" width="300" alt="The Batocera page on a phone: a game playing, 11579 games on the box, the filters at the top of the home, the systems by name">
</p>

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=vjt&repository=ha-batocera&category=integration)

## What you get

### The games

A Batocera page in Home Assistant's sidebar: the box's games with their
covers, favourites, recently played, one tile per system and per ROM folder
(ROMs sorted into folders, by genre or anything else, are browsed as such,
as EmulationStation's folder view shows them, each folder with the picture
EmulationStation shows for it).
Each place says how many games it holds.

<p>
  <img src="docs/page-games.jpg" width="300" alt="The Batocera page on a phone: nothing playing, the box's systems as tiles">
  <img src="docs/page-folders.jpg" width="300" alt="The Batocera page on a phone: Nintendo 64, 259 games, its ROMs sorted into folders by genre">
</p>

### Search and filters

A search that works at every level, by name first, then apart by what the
descriptions say; and the games filtered by genre, decade and rating, in a
system or across all of them. A search or the filters say how many games
they found.

<p>
  <img src="docs/page-filters.jpg" width="300" alt="The Batocera page on a phone: the home filtered to 1980s platform games and searched for mario, 9 found, each tile naming its system">
  <img src="docs/page-search.jpg" width="300" alt="The Batocera page on a phone: searched for robotnik, 19 found, one by name and the rest under IN THE DESCRIPTION, from Mega Drive to MAME">
</p>

### PRESS START

Tap a game to see what it is (year, genre, players, rating, the space it
takes on the box, who made it, how much it was played, its description),
PRESS START, and it starts on the TV.

<p>
  <img src="docs/page-launch.jpg" width="300" alt="The Batocera page on a phone: Metal Sonic Rebooted about to start, with its year, genre, players, rating, authors and description, quitting the game playing now">
</p>

### High scores

The HIGH SCORES tile at the home, after the favourites and recently played:
the time played today, this month and in all, the last 30 days as bars
stacked by console, then the most played games and the consoles of today,
of the month or of all time. Today and the month come from the sessions
Home Assistant logs, from this version on; all time is EmulationStation's
own count, with the years before.

### What is playing, and the TV

- **What is playing**: game, system, emulator, cover, since when, and the
  minutes played today; the recently played list marks it.
- **The TV screen**, menus included: a screenshot every 15 seconds, and live
  while someone watches it (the first picture at the top).

<p>
  <img src="docs/page-recent.jpg" width="300" alt="The Batocera page on a phone: the 50 recently played games, the one playing now marked; one title blurred">
</p>

### The microphone

- **A yell guard**: a pad's microphone hears a sustained yell, the TV
  shows a triangle, Home Assistant counts it and fires `batocera_yell`.
  Turned on, it warns aloud, then freezes the game for longer each time.

### Stop, pause, power, limits

- **Stop and pause**: stop quits the game the way the exit hotkey does, so
  saves are written; pause is offered when the emulator has a pause hotkey.
- **Shut down**: the box goes off the way EmulationStation's own menu does
  it, so the gamelists are saved, after quitting the game as stop does.
- **Power on**: Wake-on-LAN, with no MAC address to type in: the box tells
  Home Assistant how to wake it while it is on. Its network card must have
  Wake-on-LAN on (the diagnostic Wake-on-LAN sensor says whether it has):
  ha-batocera leaves that setting alone unless `wake_on_lan=on` is in
  `/userdata/system/ha-batocera/ha-batocera.conf`, and then turns it on,
  if it is off, each time the daemon starts.
- **Limits**: a daily playtime cap, a break after a block of play or
  started by hand, a time window in which games are allowed, a manual
  lock, and a warning some minutes before the end, which the box says
  aloud once you give it a voice. Batocera has no user profiles, so limits
  apply to the whole box.

<p align="center">
  <img src="docs/page-offline.jpg" width="300" alt="The Batocera page on a phone: the box is off, OFFLINE, no signal from the box, a POWER ON button; the games are still there to browse">
</p>

It is two parts, both in this repository: a Home Assistant integration
(`custom_components/batocera/`) and a small daemon for the box (Python 3,
standard library only), which ships inside the integration. They talk over
MQTT; the daemon uses the `mosquitto_pub` and `mosquitto_sub` clients
Batocera already has, and EmulationStation's web API on the box's own
loopback address only. How it works, the MQTT topics and the tests are in
[docs/internals.md](docs/internals.md).

```mermaid
flowchart LR
  launcher[Batocera launcher] -->|"gameStart / gameStop"| hook
  hook -->|"FIFO, never blocks"| daemon[ha_batocera.py]
  daemon <-->|"catalog, launch"| es[EmulationStation]
  daemon <-->|"retained MQTT"| broker[MQTT broker]
  broker <--> ha[Home Assistant]
```

## Install

You need an MQTT broker that the box can reach, Home Assistant's
[MQTT integration](https://www.home-assistant.io/integrations/mqtt/) connected
to it, and a Batocera release that has `batocera-services` (user services in
`/userdata/system/services`). Each box is one entry of the integration.

**1. The integration.** With [HACS](https://hacs.xyz), use the button above,
or: HACS, three dots menu, Custom repositories, add
`https://github.com/vjt/ha-batocera` with type Integration. Install
"Batocera" and restart Home Assistant. Without HACS, copy
`custom_components/batocera/` into your configuration's `custom_components/`
and restart.

**2. The daemon on the box, from Home Assistant.**

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=batocera)

Settings, Devices & services, Add integration, "Batocera", then "Install
ha-batocera on the box". Give the box a name (its topics go under
`batocera/<name>`), its host name or address, and its root password
(Batocera's default is `linux`). Home Assistant connects over SSH as root,
trusts the box's host key from then on, installs a key of its own, sets up
MQTT for the box, runs the installer, and checks from the box that the daemon
reaches the broker. The root password is not stored.

The box gets an MQTT account of its own, never Home Assistant's, which
usually has far more rights than a box needs:

- **With the Mosquitto broker add-on** behind Home Assistant's MQTT
  integration, there is nothing to answer. Home Assistant adds the login
  `batocera-<name>`, with a random password, to the add-on's options and
  restarts the add-on: devices on MQTT reconnect within seconds. Deleting the
  box from the integration removes the login.
- **With any other broker**, create an account for the box on it, and fill
  in the form's Advanced section: the broker's host and port as the box
  reaches them (an address on your network, not `core-mosquitto` or
  `localhost`), and the account. If the broker uses ACLs, the account needs
  the rights listed under [MQTT topics](docs/internals.md#mqtt-topics).

With Advanced left empty, Home Assistant looks for the broker from the box:
at the address in Home Assistant's MQTT integration, unless only Home
Assistant can resolve it (`core-mosquitto`, `localhost`), then at Home
Assistant's own address as the box sees it, then at `homeassistant.local`.
Without the add-on, a broker found this way is used only if it lets the box
in without an account; if it wants one, the form comes back with its address
filled in under Advanced. A broker that Home Assistant reaches over TLS is not
looked for: fill in Advanced with a listener the box can use, or install the
daemon yourself (2b) and add the TLS options to its broker settings.

Home Assistant then keeps the daemon up to date: when the box comes online and
no game is running, it reinstalls the daemon if the versions differ. A game in
progress is never interrupted. Problems (a failed update, a box presenting a
different SSH host key) show up under Settings, Repairs; Reconfigure on the
box, with the root password, sorts them out.

**2b. Or install the daemon yourself**, if you would rather not give Home
Assistant root on the box. As root on the box, with [`get.sh`](get.sh), which
downloads this release from GitHub over HTTPS and runs the installer:

```sh
curl -fsSLo /tmp/ha-batocera-get.sh https://raw.githubusercontent.com/vjt/ha-batocera/v0.17.0/get.sh && sh /tmp/ha-batocera-get.sh
```

Then add the integration in Home Assistant and pick "The box already runs
ha-batocera". Home Assistant does not update a box set up this way: run the
command again to upgrade.

**Uninstall.** On the box, `/userdata/system/ha-batocera/uninstall.sh`
removes the service, the hook, the daemon and Home Assistant's SSH key, and
clears the retained messages. Then delete the box from the integration, which
also removes its login from the Mosquitto add-on, if Home Assistant added one.

## Who may play

Everyone who can open Home Assistant sees the page and browses the games.
**Launching, pausing and stopping** take an admin, or a user picked in the
integration's options ("Who may play"); nobody else by default. This applies
everywhere in Home Assistant, not only to the page. Automations, which run
without a user, are allowed.

## Limits

The limits and the manual lock are set on the box's device page (Settings,
Devices & services, Batocera), and changing them takes an admin. Home
Assistant decides, the box obeys:

- Playtime is counted from the sessions the box reports, and survives
  restarts. A session across midnight counts for the new day from midnight.
  A box that goes away mid-game (a power cut, the network) counts until
  then; if the game was still running when the box is back, the time away
  counts too.
- With "Play block" and "Break" both set (minutes; 0, the default, turns
  the rule off), the box is locked for the break once that much was played
  in a row. Play is in a row while no pause as long as the break splits it:
  shorter pauses join the games around them, a longer one starts a new
  block. The break counts from the moment the game stopped, and a game
  launched during it is stopped at once and changes nothing. Play counts as
  for the daily limit: from a game's launch to its end, its own pauses
  included, EmulationStation's menus not. Blocks and breaks go on across
  midnight, and across restarts of Home Assistant and of the box.
- "Warning" minutes (5 by default, 0 for none) before the daily limit, the
  break or the end of the window, the integration fires a `batocera_warning`
  event (`entry_id`, `name`, `reason`, `minutes_left`), once per game
  session.
- At the daily limit, after a full block, in a break started by hand,
  outside the window or under the manual lock, the running game is
  stopped, again every minute while one keeps running. While locked, the
  page shows GAME OVER and launches are refused; a game started on the box
  itself is stopped as soon as it starts, since Batocera ignores the hook's
  exit code. A [freeze for yelling](#the-microphone-1) stops no game that
  way, and the page's banner says TOO LOUD — FROZEN UNTIL 15:30.
- `binary_sensor.<box>_locked` says why in `reason` (`manual`, `window`,
  `limit`, `break` or `yell`, a freeze: the first that applies) and, in
  `until`, when games are allowed again, to the minute: the end of the break
  or of the freeze, the later of the two, then midnight if
  today's limit is used up, then the window's next opening if it is closed
  by then. So a break that would end after the window closed says the next
  opening. Under the manual lock, and in a break with no end, there is no
  `until`. The lock lifts at that time, and in a break the page says BREAK
  UNTIL 15:30.

When "allowed until" is earlier than "allowed from", the window spans
midnight; when they are equal, there is no window.

Three buttons change the lock by hand, and they too take an admin:

- "Start break" starts a break now, as long as "Break" says: the lock says
  until when and lifts then, and the play before the break's end counts
  for no block. While "Break" is 0 the break has no end: it lasts until
  "End break", and the page says BREAK UNTIL END BREAK. Either way the
  running game is stopped as at the end of a block.
- "End break" ends the break, earned or started by hand, and starts the
  play in a row over from now, a running game included.
- "Reset playtime today" starts today's playtime over from now; a break
  stays as it is.

The sessions stay in the statistics as they were. The page shows admins,
at its top, the one that changes the lock: END BREAK in a break, RESET
TODAY at the daily limit, START BREAK while unlocked, END FREEZE during a
freeze (when there is no PAUSE); none under the manual lock or outside the
window, which none of them would lift. A press
done says so in a toast: "Break over: unlocked", "Today's playtime reset",
"Break started, until 15:30" (or "until END BREAK"), "Freeze over".

### Said from the TV

Pick a text-to-speech entity as "Voice" in the integration's options
(Settings, Devices & services, Batocera, Configure) and the box speaks, in
English, over the game's sound:

| When | What |
|------|------|
| the warning | "10 minutes left. Then it is time for a break of 2 hours." Before the daily limit, "Then no more games today."; before the window closes, "Then it is time to stop." |
| the running game is stopped | "Time is up. 2 hours of break now. You can play again at 3 30." At the daily limit, "That's all for today. You can play again tomorrow."; in a break with no end, "Time is up. A break now." |
| a game is launched while locked | "No games now. You can play again at 3 30." |
| a yell, with the yell guard on | "Too loud. Quieter, please. Warning 1 of 3.", then "Too loud. The game is frozen for 2 minutes."; see [The microphone](#the-microphone-1) |

The time is the lock's `until`, "tomorrow" when it is on a later day; the
manual lock and a break with no end name none. Any text-to-speech engine
of your Home Assistant does; "Voice language" and "Voice name" are for
engines with several, as the engine names them. Home Assistant makes the
audio and the daemon plays it on the box's audio output, so it is heard
while the TV shows the box. Without a voice, the default, nothing is said. A daemon from before this
does not listen and stays silent: Home Assistant updates the ones it
installed, the others run `get.sh` again.

The warning is an event too, so you can also deliver it your way:

```yaml
automation:
  - alias: Batocera, time almost up
    triggers:
      - trigger: event
        event_type: batocera_warning
    actions:
      - action: notify.mobile_app_phone
        data:
          message: >
            {{ trigger.event.data.name }}: {{ trigger.event.data.minutes_left }}
            minutes left.
```

Different limits on different days are an automation that sets
`number.<box>_daily_limit` (or the window, or the block) at midnight.

### The microphone

The box listens, through a DualSense's microphone, for a sustained loud
noise: a yell. When it hears one, a warning triangle shows on the TV for 6
seconds, Home Assistant counts it, and fires the event `batocera_yell`.

`select.arcade_yell_guard` says what else happens. In "Watch only", the
default, nothing: use it to set the threshold. "On" climbs a ladder by the
yells of today, said on the TV once the box has a [voice](#said-from-the-tv):

| Yell of the day | What happens |
|-----------------|--------------|
| 1, 2, 3 | a warning: "Too loud. Quieter, please. Warning 1 of 3."; the third, "Too loud. Last warning: next time the game stops." |
| 4 | the game is frozen for 1 minute: "Too loud. The game is frozen for 1 minute." |
| 5 to 8, 9 to 12, 13 to 16 | the three warnings again, then a freeze of 2, 5 and 10 minutes |
| every four after them | the three warnings, then 15 minutes |

A frozen game is stopped where it is, not quit, under a countdown; it goes
on when the time is over, and the TV says "You can play again. No yelling,
please, or the game stops again." With no game running the countdown shows
all the same, and no game starts until it ends ("Too loud. No games for 2
minutes."). Meanwhile `binary_sensor.arcade_locked` is on with reason
`yell`, and launch and pause are refused. An admin ends it early with
`button.arcade_end_freeze`. The frozen minutes are not play: the daily
limit, the play block and the high scores count without them, and while
the game stays frozen they are no break either. A game quit during a freeze
ends there: the freeze runs on and no game starts until it ends, and from
the quit on it is time without games, which counts towards a break like any
other.

While something else keeps the games off (a break, the daily limit, the
window, the manual lock), a yell is only counted: nothing is said and
nothing is frozen.

The count starts over at midnight, with Reset yells, and when the mode
changes.

What it needs:

- a DualSense on Bluetooth, lying near the players;
- a kernel whose `hid-playstation` ignores the DualSense's microphone
  reports. No Batocera release has one yet; the patch is at
  [vjt/dualsense-mic](https://github.com/vjt/dualsense-mic). Under the stock
  driver the box does not turn the microphone on, and Home Assistant shows
  the Repair "the microphone stays off";
- `libopus` and a Wayland compositor with the layer shell, which Batocera
  ships.

To turn it on, enable the six entities of the box, disabled until enabled
(`switch.arcade_microphone`, `number.arcade_yell_threshold`,
`sensor.arcade_yells_today`, `button.arcade_reset_yells`,
`select.arcade_yell_guard` and `button.arcade_end_freeze`, under
[Entities](#entities)), pick the pads in "Listening pads" in the
integration's options, and turn Microphone on. The options offer
the DualSense pads the box has seen, and have no "Listening pads" before the
first: connect the DualSense over Bluetooth, and the box lists it within a
minute.

Deleting the box from the integration turns its microphone off; while Home
Assistant is down or the entry disabled, the box keeps listening.
Microphone, the threshold, the yell guard, Reset yells and End freeze take
an admin, as the limits do.

`number.arcade_yell_threshold` sets the loudness in dBFS, from -40 to -10,
-25 by default; lower is more sensitive. A second is above it when its sound
is for at least half of it: a knock on the pad is too short to count. It is a
yell when 8 of the last 12 seconds are above it. After a yell the box is deaf for 30 seconds, and
while it speaks.

A pad whose hidraw node another program reads does not listen: its `state`
in the `pads` attribute of `switch.arcade_microphone` is `busy`.

**Audio never leaves the box, and is not stored on it.** Only loudness
numbers leave the reader, and `ha-batocera-mic.log` holds one line of them a
second.

The event carries `entry_id`, `name`, `action` (`detected` in "Watch only"
and while something else locks the box, else `warning` or `freeze`), `count` (the yells of today), `minutes` (of the
freeze, else `null`), `pad`, `levels` (the last readings in dBFS, `null` for
silence) and `threshold`:

```yaml
automation:
  - alias: Batocera, someone yells
    triggers:
      - trigger: event
        event_type: batocera_yell
    actions:
      - action: notify.mobile_app_phone
        data:
          message: "{{ trigger.event.data.name }}: yell number {{ trigger.event.data.count }}."
```

## Entities

For a box named "Arcade":

| Entity | What |
|--------|------|
| `media_player.arcade` | playing / paused / idle / off; title = game, source = system, app = emulator, picture = cover. Browse and play media list and launch the box's games; pause, play and stop work. Attributes: `pausable`, `minutes_left`, `catalog` |
| `image.arcade_screen` | what the TV shows, updated when it changes |
| `binary_sensor.arcade_playing` | on while a game runs |
| `sensor.arcade_game`, `sensor.arcade_system` | the running game and system |
| `sensor.arcade_session_start` | when the running game started |
| `sensor.arcade_playtime_today` | minutes played since local midnight |
| `button.arcade_stop_game` | quits the running game |
| `number.arcade_daily_limit` | daily limit in minutes, 0 = none |
| `number.arcade_play_block`, `number.arcade_break` | minutes of play in a row before a break, and minutes of break; 0 = off |
| `number.arcade_warning` | minutes before a stop at which the warning comes, 5 by default, 0 = none |
| `time.arcade_allowed_from`, `time.arcade_allowed_until` | the window in which games are allowed |
| `switch.arcade_manual_lock` | locks the box until turned off |
| `button.arcade_start_break` | starts a break now, as long as `number.arcade_break` says; while that is 0, one with no end, until End break |
| `button.arcade_new_play_block` (`button.arcade_end_break` on a box added from 0.13.1 on) | End break: ends the break, earned or started by hand; the play in a row counts from now |
| `button.arcade_reset_playtime_today` | today's playtime counts from now |
| `switch.arcade_microphone` | listens for yells through the pads picked in the options; attributes `pads`: each picked pad's `id`, `name`, `battery` and `state` (as in [`mic_state`](docs/internals.md#mqtt-topics), `absent` when the box does not list it), `state`: `listening` while every picked pad listens, else the state of the first that does not, `off` while the switch is off, no pad is picked or the box is away, `battery`: the lowest of the picked pads, `driver`: `ok` or `stock`; disabled until enabled |
| `number.arcade_yell_threshold` | the loudness of a yell, -40 to -10 dBFS, -25 by default; disabled until enabled |
| `sensor.arcade_yells_today` | the yells heard since local midnight; attributes `last`: when the latest was heard, `next`: what the next one brings, `warning` or minutes of freeze, `null` in "Watch only"; disabled until enabled |
| `button.arcade_reset_yells` | today's yells start over from zero; disabled until enabled |
| `select.arcade_yell_guard` | "Watch only" (`watch`, the default) counts the yells, "On" (`on`) warns and freezes; disabled until enabled |
| `button.arcade_end_freeze` | thaws a frozen game early; available while one is; disabled until enabled |
| `binary_sensor.arcade_locked` | on while games are not allowed; attributes `reason`: `manual`, `window`, `limit`, `break` or `yell` (a freeze, when nothing else locks), and `until`: when they are allowed again |

The entities that mirror the box become unavailable when it is unreachable,
and the media player shows "off" after a clean shutdown. Playtime and limits
stay available.

Each new screenshot is a change of `image.arcade_screen`, which the recorder
keeps like any other. To keep them out of the history, exclude it:

```yaml
recorder:
  exclude:
    entities:
      - image.arcade_screen
```

The live frames are never recorded. `screen_every=0` in
`/userdata/system/ha-batocera/ha-batocera.conf` turns screenshots, and the
live screen, off.

## Security

EmulationStation's web API, with its `PublicWebAccess` setting on, takes
commands on port 1234 from the whole network without authentication: anyone
on the LAN can launch or kill games and send input. ha-batocera uses it from
the box itself only and never changes the setting, but while it is on, Home
Assistant shows a warning under Settings, Repairs with the commands to
restrict it. The installer points out the same, and `es_web_notifier`
(port 8080, same problem).

## Open points

- **Broker unreachable.** The daemon keeps enforcing the last lock it
  received, but starts unlocked until the broker delivers it, and Home
  Assistant cannot stop a game while the broker is down: a break that ends
  meanwhile keeps the box locked until the broker is back, one that should
  begin does not.
- **On-screen warning.** The warning is said, once the box has a voice, but
  nothing shows inside the running game.
- **Home Assistant down.** While it is, nothing is stopped; once back, a
  game still running past its block is stopped and the break counts from
  then. Of the games that ended meanwhile only the last is known: the box
  keeps one `last_session`.
- **A daemon killed outright** (SIGKILL, power loss) leaves
  `ignore_mic_mute_button` set to `Y` until the daemon is started again,
  which puts the old value back; the box's reboot does too.
- **Microphones.** Only the DualSense (054c:0ce6) on Bluetooth is known to
  work, and only under a `hid_playstation` that ignores the microphone's
  reports.
- **The microphone's state is shown, not enforced.** A pad muted, moved
  away or switched off hears nothing, and the box does not say so beyond
  the pad's `state` in the attributes of `switch.arcade_microphone`.
- **A yell with Home Assistant away.** The box draws the triangle and
  publishes the yell; nobody is there to count it or fire the event, and
  it is not kept for later.
- **Pause has no feedback.** The pause hotkey toggles and nothing reports
  back: pausing from the pad leaves `paused` wrong until the game ends. Play
  time keeps counting while paused.
- **Gamelists.** Only the `gamelist.xml` next to the ROMs, or in a folder
  above them, is read. Without one, the name is the file name and there is no
  cover. A folder's picture is the one the `gamelist.xml` in its system's ROM
  folder gives it (`thumbnail`, else `image`); a folder without one there
  shows none.
- **Launch waits on an idle box.** With EmulationStation's `PowerSaverMode`
  set to `enhanced` or `instant`, an idle EmulationStation keeps a `/launch`
  queued until the next pad or keyboard input, or until the screensaver
  starts: a game started from Home Assistant may not start for minutes.
  Seen on Batocera 44. Until
  [batocera-emulationstation#2305](https://github.com/batocera-linux/batocera-emulationstation/pull/2305)
  is released, set `PowerSaverMode` to `default` in
  `/userdata/system/configs/emulationstation/es_settings.cfg`, with
  EmulationStation stopped.
- **Checked on one box.** The catalog, covers, search, launch, stop and the
  screen are checked on one x86_64 box with Batocera 43. Pause and Kid mode
  are not checked on the box yet. Other releases may answer differently.

## License

MIT, see [LICENSE](LICENSE).
