/**
 * Engine probe: run the card against a real, throwaway Home Assistant.
 *
 * The card's flat projection, timed flights, relief and label filtering all
 * ride on Home Assistant's own map component and its map engine. The Python
 * suite cannot see that coupling, so this probe does: it boots Home
 * Assistant with the integration, opens a dashboard with the card in a real
 * browser and checks that the engine the card reaches is there and set to
 * the projection the card asked for. A rename in a future Home Assistant
 * release fails here instead of on someone's television.
 *
 * Run from the repository root:
 *
 *   npm i playwright && npx playwright install chromium
 *   python3 -m venv /tmp/ha-probe
 *   /tmp/ha-probe/bin/pip install homeassistant home-assistant-frontend
 *   HA_PYTHON=/tmp/ha-probe/bin/python node scripts/ci_probe.mjs
 *
 * Environment: HA_PYTHON (python with Home Assistant installed; Home
 * Assistant refuses to start outside a virtual environment or container),
 * PROBE_TIMEOUT (HA startup, default 180000 ms),
 * PROBE_SCREENSHOT (where a failure screenshot goes, default
 * probe-failure.png in the repository root).
 *
 * Exits 0 when the engine answers and the projection matches, 1 otherwise.
 */

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PY = process.env.HA_PYTHON || "python3";
// Home Assistant's own port. Setting another one in configuration.yaml makes
// Home Assistant 2026.11 and later ask for confirmation and undo it after
// five minutes, so the probe leaves the http section alone.
const PORT = 8123;
const BASE = `http://127.0.0.1:${PORT}`;
const CLIENT_ID = `${BASE}/`;
const START_TIMEOUT = Number(process.env.PROBE_TIMEOUT || 180000);
const PAGE_TIMEOUT = 60000;
const SCREENSHOT = process.env.PROBE_SCREENSHOT || path.join(ROOT, "probe-failure.png");

// ----- Home Assistant -------------------------------------------------------

const base = fs.mkdtempSync(path.join(os.tmpdir(), "travelmap-probe-"));
const configDir = path.join(base, "config");
const tripsDir = path.join(configDir, "media", "trips");
fs.mkdirSync(path.join(configDir, "custom_components"), { recursive: true });
fs.cpSync(
  path.join(ROOT, "custom_components", "travelmap"),
  path.join(configDir, "custom_components", "travelmap"),
  { recursive: true },
);
fs.mkdirSync(path.join(tripsDir, "probe-trip", "probe-place"), { recursive: true });
fs.writeFileSync(
  path.join(tripsDir, "probe-trip", "trip.yaml"),
  "title: Probe\ncountry: Testland\nstart: 2026-01-01\nplaces:\n  probe-place:\n    lat: 52.37\n    lon: 4.90\n",
);
fs.writeFileSync(
  path.join(configDir, "configuration.yaml"),
  [
    "default_config:",
    "history:",
    "frontend:",
    "lovelace:",
    "  mode: storage",
    "",
  ].join("\n"),
);

const hass = spawn(PY, ["-m", "homeassistant", "-c", configDir], {
  stdio: ["ignore", "inherit", "inherit"],
});

let accessToken = "";

async function api(pathname, options = {}, token = true) {
  const headers = { ...(options.headers || {}) };
  if (token && accessToken) headers.Authorization = `Bearer ${accessToken}`;
  const response = await fetch(`${BASE}${pathname}`, { ...options, headers });
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    /* not JSON; the raw text is kept below */
  }
  if (!response.ok) {
    throw new Error(`${options.method || "GET"} ${pathname} -> ${response.status}: ${text.slice(0, 400)}`);
  }
  return data;
}

async function waitForHass() {
  const deadline = Date.now() + START_TIMEOUT;
  for (;;) {
    try {
      const response = await fetch(`${BASE}/api/onboarding`);
      if (response.ok) return;
    } catch {
      /* not up yet */
    }
    if (hass.exitCode !== null) throw new Error(`Home Assistant exited with ${hass.exitCode}`);
    if (Date.now() > deadline) throw new Error("Home Assistant did not start in time");
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

async function onboard() {
  const steps = await api("/api/onboarding", {}, false);
  if (steps.find((step) => step.step === "user")?.done) {
    throw new Error("fresh instance expected: the user step is already done");
  }
  const created = await api(
    "/api/onboarding/users",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: "Probe",
        username: "probe",
        password: "probe-probe-probe",
        client_id: CLIENT_ID,
        language: "en",
      }),
    },
    false,
  );
  const tokens = await api(
    "/auth/token",
    {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        code: created.auth_code,
        client_id: CLIENT_ID,
      }),
    },
    false,
  );
  accessToken = tokens.access_token;
  await api("/api/onboarding/core_config", { method: "POST" });
  await api("/api/onboarding/analytics", { method: "POST" });
  await api(
    "/api/onboarding/integration",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client_id: CLIENT_ID, redirect_uri: `${BASE}/lovelace` }),
    },
  );
}

async function addIntegration() {
  const flows = await fetch(`${BASE}/api/config/config_entries/flow`, {
    method: "POST",
    headers: { Authorization: `Bearer ${accessToken}`, "Content-Type": "application/json" },
    body: JSON.stringify({ handler: "travelmap" }),
  });
  const started = await flows.json();
  if (!flows.ok || !started.flow_id) throw new Error(`flow start failed: ${JSON.stringify(started)}`);
  const response = await fetch(`${BASE}/api/config/config_entries/flow/${started.flow_id}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${accessToken}`, "Content-Type": "application/json" },
    body: JSON.stringify({ path: tripsDir }),
  });
  const result = await response.json();
  if (!response.ok || result.type !== "create_entry") {
    throw new Error(`config flow failed: ${JSON.stringify(result)}`);
  }
}

/** Run websocket commands in order and return their results. */
async function websocket(commands) {
  const socket = new WebSocket(`ws://127.0.0.1:${PORT}/api/websocket`);
  const results = [];
  let id = 0;
  await new Promise((resolve, reject) => {
    const next = () => {
      if (id === commands.length) {
        resolve();
        return;
      }
      id += 1;
      socket.send(JSON.stringify({ id, ...commands[id - 1] }));
    };
    socket.addEventListener("error", () => reject(new Error("websocket error")));
    socket.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      if (message.type === "auth_required") {
        socket.send(JSON.stringify({ type: "auth", access_token: accessToken }));
      } else if (message.type === "auth_ok") {
        next();
      } else if (message.type === "auth_invalid") {
        reject(new Error(`websocket auth failed: ${message.message}`));
      } else if (message.type === "result" && message.id === id) {
        if (!message.success) {
          reject(new Error(`${commands[id - 1].type} failed: ${JSON.stringify(message.error)}`));
          return;
        }
        results.push(message.result);
        next();
      }
    });
  });
  socket.close();
  return results;
}

async function addDashboard() {
  // Dashboards are made over the websocket API; there is no REST endpoint.
  await websocket([
    {
      type: "lovelace/dashboards/create",
      url_path: "travelmap-probe",
      title: "Probe",
      mode: "storage",
      show_in_sidebar: false,
      require_admin: false,
    },
    {
      type: "lovelace/config/save",
      url_path: "travelmap-probe",
      config: {
        views: [
          {
            title: "Probe",
            panel: true,
            cards: [{ type: "custom:travelmap-card", height: "480px" }],
          },
        ],
      },
    },
  ]);
}

// ----- Browser ----------------------------------------------------------------

let browser = null;
const logs = [];
let result = null;
try {
  await waitForHass();
  await onboard();
  await addIntegration();
  await addDashboard();

  browser = await chromium.launch();
  const context = await browser.newContext();
  await context.addInitScript(
    (a) => {
      localStorage.setItem(
        "hassTokens",
        JSON.stringify({
          access_token: a.token,
          token_type: "Bearer",
          expires_in: 1800,
          hassUrl: a.base,
          clientId: null,
          expires: Date.now() + 1e12,
          refresh_token: "",
        }),
      );
    },
    { base: BASE, token: accessToken },
  );
  const page = await context.newPage();
  page.on("console", (message) => logs.push(`${message.type()}: ${message.text()}`));
  await page.goto(`${BASE}/travelmap-probe/0`, { waitUntil: "domcontentloaded" });
  // The card sets the projection once the map style has loaded, so wait for
  // the state it is meant to reach; on a timeout, report the last one seen.
  try {
    const handle = await page.waitForFunction(
      () => {
        const stack = [document];
        while (stack.length) {
          const node = stack.pop();
          const card = node.querySelector("travelmap-card");
          if (card && card._engineMap) {
            const engine = card._engineMap();
            if (engine) {
              const projection = engine.getProjection ? engine.getProjection() : undefined;
              const state = {
                projection: projection ? projection.type : "unknown",
                markers: card._markers ? card._markers.size : -1,
              };
              window.__travelmapProbe = state;
              return state.projection === "mercator" && state.markers >= 1 ? state : null;
            }
          }
          for (const element of node.querySelectorAll("*")) {
            if (element.shadowRoot) stack.push(element.shadowRoot);
          }
        }
        return null;
      },
      null,
      { timeout: PAGE_TIMEOUT },
    );
    // waitForFunction hands back a handle to the value, not the value itself.
    result = await handle.jsonValue();
    await handle.dispose();
  } catch (err) {
    const last = await page.evaluate(() => window.__travelmapProbe ?? null);
    throw new Error(
      last
        ? `unexpected page state after ${PAGE_TIMEOUT} ms: ${JSON.stringify(last)}`
        : `the card never reached its map engine (${err.message})`,
    );
  }
  console.log(`PROBE OK: engine reachable, projection mercator, ${result.markers} marker(s).`);
} catch (err) {
  console.error("PROBE FAILED:", err.message);
  console.error(logs.slice(-40).join("\n"));
  try {
    const pages = browser && browser.contexts()[0] ? browser.contexts()[0].pages() : [];
    if (pages.length) {
      await pages[0].screenshot({ path: SCREENSHOT, fullPage: true });
      console.error(`screenshot: ${SCREENSHOT}`);
    }
  } catch {
    /* the screenshot is best effort */
  }
  process.exitCode = 1;
} finally {
  if (browser) await browser.close();
  hass.kill("SIGTERM");
  fs.rmSync(base, { recursive: true, force: true });
}
