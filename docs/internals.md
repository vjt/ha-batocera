# ha-batocera internals

How the daemon and the integration work, what the installer leaves on the box,
the MQTT protocol between them, and how to run the tests. The
[README](../README.md) covers installing and using it.

## How it works

```mermaid
flowchart LR
  subgraph box[Batocera box]
    launcher[launcher] -->|"gameStart / gameStop"| hook
    hook -->|"FIFO, never blocks"| daemon[ha_batocera.py]
    daemon -->|"games, launch on 127.0.0.1:1234"| es[EmulationStation]
    daemon -->|"stop"| swiss[batocera-es-swissknife]
  end
  daemon -->|"state, screen, catalog/*, resp/*, mic_state, yell, frozen"| broker[MQTT broker]
  broker -->|"cmd, lock, req, watch, say, mic"| daemon
  broker -->|"what the box publishes"| ha["Home Assistant: media player, page, limits"]
  ha -->|"cmd, lock, req, watch, say, mic"| broker
```

- Batocera runs every executable in `/userdata/system/scripts/` when a game
  starts and stops. The hook hands the event to the daemon through a FIFO,
  with a one-second timeout, so it can never delay a launch. It passes the
  launcher's pid, and the daemon checks every 15 seconds that it is still
  alive: a crash or a lost stop event still ends the session.
- The game's name and cover come from the system's `gamelist.xml` (box art,
  falling back to the image), as scraped by EmulationStation. Covers are
  downscaled with `ffmpeg` to at most 512 pixels a side.
- Every 15 seconds `grim` takes a screenshot from Batocera's Wayland
  compositor (Batocera 40 and later) and `ffmpeg` scales it down to a
  640-pixel-wide JPEG, both at the lowest CPU priority; it is published only
  when the screen changed. `screen_every=<seconds>` in `ha-batocera.conf`
  changes the interval, `screen_every=0` turns screenshots off.
- While someone watches the live screen, the box sends a 1280-pixel-wide
  frame every second the screen changed. Home Assistant asks for 60 seconds
  of them at a time and renews them while anyone watches; when the last
  viewer leaves, or Home Assistant goes away, they stop within a minute. The
  frames are not retained and go to the open streams only: no entity changes
  and the recorder never sees them. With screenshots off there is no live
  screen either.
- The state is published as retained MQTT messages. A persistent
  `mosquitto_sub` receives commands and holds the MQTT will that marks the box
  offline if the daemon or the network goes away.
- One loop does what changes the box, in order: the hook's events, the
  commands, the catalog, the screenshots, and every retained message. A
  thread reads `mosquitto_sub` and another the hook's FIFO; each hands its
  lines to the loop through a queue. The requests that only read what the
  daemon keeps (`cover`, `info`, `search`) never reach the loop: each is
  answered on a thread of a pool, so a cover waits neither for the covers
  asked with it nor for a catalog read, a screenshot or a game being quit.
  The loop replaces the catalog whole when it reads it again: a request
  sees the one before or the one after. A failure on a thread ends the
  daemon, as one in the loop does.
- Broker host, port and credentials live in mosquitto client config files
  (mode 600), never on a command line where `ps` would show them.
- `stop` runs `batocera-es-swissknife --emukill`; if the launcher is still
  alive 5 seconds later, the daemon kills its process tree.
- The break after a block of play is not stored anywhere: Home Assistant
  works it out, at every message of the box and every minute, from the
  sessions it keeps (see Play statistics), the running one, the two numbers
  and the time. A break started by hand is: its end is kept with the
  limits, or that it has none (no Break length: it lasts until End break),
  and the block counts the play after it only. While locked Home Assistant
  knows when the lock ends, if it does, and looks again at that instant.
- What the box says, the warning before a stop and the stop, is a sentence
  Home Assistant has the text-to-speech engine of its options make as an
  MP3, and publishes on `say` after `lock` and `cmd`. The daemon gives it to
  `ffmpeg` on stdin, which plays it on ALSA's default output, the box's
  audio server, over the game's sound, while the daemon goes on (not
  `-f pulse`: that output quits before the server has played the end);
  a new sentence ends the one still playing. Home Assistant drops what an
  engine takes more than 30 seconds to make.
- The pads' microphones listen when Home Assistant names the pads on `mic`
  (a DualSense, 054c:0ce6, on Bluetooth; no other pad is known to work).
  The daemon starts one `mic.py` per named pad that is connected, on the
  pad's hidraw node, and looks again every 5 seconds while pads are named
  (60 seconds, for the pads and their batteries, while none is). The reader
  turns the pad's microphone on, decodes its audio with `libopus` and prints
  one line a second, `<level> <peak> <frames> <lost> <muted> <failed>`, e.g.
  `-53.3 -30.1 99 0 0 0`: level and peak in dBFS (one decimal, `-inf` for
  silence), the audio reports decoded and missed, whether the pad's mute
  button is on (`1`, `0`, `?` until the pad says), and the audio reports
  heard that would not decode. A line with no audio decoded while the pad
  is not muted (the pad sends nothing, or nothing that decodes) is warned
  of in the log once per reader: that silence is not the room's. The level
  is the median RMS of the second's 10 ms frames, not the RMS of the whole
  second: a pad that is knocked gives a few frames at full scale, whose
  energy alone makes the whole second loud. No audio
  leaves the reader process: the daemon, the logs and the broker only ever
  see those numbers. The reader turns the microphone off when it ends, on SIGTERM, on
  a closed pipe or on an error, but a reader killed or dead may not have:
  after a reader that ended by itself, and after one the daemon ended that
  did not end with status 0, the daemon sends the off report itself (to
  the pad's own node only, while the driver is proven), as a pad left
  streaming would fill a process that holds its node with audio it takes
  for input. A reader that ends by itself, or that cannot be started
  (a warning in the log), is not started again for 30 seconds (`failed`).
- The daemon turns a microphone on only when the pads' driver is proven to
  ignore its reports, else they are taken for input. The proof is the
  `ignore_mic_mute_button` parameter of `hid_playstation`
  (`/sys/module/hid_playstation/parameters/`), or a kernel release known to
  carry the patch (none yet): `driver` in `mic_state` is `ok` or `stock`.
  There is no probe, as a probe is a microphone turned on under a driver
  that may not ignore it. `mic.py` asks for the same proof itself: without
  it, it sends nothing and ends with status 1 and one line on stderr, so a
  hand run on a stock box does no harm. While the microphone is on the daemon sets the parameter
  to `Y`, so the mute button does nothing, and puts the old value back once it
  is off: not with the last reader, as a press between a pad's return and its
  reader's start would mute it for good. It keeps that value in `/var/run/ha-batocera.mute`, beside
  the FIFO, and puts it back at its start: a crash does not leave the mute
  button dead. After a SIGKILL the parameter stays `Y` until the daemon is
  started again, which restores it before anything else; the reader, whose
  pipe is closed, turns its microphone off at its next line.
- A pad is read only when no other process holds its hidraw node: the
  daemon looks at every process's descriptors on each look and, while one
  holds the node (an emulator, another reader of the box), the pad is `busy`
  and has no reader. The pad is read again when the holder lets go. A
  descriptor holds the node when its path is the node's, or when it has
  the node's own inode open, told from the kernel's own records in `/proc`
  (the descriptor's link and `fdinfo`, the process's `mountinfo`), with no
  `stat` of the file it has open. Reading `fdinfo` runs that file's
  `show_fdinfo`, where it has one (amdgpu's takes a mutex, epoll's its
  `ep->mtx`): NFS has none, so a hung NFS mount cannot stall the look, but
  a GPU hang can hold the read until the GPU recovers. The inode finds the
  box's `/dev` bound into a chroot, by whatever path; the path finds a node
  a container made apart with `mknod` under the same name (as Docker's
  `--device` does), and serves a kernel whose `fdinfo` has no inode
  number. A node of the same name that is another device makes the pad
  `busy` for nothing, the safe side. The daemon runs as root, which sees
  every process's descriptors; a process whose descriptors it still cannot
  see (a security module's rule) is taken for no holder, said in the log
  at debug level. A daemon that is not root would take every process it
  cannot see for a holder: every pad `busy`.
- Yells are told by a window: Home Assistant sends, with the pads, a
  `threshold` (dBFS), a `window` (seconds, at most 60) and `need`. A pad's
  window is its last `window` readings of one second; when `need` of them
  are above the threshold it is a yell. The daemon then draws the warning
  triangle for 6 seconds, publishes `yell` (not retained), empties every
  window and hears nothing for 30 seconds. Nothing is heard either while a
  sentence plays on `say`, so the box does not answer its own voice, nor
  during a freeze. A new `mic` empties the windows.
- A freeze (the `freeze` request) stops the running game for a while and
  lets it go on, never quitting it. Home Assistant decides it and for how
  long; from then on the box needs nobody:
  - the launcher gets a SIGSTOP, then every process under it. The launcher
    first: stopped, it starts nothing more, so a game caught while it starts
    waits there, its emulator not yet run. The daemon looks for processes
    again until a look finds none it has not stopped;
  - `overlay.py` darkens the screen and counts the time left down, over the
    game. A box that cannot draw freezes the game all the same. When the
    compositor closes it, as when the TV goes off and on, the daemon starts
    it again with the time left, at its next look (15 seconds at most). One
    that failed, as it does when there is no screen yet, is not started
    again;
  - no game starts: a launch request answers `locked`, a game started from
    EmulationStation is quit, as under `lock`. `lock` itself is not touched;
  - the thaw is the daemon's own timer, on a clock nobody sets, so it comes
    with Home Assistant or the broker away, whatever happens to the time of
    day: a SIGCONT to all it stopped, the overlay cleared, `frozen`
    published. A `thaw` request brings it forward. It waits its turn on the
    daemon's loop: a message the broker does not answer can delay it by
    about ten seconds;
  - a game quit meanwhile (`stop`, a shutdown) is continued first, so that
    it saves and leaves. One killed on the box itself is not ("Kill it!" in
    the control center, EmulationStation's `/emukill`): that finds the
    emulator stopped, and kills it without a clean exit. When a game ends
    during a freeze the countdown and the refusals go on to the freeze's
    end;
  - a freeze with no game running is the countdown and the refusals alone.
- A game is never left stopped by a daemon that is gone. Before it stops a
  process the daemon writes its pid to the freeze's guard, a small shell of
  its own session that waits on a pipe from the daemon and sends a SIGCONT
  to every pid it was told when the pipe closes. A daemon told to leave
  thaws by itself; one killed outright, or out of memory, closes the pipe by
  ending. Without the guard there is no freeze (`failed`). Nothing about a
  freeze is kept over a restart of the daemon: the game then goes on, and
  the session it adopts starts without frozen intervals.
- The triangle and a freeze's countdown are drawn by `overlay.py`, started
  when there is something to draw and ended when its time is over (the next
  one starts it again): a client of the Wayland compositor over its socket
  (standard library only, no `libwayland`), a `wlr-layer-shell` surface on
  the overlay layer, so over fullscreen games, with an empty input region:
  it takes no key, pad or pointer event. The daemon writes a command a line
  on its standard input, which never blocks it: `warn <seconds>` (the
  triangle), `freeze <seconds>` (a dark veil, the triangle and the minutes
  and seconds left, in place of a triangle; a `warn` meanwhile is ignored)
  and `clear`, which ends it, as closing its input does. The countdown is on
  the overlay's own monotonic clock, in two buffers, made again when the
  compositor gives the surface another size: each second it draws
  the digits on one the compositor has released, and says that only their
  rectangle changed. The overlay waits on the compositor only in its
  `select`, with its standard input: its socket never blocks, to connect or
  to send. A compositor that does not show the picture within the command's
  seconds, or whose queue of connections is full, ends the overlay with a
  line in the log, and no more.
- A launch quits the running game first, then asks EmulationStation to launch
  the new one, as if it were picked in its menus: the hook, the lock and the
  limits see an ordinary launch.
- Pause sends the emulator's pause hotkey through Batocera's `hotkeygen`,
  offered when the emulator has one.
- Shut down does what EmulationStation's SHUTDOWN SYSTEM does: that one
  quits, saving the gamelists, touches `/tmp/shutdown.please` (with it,
  `emulationstation-standalone` does not start it again) and runs
  `shutdown -P -h now`. Its web API has no call for that, so the daemon
  quits the running game as `stop` does, waits for EmulationStation to be
  idle, touches the flag, asks `/quit`, and runs `shutdown -P -h now` once
  EmulationStation has left (60 seconds at most). Stopping EmulationStation
  with a SIGTERM, as `poweroff` and its init script do, saves nothing.
- Power on is Wake-on-LAN, sent by Home Assistant itself (UDP port 9, six
  `FF` bytes then the MAC address sixteen times) to the box's subnet's
  broadcast address: Home Assistant may have several networks, and
  `255.255.255.255` leaves from the default route's. The daemon reports
  the MAC and broadcast addresses of its default route's interface, and
  its Wake-on-LAN setting, which it changes only with `wake_on_lan=on` in
  `ha-batocera.conf`: then, when Wake-on-LAN is off but the card can wake
  on the magic packet, it turns it on (`ethtool -s <interface> wol g`),
  once each time it starts. Without it, a card set not to wake stays so,
  and Power on cannot wake the box. Home Assistant keeps the last report
  for when the box is off; the integration's options can override both
  addresses, under Advanced.

## The installer

The installer asks for a device name (used in the topics, default: the
hostname in lower case), the broker host and port, and the MQTT user and
password. It then:

- installs the daemon in `/userdata/system/ha-batocera/`;
- installs the service as `/userdata/system/services/ha_batocera`, enables and
  starts it (it also shows up under System settings, Services, in
  EmulationStation);
- installs the hook as `/userdata/system/scripts/ha_batocera`.

Running it again upgrades the code and keeps the settings. For unattended
installs, settings can be passed in the environment, and then replace the ones
on the box: `DEVICE`, and `MQTT_HOST`, `MQTT_PORT`, `MQTT_USER`,
`MQTT_PASSWORD`. When `MQTT_HOST` is set, nothing is asked about the broker:
without `MQTT_USER` it is reached without authentication.

Files on the box:

| File | Contents |
|------|----------|
| `/userdata/system/ha-batocera/VERSION` | the installed version |
| `/userdata/system/ha-batocera/ha-batocera.conf` | `device=` and, optionally, `topic_prefix=` (default `batocera`), `screen_every=` and `wake_on_lan=` (`on` or `off`, default `off`) |
| `/userdata/system/ha-batocera/mosquitto_pub`, `mosquitto_sub` | broker options, one per line: `-h mqtt.example.lan`, `-p 1883`, `-u user`, `-P password`; TLS options such as `--cafile` work too |
| `/userdata/system/logs/ha-batocera.log` | the daemon's log |
| `/userdata/system/logs/ha-batocera-mic.log` | a line a second per listening pad: `<pad> <level> <peak> <frames> <lost>` (dBFS), to set the threshold by; two files of 5 MB at most (`.1` the older); made at the first line, so a box whose pads never listened has none |
| `/userdata/system/ha-batocera/mic.py`, `overlay.py` | the pads' microphone reader, and the warning triangle and a freeze's countdown, started by the daemon |
| `/var/run/ha-batocera.mute` | while the microphone is on: the value `ignore_mic_mute_button` had before; gone once it is off |

After changing any of them: `batocera-services stop ha_batocera; batocera-services start ha_batocera`.

The installer also points out, without changing them:

- **The wiki's `mqtt_events` script**, which publishes raw events under the
  same `batocera/<host>/` prefix: it prints the commands to remove it and
  clear the retained messages it left.
- **EmulationStation's web API** open to the network (`PublicWebAccess`): it
  prints how to restrict it to the box.
- **`es_web_notifier`**, which listens on port 8080 for the whole network
  without authentication: it prints how to turn it off, if nothing else of
  yours uses it.

### Installed from Home Assistant

Home Assistant connects to the box over SSH as root, with the password:

- it trusts the box's SSH host key from this first connection on (Batocera
  keeps its host keys in `/userdata/system/ssh`, so they survive upgrades);
- it generates an ed25519 key pair of its own and adds the public key to
  `/userdata/system/.ssh/authorized_keys`, root's, with the comment
  `ha-batocera`, replacing the key of any earlier pairing;
- it copies the daemon to the box and runs the installer with the broker
  settings below, the MQTT password on the installer's standard input, never
  on a command line;
- with its own key, it checks the daemon's version, and that the box connects
  to the broker with the files the daemon reads: `mosquitto_pub`, run as the
  daemon runs it, publishes an empty message, not retained, on
  `batocera/<device>/check`.

The broker settings are the ones typed under Advanced, as given. Without them,
Home Assistant looks, from the box, over the same SSH connection and before
anything on the box changes:

- **Where.** In this order, all on the port of Home Assistant's MQTT entry
  (default 1883): the host of that entry, unless it only means something
  inside Home Assistant (`core-mosquitto`, `localhost`, a loopback address);
  Home Assistant's address as the box sees it, the first field of
  `$SSH_CLIENT` (not the local address of Home Assistant's socket, which
  behind Docker's NAT is the container's); `homeassistant.local`. The first
  one the box connects to wins, with an MQTT CONNECT by `mosquitto_pub`, its
  options in a mode-600 file of a private temporary directory, written from
  standard input. A broker Home Assistant reaches over TLS is not looked for.
- **Who.** When Home Assistant runs the Mosquitto add-on (Supervisor) and
  its MQTT entry uses it, Home Assistant adds the login `batocera-<device>`,
  with a random password, to the add-on's `logins` option, through the MQTT
  integration's own add-on manager, leaving the other options as they are.
  It then restarts the add-on and waits until its own MQTT client is
  connected to it again. Removing the entry removes the login, and restarts
  the add-on if it runs. No Home Assistant user is created. With any other
  broker, nothing is created: the box gets a broker only if it needs no
  account.

The errors name the broker tried: `mqtt_refused` (connection refused, or host
not found), `mqtt_timeout`, `mqtt_auth` (user name or password), `mqtt_tls`.
When the check after installing fails, the daemon stays installed with those
settings: installing again overwrites them.

The root password is used for that connection only and is not stored. Home
Assistant keeps the private key, the host key and the name of its add-on
login, if any, in its config entry.

Each time the box comes online, as soon as no game is running, Home Assistant
compares the daemon version on the box with the one it ships. If they differ,
it installs its own and restarts the service, keeping the settings on the
box. A game in progress is never interrupted: restarting the daemon would lose
that session. A failed update is tried again the next time the box comes
online, or when the integration is reloaded.

## MQTT topics

All under `batocera/<device>/` (the prefix is set by `topic_prefix` and
`device` in `ha-batocera.conf`). QoS 1.

| Topic | Retained | Published by | Payload |
|-------|----------|--------------|---------|
| `availability` | yes | box (will) | `online` / `offline` |
| `state` | yes | box | `playing` / `idle` / `off` |
| `game` | yes | box | game name, empty when idle |
| `system` | yes | box | system short name (e.g. `megadrive`), empty when idle |
| `emulator` | yes | box | emulator, or `emulator/core` (e.g. `libretro/genesisplusgx`), empty when idle |
| `started_at` | yes | box | ISO 8601 UTC timestamp of the game start, empty when idle |
| `cover` | yes | box | raw JPEG bytes (at most 512 px a side, 500 KB), empty when there is none |
| `screen` | yes | box | raw JPEG bytes, 640 px wide (at most 500 KB): what the TV shows; empty when there is no screenshot or the box shut down |
| `last_session` | yes | box | JSON: `game`, `game_id` (its id in the catalog; daemons before 0.10 leave it out), `system`, `emulator`, `started_at`, `ended_at`, `seconds` (from start to end, frozen or not), `frozen` (its frozen intervals, a list of `["<start>", "<end>"]` in ISO 8601 UTC, `[]` when none; daemons before 0.16.0 leave it out) |
| `version` | yes | box | the daemon's version |
| `game_id` | yes | box | the running game's id in the catalog, empty when idle |
| `pausable` | yes | box | `ON` / `OFF`: whether the running emulator has a pause hotkey; empty when idle or not known |
| `paused` | yes | box | `ON` / `OFF`, as far as the daemon knows; empty when idle |
| `frozen` | yes | box | empty when there is no freeze and the running session has had none; else JSON: `until` (ISO 8601 UTC; `null` when no freeze runs) and `session`, the running session's frozen intervals as in `last_session`, oldest first, the one of a freeze that runs ending at `until`; `[]` with no game. Daemons before 0.16.0 do not publish it |
| `public_web_access` | yes | box | `ON` / `OFF`: whether EmulationStation's web API is open to the network |
| `network` | yes | box | JSON: how to wake the box, see below |
| `catalog/index` | yes | box | JSON: the systems in the catalog, see below |
| `catalog/system/<name>` | yes | box | gzip-compressed JSON: the games of one system, see below |
| `catalog/logo/<name>` | yes | box | raw SVG, PNG or JPEG bytes (at most 256 KB): the system's logo from the theme; empty when there is none |
| `live` | no | box | raw JPEG bytes, 1280 px wide: what the TV shows, while someone watches |
| `cmd` | no | Home Assistant | `stop` |
| `lock` | yes | Home Assistant | `ON` / `OFF` |
| `req` | no | Home Assistant | JSON: a request, see below |
| `watch` | no | Home Assistant | `live`: someone watches, send live frames for 60 seconds; `off`: nobody does |
| `say` | no | Home Assistant | JSON `{"audio": "<base64 of an MP3>"}`, at most 512 KB of audio: played once on the box's audio output |
| `resp/<id>` | no | box | JSON: the answer to request `<id>` |
| `mic` | yes | Home Assistant | empty: off; else JSON `{"pads": ["0c:27:56:26:bd:cb"], "threshold": -25, "need": 8, "window": 12}`: the pads' Bluetooth addresses (lower case), the level in dBFS (-100 to 0), seconds of the window (1 to 60) and how many of them above the level make a yell (1 to `window`); anything else is dropped with a warning and counts as off |
| `mic_state` | yes | box | JSON: `driver` (`ok` / `stock`), `opus` (whether `libopus` loads), `pads`: a list of `id`, `name`, `battery` (percent, or `null`), `state`; daemons before 0.15.0 do not publish it |
| `yell` | no | box | JSON: `at` (ISO 8601 UTC), `pad`, `levels` (the window's readings in dBFS, `null` for silence), `threshold` |

Home Assistant mirrors `mic` as it does `lock`: it publishes it, retained,
from the Microphone switch, the threshold and the pads of its options.

An empty retained message clears the topic. When a game ends, `last_session`
is published before `state` turns `idle`.

The `state` of a pad in `mic_state`: `listening` (its reader runs), `muted`
(its reader runs, the pad's mute button is on), `off`
(connected, not named, or the driver is `stock`), `absent` (named or read, not
connected), `busy` (another process holds its node), `failed` (its reader
ended by itself, or could not be started, less than 30 seconds ago, or
`libopus` does not load). It is
published when it changes; when the daemon leaves, every pad is `off`.

`network` is the interface of the IPv4 default route, from `ip -j`, and
its Wake-on-LAN setting, from `ethtool`, checked when the daemon starts
(every 30 seconds until there is a default route) and every 30 minutes,
and published when it changes:

```json
{"interface": "eth0", "mac": "38:05:25:0a:0b:0c", "broadcast": "192.168.1.255",
 "wake_on": "g", "supports_wake_on": "pumbg"}
```

`wake_on` and `supports_wake_on` are `ethtool`'s letters, `g` being the
magic packet; a field it cannot tell is empty. Home Assistant shows them as
the diagnostic Wake-on-LAN binary sensor.

If your broker uses ACLs, the box needs to publish to `batocera/<device>/#`
and to subscribe to its `cmd`, `lock`, `req`, `watch`, `say`, `mic`,
`availability` and `catalog/index` topics; Home Assistant needs to read
`batocera/<device>/#` and to publish `cmd`, `lock`, `req`, `watch`, `say` and
`mic`.

### The catalog

The daemon reads the games from EmulationStation's web API, on the box's
loopback address only, and publishes them. Only game systems are listed (no
collections), only the visible ones, and no hidden games; when
EmulationStation is in Kid mode, only the games marked as kid games.

`catalog/index` lists the systems that have games:

```json
[{"name": "megadrive", "fullname": "Sega Mega Drive", "manufacturer": "Sega",
  "year": 1988, "count": 2, "hash": "3f2a9c0e1b7d",
  "folders": {"Platform": "5c0a9e3b71d2"}}]
```

`hash` changes when the system's games do: a system is published again only
then. `folders`, left out when empty, gives the id of the picture of each
folder that has one, among the folders the rows name and those above them.
EmulationStation's web API lists games only, so the daemon reads the
`<folder>` entries of the `gamelist.xml` in the system's ROM folder: the
`thumbnail`, else the `image`, as for a game's cover. The id is the first 12
hex digits of the MD5 of the picture's path, size and time of change: a
picture made anew has another, the index is published again and the games
are not. The file's path stays on the box. Daemons before 0.14.0 leave `folders`
out, and their folders show no picture.

`catalog/system/<name>` holds, gzip-compressed, one row per game:

```json
[["9b1c4e0d2a37", "Sonic the Hedgehog", 1991, "Platform", "1", 3, 12, "20261102T183000", "Platform", 0.75, 4321],
 ["0d5e7a9b3c21", "Streets of Rage", 1991, "Beat'em up", "1-2", 0, 0, "", "", null, 0]]
```

That is: id, name, year (or `null`), genre, players, flags, play count, last
played (EmulationStation's local time, or empty), folder, rating, time
played (EmulationStation's `gametime`: seconds played in all, 0 when never
or not a number). Flags: 1 =
favourite, 2 = has a cover. The folder is where EmulationStation lists the
game, under its system's ROM folder (`Fighter` for
`/userdata/roms/mame/Fighter/kinst.zip`, `a/b` when nested), empty at the
top, as its folder view has it: the system's own `FolderViewMode` from
`es_settings.cfg`, unless unset or `auto`, else the global one, `never`
when unset (`windows_installers` always shows its folders). With `always`
it is the ROM's folder; with `never`, every game is at the top; with
`having multiple games`, a folder holding a single game, its sub-folders
included, lists that game in its place (hidden games aside, kid games or
not). A changed folder view shows at the next reading of the catalog. The
rating is
EmulationStation's, from 0 to 1, or `null` when the game is unrated (`0`) or
the rating is not a number; rows of daemons before 0.7 stop at the folder,
and their games count as unrated; rows of daemons before 0.10 stop at the
rating, and their time played is not known. The id is the first 12 hex digits of the
MD5 of the ROM's path: `game_id` uses the same, so the running game can be
found in the catalog.

The page's genre, decade and rating filters get a system's genre, year and
rating by game id from Home Assistant, through the `batocera/games`
websocket command (`entry_id`, `system`): the media browser does not carry
them. While a filter is set, a system or one of its folders is listed with
everything under it as one list of games, no folder tiles, through the media
browser id `all:<system>` or `all:<system>:<folder>`, which the tree never
links to; favourites and recently played are flat already.

The home has the same filters, over every game. Without `system`,
`batocera/games` answers for every game of every system: the page asks for
it when a filter is first used at the home, not on every visit, and again
for a new catalog only while a filter is set there. While one is set, the
home lists the media browser id `all`, every game of every system by name,
instead of the system tiles; the page keeps that list for its catalog. The
home's filters and a system's are separate: each resets when it is left.

The media browser's root lists favourites, recently played, then the
systems by the name shown, case aside.

The catalog is published when the daemon starts (and again until
EmulationStation answers), after each game (that system only), every 30
minutes while no game runs, and on request. Systems that disappear are
cleared. Covers for it are sent on request, downscaled to 256 pixels at the
lowest CPU priority, and kept by Home Assistant for a week. So are the
folders' pictures: the media browser gives a folder with one a thumbnail,
and Home Assistant keeps it by the picture's id, which is also in the
thumbnail's URL (`media_image_id`), as a system's logo is. A picture the box
made anew is therefore asked of the box again, by Home Assistant and by the
page, at the next reading of the catalog.

The page's launch dialog says what the game is. `batocera/games` with
`game` (a game id) answers for that game only; each game's facts there are
`genre`, `year` and `rating`, plus `players`, `playcount` and `lastplayed`
when there are (most games were never played). The rest is not in the
catalog, a description per game being too much for it: the dialog asks
`batocera/info` (`entry_id`, `game`), and Home Assistant asks the box (the
`info` request below) and answers `desc`, `developer`, `publisher`,
`gametime` (seconds played in all, as EmulationStation counts them) and
`size` (the bytes the game takes on the box), each left out when there is
none. Home Assistant keeps the answer for a week, like a cover, in memory
and next to the covers on disk, but only while the game's last played in
the catalog stays the same: a game played since is asked again, for its new
total. An answer kept before the box measured sizes (no `format` 2 in the
kept JSON) is asked again once, and serves until the box answers. When the
box cannot say (offline, busy, or a daemon before 0.8, which answers
`bad_request`), `batocera/info` answers `{}`, nothing is kept, and the
dialog shows the catalog's facts alone. The dialog shows the size with the
year, genre, players and rating, in SI units: `850 MB`, `2.3 GB`, `25 GB`.

The page's search finds games by name and, apart, by description. The
media player's search (`media_player/search_media`) answers `result`, the
games whose name holds the query, as any media search, and
`in_description`, the games whose description holds it and whose name does
not, each by name and at most 200; the page lists the second under an IN
THE DESCRIPTION heading. The descriptions never leave the box: the daemon
keeps them in memory with the catalog, folded as a search compares text (no
case, no accents, every run of blanks as one space), and Home Assistant
asks it through the `search` request below, for a query of 3 to 100
characters, of the system the search starts from or of all. When the box
cannot answer (offline, a daemon without the request, which answers
`bad_request`, or no answer within 3 seconds), `in_description` is empty and
the name matches go out alone.

### Requests

Home Assistant sends requests on `req`, as JSON with an `id` of 8 to 32
lower-case hex digits and an `op`; the box answers on `resp/<id>`. Requests
bigger than 4 KB, or without a valid id, are dropped.

| `op` | Other fields | Answer when it works |
|------|--------------|----------------------|
| `cover` | `system`, `game` (an id from the catalog); or `system`, `folder` (a folder the index gives a picture for) | `jpeg`: the game's cover, or the folder's picture, base64, at most 256 px a side. `no_cover` for a folder without a picture, or not in the catalog |
| `freeze` | `seconds`: a whole number, 1 to 3600 | `until`: when it ends (ISO 8601 UTC); `game`: whether a game was stopped (see How it works). `frozen` while another freeze runs: that one goes on as it was. `failed` when its guard could not be started: nothing stays stopped |
| `info` | `system`, `game` | `desc`, `developer`, `publisher` (text; the description cut at 2 KB, the others at 256 bytes) and `gametime` (seconds played in all), from EmulationStation's `/systems/<system>/games/<id>`, one game at a time; and `size`, the bytes the game takes, measured then: a file's size; an `.m3u` with every disc it lists (and the tracks of a `.cue` among them), a `.cue` with every `FILE` it names, each relative to the list's folder; a folder, every file under it, symlinks not followed. Each file counted once; one missing or unreadable is left out. A folder of more than 50000 files and folders is not measured, and at most 64 KB of a list is read. Each field left out when empty |
| `launch` | `system`, `game` | nothing more, once EmulationStation was asked to launch it |
| `pause` | `paused`: `true` or `false` | `paused`: what the daemon believes now. `frozen` during a freeze: the game would take the hotkey at the thaw |
| `refresh` | none | nothing more; the catalog is read again |
| `shutdown` | none | nothing more, once EmulationStation was asked to quit; the box then powers off (see How it works). `busy` when EmulationStation is not idle 10 seconds after the game, `es_unreachable` when it does not answer: the box stays on. Without EmulationStation running, the box powers off at once |
| `search` | `query` (text), optionally `system` | `games`: the ids of the games (of that system, or of all) whose description holds the query and whose name does not, by name, at most 200; none for a query under 3 characters. Accents, case and line breaks aside; from the descriptions the daemon keeps with the catalog, EmulationStation is not asked |
| `thaw` | none | nothing more: the freeze is over, or there was none |

Answers are `{"id": ..., "ok": true, ...}` or `{"id": ..., "ok": false,
"error": ...}`, where the error is one of `bad_request`, `unknown_game`,
`no_cover`, `locked`, `busy`, `not_playing`, `not_pausable`,
`es_unreachable`, `shutting_down`, `frozen` or `failed`.

`cover`, `info` and `search` only read what the daemon keeps, and are
answered side by side, each on a thread of its own (see How it works):
Home Assistant asks for 4 covers at a time, and the box works on the 4 at
once. The others are answered by the loop, one after the other.

The box launches only games from its own catalog: a request names a game by
its id, never by a path, and a folder by its name in the catalog, whose
picture is the file the catalog read. It refuses to launch while the lock
is on or a freeze runs. A launch first quits the running game, as `stop`
does, and waits for EmulationStation to be idle again.

Pause sends the emulator its pause hotkey through Batocera's `hotkeygen`.
The hotkey toggles, and the emulator says nothing back: `paused` is the
daemon's belief, not a measurement.

While the box shuts down, a launch, a freeze or another shutdown answers
`shutting_down`, a launch waiting for EmulationStation is answered so, and
a game that starts anyway is quit. A daemon from before shutdowns answers
`bad_request`, and Home Assistant says it must be updated. One before
0.16.0 answers it to `freeze` and `thaw`.

## The yell guard in Home Assistant

Home Assistant decides, the box obeys. It counts the yells of today and, with
`select.<box>_yell_guard` on `on` and no other lock, takes the ladder's
step: a sentence (`say`), or the `freeze` request, the sentence following its
answer. A freeze
refused or not answered is a line in the log, and the yell stays counted.

Of a freeze Home Assistant believes only the box's `frozen` topic. While its
`until` is to come the box is locked with reason `yell`, unless another
reason applies: then that one shows, and acts as ever. For `yell` alone
nothing goes out on `lock` or `cmd`: the box refuses launches and thaws by
its own timer, and a retained lock could outlast the freeze. `until` turning
empty with no other lock is the thaw that is said. The broker keeps the
`until` of a box that is gone (a power cut): while `availability` says so no
freeze is believed, and a box that is back says `frozen` again.

A session's frozen intervals (`frozen.session`, then `last_session.frozen`)
are not play: the daily limit, the play block and the statistics count
without them. In the session log they are a seventh column, only for sessions
that have one. The running session's intervals are also kept in the store,
for after a restart: the retained topics come in no order, and a game told
before its freezes would fill a limit.

## Play statistics

The page's high scores come from Home Assistant, through the
`batocera/stats` websocket command (`entry_id`).

Today, this month (the calendar month, in Home Assistant's time zone) and
the last 30 days come from the sessions Home Assistant keeps, in its own
store (`batocera.<entry_id>.sessions`, removed with the box): each
`last_session` the box sends, by start and end, system, game id and name,
and the game the box was playing when it went away (a power cut, the
network), ended then and marked cut; with each, when it was frozen, which no
figure counts as played. Sessions never overlap on a box: one
that overlaps a kept session replaces it, so a `last_session` seen again
is kept once, and the full session replaces its cut. Sessions are kept for
400 days. The log starts with the version that keeps it: there is nothing
before. All time comes from EmulationStation's own counts in the catalog
(time played and play count), which hold the history from before
ha-batocera; it is not live, EmulationStation counts a game when it ends.

```json
{"date": "2026-11-20", "log_since": "2026-11-02",
 "names": {"snes": "Super Nintendo", "switch": "Nintendo Switch"},
 "days": [{"date": "2026-10-22", "seconds": {"snes": 2040}}, "..."],
 "today": {"seconds": 5700,
           "games": [{"id": "9b1c4e0d2a37", "name": "Super Mario Bros. Wonder", "system": "switch",
                      "seconds": 5700, "count": 1, "playing": true}],
           "systems": [{"system": "switch", "seconds": 5700, "games": 1,
                        "top": "Super Mario Bros. Wonder"}]},
 "month": {"...": "as today"},
 "all": {"seconds": 1324800, "played": 312, "owned": 11579,
         "games": [{"id": "5f4e3d2c1b0a", "name": "Street Fighter II' Turbo", "system": "snes",
                    "seconds": 220800, "count": 212}],
         "systems": [{"system": "snes", "seconds": 655200, "games": 64, "owned": 812,
                      "top": "Street Fighter II' Turbo"}]}}
```

- `date` is Home Assistant's local date; `log_since` the local date of the
  oldest session kept or of the running game, `null` when there is neither.
- `names`: the full name, from the catalog index, of every system named in
  the answer; the short name for a system the catalog does not list.
- `days`: the last 30 local days, oldest first, seconds per system;
  sessions are split at local midnight.
- `today` and `month` include the running game up to now, marked
  `playing`, while the box is online. `games` are ranked by seconds, then
  by name: 10 for today, 30 for the month; `id` is `null` for sessions of
  daemons before 0.10, which do not send it; `count` is how many sessions
  of the game touch the range. `systems` lists every system with time in
  the range, with how many games were played and the one played most.
- `all` is `null` while the catalog does not say the time played (a daemon
  before 0.10). Otherwise: the time played over the catalog, how many games
  have a play count (`played`) of how many (`owned`), the 30 games played
  longest with their play count, and per system with time played: the time,
  games played, games owned and the one played longest.
- All seconds are whole.

## Development

Daemon tests, standard library only, need `ffmpeg` and `ffprobe` for the cover
tests (they are skipped otherwise):

```sh
python3 -m unittest discover -s tests/daemon -v
```

Integration tests, with
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)
(last run with 0.13.375, that is Home Assistant 2026.10.4) and the
integration's requirement from `manifest.json`, in a throwaway container. SSH
is faked: they never connect anywhere.

```sh
docker run --rm -v "$PWD":/src:ro python:3.14-slim sh -c '
  pip install -q pytest-homeassistant-custom-component asyncssh==2.24.0 "habluetooth<10" &&
  cp -r /src /repo && cd /repo && python -m pytest -p no:cacheprovider'
```

The page's card, in [jsdom](https://github.com/jsdom/jsdom), also in a
throwaway container:

```sh
docker run --rm -v "$PWD":/src:ro node:22-slim sh -c '
  cp -r /src /repo && cd /repo/tests/card && npm install --silent && npm test'
```

`custom_components/batocera/daemon/VERSION` must equal the `version` in
`manifest.json`, and `get.sh` and the README must fetch the matching `v` tag
(a daemon test checks all three): Home Assistant reinstalls the daemon on
boxes that report another version, so bump them together for every release,
and tag it.
