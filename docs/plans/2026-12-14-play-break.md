# A break after a block of play, said from the TV

Plan, 2026-12-14. No code yet. Read on `origin/main` 3e8c585 (v0.10.1); the
local checkout sits on the merged branch `stats-ha`, local `main` is 14 behind:
branch from `origin/main`.

What is marked **ASSUMPTION** was inferred, the rest was read in the code or
measured (where, it says).

## 1. Today

### Limits (`Box` in `box.py`)

- Settings: `daily_limit` (minutes, 0 = none), `allowed_from` / `allowed_until`
  (equal = no window), `manual_lock`. Set by `set_option()`, kept in the store
  `batocera.<entry_id>` (`_data()`, read in `async_setup()`).
- Play = sessions: the running one (`started_at` + `state == "playing"`,
  `_session_running()`), the ended ones (`last_session`, `_count_session()`),
  the one cut when the box goes away (`_on_message`, `availability`). Every
  session is also kept, with start and end, in `SessionLog` (`stats.py`, store
  `batocera.<entry_id>.sessions`, 400 days).
- `_evaluate()` runs on every message of the box and every minute (`_tick`):
  reason `manual`, else `window`, else `limit`; publishes `lock` ON/OFF
  (retained) when it changes; while a game runs under a lock, `cmd stop`, again
  after `RESEND_STOP` (1 minute).
- The daemon (`ha_batocera.py`): `on_mqtt` keeps `self.locked`; `start()` stops
  at once a game launched under the lock; `req_launch` answers `locked`.

### The warning, exactly

`_evaluate()`, game running and not locked: of the limits set it takes the one
with the least time left; at `WARN_BEFORE` (5 minutes) or less, once per game
session (`_warned != started_at`), it fires the Home Assistant event
`batocera_warning` (`entry_id`, `name`, `reason`, `minutes_left`). That is all:

- nothing goes to the box: no topic carries it, the daemon has no code for it.
  No EmulationStation popup, no sound, nothing on the TV;
- on the phone page the TIME LEFT clock turns red at 5 minutes or less
  (`batocera-card.js`, class `low`);
- the README leaves delivery to an automation on the event, and lists "the
  five-minute warning does not show inside the running game" as an open point;
- at the end the game closes into EmulationStation without a word
  (`stop()`: `batocera-es-swissknife --emukill`).

## 2. The rule

Play block `B` minutes, break `R` minutes; the rule is off unless both are over 0.

- A block is play with no pause of `R` or more inside it. Pauses shorter than
  `R` join the sessions around them into one block.
- When the block's play reaches `B`: locked, reason `break`, the running game
  stopped. The break ends `R` after the end of the block's play, that is after
  the game really stopped (as `kidlimit.sh`: `brk = now + BREAK` at the stop).
- A game launched during the break is stopped at once (the daemon does that
  already) and changes nothing: not the block, not the break's end.
- After the break, or after any pause of `R`, the block starts from 0.

Play is what the integration already counts: from the launcher's start to its
end, pauses inside a game included, EmulationStation's menus not. A game not
started through Batocera's launcher is not seen; one started through
EmulationStation's API is.

Derived, not stored: the state is a pure function of the sessions kept, the
running one, `B`, `R` and now. New in `box.py`:

```
play_block(sessions, block, pause, now) -> Block(played, break_until)
    # sessions: oldest first, never overlapping, the running one last, end = now
    played, last_end, until = 0, None, None
    for s in sessions:
        start = s.start
        if until is not None:              # a break
            if s.end <= until: continue    # launched in it, stopped: nothing
            start = max(start, until)      # what ran past its end is new play
            played, until = 0, None
        elif last_end is not None and start - last_end >= pause:
            played = 0                     # a pause as long as a break
        played += s.end - start
        last_end = s.end
        if played >= block:
            until = s.end + pause
    if until is not None and until <= now: played, until = 0, None
    elif until is None and last_end is not None and now - last_end >= pause: played = 0
    return Block(played, until)
```

While the game that filled the block still runs, `break_until` is now + `R`
and moves until it ends. The walk need not start at the log's first session:
between two consecutive sessions `R` or more apart the state is always
(0, none), so it starts after the newest such gap.

## 3. Entities and options

| Entity | What | Default |
|--------|------|---------|
| `number.<box>_play_block` | minutes of play in a row before a break, 0 = off | 0 |
| `number.<box>_break` | minutes of break, 0 = off | 0 |
| `number.<box>_warning` | minutes before the end at which the warning comes, 0 = none | 5 |
| `binary_sensor.<box>_locked` | `reason` gains `break`; new attribute `until`: when play is allowed again, rounded up to the minute; none while unlocked or under the manual lock | |
| `media_player.<box>` | `minutes_left` counts the block too | |

- `number.py`: `DailyLimit` becomes one class for the four minutes entities
  (key = `Box` attribute = store key: `daily_limit`, `play_block`, `play_break`,
  `warn_before`; names "Daily limit", "Play block", "Break", "Warning"). The
  unique id of `daily_limit` stays. All admin only (`async_check_admin`),
  `EntityCategory.CONFIG`.
- Values live where the others do: the store `batocera.<entry_id>`, one new
  key each in `_data()`, read in `async_setup()` with `.get(key, default)`
  (stores of before have none; store version stays 1).
- `WARN_BEFORE` goes away: `warn_before` replaces it.
- Integration options (`BatoceraOptionsFlow`, `const.py`), for the voice:
  `voice` (a `tts` entity, `EntitySelector`; empty = nothing is said),
  `voice_language`, `voice_name` (both optional text, for engines with several).

## 4. `Box`

- `played_sessions(now)`: the log's sessions with the running one in place of
  those it overlaps. `stats.compute()` does this inline today: both call it.
- `_block(now)`: `play_block()` over them; none when the rule is off.
- `_limits_left(now)` returns the seconds left by reason, for the limits set:
  `limit`, `window`, `break` (`B` - played; 0 in a break). `minutes_left()` is
  the least of them, as now.
- `_evaluate()`, reason in this order: `manual`, `window`, `limit`, `break`.
- `_allowed_again(now, block)` -> the instant no lock applies any more, none
  under the manual lock: the break's end if one is on; then, if the daily limit
  is used up on that day, the next local midnight; then, if that falls outside
  the window, the window's next opening (new helper beside `_window_left()`).
  It is `locked_until`; the `until` attribute is it rounded up to the minute.
  So a break that would end after the window closes says tomorrow's opening.
- Unlock on time: while locked with a known end, one
  `async_track_point_in_time` at `locked_until` calls `_tick`; armed again when
  the end changes, dropped at unlock and at unload. Today a lock lifts at the
  next `_evaluate()`, up to a minute late: a game launched in that minute is
  killed by the daemon before the unlock reaches it.
- The warning: the same branch, with `break` among the reasons and
  `warn_before` as the lead. Still once per game session; the event's `reason`
  may now be `break`.
- `_locked_since`: when the reason last went from none to one (in memory). It
  tells "the lock came on a running game" from "launched under the lock".
- Other limits need no code: the daily limit counts every session as before,
  time under any lock is a pause, the manual lock hides a break and shows it
  again when turned off.
- `media_player.py`: `async_play_media` raises `locked_<reason>`: add
  `locked_break` to `translations/en.json`, with `{until}`.
- Card (`batocera-card.js`): `STRINGS.lockReasons.break`, with the time from
  `lock.attributes.until` ("BREAK UNTIL 15:30"), in the banner and in the game
  sheet's message.

## 5. The voice (required)

Home Assistant makes the sentence and the audio, the daemon plays it on the
box's audio output. The 10 minutes are `number.<box>_warning`.

### When, and what (English, the words of `kidlimit.sh`)

| When | Sentence |
|------|----------|
| the warning, break next | "10 minutes left. Then it is time for a break of 2 hours." |
| the warning, daily limit next | "10 minutes left. Then no more games today." |
| the warning, window next | "10 minutes left. Then it is time to stop." |
| the lock comes on a running game, `break` | "Time is up. 2 hours of break now. You can play again at 3 30." |
| the same, `limit` | "Time is up. That's all for today. You can play again tomorrow." |
| the same, `window` | "Time is up. No more games now. You can play again tomorrow." |
| the same, `manual` | "Time is up. No more games now." |
| a game launched under a lock | "No games now. You can play again at 3 30." |

- Said where the event fires (warning) and where `cmd stop` is published
  (stop): the stop's own 1 minute limit is the voice's too, as `kidlimit.sh`
  says it at most once a minute.
- The stop never waits for the voice: `lock` and `cmd stop` go out first, the
  audio follows when it is made. The daemon handles them in order, so the
  sentence comes as the game closes.
- "at 3 30" is `until`, in Home Assistant's time zone; "tomorrow" when it falls
  on a later day; nothing under the manual lock. Times and spans read as
  `kidlimit.sh`'s `hm()` and `span()`: "3 o'clock", "3 oh 5", "3 30"; "one
  hour", "2 hours", "90 minutes".

### Home Assistant side: new `speech.py`

- Pure text: `spoken_time()`, `spoken_span()`, `again()`, `warning()`,
  `time_up()`, `no_games()`.
- `async_say(hass, box, text)`: `tts.generate_media_source_id(hass, text,
  engine=<voice>, language=<voice_language or None>, options={"preferred_format":
  "mp3", + "voice" when set})`, then `tts.async_get_media_source_audio()` ->
  `(extension, bytes)`, under a timeout; published on `<prefix>/say`. A failure
  (no engine, the engine's error, the timeout, audio over the size bound) is
  one warning in the log and nothing more. Both functions and the option were
  read in Home Assistant 2026.12.2: `preferred_format` is taken by every
  engine (converted with ffmpeg when the engine gives another), any other
  option the engine does not list is refused.
- `Box._say(text)`: nothing without a voice; else
  `entry.async_create_background_task(async_say(...))`.
- `manifest.json`: `tts` in `after_dependencies` (hassfest wants it for the
  import); the import stays inside `async_say`.

### The protocol

| Topic | Retained | Published by | Payload |
|-------|----------|--------------|---------|
| `say` | no | Home Assistant | JSON `{"audio": "<base64 of an MP3>"}`: played once on the box's audio output |

The box subscribes to `say`, Home Assistant publishes it: one more name in the
ACL paragraph of `docs/internals.md`.

### Daemon side (`ha_batocera.py`)

- `spawn_sub()`: `-t <base>/say`. `on_mqtt()`: leaf `say` -> `say(payload)`.
- `say()`: JSON, base64, at most `SAY_MAX` bytes (a protocol bound, as
  `COVER_MAX`), else a warning and nothing. The audio goes to an unnamed
  temporary file given as stdin to
  `ffmpeg -nostdin -loglevel error -f mp3 -i - -f pulse ha-batocera`, started
  with `subprocess.Popen` and the environment `grab_screen()` uses: the main
  loop never waits for a sentence. `-f mp3`: only that decoder reads what the
  broker brings.
- One at a time: a sentence still playing is ended for the new one. `tick()`
  looks at the one that finished and logs a failure with ffmpeg's stderr.

### What it needs

- On the box: nothing to install, nothing to run. Measured on a Batocera
  44): `ffmpeg -devices` lists the `pulse` output; half a second of silence to
  it from the daemon's bare environment (`env -i HOME=/`) returns 0; the server
  is PipeWire's, default sink the HDMI output. `install.sh` already requires
  ffmpeg. **ASSUMPTION**: an MP3 on stdin plays as that silence did (only the
  silence was tried: the daemon PR tries a real one on the box first), and
  other Batocera releases have the same.
- In Home Assistant: one `tts` entity, picked once in the integration's
  options. A daemon before this release does not listen on `say`: silence, no
  error. Home Assistant updates the daemons it installed; the others run
  `get.sh` again.
- It is heard only while the TV shows the box, which it does while they play.
  The sentence plays over the game's sound at the box's volume.

## 6. Persistence and edge cases

- **Home Assistant restarts mid-block or mid-break**: nothing to restore. The
  sessions are in their store, the running game is in the retained
  `started_at` and `state`, the first `_evaluate()` gives the same block and
  the same `until`. `_warned` goes into the store too, so a restart in the
  last minutes does not say the warning twice.
- **Home Assistant down while games end**: `last_session` is one retained
  topic, only the last session ended is seen afterwards. Today's limit of the
  daily playtime, the block's too.
- **Home Assistant down when the block fills**: nothing stops the game. Once
  back, the game still running is stopped and the break counts from that stop;
  if they had stopped by themselves, from then.
- **Box off or rebooted**: a break is wall-clock time from the last play, it
  runs on. A block goes on after a reboot shorter than `R`.
- **Box gone mid-game** (power, network): the session is cut and kept up to
  then, as now; back with the game still running, the running session takes
  the cut one's place and the time away counts.
- **A game running when the break starts**: the normal case. If it does not
  die, `cmd stop` goes again every minute and the break has not begun.
- **Midnight**: sessions are instants, a block or a break across midnight is
  one. Only the daily limit starts again at local midnight, as now.
- **Broker unreachable**: the daemon keeps the last lock it got (README, open
  points), so a break that ends meanwhile keeps the box locked until the
  broker is back, and one that should begin does not. A daemon restarted
  without the broker starts unlocked. Unchanged; said in the README.
- **Settings changed**: the state follows at the next `_evaluate()`, which
  `set_option()` calls: a shorter break may end at once, block 0 lifts it.
- **Clocks**: session times are the box's, now is Home Assistant's, as for the
  daily playtime.

## 7. Tests

Style of `tests/ha/test_entities.py` and `test_stats.py` (own small helpers
per file, `freezer`, `mqtt_mock`, `hass_storage`, `async_capture_events`); the
daemon's are `unittest` with `mock.patch.object(hb.subprocess, "Popen")` as
`LiveTest.test_subscribes_to_watch`.

`tests/ha/test_break.py` (new):

- `play_block()` on literal sessions, parametrized: short pauses join; a pause
  of `R` starts over; the block filled gives end + `R`; a session inside the
  break moves nothing; one running past the break's end counts from there; the
  running session that fills it gives now + `R`; off with `B` or `R` at 0.
- the block warns, stops and breaks: event with `reason: break`; `lock` ON and
  `cmd stop`; `locked` on, `reason` `break`, `until`; after the session ends
  `until` is its end + `R`; `lock` OFF at that instant, not at the next tick.
- a launch during the break: `cmd stop`, `until` unchanged; a second one
  within the minute gets no second stop.
- restart: stores written by hand (settings, sessions) give the break back,
  and the minutes left of a block half played.
- the box gone mid-block, back before and after `R`.
- across midnight: the block goes on while `playtime_today` starts again.
- with the other limits: `limit` wins and `until` is midnight; a break ending
  after the window closes says the next opening; the manual lock hides it,
  `until` none, and gives it back.
- settings changed during a break.
- `number.<box>_warning`: 10 warns at 10, 0 never.

`tests/ha/test_speech.py` (new), the two `tts` functions patched:

- the texts: times, spans, "tomorrow", singular minute.
- the warning and the stop publish `say`, not retained, after `lock` and
  `cmd stop`; the text, engine, language and `preferred_format` asked for.
- a launch under a lock says "No games now…", once a minute.
- no voice: nothing on `say`, the event still fires.
- the engine fails or hangs: a warning, the stop went out anyway.
- the options flow takes and drops the voice.

Extended: `test_entities.py` (`test_settings_and_playtime_survive_restart`:
the new keys, and the old store without them), `test_access.py`
(`test_limits_are_for_admins_only`: the new numbers), `tests/card/card.test.mjs`
("offline and locked banners": `break` with `until`).

`tests/daemon/test_ha_batocera.py`, new `SayTest`: subscribes to `say`; plays
what it gets (the command, the bytes on stdin); drops what is not JSON, not
base64, empty or over `SAY_MAX`; a new one ends the one playing; a failed
player is logged at `tick()`.

Commands, from `.github/workflows/tests.yml` and `docs/internals.md`:

```sh
python3 -m unittest discover -s tests/daemon -v
docker run --rm -v "$PWD":/src:ro python:3.14-slim sh -c '
  pip install -q pytest-homeassistant-custom-component asyncssh==2.24.0 &&
  cp -r /src /repo && cd /repo && python -m pytest -p no:cacheprovider'
docker run --rm -v "$PWD":/src:ro node:22-slim sh -c '
  cp -r /src /repo && cd /repo/tests/card && npm install --silent && npm test'
```

CI runs the three on every push, plus hassfest and the HACS check
(`validate.yml`).

## 8. Docs

- `README.md`: "Limits" (the rule, the three numbers, `until`, what is said and
  the voice option), the entities table, "What you get", and "Open points":
  the warning is now said, still not drawn; the broker line gains the break.
- `docs/internals.md`: the `say` topic, the ACL names, one "How it works" line.
- `translations/en.json`: `locked_break`, the three option fields.

## 9. Release

As the repository does it (PRs #23 to #30, `docs/internals.md`):

1. One branch and PR per part, each with its docs commit: "Daemon: …",
   "Home Assistant: …", "Card: …". CI green on each.
2. "Release 0.11.0: …" on `main`: `manifest.json` `version`, `daemon/VERSION`,
   `TAG=` in `get.sh`, the `get.sh` URL in the README (`VersionTest` checks the
   four). Annotated tag `v0.11.0`, pushed.
3. To Home Assistant: HACS update and restart; or the release's
   `custom_components/batocera/` copied over the old one, and restart.
4. To the box: Home Assistant reinstalls the daemon by itself when the box is
   online with no game running and the versions differ (`_keep_daemon_updated`,
   `installer.async_update`; it keeps the box's settings). Boxes installed by
   hand: `get.sh` again.

## 9b. Not in this plan

- Anything drawn on the TV: EmulationStation is behind the game.
- `media_player.<box>` as a target for `tts.speak` (any sentence to the TV):
  the `say` topic makes it a small follow-up.
- A lock that expires on the box by itself when the broker is away.
- Limits per person: Batocera has no profiles.

## 10. Decisions

Open: the voice engine, the default window, the warning lead entity, speech speed (asked 14/12).
