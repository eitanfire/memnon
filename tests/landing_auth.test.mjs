import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const html = readFileSync(new URL("../public/index.html", import.meta.url), "utf8");
const match = html.match(/onAuthStateChanged\(auth, async \(user\) => \{([\s\S]*?)\n      \}\);/);
assert.ok(match, "landing auth callback exists");
const runCallback = new Function(
  "user", "fetch", "window", "trackAnalytics", "API", "routes", "showAuthMessage", "console",
  `return (async () => {${match[1]}})();`,
);

function run({ profile, responseOk = true, error = null }) {
  const calls = [];
  const messages = [];
  const window = { location: { href: "https://memnon.app/" } };
  const user = { getIdToken: async () => "synthetic-id-token" };
  const fetch = async (url, options) => {
    calls.push({ url, options });
    if (error) throw error;
    return { ok: responseOk, status: 503, json: async () => profile };
  };
  return runCallback(
    user, fetch, window, () => {}, "/api",
    { setup: "/setup", today: "/today" },
    (message) => messages.push(message), { error: () => {} },
  ).then(() => ({ calls, messages, window }));
}

test("landing routes an established profile using the authenticated API", async () => {
  const result = await run({ profile: { drive_connected: true, lane: "teacher" } });
  assert.equal(result.calls[0].url, "/api/me");
  assert.equal(result.calls[0].options.headers.Authorization, "Bearer synthetic-id-token");
  assert.equal(result.window.location.href, "/today");
  assert.deepEqual(result.messages, []);
});

test("landing routes an incomplete profile to setup", async () => {
  const result = await run({ profile: { drive_connected: true } });
  assert.equal(result.window.location.href, "/setup");
});

test("landing keeps the user on the page when profile loading fails", async () => {
  for (const input of [{ responseOk: false }, { error: new Error("network") }]) {
    const result = await run(input);
    assert.equal(result.window.location.href, "https://memnon.app/");
    assert.match(result.messages[0], /could not be loaded/);
  }
});
