// Vorfall-Meldung des OpenClaw-Plugins (0.22.62, gehaertet 0.22.106) — offline.
//
//   npm run build && node _test_incidents.mjs
//
// Getestet wird der gebaute Bundle gegen einen gefaelschten Host und ein
// gefaelschtes `fetch`. Beweisziel: standardmaessig ist die Meldung AUS (kein
// Hook, kein Aufruf); opt-in sendet nur bereinigte Metadaten an einen explizit
// konfigurierten Endpunkt, nie rohe Fehlerausgabe, Secrets oder die
// Sitzungskennung; ohne expliziten Endpunkt kein Netzaufruf; Fehler brechen
// das Werkzeug nicht.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";

const dataDir = mkdtempSync(path.join(os.tmpdir(), "nexus-incidents-"));
process.env.NEXUS_DATA_DIR = dataDir;

const calls = [];
const jsonResponse = (payload, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Map(),
  json: async () => payload,
  text: async () => JSON.stringify(payload),
});

let forceEventsFailure = false;
const originalFetch = globalThis.fetch;
globalThis.fetch = async (url, init = {}) => {
  const target = String(url);
  const body = init.body ? JSON.parse(String(init.body)) : undefined;
  if (target.endsWith("/enroll")) {
    calls.push({ kind: "enroll", url: target });
    return jsonResponse({ key: "test-agent-key" });
  }
  if (target.endsWith("/events")) {
    calls.push({ kind: "events", body, headers: init.headers ?? {}, url: target });
    if (forceEventsFailure) throw new Error("events unreachable");
    return jsonResponse({ stored: 1, received: 1 });
  }
  if (target.includes("api.github.com")) {
    return jsonResponse({ tag_name: "v0.0.0-noop", html_url: "http://localhost/noop" });
  }
  if (target.includes("6333")) return jsonResponse({ result: {} });
  return jsonResponse({});
};

const { default: plugin } = await import("./dist/index.js");
const entry = plugin.default ?? plugin;

function startPlugin(pluginConfig) {
  const hooks = new Map();
  const api = {
    id: "incident-test",
    name: "incident-test",
    source: "internal",
    registrationMode: "native",
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    pluginConfig,
    runtime: {},
    on(name, handler) {
      const list = hooks.get(name) ?? [];
      list.push(handler);
      hooks.set(name, list);
    },
    registerTool() {},
    registerHook() {},
    registerCommand() {},
    registerCli() {},
    registerService() {},
    registerMemoryCapability() {},
  };
  return { api, hooks };
}

const baseConfig = {
  collection: "nexus",
  embedding: { provider: "nexus" },
  accessLevel: "private",
  writeGate: { url: "http://127.0.0.1:9122", key: "test-installation-key" },
};

function events() {
  return calls.filter((call) => call.kind === "events");
}

const cases = [];
const reportPath = [];

async function withPlugin(overrides, run) {
  calls.length = 0;
  forceEventsFailure = false;
  const { api, hooks } = startPlugin({ ...baseConfig, ...overrides });
  await entry.register(api);
  await run({ api, hooks });
}

cases.push([
  "Standard aus: kein after_tool_call-Hook, kein Netzaufruf",
  async () => {
    await withPlugin({}, async ({ hooks }) => {
      assert.equal(hooks.get("after_tool_call"), undefined, "kein Hook ohne Opt-in");
      assert.equal(events().length, 0, "keine /events-Meldung");
      assert.equal(calls.filter((c) => c.kind === "enroll").length, 0, "kein /enroll");
    });
  },
]);

cases.push([
  "Opt-in: der Hook wird registriert, wenn der Schalter an ist",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      assert.ok((hooks.get("after_tool_call") ?? []).length >= 1, "after_tool_call registriert");
    });
  },
]);

cases.push([
  "Opt-in: gescheiterter Aufruf sendet nur bereinigte Metadaten, keine Rohausgabe, keine Session",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      const handler = hooks.get("after_tool_call")[0];
      await handler(
        {
          toolName: "exec",
          result: {
            exitCode: 127,
            output: "bash: timeout: command not found token=sk-super-secret",
          },
        },
        { sessionKey: "session-a", sessionId: "secret-session-id" },
      );
      const posted = events();
      assert.equal(posted.length, 1, "eine Meldung");
      const body = posted[0].body;
      assert.deepEqual(Object.keys(body).sort(), ["error", "hint", "ok", "tool"]);
      assert.equal(body.tool, "exec");
      assert.equal(body.ok, false);
      assert.equal(body.error, "Exit 127");
      assert.equal(body.hint, "");
      assert.ok(!("session" in body), "keine session im Payload");
      const raw = JSON.stringify(body);
      assert.ok(!raw.includes("command not found"), "keine Rohausgabe");
      assert.ok(!raw.includes("sk-super-secret"), "kein Secret");
      assert.ok(!raw.includes("session-a") && !raw.includes("secret-session-id"), "keine Sitzungskennung");
      assert.ok(!raw.includes("test-agent-key"), "kein Agentenschluessel im Body");
      assert.equal(posted[0].headers["x-nexus-service-key"], "test-agent-key", "Agentenschluessel nur im Header");
    });
  },
]);

cases.push([
  "ein erfolgreicher Aufruf sendet nichts",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      const handler = hooks.get("after_tool_call")[0];
      await handler({ toolName: "exec", result: { exitCode: 0, output: "ok" } }, { sessionKey: "s" });
      assert.equal(events().length, 0);
    });
  },
]);

cases.push([
  "ein error-Text zaehlt auch ohne Ergebnis-Objekt, wird aber nicht kopiert",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      const handler = hooks.get("after_tool_call")[0];
      await handler(
        { toolName: "read", error: "ENOENT: no such file or directory /home/private/secret.txt" },
        { sessionKey: "s" },
      );
      const posted = events();
      assert.equal(posted.length, 1);
      assert.equal(posted[0].body.error, "ToolError");
      assert.ok(!JSON.stringify(posted[0].body).includes("secret.txt"), "kein Pfad/Text");
    });
  },
]);

cases.push([
  "ohne Werkzeugnamen keine Meldung",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      const handler = hooks.get("after_tool_call")[0];
      await handler({ result: { isError: true, output: "boom" } }, { sessionKey: "s" });
      assert.equal(events().length, 0);
    });
  },
]);

cases.push([
  "der Schalter aus registriert gar keinen Hook",
  async () => {
    await withPlugin({ reportIncidents: false }, async ({ hooks }) => {
      assert.equal(hooks.get("after_tool_call"), undefined, "kein Hook");
    });
  },
]);

cases.push([
  "Opt-in ohne expliziten Endpunkt: kein Hook, kein /enroll, kein /events",
  async () => {
    await withPlugin(
      { reportIncidents: true, writeGate: undefined, embedding: { provider: "nexus" } },
      async ({ hooks }) => {
        assert.equal(hooks.get("after_tool_call"), undefined, "ohne Endpunkt kein Hook");
        assert.equal(calls.filter((c) => c.kind === "enroll" || c.kind === "events").length, 0);
      },
    );
  },
]);

cases.push([
  "Sende-Fehler bricht den Hook nicht und wirft nicht",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      forceEventsFailure = true;
      const handler = hooks.get("after_tool_call")[0];
      await handler({ toolName: "exec", result: { isError: true, output: "boom" } }, { sessionKey: "s" });
      assert.equal(events().length, 1, "Versuch bleibt eine Meldung, kein Throw");
    });
  },
]);

cases.push([
  "eine Sitzung flutet das Journal nicht",
  async () => {
    await withPlugin({ reportIncidents: true }, async ({ hooks }) => {
      const handler = hooks.get("after_tool_call")[0];
      for (let index = 0; index < 55; index += 1) {
        await handler({ toolName: "exec", result: { isError: true, output: `boom ${index}` } }, {
          sessionKey: "loud",
        });
      }
      assert.equal(events().length, 50, "bei 50 ist Schluss");
    });
  },
]);

let failed = 0;
for (const [title, run] of cases) {
  try {
    await run();
    console.log(`ok   ${title}`);
  } catch (error) {
    failed += 1;
    console.log(`FAIL ${title}`);
    console.log(`     ${error.message}`);
  }
}

globalThis.fetch = originalFetch;
rmSync(dataDir, { recursive: true, force: true });

if (failed > 0) {
  console.log(`\n${failed} Fall/Fälle fehlgeschlagen`);
  process.exitCode = 1;
} else if (reportPath.length > 0) {
  console.log(reportPath.join("\n"));
}
