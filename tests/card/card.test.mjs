// The card in jsdom, against a box faked through its entities and the
// websocket answers Home Assistant would give. jsdom has no layout: how the
// page looks is not checked here.
import { JSDOM } from "jsdom";
import fs from "node:fs";
import assert from "node:assert/strict";

const here = (path) => new URL(path, import.meta.url);
const source = fs.readFileSync(here("../../custom_components/batocera/www/batocera-card.js"), "utf8");
let failures = 0;
const tests = [];
const test = (name, fn) => tests.push([name, fn]);

const ENTITIES = {
  player: "media_player.arcade", locked: "binary_sensor.arcade_locked",
  playtime: "sensor.arcade_playtime_today", started: "sensor.arcade_session_start",
  limit: "number.arcade_daily_limit", manual: "switch.arcade_manual_lock",
  screen: "image.arcade_screen", shutdown: "button.arcade_shut_down", power_on: "button.arcade_power_on",
  new_block: "button.arcade_new_play_block", reset_playtime: "button.arcade_reset_playtime_today",
  start_break: "button.arcade_start_break", end_freeze: "button.arcade_end_freeze",
};
const s = (state, attributes = {}) => ({ state, attributes, last_changed: new Date().toISOString() });

const idleStates = (over = {}) => ({
  "media_player.arcade": s("idle", { supported_features: 512 | 4096 | 131072, catalog: "c1" }),
  "binary_sensor.arcade_locked": s("off", { reason: null }),
  "sensor.arcade_session_start": s("unknown"),
  "sensor.arcade_playtime_today": s("12"),
  ...over,
});
const playingStates = (attrs = {}, over = {}) => idleStates({
  "media_player.arcade": s("playing", {
    supported_features: 1 | 2 | 4096 | 512 | 16384 | 131072, media_title: "Sonic the Hedgehog",
    source: "megadrive", media_content_id: "game:megadrive:9b1c4e0d2a37",
    entity_picture: "/api/media_player_proxy/media_player.arcade?token=t&cache=1",
    pausable: true, minutes_left: 42, catalog: "c1", ...attrs,
  }),
  "sensor.arcade_session_start": s(new Date(Date.now() - 125000).toISOString()),
  ...over,
});

// The media browser as Home Assistant answers it for this box.
const thumb = (id) => `/api/media_player_proxy/media_player.arcade/browse_media/game/${id}?token=t1`;
const game = (system, id, title, cover = true) => ({
  media_class: "game", media_content_id: `game:${system}:${id}`, media_content_type: "game",
  title, can_play: true, can_expand: false, thumbnail: cover ? thumb(`game:${system}:${id}`) : null,
});
const folder = (id, title, children) => ({
  media_class: "directory", media_content_id: id, media_content_type: "directory", title,
  can_play: false, can_expand: true, children, thumbnail: null,
});
const SONIC = game("megadrive", "9b1c4e0d2a37", "Sonic the Hedgehog");
const SOR = game("megadrive", "0d5e7a9b3c21", "Streets of Rage");
const BARE = game("megadrive", "1a2b3c4d5e6f", "Bare", false);
const POKEMON = game("megadrive", "2b3c4d5e6f70", "Pokémon Crystal");
const MARIO = game("snes", "5f4e3d2c1b0a", "Super Mario World");
const FOLDERS = {
  "": folder("", "Arcade", [
    folder("fav", "Favourites"), folder("recent", "Recently played"),
    folder("system:megadrive", "Sega Mega Drive"), folder("system:snes", "Super Nintendo"),
  ]),
  "system:megadrive": folder("system:megadrive", "Sega Mega Drive", [BARE, POKEMON, SONIC, SOR]),
  "fav:megadrive": folder("fav:megadrive", "Favourites · Sega Mega Drive", [SONIC]),
  "recent:megadrive": folder("recent:megadrive", "Recently played · Sega Mega Drive", [SOR, SONIC]),
  "system:snes": folder("system:snes", "Super Nintendo", [MARIO]),
  fav: folder("fav", "Favourites", [SONIC]),
  recent: folder("recent", "Recently played", [MARIO, SOR, SONIC]),
  // What the filters list: a system or folder, sub-folders included.
  "all:megadrive": folder("all:megadrive", "Sega Mega Drive", [BARE, POKEMON, SONIC, SOR]),
  "all:snes": folder("all:snes", "Super Nintendo", [MARIO]),
  // What the home's filters list: every game of every system, by name.
  all: folder("all", "Arcade", [BARE, POKEMON, SONIC, SOR, MARIO]),
};
const browseMedia = (folders = FOLDERS) => (msg) =>
  folders[msg.media_content_id] ? Promise.resolve(structuredClone(folders[msg.media_content_id]))
    : Promise.reject(new Error("not found"));
// Home Assistant's media search over the same games: of the system the
// search starts from (sub-folders included), or of all.
const fold = (text) => text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
const searchMedia = (folders = FOLDERS) => (msg) => {
  const games = new Map();
  for (const f of Object.values(folders)) {
    for (const c of f.children || []) if (c.can_play) games.set(c.media_content_id, c);
  }
  const scope = msg.media_content_id ? msg.media_content_id.split(":")[1] : null;
  const query = fold(msg.search_query.trim());
  const result = [...games.values()]
    .filter((g) => (!scope || g.media_content_id.split(":")[1] === scope) && fold(g.title).includes(query))
    .sort((a, b) => fold(a.title).localeCompare(fold(b.title)));
  return Promise.resolve({ result: structuredClone(result) });
};
const SEARCH_WAIT = 300;  // past the card's debounce
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

const windows = [];
const flush = () => new Promise((r) => setTimeout(r, 0));

async function mount(states = idleStates(), { control = true, admin = false, ws = {}, folders = FOLDERS, fetch } = {}) {
  const dom = new JSDOM("<!doctype html><body></body>", { runScripts: "outside-only", url: "https://ha.example/batocera" });
  const { window } = dom;
  windows.push(window);
  window.eval(source);
  let blobs = 0;
  window.URL.createObjectURL = () => `blob:cover-${++blobs}`;
  window.URL.revokeObjectURL = () => {};
  const calls = [];
  const wsCalls = [];
  const toasts = [];  // what the frontend would show
  window.addEventListener("hass-notification", (e) => toasts.push(e.detail.message));
  const fetched = [];
  ws = { "media_player/browse_media": browseMedia(folders), "media_player/search_media": searchMedia(folders), ...ws };
  const card = window.document.createElement("batocera-card");
  card.setConfig({ name: "Arcade", entry_id: "e1", entities: ENTITIES });
  window.document.body.appendChild(card);
  let current = states;
  let answer = () => Promise.resolve();  // what the services answer
  const hass = () => ({
    states: { ...current },
    user: { is_admin: admin },
    locale: { language: "en" },
    callService: (d, sv, data) => { calls.push([d, sv, data]); return answer(); },
    callWS: (msg) => {
      wsCalls.push(msg);
      if (msg.type === "batocera/access") return Promise.resolve({ control });
      const answer = ws[msg.type];
      return answer ? answer(msg) : Promise.reject(new Error("unknown command"));
    },
    fetchWithAuth: (url) => {
      fetched.push(url);
      return fetch ? fetch(url) : Promise.resolve({ ok: !url.includes("1a2b3c"), blob: () => Promise.resolve({}) });
    },
  });
  card.hass = hass();
  await flush();
  const root = card.shadowRoot;
  const $ = (q) => root.querySelector(q);
  const $$ = (q) => [...root.querySelectorAll(q)];
  const set = async (next) => { current = next; card.hass = hass(); await flush(); };
  // jsdom objects are cross-realm: compare calls through JSON.
  const sent = () => JSON.parse(JSON.stringify(calls));
  const asked = (type) => JSON.parse(JSON.stringify(wsCalls.filter((m) => m.type === type)));
  const text = (q) => ($(q) ? $(q).textContent : undefined);
  const shown = (q) => !!$(q) && !$(q).classList.contains("hidden");
  const tiles = () => $$(".grid .tile .tn").map((n) => n.textContent);
  const open = async (title) => {
    const tile = $$(".grid .tile").find((t) => t.querySelector(".tn").textContent === title);
    assert.ok(tile, `no tile ${title} in ${tiles()}`);
    tile.click();
    await flush();
  };
  const type = async (text) => {
    $(".search").value = text;
    $(".search").dispatchEvent(new window.Event("input"));
    await flush();
  };
  // Type, then wait past the debounce for the search to be asked and answered.
  const search = async (text) => {
    await type(text);
    await wait(SEARCH_WAIT);
    await flush();
  };
  const services = (fn) => { answer = fn; };
  const select = (key) => $(`.filters [data-filter="${key}"]`);
  const options = (key) => [...select(key).querySelectorAll("option")].map((o) => o.textContent);
  const filter = async (key, value) => {
    select(key).value = value;
    select(key).dispatchEvent(new window.Event("change", { bubbles: true }));
    await flush();
  };
  // What each filter shows: the select is see-through, over a label.
  const labels = () => ["genre", "decade", "rating"].map((key) =>
    select(key).closest(".pick").querySelector("span").textContent);
  // A tap on a filter, before a choice: the home asks for its games then.
  const use = async (key) => {
    select(key).dispatchEvent(new window.FocusEvent("focusin", { bubbles: true }));
    await flush();
  };
  // The system each game tile says it is from.
  const systems = () => $$(".grid .tile .ts").map((n) => n.textContent);
  return {
    window, card, root, $, $$, calls, wsCalls, fetched, toasts, sent, asked, set, text, shown, tiles, open, type, search,
    services, select, options, filter, labels, use, systems,
  };
}

// --- the now-playing bar ------------------------------------------------

test("idle: no game, insert coin", async () => {
  const t = await mount();
  assert.equal(t.text(".title"), "NO GAME");
  assert.ok(!t.shown(".clock"));
  assert.ok(!t.shown(".ctl"));
  assert.equal(t.text(".banner .big"), "INSERT COIN");
  assert.equal(t.text(".banner .note"), "PICK A GAME");
});

test("playing: title, system, time played, time left, cover", async () => {
  const t = await mount(playingStates());
  assert.equal(t.text(".title"), "Sonic the Hedgehog");
  assert.equal(t.text(".sub"), "MEGADRIVE · 2:05");
  assert.equal(t.text(".clock .label"), "TIME LEFT");
  assert.equal(t.text(".clock .left"), "0:42");
  assert.equal(t.$(".cover img").getAttribute("src"), "/api/media_player_proxy/media_player.arcade?token=t&cache=1");
  assert.ok(!t.shown(".banner"));
  assert.ok(t.shown(".ctl"));
});

test("no limit: free play", async () => {
  const t = await mount(playingStates({ minutes_left: null }));
  assert.equal(t.text(".clock .label"), "FREE PLAY");
  assert.equal(t.text(".clock .left"), "");
});

test("the last minutes are flagged", async () => {
  const t = await mount(playingStates({ minutes_left: 4 }));
  assert.ok(t.$(".clock").classList.contains("low"));
});

test("the screen is a preview in the bar; tap opens it, escape or off closes it", async () => {
  const shot = (at) => s(at, { entity_picture: "/api/image_proxy/image.arcade_screen?token=k" });
  const t = await mount();
  assert.ok(!t.shown(".shot"));  // no screenshot yet
  assert.ok(!t.$(".screen"));  // the old full-width block is gone
  assert.ok(t.$(".bar .shot"), "the preview sits in the bar");
  await t.set(idleStates({ "image.arcade_screen": shot("2026-11-13T17:00:00+00:00") }));
  assert.ok(t.shown(".shot"));
  const src = "/api/image_proxy/image.arcade_screen?token=k&t=2026-11-13T17%3A00%3A00%2B00%3A00";
  assert.equal(t.$(".shot img").getAttribute("src"), src);
  assert.ok(!t.shown(".zoom"));
  t.$(".shot").click();
  assert.ok(t.shown(".zoom"));
  assert.equal(t.$(".zoom img").getAttribute("src"), src);
  t.$(".zoom").dispatchEvent(new t.window.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  assert.ok(!t.shown(".zoom"));
  t.$(".shot").click();
  t.$(".zoom").click();  // a tap anywhere closes it too
  assert.ok(!t.shown(".zoom"));
  await t.set(playingStates({}, { "image.arcade_screen": shot("2026-11-13T17:00:15+00:00") }));
  assert.match(t.$(".shot img").getAttribute("src"), /&t=2026-11-13T17%3A00%3A15/);
  t.$(".shot").click();
  assert.match(t.$(".zoom img").getAttribute("src"), /&t=2026-11-13T17%3A00%3A15/);
  await t.set(idleStates({
    "media_player.arcade": s("off"), "image.arcade_screen": shot("2026-11-13T17:00:30+00:00"),
  }));
  assert.ok(!t.shown(".shot"));  // the last one, from before it went off: not now
  assert.ok(!t.shown(".zoom"));  // and an open zoom closes
  await t.set(idleStates({ "image.arcade_screen": s("unknown", { entity_picture: "/x?token=k" }) }));
  assert.ok(!t.shown(".shot"));
  assert.equal(t.$(".shot img").getAttribute("src"), null);
});

test("zoomed, the screen is live: a signed stream until it closes", async () => {
  const shot = (at) => s(at, { entity_picture: "/api/image_proxy/image.arcade_screen?token=k" });
  const sign = (msg) => Promise.resolve({ path: `${msg.path}?authSig=sig` });
  const t = await mount(idleStates({ "image.arcade_screen": shot("2026-11-13T17:00:00+00:00") }),
    { ws: { "auth/sign_path": sign } });
  const still = t.$(".shot img").getAttribute("src");
  assert.deepEqual(t.asked("auth/sign_path"), []);  // nobody looks: no stream
  t.$(".shot").click();
  assert.equal(t.$(".zoom img").getAttribute("src"), still);  // until the stream is signed
  await flush();
  assert.deepEqual(t.asked("auth/sign_path"),
    [{ type: "auth/sign_path", path: "/api/batocera/e1/live", expires: 60 }]);
  assert.equal(t.$(".zoom img").getAttribute("src"), "/api/batocera/e1/live?authSig=sig");
  // A new preview does not cut the stream.
  await t.set(idleStates({ "image.arcade_screen": shot("2026-11-13T17:00:15+00:00") }));
  assert.equal(t.$(".zoom img").getAttribute("src"), "/api/batocera/e1/live?authSig=sig");
  t.$(".zoom").click();  // closed: no src, the browser drops the stream
  assert.equal(t.$(".zoom img").getAttribute("src"), null);
  t.$(".shot").click();
  await flush();
  assert.equal(t.asked("auth/sign_path").length, 2);  // signed again: it expires
  // The stream fails: back to the preview.
  t.$(".zoom img").dispatchEvent(new t.window.Event("error"));
  assert.equal(t.$(".zoom img").getAttribute("src"), t.$(".shot img").getAttribute("src"));
  t.card.remove();  // off the page: the stream goes too
  assert.equal(t.$(".zoom img").getAttribute("src"), null);
});

test("zoomed, the preview stays when the stream cannot be had", async () => {
  const shot = s("2026-11-13T17:00:00+00:00", { entity_picture: "/api/image_proxy/image.arcade_screen?token=k" });
  const t = await mount(idleStates({ "image.arcade_screen": shot }));  // sign_path refused
  t.$(".shot").click();
  await flush();
  assert.equal(t.asked("auth/sign_path").length, 1);
  assert.equal(t.$(".zoom img").getAttribute("src"), t.$(".shot img").getAttribute("src"));
  // Closed before the answer came: no stream is opened late.
  let answer;
  const late = await mount(idleStates({ "image.arcade_screen": shot }),
    { ws: { "auth/sign_path": () => new Promise((resolve) => { answer = resolve; }) } });
  late.$(".shot").click();
  late.$(".zoom").click();
  answer({ path: "/api/batocera/e1/live?authSig=late" });
  await flush();
  assert.equal(late.$(".zoom img").getAttribute("src"), null);
});

test("offline and locked banners", async () => {
  const t = await mount(idleStates({ "media_player.arcade": s("unavailable") }));
  assert.equal(t.text(".banner .big"), "OFFLINE");
  await t.set(idleStates({ "media_player.arcade": s("off") }));
  assert.equal(t.text(".banner .big"), "OFFLINE");
  await t.set(idleStates({ "binary_sensor.arcade_locked": s("on", { reason: "limit" }) }));
  assert.equal(t.text(".banner .big"), "GAME OVER — LOCKED");
  assert.equal(t.text(".banner .note"), "NO TIME LEFT TODAY");
  await t.set(idleStates({ "binary_sensor.arcade_locked": s("on", { reason: "window" }) }));
  assert.equal(t.text(".banner .note"), "OUTSIDE PLAY HOURS");
  // A break says until when, as Home Assistant's clock reads.
  const until = "2026-03-02T15:30:00-08:00";
  await t.set(idleStates({ "binary_sensor.arcade_locked": s("on", { reason: "break", until }) }));
  assert.equal(t.text(".banner .big"), "GAME OVER — LOCKED");
  assert.equal(t.text(".banner .note"), "BREAK UNTIL 15:30");
  // One started by hand with no Break length has no end.
  await t.set(idleStates({ "binary_sensor.arcade_locked": s("on", { reason: "break", until: null }) }));
  assert.equal(t.text(".banner .note"), "BREAK UNTIL END BREAK");
});

test("browse only for those who may not play", async () => {
  const t = await mount(playingStates(), { control: false });
  assert.ok(!t.shown(".ctl"));
  await t.set(idleStates());
  assert.equal(t.text(".banner .note"), "BROWSE ONLY");
  assert.deepEqual(t.asked("batocera/access"), [{ type: "batocera/access", entry_id: "e1" }]);
});

test("kill takes two taps", async () => {
  const t = await mount(playingStates());
  t.$(".kill").click();
  assert.equal(t.text(".kill"), "💣 SURE?");
  assert.deepEqual(t.sent(), []);
  t.$(".kill").click();
  assert.deepEqual(t.sent(), [["media_player", "media_stop", { entity_id: "media_player.arcade" }]]);
  assert.equal(t.text(".kill"), "✖ KILL");
});

test("pause: as far as the box knows", async () => {
  const t = await mount(playingStates());
  assert.equal(t.text(".pause"), "⏸ PAUSE");
  t.$(".pause").click();
  assert.deepEqual(t.sent().at(-1), ["media_player", "media_pause", { entity_id: "media_player.arcade" }]);
  await t.set(playingStates({ pausable: null }));
  assert.equal(t.text(".pause"), "⏸ PAUSE?");
  assert.ok(!t.$(".pause").disabled);
  await t.set(playingStates({ pausable: false }));
  assert.equal(t.text(".pause"), "NO PAUSE");
  assert.ok(t.$(".pause").disabled);
  await t.set(idleStates({ "media_player.arcade": s("paused", { ...playingStates()["media_player.arcade"].attributes }) }));
  assert.equal(t.text(".pause"), "▶ RESUME");
  assert.match(t.text(".sub"), /PAUSED/);
  t.$(".pause").click();
  assert.deepEqual(t.sent().at(-1), ["media_player", "media_play", { entity_id: "media_player.arcade" }]);
});

// Home Assistant offers one power button at a time: Shut down while the box
// is online, Power on while it is not and its MAC address is known.
const powerOn = (over = {}) => ({
  "button.arcade_shut_down": s("unknown"), "button.arcade_power_on": s("unavailable"), ...over,
});
const powerOff = (player = "off") => ({
  "media_player.arcade": s(player),
  "button.arcade_shut_down": s("unavailable"), "button.arcade_power_on": s("unknown"),
});

test("power: shut down takes two taps, power on one, each waits for the box", async () => {
  const t = await mount(idleStates(powerOn()));
  assert.ok(t.shown(".ctl"));
  assert.ok(!t.shown(".pause") && !t.shown(".kill"));  // no game
  assert.equal(t.text(".power"), "⏻ SHUT DOWN");
  t.$(".power").click();
  assert.equal(t.text(".power"), "⏻ SURE?");
  assert.ok(t.$(".power").classList.contains("sure"));
  assert.deepEqual(t.sent(), []);
  t.$(".power").click();
  assert.deepEqual(t.sent(), [["button", "press", { entity_id: "button.arcade_shut_down" }]]);
  assert.equal(t.text(".power"), "⏻ BYE…");
  assert.ok(t.$(".power").disabled);
  t.$(".power").click();
  assert.equal(t.sent().length, 1);

  await t.set(idleStates(powerOff()));  // gone: the other button
  assert.equal(t.text(".power"), "⏻ POWER ON");
  assert.ok(!t.$(".power").disabled);
  t.$(".power").click();
  assert.deepEqual(t.sent().at(-1), ["button", "press", { entity_id: "button.arcade_power_on" }]);
  assert.equal(t.text(".power"), "⏻ WAKING…");
  assert.ok(t.$(".power").disabled);
  await t.set(idleStates(powerOff("unavailable")));  // still waiting
  assert.equal(t.text(".power"), "⏻ WAKING…");
  await t.set(idleStates(powerOn()));  // back
  assert.equal(t.text(".power"), "⏻ SHUT DOWN");
  assert.ok(!t.$(".power").disabled);
});

test("power: next to pause and kill; nothing to press without a button for it", async () => {
  const t = await mount(playingStates({}, powerOn()));
  assert.ok(t.shown(".pause") && t.shown(".kill") && t.shown(".power"));
  await t.set(idleStates({ ...powerOff(), "button.arcade_power_on": s("unavailable") }));
  assert.ok(!t.shown(".ctl"));  // off, and no MAC address known: no way to wake it
  await t.set(idleStates({ ...powerOn(), "button.arcade_shut_down": s("unavailable") }));
  assert.ok(!t.shown(".ctl"));
  const kid = await mount(idleStates(powerOn()), { control: false });
  assert.ok(!kid.shown(".ctl"));
  await kid.set(idleStates(powerOff()));
  assert.ok(!kid.shown(".ctl"));
});

test("power: a refused press gives the button back", async () => {
  const t = await mount(idleStates(powerOff()));
  t.services(() => Promise.reject(new Error("no")));
  t.$(".power").click();
  assert.equal(t.text(".power"), "⏻ WAKING…");
  await flush();
  assert.equal(t.text(".power"), "⏻ POWER ON");
  assert.ok(!t.$(".power").disabled);
});

const lockedFor = (reason, until = null) => ({ "binary_sensor.arcade_locked": s("on", { reason, until }) });
const MORE = {
  "button.arcade_new_play_block": s("unknown"),
  "button.arcade_reset_playtime_today": s("unknown"),
  "button.arcade_start_break": s("unknown"),
};
// Which of the three an admin sees.
const more = (t) => [".block", ".today", ".break"].filter((q) => t.shown(q));

test("more play or a break: the button that changes the lock, for admins only", async () => {
  const t = await mount(idleStates(MORE), { admin: true });
  assert.deepEqual(more(t), [".break"]);  // unlocked
  assert.ok(t.shown(".ctl") && !t.shown(".pause") && !t.shown(".kill"));
  assert.equal(t.text(".break"), "☕ START BREAK");
  await t.set(idleStates({ ...MORE, ...lockedFor("break", "2026-03-02T15:30:00+01:00") }));
  assert.deepEqual(more(t), [".block"]);
  assert.equal(t.text(".block"), "▶ END BREAK");
  await t.set(idleStates({ ...MORE, ...lockedFor("limit") }));
  assert.deepEqual(more(t), [".today"]);
  assert.equal(t.text(".today"), "↻ RESET TODAY");
  for (const reason of ["manual", "window"]) {  // neither would lift these
    await t.set(idleStates({ ...MORE, ...lockedFor(reason) }));
    assert.deepEqual(more(t), []);
    assert.ok(!t.shown(".ctl"));
  }
  await t.set(playingStates({}, MORE));  // next to pause and kill
  assert.ok(t.shown(".pause") && t.shown(".kill"));
  assert.deepEqual(more(t), [".break"]);
  // An unavailable button is not offered.
  await t.set(idleStates({ ...MORE, "button.arcade_start_break": s("unavailable") }));
  assert.deepEqual(more(t), []);
  await t.set(idleStates({ ...MORE, ...lockedFor("limit"), "button.arcade_reset_playtime_today": s("unavailable") }));
  assert.deepEqual(more(t), []);
  // Not known whether locked: no break offered.
  await t.set(idleStates({ ...MORE, "binary_sensor.arcade_locked": s("unavailable") }));
  assert.deepEqual(more(t), []);
  const player = await mount(idleStates(MORE));  // may play, sets no limits
  assert.ok(!player.shown(".ctl"));
  assert.deepEqual(more(player), []);
});

test("more play: each press says what it did", async () => {
  const t = await mount(idleStates({ ...MORE, ...lockedFor("break", "2026-03-02T15:30:00+01:00") }), { admin: true });
  t.$(".block").click();
  await flush();
  assert.deepEqual(t.toasts, ["Break over: unlocked"]);
  await t.set(idleStates({ ...MORE, ...lockedFor("limit") }));
  t.$(".today").click();
  await flush();
  assert.deepEqual(t.toasts, ["Break over: unlocked", "Today's playtime reset"]);
  assert.deepEqual(t.sent(), [
    ["button", "press", { entity_id: "button.arcade_new_play_block" }],
    ["button", "press", { entity_id: "button.arcade_reset_playtime_today" }],
  ]);
  // A refusal is the frontend's own message: no toast of ours.
  t.services(() => Promise.reject(new Error("no")));
  t.$(".today").click();
  await flush();
  assert.equal(t.toasts.length, 2);
});

test("a break: the toast says until when, once the lock does", async () => {
  const t = await mount(idleStates(MORE), { admin: true });
  const inBreak = idleStates({ ...MORE, ...lockedFor("break", "2026-03-02T15:30:00+01:00") });
  // The answer first: the lock that says until when comes after it.
  t.$(".break").click();
  await flush();
  assert.deepEqual(t.sent(), [["button", "press", { entity_id: "button.arcade_start_break" }]]);
  assert.deepEqual(t.toasts, []);
  await t.set(inBreak);
  assert.deepEqual(t.toasts, ["Break started, until 15:30"]);
  await t.set(inBreak);
  assert.equal(t.toasts.length, 1);
  // The lock first, then the answer.
  await t.set(idleStates(MORE));
  let answer;
  t.services(() => new Promise((resolve) => { answer = resolve; }));
  t.$(".break").click();
  await t.set(inBreak);
  assert.equal(t.toasts.length, 1);
  answer();
  await flush();
  assert.deepEqual(t.toasts, ["Break started, until 15:30", "Break started, until 15:30"]);
  // Refused: nothing changes, nothing is said, not even at a later break.
  await t.set(idleStates(MORE));
  t.services(() => Promise.reject(new Error("no")));
  t.$(".break").click();
  await flush();
  await t.set(inBreak);
  assert.equal(t.toasts.length, 2);
  // No Break length: a break with no end.
  await t.set(idleStates(MORE));
  t.services(() => Promise.resolve());
  t.$(".break").click();
  await flush();
  await t.set(idleStates({ ...MORE, ...lockedFor("break") }));
  assert.equal(t.toasts[2], "Break started, until END BREAK");
  assert.equal(t.text(".banner .note"), "BREAK UNTIL END BREAK");
  assert.deepEqual(more(t), [".block"]);
});

// --- frozen: the kids yelled -----------------------------------------

const FROZEN = lockedFor("yell", "2026-03-02T15:32:00+01:00");
const BANNER = "TOO LOUD — FROZEN UNTIL 15:32";
const THAW = { "button.arcade_end_freeze": s("unknown") };

test("frozen in a game: until when, over it; no pause, quit stays", async () => {
  const t = await mount(playingStates({}, { ...MORE, ...THAW, ...FROZEN }));  // may play, not an admin
  assert.equal(t.text(".title"), "Sonic the Hedgehog");
  assert.ok(t.shown(".banner"));
  assert.equal(t.text(".banner .big"), BANNER);
  assert.equal(t.text(".banner .note"), "");
  assert.ok(t.shown(".ctl") && t.shown(".kill"));
  assert.ok(!t.shown(".pause") && !t.shown(".thaw"));
  assert.deepEqual(more(t), []);
  await t.set(playingStates({}, { ...MORE, ...THAW }));  // thawed: the lock's reason is null
  assert.ok(!t.shown(".banner"));
  assert.ok(t.shown(".pause") && t.shown(".kill") && !t.shown(".thaw"));
});

test("frozen: an admin ends the freeze", async () => {
  const t = await mount(playingStates({}, { ...MORE, ...THAW, ...FROZEN }), { admin: true });
  assert.ok(t.shown(".thaw") && t.shown(".kill") && !t.shown(".pause"));
  assert.deepEqual(more(t), []);
  assert.equal(t.text(".thaw"), "▶ END FREEZE");
  t.$(".thaw").click();
  await flush();
  assert.deepEqual(t.sent(), [["button", "press", { entity_id: "button.arcade_end_freeze" }]]);
  assert.deepEqual(t.toasts, ["Freeze over"]);
  await t.set(idleStates({ ...THAW, ...FROZEN }));  // no game, still frozen
  assert.ok(t.shown(".ctl") && t.shown(".thaw"));
  // Not offered: unavailable, its entity disabled, or another lock.
  await t.set(idleStates({ "button.arcade_end_freeze": s("unavailable"), ...FROZEN }));
  assert.ok(!t.shown(".ctl") && !t.shown(".thaw"));
  await t.set(idleStates(FROZEN));
  assert.ok(!t.shown(".thaw"));
  await t.set(idleStates({ ...THAW, ...lockedFor("limit") }));
  assert.ok(!t.shown(".thaw"));
  await t.set(idleStates(THAW));
  assert.ok(!t.shown(".thaw"));
});

test("frozen with no game: the same banner, and a tile says why it cannot start", async () => {
  const t = await mount(idleStates(FROZEN));
  assert.equal(t.text(".banner .big"), BANNER);
  await t.open("Sega Mega Drive");
  await t.open("Sonic the Hedgehog");
  assert.ok(t.$(".start").disabled);
  assert.equal(t.text(".smsg"), BANNER);
  await t.set(idleStates());
  assert.equal(t.text(".banner .big"), "INSERT COIN");
  assert.ok(!t.$(".start").disabled);
});

// --- browsing ---------------------------------------------------------

test("the top: favourites, recent, then the systems", async () => {
  const t = await mount();
  assert.equal(t.text(".where .wt"), "Arcade");
  assert.ok(!t.shown(".back"));
  assert.ok(!t.shown(".tabs"));
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo"]);
  assert.ok(t.$(".grid .tile.fav") && t.$(".grid .tile.recent"));
});

test("the top says how many games, before any filter asks for their facts", async () => {
  const t = await mount(idleStates({
    "media_player.arcade": s("idle", { supported_features: 512 | 4096 | 131072, catalog: "c1", games: 11579 }),
  }));
  assert.equal(t.asked("batocera/games").length, 0);
  assert.equal(t.text(".where .count"), "11579 GAMES");
});

test("a system: its games, its tabs, back to the top", async () => {
  const t = await mount();
  await t.open("Sega Mega Drive");
  assert.deepEqual(t.asked("media_player/browse_media").at(-1), {
    type: "media_player/browse_media", entity_id: "media_player.arcade",
    media_content_id: "system:megadrive", media_content_type: "directory",
  });
  assert.equal(t.text(".where .wt"), "Sega Mega Drive");
  assert.deepEqual(t.tiles(), ["Bare", "Pokémon Crystal", "Sonic the Hedgehog", "Streets of Rage"]);
  assert.equal(t.text(".where .count"), "4 GAMES");
  assert.ok(t.shown(".tabs") && t.shown(".back"));
  assert.equal(t.$('.tabs [data-kind="system"]').getAttribute("aria-pressed"), "true");
  t.$('.tabs [data-kind="fav"]').click();
  await flush();
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog"]);
  assert.equal(t.text(".where .count"), "1 GAME");
  t.$('.tabs [data-kind="recent"]').click();
  await flush();
  assert.deepEqual(t.tiles(), ["Streets of Rage", "Sonic the Hedgehog"]);
  t.$(".back").click();
  await flush();
  assert.equal(t.tiles().length, 5);
  assert.equal(t.text(".where .wt"), "Arcade");
});

test("search, without minding case or accents", async () => {
  const t = await mount();
  await t.open("Sega Mega Drive");
  await t.search("POKEMON");
  assert.deepEqual(t.tiles(), ["Pokémon Crystal"]);
  assert.equal(t.text(".where .count"), "1 FOUND");
  await t.search("zelda");
  assert.deepEqual(t.tiles(), []);
  assert.equal(t.text(".status .big"), "NO MATCH");
  assert.equal(t.text(".where .count"), "");
  t.$(".back").click();
  await flush();
  assert.equal(t.$(".search").value, "");
});

test("search from the top finds games of every system", async () => {
  const t = await mount();
  await t.type("ma");
  await t.search("mario");  // typed fast: one search, for the last text
  assert.deepEqual(t.asked("media_player/search_media"), [
    { type: "media_player/search_media", entity_id: "media_player.arcade", search_query: "mario" },
  ]);
  assert.deepEqual(t.tiles(), ["Super Mario World"]);
  await t.search("s");
  assert.deepEqual(t.tiles(), ["Pokémon Crystal", "Sonic the Hedgehog", "Streets of Rage", "Super Mario World"]);
  await t.open("Super Mario World");
  assert.ok(t.shown(".sheet"));
  assert.equal(t.text(".ssystem"), "Super Nintendo");
  t.$(".cancel").click();
  await t.type("");  // cleared: the systems again, at once
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo"]);
  await wait(SEARCH_WAIT);
  assert.equal(t.asked("media_player/search_media").length, 2);
});

test("only the latest search shows", async () => {
  const pending = [];
  const t = await mount(idleStates(), {
    ws: { "media_player/search_media": (msg) => new Promise((resolve) => pending.push([msg, resolve])) },
  });
  await t.search("sonic");
  await t.search("mario");
  assert.equal(pending.length, 2);
  pending[1][1]({ result: [MARIO] });
  await flush();
  pending[0][1]({ result: [SONIC] });  // late: thrown away
  await flush();
  assert.deepEqual(t.tiles(), ["Super Mario World"]);
  await t.type("");
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo"]);
});

// The search's answer with, apart, what the box found in the descriptions:
// query -> those games, as Home Assistant lists them.
const describing = (found) => (msg) => searchMedia()(msg)
  .then((answer) => ({ ...answer, in_description: structuredClone(found[msg.search_query] || []) }));
// The grid as it reads: the tiles' names, the section's heading as "|".
const grid = (t) => t.$$(".grid > *").map((n) => (n.classList.contains("apart") ? "|" : n.querySelector(".tn").textContent));

test("search: what only a description holds comes apart, after the names", async () => {
  const t = await mount(idleStates(), {
    ws: { "media_player/search_media": describing({ sonic: [SOR, MARIO], snowboard: [POKEMON] }) },
  });
  await t.search("sonic");
  assert.deepEqual(grid(t), ["Sonic the Hedgehog", "|", "Streets of Rage", "Super Mario World"]);
  assert.equal(t.text(".grid .apart"), "IN THE DESCRIPTION");
  assert.deepEqual(t.systems(), ["Sega Mega Drive", "Sega Mega Drive", "Super Nintendo"]);
  assert.equal(t.text(".where .count"), "3 FOUND");  // both lists
  await t.open("Super Mario World");  // a game like any other
  assert.equal(t.text(".ssystem"), "Super Nintendo");
  t.$(".cancel").click();
  // In a description only: no NO MATCH, the section alone.
  await t.search("snowboard");
  assert.deepEqual(grid(t), ["|", "Pokémon Crystal"]);
  assert.ok(!t.shown(".status"));
  assert.equal(t.text(".where .count"), "1 FOUND");
  // Nowhere: no section.
  await t.search("zelda");
  assert.deepEqual(grid(t), []);
  assert.equal(t.text(".status .big"), "NO MATCH");
});

test("search: as many found by description as Home Assistant answers is a +", async () => {
  const many = Array.from({ length: 200 }, (_, i) => game("snes", i.toString(16).padStart(12, "0"), `Game ${i}`));
  const t = await mount(idleStates(), { ws: { "media_player/search_media": describing({ sonic: many }) } });
  await t.search("sonic");
  assert.equal(t.tiles().length, 201);
  assert.equal(t.text(".where .count"), "201+ FOUND");
});

const KI = game("mame", "0000000000a1", "Killer Instinct");
const GALAXIAN = game("mame", "0000000000a2", "Galaxian");
const MAME = {
  ...FOLDERS,
  "": folder("", "Arcade", [
    ...FOLDERS[""].children,
    { ...folder("system:mame", "MAME"), thumbnail: thumb("system:mame") },
  ]),
  "system:mame": folder("system:mame", "MAME", [folder("dir:mame:Fighter", "Fighter"), GALAXIAN]),
  "dir:mame:Fighter": folder("dir:mame:Fighter", "Fighter", [KI]),
  "fav:mame": folder("fav:mame", "Favourites · MAME", [KI]),
  "all:mame": folder("all:mame", "MAME", [GALAXIAN, KI]),
  "all:mame:Fighter": folder("all:mame:Fighter", "Fighter", [KI]),
  all: folder("all", "Arcade", [BARE, GALAXIAN, KI, POKEMON, SONIC, SOR, MARIO]),
};

test("inside a system, search covers its sub-folders", async () => {
  const t = await mount(idleStates(), { folders: MAME });
  await t.open("MAME");
  await t.open("Fighter");
  await t.search("galax");
  assert.deepEqual(t.asked("media_player/search_media").at(-1), {
    type: "media_player/search_media", entity_id: "media_player.arcade", search_query: "galax",
    media_content_type: "directory", media_content_id: "dir:mame:Fighter",
  });
  assert.deepEqual(t.tiles(), ["Galaxian"]);
  t.$('.tabs [data-kind="fav"]').click();  // favourites: filtered here, the query stays
  await flush();
  assert.equal(t.$(".search").value, "galax");
  assert.deepEqual(t.tiles(), []);
  await t.search("killer");
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);
  await t.search("galax");
  assert.deepEqual(t.tiles(), []);
  assert.equal(t.asked("media_player/search_media").length, 1);
});

test("systems show their logo, folders a folder tile", async () => {
  const t = await mount(idleStates(), { folders: MAME });
  const mame = t.$$(".grid .tile.system").find((n) => n.querySelector(".tn").textContent === "MAME");
  assert.ok(mame.classList.contains("logo"));
  assert.ok(mame.querySelector(".art img"), "the logo");
  await flush();
  assert.ok(t.fetched.includes(thumb("system:mame")), "fetched with the user's auth");
  const snes = t.$$(".grid .tile.system").find((n) => n.querySelector(".tn").textContent === "Super Nintendo");
  assert.ok(!snes.classList.contains("logo") && !snes.querySelector(".art img"));
  await t.open("MAME");
  const fighter = t.$$(".grid .tile").find((n) => n.querySelector(".tn").textContent === "Fighter");
  assert.ok(fighter.classList.contains("dir"));
  await t.open("Fighter");
  assert.equal(t.text(".where .wt"), "Fighter");
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);
  assert.ok(t.shown(".tabs"));
  t.$('.tabs [data-kind="system"]').click();  // ALL: the whole system again
  await flush();
  assert.deepEqual(t.asked("media_player/browse_media").at(-1).media_content_id, "system:mame");
  t.$(".back").click();  // from the system, not from a folder left behind
  await flush();
  assert.equal(t.text(".where .wt"), "Arcade");
  assert.ok(!t.shown(".back"));
});

test("a folder with a picture shows it, as a cover; its sign without one, or until it comes", async () => {
  // Home Assistant names the picture in media_image_id, as a logo.
  const pic = (name, id, token = "t1") =>
    `/api/media_player_proxy/media_player.arcade/browse_media/game/dir:mame:${name}?token=${token}&media_image_id=${id}`;
  const system = (fighter) => folder("system:mame", "MAME", [
    { ...folder("dir:mame:Fighter", "Fighter"), thumbnail: fighter },
    { ...folder("dir:mame:Broken", "Broken"), thumbnail: pic("Broken", "1a2b3c") },  // the box cannot send it
    folder("dir:mame:Shooter", "Shooter"), GALAXIAN,
  ]);
  const folders = { ...MAME, "system:mame": system(pic("Fighter", "aaa")) };
  const t = await mount(idleStates(), { folders });
  await t.open("MAME");
  await flush();
  const tile = (title) => t.$$(".grid .tile").find((n) => n.querySelector(".tn").textContent === title);
  const fighter = () => t.fetched.filter((u) => u.includes("dir:mame:Fighter"));
  assert.deepEqual(fighter(), [pic("Fighter", "aaa")], "fetched with the user's auth");
  assert.ok(tile("Fighter").classList.contains("dir") && tile("Fighter").classList.contains("pic"));
  assert.ok(tile("Fighter").querySelector(".art").classList.contains("loaded"));
  assert.match(tile("Fighter").querySelector(".art img").src, /^blob:cover-/);
  assert.equal(tile("Fighter").querySelector(".art .sign").textContent, "▤");
  // No picture came: the sign stays, and no NO SIGNAL over a folder.
  assert.ok(tile("Broken").querySelector(".art").classList.contains("none"));
  assert.ok(!tile("Broken").querySelector(".art").classList.contains("loaded"));
  assert.equal(tile("Broken").querySelector(".art").textContent, "▤");
  // No picture on the box: a folder tile, as before.
  assert.ok(!tile("Shooter").classList.contains("pic") && !tile("Shooter").querySelector("img"));
  assert.equal(tile("Shooter").querySelector(".art").textContent, "▤");
  // It still opens.
  await t.open("Fighter");
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);
  t.$(".back").click();
  await flush();
  // A new catalog with the same picture: not fetched again, whatever the
  // token. A new picture: fetched, not the one known.
  folders["system:mame"] = system(pic("Fighter", "aaa", "t2"));
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c2" }) }));
  await flush();
  assert.deepEqual(fighter(), [pic("Fighter", "aaa")]);
  folders["system:mame"] = system(pic("Fighter", "bbb", "t2"));
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c3" }) }));
  await flush();
  await flush();
  assert.deepEqual(fighter(), [pic("Fighter", "aaa"), pic("Fighter", "bbb", "t2")]);
  assert.ok(tile("Fighter").querySelector(".art").classList.contains("loaded"));
});

// --- filters ---------------------------------------------------------------

// What batocera/games answers: genre, year and rating by game id.
const FACTS = {
  megadrive: {
    [SONIC.media_content_id.split(":")[2]]: { genre: "Platform / Run & Jump", year: 1991, rating: 0.75 },
    [SOR.media_content_id.split(":")[2]]: { genre: "Beat'em up", year: 1991, rating: 0.85 },
    [BARE.media_content_id.split(":")[2]]: { genre: "None", year: null, rating: null },
    [POKEMON.media_content_id.split(":")[2]]: { genre: "Platform", year: 2000, rating: null },
  },
  snes: { [MARIO.media_content_id.split(":")[2]]: { genre: "", year: 1990, rating: null } },
  mame: {
    [KI.media_content_id.split(":")[2]]: { genre: "Fighting", year: 1994, rating: 0.8 },
    [GALAXIAN.media_content_id.split(":")[2]]: { genre: "Shoot'em Up / Fixed", year: 1979, rating: 0.6 },
  },
};
// Without a system: every game, the home's; with a game, that one only.
const gamesOf = (facts = FACTS) => (msg) => {
  const games = msg.system ? facts[msg.system] || {} : Object.assign({}, ...Object.values(facts));
  const one = msg.game && games[msg.game] ? { [msg.game]: games[msg.game] } : {};
  return Promise.resolve(structuredClone(msg.game ? one : games));
};
const filtered = (over = {}) => mount(idleStates(), { ws: { "batocera/games": gamesOf() }, ...over });

test("filters: what the system's games have, combined", async () => {
  const t = await filtered();
  assert.deepEqual(t.asked("batocera/games"), []);  // at the top: the home's, asked once used
  await t.open("Sega Mega Drive");
  await flush();
  assert.deepEqual(t.asked("batocera/games"), [{ type: "batocera/games", entry_id: "e1", system: "megadrive" }]);
  assert.ok(t.shown(".filters") && !t.shown(".filters .reset"));
  assert.deepEqual(t.options("genre"), ["ANY GENRE", "Beat'em up", "Platform"]);  // families; no "None"
  assert.deepEqual(t.options("decade"), ["ANY DECADE", "1990s", "2000s"]);
  assert.deepEqual(t.options("rating"), ["ANY RATING", "★★★★", "★★★", "★★", "★"]);
  assert.deepEqual(t.labels(), ["GENRE", "DECADE", "RATING"]);
  await t.filter("genre", "Platform");
  assert.deepEqual(t.tiles(), ["Pokémon Crystal", "Sonic the Hedgehog"]);
  assert.deepEqual(t.labels(), ["Platform", "DECADE", "RATING"]);  // the choice, shown
  assert.deepEqual(t.$$(".pick.on").map((p) => p.querySelector("select").dataset.filter), ["genre"]);
  assert.ok(t.shown(".filters .reset"));
  await t.filter("decade", "1990");
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog"]);
  await t.filter("decade", "");
  await t.filter("rating", "4");  // no platformer has four stars or more
  assert.deepEqual(t.tiles(), []);
  assert.equal(t.text(".status .big"), "NO MATCH");
  assert.equal(t.text(".status .note"), "THE FILTERS LEAVE NO GAME");
  t.$(".filters .reset").click();
  await flush();
  assert.deepEqual(t.tiles(), ["Bare", "Pokémon Crystal", "Sonic the Hedgehog", "Streets of Rage"]);
  assert.deepEqual(["genre", "decade", "rating"].map((k) => t.select(k).value), ["", "", ""]);
  assert.deepEqual(t.labels(), ["GENRE", "DECADE", "RATING"]);
  assert.ok(!t.shown(".filters .reset") && !t.shown(".status"));
  await t.filter("rating", "3");
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog", "Streets of Rage"]);  // unrated: any only
});

test("filters: only the choices there are", async () => {
  const t = await filtered();
  await t.open("Super Nintendo");
  await flush();
  assert.deepEqual(t.options("genre"), ["ANY GENRE"]);
  assert.ok(t.select("genre").disabled && t.select("rating").disabled);  // no genre, no rating
  assert.ok(!t.select("decade").disabled);
  const u = await mount();  // batocera/games refused: no filters
  await u.open("Sega Mega Drive");
  await flush();
  assert.ok(!u.shown(".filters"));
  assert.equal(u.tiles().length, 4);
});

test("filters stay through tabs and search, and reset when the system is left", async () => {
  const t = await filtered();
  await t.open("Sega Mega Drive");
  await flush();
  await t.filter("decade", "1990");
  await t.search("s");  // by name, among what the filters list
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog", "Streets of Rage"]);
  assert.deepEqual(t.asked("media_player/search_media"), []);
  await t.type("");
  t.$('.tabs [data-kind="fav"]').click();
  await flush();
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog"]);
  await t.filter("genre", "Beat'em up");
  assert.equal(t.text(".status .note"), "THE FILTERS LEAVE NO GAME");
  t.$('.tabs [data-kind="recent"]').click();
  await flush();
  assert.deepEqual(t.tiles(), ["Streets of Rage"]);
  assert.equal(t.select("genre").value, "Beat'em up");
  t.$(".back").click();
  await flush();
  assert.deepEqual(t.options("genre"), ["ANY GENRE", "LOADING…"]);  // the home's, not asked yet
  assert.ok(!t.shown(".filters .reset"));
  await t.open("Sega Mega Drive");
  await flush();
  assert.equal(t.select("genre").value, "");
  assert.equal(t.tiles().length, 4);
  assert.equal(t.asked("batocera/games").length, 1);  // same catalog: asked once
});

test("filters list a system or folder with its sub-folders, without folder tiles", async () => {
  const t = await filtered({ folders: MAME });
  await t.open("MAME");
  await flush();
  assert.deepEqual(t.tiles(), ["Fighter", "Galaxian"]);
  await t.filter("genre", "Fighting");
  assert.equal(t.asked("media_player/browse_media").at(-1).media_content_id, "all:mame");
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);  // from the Fighter folder
  assert.equal(t.text(".where .wt"), "MAME");
  const asked = t.asked("media_player/browse_media").length;
  await t.filter("decade", "1990");  // the same list: not asked again
  assert.equal(t.asked("media_player/browse_media").length, asked);
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);
  t.$(".filters .reset").click();
  await flush();
  assert.equal(t.asked("media_player/browse_media").at(-1).media_content_id, "system:mame");
  assert.deepEqual(t.tiles(), ["Fighter", "Galaxian"]);  // the folders again
  await t.open("Fighter");
  await t.filter("rating", "4");
  assert.equal(t.asked("media_player/browse_media").at(-1).media_content_id, "all:mame:Fighter");
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);
  assert.equal(t.text(".where .wt"), "Fighter");
  t.$('.tabs [data-kind="fav"]').click();  // favourites are flat already
  await flush();
  assert.equal(t.asked("media_player/browse_media").at(-1).media_content_id, "fav:mame");
  assert.equal(t.select("rating").value, "4");
});

test("home filters: every game, asked on first use, one flat list", async () => {
  const t = await filtered({ folders: MAME });
  assert.ok(t.shown(".filters") && !t.shown(".filters .reset"));
  assert.deepEqual(t.labels(), ["GENRE", "DECADE", "RATING"]);
  assert.deepEqual(t.options("genre"), ["ANY GENRE", "LOADING…"]);
  await t.open("Super Nintendo");
  await flush();
  t.$(".back").click();
  await flush();
  // Not on a visit: a system's own only.
  assert.deepEqual(t.asked("batocera/games"), [{ type: "batocera/games", entry_id: "e1", system: "snes" }]);
  await t.use("genre");
  assert.deepEqual(t.asked("batocera/games").at(-1), { type: "batocera/games", entry_id: "e1" });
  assert.deepEqual(t.options("genre"), ["ANY GENRE", "Beat'em up", "Fighting", "Platform", "Shoot'em Up"]);
  assert.deepEqual(t.options("decade"), ["ANY DECADE", "1970s", "1990s", "2000s"]);
  assert.deepEqual(t.options("rating"), ["ANY RATING", "★★★★", "★★★", "★★", "★"]);
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo", "MAME"]);
  await t.filter("decade", "1990");
  assert.equal(t.asked("media_player/browse_media").at(-1).media_content_id, "all");
  assert.deepEqual(t.tiles(), ["Killer Instinct", "Sonic the Hedgehog", "Streets of Rage", "Super Mario World"]);
  assert.deepEqual(t.systems(), ["MAME", "Sega Mega Drive", "Sega Mega Drive", "Super Nintendo"]);
  assert.equal(t.text(".where .wt"), "Arcade");
  assert.ok(t.shown(".filters .reset") && !t.shown(".back") && !t.shown(".tabs"));
  await t.filter("rating", "4");
  assert.deepEqual(t.tiles(), ["Killer Instinct", "Streets of Rage"]);
  await t.filter("genre", "Platform");
  assert.deepEqual(t.tiles(), []);
  assert.equal(t.text(".status .big"), "NO MATCH");
  assert.equal(t.text(".status .note"), "THE FILTERS LEAVE NO GAME");
  t.$(".filters .reset").click();
  await flush();
  assert.equal(t.asked("media_player/browse_media").at(-1).media_content_id, "");
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo", "MAME"]);
  assert.deepEqual(t.labels(), ["GENRE", "DECADE", "RATING"]);
  assert.ok(!t.shown(".filters .reset") && !t.shown(".status"));
  // Used again, same catalog: neither the facts nor the list are asked again.
  const browsed = t.asked("media_player/browse_media").length;
  await t.use("genre");
  await t.filter("genre", "Fighting");
  assert.equal(t.asked("batocera/games").length, 2);
  assert.equal(t.asked("media_player/browse_media").length, browsed);
  assert.deepEqual(t.tiles(), ["Killer Instinct"]);
  // A game from the list opens as from its system.
  await t.open("Killer Instinct");
  assert.ok(t.shown(".sheet"));
  assert.equal(t.text(".stitle"), "Killer Instinct");
  assert.equal(t.text(".ssystem"), "MAME");
});

test("home filters and search: names matched here, among every game", async () => {
  const t = await filtered();
  await t.search("s");  // nothing set: Home Assistant's search
  assert.deepEqual(t.tiles(), ["Pokémon Crystal", "Sonic the Hedgehog", "Streets of Rage", "Super Mario World"]);
  assert.deepEqual(t.systems(), ["Sega Mega Drive", "Sega Mega Drive", "Sega Mega Drive", "Super Nintendo"]);
  await t.use("decade");
  await t.filter("decade", "1990");  // the query stays
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog", "Streets of Rage", "Super Mario World"]);
  await t.search("street");
  assert.deepEqual(t.tiles(), ["Streets of Rage"]);
  assert.equal(t.asked("media_player/search_media").length, 1);
  t.$(".filters .reset").click();  // the filters and the query, both gone
  await flush();
  await wait(SEARCH_WAIT);
  assert.equal(t.$(".search").value, "");
  assert.equal(t.asked("media_player/search_media").length, 1);
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo"]);
  assert.ok(!t.shown(".filters .reset"));
});

test("a search alone shows reset, which clears it", async () => {
  const t = await filtered();
  assert.ok(!t.shown(".filters .reset"));
  await t.search("mario");
  assert.deepEqual(t.tiles(), ["Super Mario World"]);
  assert.ok(t.shown(".filters .reset"));
  t.$(".filters .reset").click();
  await flush();
  assert.equal(t.$(".search").value, "");
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo"]);
  assert.ok(!t.shown(".filters .reset"));
  await t.open("Sega Mega Drive");
  await flush();
  await t.type("s");  // in a system too
  assert.ok(t.shown(".filters .reset"));
  t.$(".filters .reset").click();
  await flush();
  assert.equal(t.tiles().length, 4);
  assert.ok(!t.shown(".filters .reset"));
});

test("the home and each system have filters of their own", async () => {
  const t = await filtered({ folders: MAME });
  await t.open("Sega Mega Drive");
  await flush();
  await t.filter("genre", "Platform");
  t.$(".back").click();  // not carried out: the systems, nothing set
  await flush();
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo", "MAME"]);
  assert.deepEqual(t.labels(), ["GENRE", "DECADE", "RATING"]);
  assert.ok(!t.shown(".filters .reset"));
  await t.use("genre");
  assert.deepEqual(t.options("genre"), ["ANY GENRE", "Beat'em up", "Fighting", "Platform", "Shoot'em Up"]);
  await t.filter("genre", "Platform");
  assert.deepEqual(t.tiles(), ["Pokémon Crystal", "Sonic the Hedgehog"]);
  t.$(".filters .reset").click();
  await flush();
  await t.open("Super Nintendo");  // not carried in: the system's own choices, nothing set
  await flush();
  assert.deepEqual(t.options("genre"), ["ANY GENRE"]);
  assert.deepEqual(t.options("decade"), ["ANY DECADE", "1990s"]);
  assert.deepEqual(["genre", "decade", "rating"].map((k) => t.select(k).value), ["", "", ""]);
  assert.deepEqual(t.tiles(), ["Super Mario World"]);
  assert.deepEqual(t.systems(), []);  // one system: no need to say
  await t.filter("decade", "1990");
  t.$(".back").click();
  await flush();
  assert.equal(t.select("decade").value, "");
  assert.equal(t.tiles().length, 6);
  // The favourites of all systems have none.
  await t.open("Favourites");
  assert.ok(!t.shown(".filters"));
});

test("home filters: a new catalog is asked again only while one is set", async () => {
  const catalog = (c) => idleStates({ "media_player.arcade": s("idle", { catalog: c }) });
  const home = (t) => t.asked("batocera/games").filter((m) => !m.system).length;
  const every = (t) => t.asked("media_player/browse_media").filter((m) => m.media_content_id === "all").length;
  const t = await filtered({ folders: MAME });
  await t.use("genre");
  await t.set(catalog("c2"));
  await flush();
  assert.equal(home(t), 1);  // nothing set: on the next use
  assert.equal(t.options("genre").length, 5);  // the old ones serve
  await t.use("genre");
  assert.equal(home(t), 2);
  await t.filter("genre", "Platform");
  assert.equal(every(t), 1);
  await t.set(catalog("c3"));
  await flush();
  assert.equal(home(t), 3);  // set: asked with the catalog, and the list too
  assert.equal(every(t), 2);
  assert.deepEqual(t.tiles(), ["Pokémon Crystal", "Sonic the Hedgehog"]);
});

test("filters: a new catalog is asked again, and a value gone goes back to any", async () => {
  const facts = structuredClone(FACTS);
  const t = await mount(idleStates(), { ws: { "batocera/games": gamesOf(facts) } });
  await t.open("Sega Mega Drive");
  await flush();
  await t.filter("genre", "Beat'em up");
  await t.filter("decade", "1990");
  facts.megadrive[SOR.media_content_id.split(":")[2]].genre = "Fighting";
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c2" }) }));
  await flush();
  assert.equal(t.asked("batocera/games").length, 2);
  assert.equal(t.select("genre").value, "");
  assert.equal(t.select("decade").value, "1990");
  assert.deepEqual(t.tiles(), ["Sonic the Hedgehog", "Streets of Rage"]);
});

// --- a game's year and stars ------------------------------------------------

// Each game tile, by title: "<year>|<stars>" at its foot, or "" without.
const metas = (t) => Object.fromEntries(t.$$(".grid .tile.game").map((n) => {
  const m = n.querySelector(".tm");
  return [n.querySelector(".tn").textContent, m ? `${m.querySelector(".ty").textContent}|${m.querySelector(".tr").textContent}` : ""];
}));
const homeAsks = (t) => t.asked("batocera/games").filter((m) => !m.system).length;

test("a game's tile: its year on the left, its stars on the right", async () => {
  const t = await filtered();
  await t.open("Sega Mega Drive");
  await flush();
  const meta = metas(t);
  assert.equal(meta["Sonic the Hedgehog"], "1991|★★★");
  assert.equal(meta["Streets of Rage"], "1991|★★★★");
  assert.equal(meta["Pokémon Crystal"], "2000|");
  assert.equal(meta.Bare, "");  // neither: no foot
  assert.equal(homeAsks(t), 0);  // the system's facts serve
});

test("recent and favourites of all systems: every game's facts, asked once", async () => {
  const t = await filtered();
  await t.open("Recently played");
  await flush();
  const meta = metas(t);
  assert.equal(meta["Super Mario World"], "1990|");
  assert.equal(meta["Streets of Rage"], "1991|★★★★");
  assert.equal(homeAsks(t), 1);
  t.$(".back").click();
  await flush();
  await t.open("Favourites");
  await flush();
  assert.equal(metas(t)["Sonic the Hedgehog"], "1991|★★★");
  assert.equal(homeAsks(t), 1);
  assert.ok(!t.shown(".filters"));  // still none there
});

test("a search at the home: years and stars too", async () => {
  const t = await filtered();
  await t.search("mario");
  await flush();
  assert.equal(metas(t)["Super Mario World"], "1990|");
  assert.equal(homeAsks(t), 1);
});

test("facts refused: the tiles go without, and are not asked again", async () => {
  const t = await mount();
  await t.open("Recently played");
  await flush();
  await t.set(idleStates());
  await flush();
  assert.equal(homeAsks(t), 1);
  assert.equal(t.$$(".grid .tile .tm").length, 0);
  assert.equal(t.tiles().length, 3);
});

test("the running game stands out", async () => {
  const t = await mount(playingStates());
  await t.open("Sega Mega Drive");
  const now = t.$$(".grid .tile.now");
  assert.equal(now.length, 1);
  assert.equal(now[0].querySelector(".tn").textContent, "Sonic the Hedgehog");
  assert.equal(now[0].querySelector(".badge").textContent, "NOW PLAYING");
  await t.set(idleStates());
  assert.equal(t.$$(".grid .tile.now").length, 0);
});

test("covers through the proxy, with the user's auth, once each", async () => {
  const t = await mount();
  await t.open("Sega Mega Drive");
  await flush();
  assert.deepEqual(t.fetched, [thumb(POKEMON.media_content_id), thumb(SONIC.media_content_id), thumb(SOR.media_content_id)]);
  const art = (title) => t.$$(".grid .tile").find((x) => x.querySelector(".tn").textContent === title).querySelector(".art");
  assert.ok(art("Sonic the Hedgehog").classList.contains("loaded"));
  assert.match(art("Sonic the Hedgehog").querySelector("img").src, /^blob:cover-/);
  assert.ok(art("Bare").classList.contains("none"));  // no cover on the box
  assert.equal(art("Bare").textContent, "NO SIGNAL");
  // In another folder: from memory, even with a new token in the URL.
  t.$('.tabs [data-kind="fav"]').click();
  await flush();
  await flush();
  assert.equal(t.fetched.length, 3);
  assert.ok(art("Sonic the Hedgehog").classList.contains("loaded"));
});

test("covers are fetched again when the card comes back on the page", async () => {
  const t = await mount();
  await t.open("Super Nintendo");
  assert.equal(t.fetched.length, 1);
  t.card.remove();
  t.window.document.body.appendChild(t.card);
  await flush();
  await flush();
  assert.equal(t.fetched.length, 2);
  assert.ok(t.$(".grid .tile .art").classList.contains("loaded"));
});

test("covers: a few at a time", async () => {
  const pending = [];
  const many = Array.from({ length: 10 }, (_, i) => game("snes", `00000000000${i}`, `Game ${i}`));
  const folders = { ...FOLDERS, "system:snes": folder("system:snes", "Super Nintendo", many) };
  const t = await mount(idleStates(), {
    folders, fetch: () => new Promise((resolve) => pending.push(resolve)),
  });
  await t.open("Super Nintendo");
  assert.equal(t.fetched.length, 4);
  pending.shift()({ ok: true, blob: () => Promise.resolve({}) });
  await flush();
  await flush();
  assert.equal(t.fetched.length, 5);
});

test("no catalog yet, or the box answers nothing", async () => {
  const empty = { "": folder("", "Arcade", [folder("fav", "Favourites"), folder("recent", "Recently played")]) };
  const t = await mount(idleStates(), { folders: empty });
  assert.equal(t.text(".status .big"), "NO CATALOG YET");
  assert.deepEqual(t.tiles(), []);
  assert.ok(!t.shown(".filters"));
  const u = await mount(idleStates(), { folders: {} });
  assert.equal(u.text(".status .big"), "NO CATALOG YET");
});

test("a new catalog is read again; a system gone leads back to the top", async () => {
  const folders = { ...FOLDERS };
  const t = await mount(idleStates(), { folders });
  await t.open("Super Nintendo");
  const asked = t.asked("media_player/browse_media").length;
  await t.set(idleStates());  // same catalog: nothing read
  assert.equal(t.asked("media_player/browse_media").length, asked);
  folders["system:snes"] = undefined;
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c2" }) }));
  await flush();
  assert.equal(t.text(".where .wt"), "Arcade");
  assert.equal(t.tiles().length, 5);
});

test("new logos: the folder is read again", async () => {
  const t = await mount(idleStates());
  const asked = t.asked("media_player/browse_media").length;
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c1", logos: "l1" }) }));
  await flush();
  assert.equal(t.asked("media_player/browse_media").length, asked + 1);
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c1", logos: "l1" }) }));
  await flush();
  assert.equal(t.asked("media_player/browse_media").length, asked + 1);
});

test("a new logo is fetched, not the one known", async () => {
  // Home Assistant names the image in media_image_id: a new one is a new
  // picture, while a new token is the same one.
  const logo = (id, token = "t1") =>
    `/api/media_player_proxy/media_player.arcade/browse_media/directory/system:mame?token=${token}&media_image_id=${id}`;
  const root = (url) => folder("", "Arcade", [...FOLDERS[""].children, { ...folder("system:mame", "MAME"), thumbnail: url }]);
  const folders = { ...MAME, "": root(logo("aaa")) };
  const t = await mount(idleStates({ "media_player.arcade": s("idle", { catalog: "c1", logos: "l1" }) }), { folders });
  await flush();
  const mame = () => t.fetched.filter((u) => u.includes("system:mame"));
  assert.deepEqual(mame(), [logo("aaa")]);
  folders[""] = root(logo("aaa", "t2"));
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c2", logos: "l1" }) }));
  await flush();
  assert.deepEqual(mame(), [logo("aaa")], "same picture, new token");
  folders[""] = root(logo("bbb", "t2"));
  await t.set(idleStates({ "media_player.arcade": s("idle", { catalog: "c2", logos: "l2" }) }));
  await flush();
  assert.deepEqual(mame(), [logo("aaa"), logo("bbb", "t2")]);
});

// --- the launch sheet ---------------------------------------------------

test("press start: launches, waits, and closes once it plays", async () => {
  const t = await mount();
  await t.open("Sega Mega Drive");
  await t.open("Sonic the Hedgehog");
  assert.ok(t.shown(".sheet"));
  assert.equal(t.text(".stitle"), "Sonic the Hedgehog");
  assert.equal(t.text(".ssystem"), "Sega Mega Drive");
  assert.equal(t.text(".swarn"), "");
  assert.ok(!t.$(".start").disabled);
  t.$(".start").click();
  await flush();
  assert.deepEqual(t.sent(), [["media_player", "play_media", {
    entity_id: "media_player.arcade", media_content_id: SONIC.media_content_id, media_content_type: "game",
  }]]);
  assert.equal(t.text(".start"), "LOADING…");
  assert.ok(t.$(".start").disabled);
  await t.set(playingStates());
  assert.ok(!t.shown(".sheet"));
});

test("it says what it quits, or that it already plays", async () => {
  const t = await mount(playingStates({
    media_title: "Super Mario World", media_content_id: MARIO.media_content_id, source: "snes",
  }));
  await t.open("Sega Mega Drive");
  await t.open("Streets of Rage");
  assert.equal(t.text(".swarn"), "QUITS Super Mario World");
  t.$(".cancel").click();
  assert.ok(!t.shown(".sheet"));
  await t.set(playingStates());  // Sonic runs
  await t.open("Sonic the Hedgehog");
  assert.equal(t.text(".swarn"), "ALREADY PLAYING");
  assert.ok(!t.shown(".start"));
});

test("locked, offline or not allowed: no start", async () => {
  const t = await mount(idleStates({ "binary_sensor.arcade_locked": s("on", { reason: "manual" }) }));
  await t.open("Sega Mega Drive");
  await t.open("Bare");
  assert.ok(t.$(".start").disabled);
  assert.equal(t.text(".smsg"), "LOCKED BY HAND");
  assert.ok(t.$(".sheet .art").classList.contains("none"));
  await t.set(idleStates({
    "binary_sensor.arcade_locked": s("on", { reason: "break", until: "2026-03-02T15:30:00-08:00" }),
  }));
  assert.ok(t.$(".start").disabled);
  assert.equal(t.text(".smsg"), "BREAK UNTIL 15:30");
  await t.set(idleStates({ "media_player.arcade": s("off") }));
  assert.equal(t.text(".smsg"), "OFFLINE");
  const u = await mount(idleStates(), { control: false });
  await u.open("Super Nintendo");
  await u.open("Super Mario World");
  assert.ok(!u.shown(".start"));
  assert.equal(u.text(".smsg"), "BROWSE ONLY");
});

test("a refused launch says why; one that never starts gives up", async () => {
  const t = await mount();
  t.services(() => Promise.reject(new Error("Arcade is locked: today's playtime is used up.")));
  await t.open("Sega Mega Drive");
  await t.open("Sonic the Hedgehog");
  t.$(".start").click();
  await flush();
  assert.equal(t.text(".smsg"), "Arcade is locked: today's playtime is used up.");
  assert.ok(!t.$(".start").disabled);

  t.services(() => Promise.resolve());
  t.$(".start").click();
  await flush();
  assert.equal(t.text(".start"), "LOADING…");
  const now = t.window.Date.now;
  t.window.Date.now = () => now() + 31000;
  await t.set(idleStates());
  t.window.Date.now = now;
  assert.equal(t.text(".smsg"), "IT DID NOT START: TRY AGAIN");
  assert.equal(t.text(".start"), "PRESS START");
});

test("the sheet closes on cancel, outside, or escape", async () => {
  const t = await mount();
  await t.open("Super Nintendo");
  await t.open("Super Mario World");
  t.$(".sheet").click();
  assert.ok(!t.shown(".sheet"));
  await t.open("Super Mario World");
  t.$(".sheet").dispatchEvent(new t.window.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  assert.ok(!t.shown(".sheet"));
});

// What batocera/info answers: what the box adds to the catalog, by game id.
const SONIC_ID = SONIC.media_content_id.split(":")[2];
const ABOUT = {
  desc: "Sonic runs fast.\nDr. Robotnik waits.", developer: "Sonic Team", publisher: "Sega", gametime: 4321,
  size: 2_300_000_000,
};
const infoOf = (answers) => (msg) => (answers[msg.game]
  ? Promise.resolve(structuredClone(answers[msg.game])) : Promise.reject(new Error("not found")));
const ABOUT_SHEET = [".sfacts", ".scredits", ".splayed", ".sdesc"];

test("the sheet tells what the game is: the catalog's facts, then the box's", async () => {
  const facts = structuredClone(FACTS);
  Object.assign(facts.megadrive[SONIC_ID], { players: "1", playcount: 12, lastplayed: "20261102T183000" });
  const t = await mount(idleStates(), {
    ws: { "batocera/games": gamesOf(facts), "batocera/info": infoOf({ [SONIC_ID]: ABOUT }) },
  });
  await t.open("Sega Mega Drive");
  await t.open("Sonic the Hedgehog");
  await flush();
  assert.deepEqual(t.asked("batocera/games").at(-1), { type: "batocera/games", entry_id: "e1", game: SONIC_ID });
  assert.deepEqual(t.asked("batocera/info"), [{ type: "batocera/info", entry_id: "e1", game: SONIC_ID }]);
  assert.deepEqual(ABOUT_SHEET.map(t.text), [
    "1991 · Platform / Run & Jump · 1 player · ★★★ · 2.3 GB",
    "Sonic Team / Sega",
    "Played 12 times · last Nov 2, 2026 · 1h 12m in all",
    "Sonic runs fast.\nDr. Robotnik waits.",
  ]);
  assert.ok(!t.$(".start").disabled);
  await t.set(idleStates());  // the box's updates do not ask again
  assert.equal(t.asked("batocera/info").length, 1);
  assert.equal(t.text(".scredits"), "Sonic Team / Sega");
});

test("an old or busy box: the catalog's facts only; nothing known, nothing said", async () => {
  const t = await mount(idleStates(), { ws: { "batocera/games": gamesOf() } });  // batocera/info fails
  await t.open("Sega Mega Drive");
  await t.open("Streets of Rage");
  await flush();
  assert.deepEqual(ABOUT_SHEET.map(t.text), ["1991 · Beat'em up · ★★★★", "", "", ""]);
  t.$(".cancel").click();
  await t.open("Bare");  // unscraped: genre "None", no year, no rating
  await flush();
  assert.deepEqual(ABOUT_SHEET.map(t.text), ["", "", "", ""]);
  assert.ok(!t.$(".start").disabled);
  const u = await mount();  // neither answers: the sheet as it was
  await u.open("Super Nintendo");
  await u.open("Super Mario World");
  await flush();
  assert.equal(u.text(".stitle"), "Super Mario World");
  assert.equal(u.text(".ssystem"), "Super Nintendo");
  assert.deepEqual(ABOUT_SHEET.map(u.text), ["", "", "", ""]);
  assert.ok(!u.$(".start").disabled);
});

test("an answer for a game no longer shown is dropped", async () => {
  let release;
  const late = new Promise((resolve) => { release = resolve; });
  const t = await mount(idleStates(), {
    ws: { "batocera/info": (msg) => (msg.game === SONIC_ID ? late : Promise.resolve({ developer: "Sega AM7" })) },
  });
  await t.open("Sega Mega Drive");
  await t.open("Sonic the Hedgehog");
  t.$(".cancel").click();
  await t.open("Streets of Rage");
  await flush();
  assert.equal(t.text(".scredits"), "Sega AM7");
  release(structuredClone(ABOUT));
  await flush();
  assert.equal(t.text(".scredits"), "Sega AM7");
  assert.equal(t.text(".sdesc"), "");
});

test("one maker is said once; a short time in minutes", async () => {
  const t = await mount(idleStates(), {
    ws: { "batocera/info": () => Promise.resolve({ developer: "Nintendo", publisher: "Nintendo", gametime: 1500 }) },
  });
  await t.open("Super Nintendo");
  await t.open("Super Mario World");
  await flush();
  assert.equal(t.text(".scredits"), "Nintendo");
  assert.equal(t.text(".splayed"), "25m in all");
});

test("the space a game takes: SI units, one decimal under 10, none from 10 up", async () => {
  let size;
  const t = await mount(idleStates(), { ws: { "batocera/info": () => Promise.resolve({ size }) } });
  await t.open("Super Nintendo");
  const shown = [];
  for (size of [850, 1500, 850_000_000, 999_700_000, 2_300_000_000, 9_960_000_000, 25_000_000_000,
    1_234_000_000_000, 0]) {
    await t.open("Super Mario World");
    await flush();
    shown.push(t.text(".sfacts"));
    t.$(".cancel").click();
    await flush();
  }
  assert.deepEqual(shown, ["850 B", "1.5 kB", "850 MB", "1.0 GB", "2.3 GB", "10 GB", "25 GB", "1.2 TB", ""]);
});

// --- the high scores -------------------------------------------------------

// What batocera/stats answers: 30 days to Friday 20 November 2026, six
// consoles over them (the sixth among OTHER), the logs since the 2nd.
const DAY_DATES = Array.from({ length: 30 }, (_, i) => {
  const d = new Date(2026, 10, 20 - 29 + i);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
});
const STATS = {
  date: "2026-11-20",
  log_since: "2026-11-02",
  names: {
    megadrive: "Sega Mega Drive", snes: "Super Nintendo", mame: "Arcade", n64: "Nintendo 64",
    psx: "PlayStation", gb: "Game Boy",
  },
  days: DAY_DATES.map((date, i) => ({
    date,
    seconds: i === 29 ? { megadrive: 3000, snes: 2400 }
      : i % 2 ? {} : { megadrive: 3600, snes: 3000, mame: 2400, n64: 1800, psx: 1200, gb: 600 },
  })),
  today: {
    seconds: 5400,
    games: [
      { id: "9b1c4e0d2a37", name: "Sonic the Hedgehog", system: "megadrive", seconds: 3000, count: 1, playing: true },
      { id: "5f4e3d2c1b0a", name: "Super Mario World", system: "snes", seconds: 2400, count: 3 },
    ],
    systems: [
      { system: "megadrive", seconds: 3000, games: 1, top: "Sonic the Hedgehog" },
      { system: "snes", seconds: 2400, games: 1, top: "Super Mario World" },
    ],
  },
  month: {
    seconds: 39000,
    games: [
      { id: "5f4e3d2c1b0a", name: "Super Mario World", system: "snes", seconds: 21600, count: 9 },
      { id: null, name: "Tetris", system: "gb", seconds: 14400, count: 1 },
      { id: "9b1c4e0d2a37", name: "Sonic the Hedgehog", system: "megadrive", seconds: 3000, count: 1, playing: true },
    ],
    systems: [
      { system: "snes", seconds: 21600, games: 1, top: "Super Mario World" },
      { system: "gb", seconds: 14400, games: 1, top: "Tetris" },
      { system: "megadrive", seconds: 3000, games: 1, top: "Sonic the Hedgehog" },
    ],
  },
  all: {
    seconds: 360000, played: 3, owned: 5,
    games: [
      { id: "5f4e3d2c1b0a", name: "Super Mario World", system: "snes", seconds: 220800, count: 212 },
      { id: "9b1c4e0d2a37", name: "Sonic the Hedgehog", system: "megadrive", seconds: 139200, count: 1 },
    ],
    systems: [
      { system: "snes", seconds: 220800, games: 1, owned: 1, top: "Super Mario World" },
      { system: "megadrive", seconds: 139200, games: 2, owned: 4, top: "Sonic the Hedgehog" },
    ],
  },
};
const statsOf = (answer = STATS) => () => Promise.resolve(structuredClone(answer));
const scored = (answer, over = {}) => mount(playingStates(), { ws: { "batocera/stats": statsOf(answer) }, ...over });
// The board as it reads: rank, name, console, time and count, row by row.
const board = (t) => t.$$(".board .row").map((row) =>
  [".rank", ".rn", ".rs", ".rt"].map((q) => row.querySelector(q).textContent).join(" | "));
const consoles = (t) => t.$$(".board .con").map((c) =>
  [".cname", ".ctime", ".cmeta"].map((q) => c.querySelector(q).textContent).join(" | "));
const kpis = (t) => t.$$(".kpi").map((k) => [".k", ".v", ".n"].map((q) => k.querySelector(q).textContent).join(" | "));
const range = async (t, key) => {
  t.$(`.board [data-range="${key}"]`).click();
  await flush();
};

test("high scores: a tile at the home, after the favourites and recently played", async () => {
  const t = await filtered();
  assert.deepEqual(t.tiles().slice(0, 3), ["Favourites", "Recently played", "HIGH SCORES"]);
  assert.ok(t.$(".grid .tile.scores .minibars"));
  await t.use("genre");
  await t.filter("decade", "1990");  // a home filter: every game, no tile
  assert.ok(!t.tiles().includes("HIGH SCORES"));
  t.$(".filters .reset").click();
  await flush();
  assert.ok(t.tiles().includes("HIGH SCORES"));
  await t.search("s");  // nor while a search lists games
  assert.ok(!t.tiles().includes("HIGH SCORES"));
  await t.type("");
  await t.open("Sega Mega Drive");  // nor in a system
  assert.ok(!t.tiles().includes("HIGH SCORES"));
});

test("high scores: the totals, the 30 days by console, today's board and consoles", async () => {
  const t = await scored();
  await t.open("HIGH SCORES");
  assert.deepEqual(t.asked("batocera/stats"), [{ type: "batocera/stats", entry_id: "e1" }]);
  assert.equal(t.text(".where .wt"), "HIGH SCORES");
  assert.equal(t.text(".where .count"), "TIME PLAYED");
  assert.ok(t.shown(".back") && !t.shown(".tabs") && !t.shown(".search") && !t.shown(".filters"));
  assert.deepEqual(t.tiles(), []);
  assert.equal(t.text(".snote"), "");
  assert.deepEqual(kpis(t), [
    "TODAY | 1h 30m | 2 consoles · 2 games",
    "NOVEMBER | 10h 50m | since Nov 2",
    "ALL TIME | 100H | as EmulationStation counts it",
    "GAMES PLAYED | 3 | of 5 in the catalog",
  ]);
  // The five consoles with most time get a colour each; the sixth is OTHER.
  const cols = t.$$(".chart .col");
  assert.equal(cols.length, 30);
  assert.ok(cols[29].classList.contains("today") && !cols[28].classList.contains("today"));
  assert.deepEqual(t.$$(".legend > span").map((n) => n.textContent),
    ["Sega Mega Drive", "Super Nintendo", "Arcade", "Nintendo 64", "PlayStation", "OTHER"]);
  const colours = (col) => [...col.querySelectorAll(".seg")].map((n) => n.style.background);
  assert.deepEqual(colours(cols[0]), ["rgb(17, 158, 172)", "rgb(216, 102, 76)", "rgb(106, 125, 240)",
    "rgb(173, 138, 18)", "rgb(207, 63, 179)", "rgb(74, 70, 112)"]);
  assert.ok(cols[0].querySelector(".seg:last-child").classList.contains("top"));
  assert.equal(colours(cols[1]).length, 0);  // nothing played that day
  assert.equal(cols[29].getAttribute("aria-label"), "FRI, NOV 20: 1h 30m");
  assert.equal(t.$$(".tbl tr").length, 31);  // the days, newest first, under a heading
  assert.equal(t.$$(".tbl tr")[1].firstChild.textContent, "FRI, NOV 20");
  assert.equal(t.text(".board .h2"), "TODAY · TOP 10");
  assert.equal(t.$('.board [data-range="today"]').getAttribute("aria-pressed"), "true");
  assert.deepEqual(t.$$(".board .tabs button").map((b) => b.textContent), ["TODAY", "NOVEMBER", "ALL TIME"]);
  assert.deepEqual(board(t), [
    "1ST | Sonic the Hedgehog▶ NOW | Sega Mega Drive | 50m1 session",
    "2ND | Super Mario World | Super Nintendo | 40m3 sessions",
  ]);
  assert.deepEqual(consoles(t), [
    "Sega Mega Drive | 50m | 1 gametop: Sonic the Hedgehog",
    "Super Nintendo | 40m | 1 gametop: Super Mario World",
  ]);
});

test("high scores: a tap on a day tells its consoles, until a second tap", async () => {
  const t = await scored();
  await t.open("HIGH SCORES");
  assert.ok(t.$(".chart .tip").hidden);
  const col = t.$$(".chart .col")[29];
  col.click();
  const tip = t.$(".chart .tip");
  assert.ok(!tip.hidden && col.classList.contains("on"));
  assert.deepEqual([...tip.children].map((n) => n.textContent),
    ["FRI, NOV 20", "Sega Mega Drive50m", "Super Nintendo40m", "TOTAL1h 30m"]);
  col.click();
  assert.ok(tip.hidden && !col.classList.contains("on"));
});

test("high scores: the month and all time, each with its board and consoles", async () => {
  const t = await scored();
  await t.open("HIGH SCORES");
  await range(t, "month");
  assert.equal(t.text(".board .h2"), "NOVEMBER · TOP 30");
  assert.equal(t.$('.board [data-range="month"]').getAttribute("aria-pressed"), "true");
  assert.equal(t.$('.board [data-range="today"]').getAttribute("aria-pressed"), "false");
  assert.deepEqual(board(t), [
    "1ST | Super Mario World | Super Nintendo | 6h 00m9 sessions",
    "2ND | Tetris | Game Boy | 4h 00m1 session",  // not in the stack: OTHER's colour
    "3RD | Sonic the Hedgehog | Sega Mega Drive | 50m1 session",  // ▶ NOW is today's only
  ]);
  assert.equal(t.$$(".board .row .sw")[1].style.background, "rgb(74, 70, 112)");
  await range(t, "all");
  assert.equal(t.text(".board .h2"), "ALL TIME · TOP 30");
  assert.deepEqual(board(t), [
    "1ST | Super Mario World | Super Nintendo | 61h 20m212 plays",
    "2ND | Sonic the Hedgehog | Sega Mega Drive | 38h 40m1 play",
  ]);
  assert.deepEqual(consoles(t), [
    "Super Nintendo | 61H | 1 of 1 games playedtop: Super Mario World",
    "Sega Mega Drive | 39H | 2 of 4 games playedtop: Sonic the Hedgehog",
  ]);
  // The range picked stays when the view is drawn again.
  await t.set(playingStates({ catalog: "c2" }));
  await flush();
  assert.equal(t.text(".board .h2"), "ALL TIME · TOP 30");
});

test("high scores: a box before all time says to update it", async () => {
  const t = await scored({ ...STATS, all: null });
  await t.open("HIGH SCORES");
  assert.deepEqual(kpis(t).slice(2), ["ALL TIME | — | update the box to know", "GAMES PLAYED | — | "]);
  await range(t, "all");
  assert.equal(t.text(".board .snone"), "ALL TIME NEEDS THE BOX UPDATED");
  assert.deepEqual(board(t), []);
  assert.deepEqual(consoles(t), []);
});

test("high scores: an empty log says it starts now", async () => {
  const empty = { seconds: 0, games: [], systems: [] };
  const t = await scored({
    ...STATS, log_since: null, days: DAY_DATES.map((date) => ({ date, seconds: {} })), today: empty, month: empty,
  });
  await t.open("HIGH SCORES");
  assert.equal(t.text(".snote"), "THE LOG STARTS NOW: TODAY AND THIS MONTH COUNT FROM HERE ON");
  assert.deepEqual(kpis(t).slice(0, 2), ["TODAY | 0m | ", "NOVEMBER | 0m | from now on"]);
  assert.equal(t.$$(".chart .seg").length, 0);
  assert.deepEqual(t.$$(".legend > span"), []);
  assert.equal(t.text(".board .snone"), "NOTHING PLAYED YET");
  assert.deepEqual(consoles(t), []);
});

test("high scores: the month since the 1st when the log is older", async () => {
  const t = await scored({ ...STATS, log_since: "2026-10-01" });
  await t.open("HIGH SCORES");
  assert.equal(kpis(t)[1], "NOVEMBER | 10h 50m | since the 1st");
});

test("high scores: no answer says so; back leads home", async () => {
  const t = await mount(idleStates(), { ws: { "batocera/stats": () => Promise.reject(new Error("unknown command")) } });
  await t.open("HIGH SCORES");
  assert.equal(t.text(".status .big"), "NO SCORES");
  assert.equal(t.text(".status .note"), "HOME ASSISTANT DID NOT ANSWER");
  assert.ok(!t.shown(".stats"));
  t.$(".back").click();
  await flush();
  assert.deepEqual(t.tiles(), ["Favourites", "Recently played", "HIGH SCORES", "Sega Mega Drive", "Super Nintendo"]);
  assert.ok(t.shown(".search") && !t.shown(".stats"));
});

test("high scores: asked anew on each visit, each starting at today", async () => {
  const t = await scored();
  await t.open("HIGH SCORES");
  await range(t, "all");
  t.$(".back").click();
  await flush();
  await t.open("HIGH SCORES");
  assert.equal(t.asked("batocera/stats").length, 2);
  assert.equal(t.text(".board .h2"), "TODAY · TOP 10");
});

// --- the look --------------------------------------------------------------

test("the pixel font is declared once on the page", async () => {
  const t = await mount();
  const other = t.window.document.createElement("batocera-card");
  other.setConfig({ name: "Attic", entities: ENTITIES });
  t.window.document.body.appendChild(other);
  other.hass = { states: idleStates(), callService: () => Promise.resolve(), callWS: () => new Promise(() => {}) };
  const faces = t.window.document.head.querySelectorAll("#batocera-pixel-font");
  assert.equal(faces.length, 1);
  assert.match(faces[0].textContent, /url\("\/batocera\/fonts\/PressStart2P-Regular\.ttf"\)/);
});

test("motion stops for those who asked", async () => {
  const t = await mount();
  assert.match(t.$("style").textContent, /prefers-reduced-motion: reduce/);
});

for (const [name, fn] of tests) {
  try {
    await fn();
    console.log("ok  ", name);
  } catch (e) {
    failures++;
    console.log("FAIL", name, "\n     ", e.stack.split("\n").slice(0, 3).join("\n      "));
  }
}
await new Promise((r) => setTimeout(r, 20));
for (const window of windows) window.close();
if (failures) {
  console.log(`\n${failures} failed`);
  process.exit(1);
}
console.log(`\nall ${tests.length} passed`);
