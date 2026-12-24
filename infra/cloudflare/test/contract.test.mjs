import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { outputs, readBase, readSettings, render, secretsFor } from "../render.mjs";
import { forContainer } from "../src/forward.ts";
import { PROCESSES } from "../src/processes.ts";

const DIGEST = `registry.cloudflare.com/0/pitstop@sha256:${"0".repeat(64)}`;
const MINIMUM = { IMAGE: "ghcr.io/demo/pitstop:abc123", ADMIN_EMAIL: "owner@demo.example" };
const config = (extra = {}) => render(readBase(), readSettings({ ...MINIMUM, ...extra }), "../../");

test("only the web app is on by default", () => {
  const settings = readSettings(MINIMUM);
  assert.deepEqual(outputs(settings), { web_url: "", target: "cloudflare", enabled_processes: ["web"] });
  assert.equal(config().vars.ENABLED, "web");
  // Present and empty: a missing list would leave an old schedule running.
  assert.deepEqual(config().triggers.crons, []);
});

test("bots and sweep can be enabled", () => {
  const both = config({ ENABLE_BOTS: "true", ENABLE_SWEEP: "true" });
  assert.equal(both.vars.ENABLED, "web,bots,sweep");
  assert.deepEqual(both.triggers.crons, ["*/5 * * * *", "30 1 * * *"]);
});

test("the bot outlives several missed ticks", () => {
  assert.ok(PROCESSES.bots.idleMinutes >= 15);
});

for (const mode of ["dev", "mock", "anything-else"]) {
  test(`AUTH_MODE=${mode} is refused`, () => {
    assert.throws(() => readSettings({ ...MINIMUM, AUTH_MODE: mode }), /AUTH_MODE must be google or oidc/);
  });
}

test("every missing setting is named at once", () => {
  assert.throws(() => readSettings({ AUTH_MODE: "oidc" }), (error) => {
    for (const name of ["IMAGE", "ADMIN_EMAIL", "OIDC_ISSUER"]) assert.match(error.message, new RegExp(name));
    return true;
  });
});

test("a blank value counts as absent", () => {
  const settings = readSettings({ ...MINIMUM, AUTH_MODE: "", ENABLE_BOTS: " " });
  assert.equal(settings.authMode, "google");
  assert.equal(settings.bots, false);
  assert.equal(readSettings({ ...MINIMUM, DOMAIN: "", TF_VAR_domain: "a.demo.example" }).domain, "a.demo.example");
});

/** Runs run.sh in a copy of this folder, with a stand-in that records what Wrangler is asked to do. */
function runScript(t, goal, { env = {}, file = "", failing = "nothing", ours = "pitstop-production" } = {}) {
  const folder = mkdtempSync(join(tmpdir(), "pitstop-"));
  t.after(() => rmSync(folder, { recursive: true }));
  for (const name of ["run.sh", "render.mjs", "src", "wrangler.base.jsonc", "package-lock.json"]) {
    cpSync(new URL(`../${name}`, import.meta.url), join(folder, name), { recursive: true });
  }
  mkdirSync(join(folder, "node_modules/.bin"), { recursive: true });
  writeFileSync(join(folder, "node_modules/.package-lock.json"), "{}");
  writeFileSync(join(folder, "settings.env"), file);
  const containers = [{ id: "ours", name: ours }, { id: "theirs", name: "other" }];
  writeFileSync(
    join(folder, "node_modules/.bin/wrangler"),
    `#!/bin/sh
echo "$*" >>calls
case "$*" in *"${failing}"*) exit 1 ;; "containers list"*) echo '${JSON.stringify(containers)}' ;; esac
`,
    { mode: 0o755 },
  );
  const { status, stdout, stderr } = spawnSync("bash", [join(folder, "run.sh"), goal], {
    env: { PATH: process.env.PATH, ...env },
    encoding: "utf8",
  });
  let calls = "";
  try {
    calls = readFileSync(join(folder, "calls"), "utf8");
  } catch {
    // Wrangler was never asked for anything.
  }
  return { status, stdout, stderr, calls };
}

test("destroy also deletes this deployment's containers, which Wrangler leaves billed", (t) => {
  const { status, calls } = runScript(t, "destroy", { env: { ...MINIMUM, CONFIRM: "cloudflare" } });
  assert.equal(status, 0);
  assert.match(calls, /^delete /m);
  assert.match(calls, /^containers delete ours /m);
  assert.doesNotMatch(calls, /theirs/);
});

test("destroy touches nothing when it cannot see the containers", (t) => {
  const env = { ...MINIMUM, CONFIRM: "cloudflare" };
  const { status, calls } = runScript(t, "destroy", { env, failing: "containers list" });
  assert.equal(status, 1);
  assert.doesNotMatch(calls, /delete/);
});

test("destroy says so when it finds no container of its own", (t) => {
  const { stderr, calls } = runScript(t, "destroy", { env: { ...MINIMUM, CONFIRM: "cloudflare" }, ours: "another" });
  assert.match(stderr, /no container named pitstop-production was found/);
  assert.doesNotMatch(calls, /containers delete/);
});

test("a container that would not go is reported", (t) => {
  const env = { ...MINIMUM, CONFIRM: "cloudflare" };
  const { status, stderr } = runScript(t, "destroy", { env, failing: "containers delete" });
  assert.equal(status, 1);
  assert.match(stderr, /could not delete: container ours/);
});

test("status with the web app off is not a failure", (t) => {
  const { status, stderr } = runScript(t, "status", { env: { ...MINIMUM, ENABLE_WEB: "false", ENABLE_BOTS: "true" } });
  assert.equal(status, 0, stderr);
});

test("a blank variable does not hide the settings file", (t) => {
  const file = "IMAGE=a:b\nADMIN_EMAIL=owner@demo.example\nDOMAIN=fleet.demo.example\n";
  const { stdout, stderr } = runScript(t, "output", { file, env: { IMAGE: "", DOMAIN: "" } });
  assert.match(stdout, /https:\/\/fleet\.demo\.example/, stderr);
});

test("secrets are named, never carried", () => {
  const everything = { ENABLE_BOTS: "true", ENABLE_SWEEP: "true" };
  const names = [...secretsFor(readSettings({ ...MINIMUM, ...everything })), "RESEND_API_KEY"];
  assert.equal(names.length, 8);
  const values = Object.fromEntries(names.map((name) => [name, `leak-${name}`]));
  const settings = readSettings({ ...MINIMUM, ...everything, ...values });
  assert.doesNotMatch(JSON.stringify([settings, render(readBase(), settings, ""), outputs(settings)]), /leak-/);
});

test("each process gets only its own secrets", () => {
  assert.ok(!PROCESSES.web.secrets.includes("DISCORD_BOT_TOKEN"));
  assert.ok(!PROCESSES.bots.secrets.includes("SESSION_SECRET"));
});

test("a custom domain is the only address and fixes the callback", () => {
  const custom = config({ DOMAIN: "fleet.demo.example" });
  assert.equal(custom.workers_dev, false);
  assert.deepEqual(custom.routes, [{ pattern: "fleet.demo.example", custom_domain: true }]);
  assert.equal(custom.vars.OIDC_REDIRECT_URI, "https://fleet.demo.example/auth/callback");
});

test("with the web app off there is no address", () => {
  const off = config({ ENABLE_WEB: "false", ENABLE_BOTS: "true", DOMAIN: "fleet.demo.example" });
  assert.equal(off.workers_dev, false);
  assert.deepEqual(off.routes, []);
});

test("any image reference works", () => {
  assert.deepEqual(config().containers[0].images.app, {
    dockerfile: "../../Dockerfile",
    build_vars: { IMAGE: "ghcr.io/demo/pitstop:abc123" },
  });
  assert.deepEqual(config({ IMAGE: DIGEST }).containers[0].images.app, { image: DIGEST });
});

test("a visitor cannot forge where they came from", () => {
  const seen = forContainer(
    new Request("https://fleet.demo.example/login?x=1", {
      headers: {
        "X-Forwarded-Proto": "http",
        "X-Forwarded-For": "10.0.0.1",
        "X-Forwarded-Host": "evil.example",
        Forwarded: "for=10.0.0.1;proto=http",
        "CF-Connecting-IP": "203.0.113.9",
        Cookie: "session=abc",
      },
    }),
  );
  // Same host, so the app builds the right callback; plain http inside.
  assert.equal(seen.url, "http://fleet.demo.example/login?x=1");
  assert.equal(seen.headers.get("X-Forwarded-Proto"), "https");
  assert.equal(seen.headers.get("X-Forwarded-For"), "203.0.113.9");
  assert.equal(seen.headers.get("X-Forwarded-Host"), null);
  assert.equal(seen.headers.get("Forwarded"), null);
  assert.equal(seen.headers.get("Cookie"), "session=abc");
  assert.equal(seen.redirect, "manual");
});

test("a form post keeps its method and body", async () => {
  const seen = forContainer(new Request("https://fleet.demo.example/x", { method: "POST", body: "a=1" }));
  assert.equal(seen.method, "POST");
  assert.equal(await seen.text(), "a=1");
});

test("versions are pinned", () => {
  const { devDependencies } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url)));
  for (const version of Object.values(devDependencies)) assert.match(version, /^\d/);
});
