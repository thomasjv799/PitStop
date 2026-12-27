// What Terraform's own tests (tests/contract.tftest.hcl) cannot see: the Worker,
// api.mjs and run.sh.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { scheduler } from "node:timers/promises";
import { forContainer } from "../src/forward.ts";
import { AUTH_MODES, PROCESSES } from "../src/processes.ts";

const IMAGE = `registry.cloudflare.com/0/pitstop@sha256:${"0".repeat(64)}`;

/** Runs a command against a stand-in for Cloudflare that answers with `routes`. */
async function run(t, command, { routes = {}, env = {}, input = "", interruptAt } = {}) {
  const requests = [];
  const server = createServer(async (request, response) => {
    let body = "";
    for await (const chunk of request) body += chunk;
    const what = `${request.method} ${request.url.replace("/accounts/acc", "")}`;
    requests.push(`${what} ${body}`.trim());
    const [status, result] = routes[what] ?? [404, null];
    response.writeHead(status, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ result, errors: status < 400 ? [] : [{ message: "refused" }] }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const child = spawn(command[0], command.slice(1), {
    detached: interruptAt !== undefined, // its own group, as at a terminal
    env: {
      PATH: process.env.PATH,
      CLOUDFLARE_API_BASE_URL: `http://127.0.0.1:${server.address().port}`,
      CLOUDFLARE_API_TOKEN: "the-token",
      CLOUDFLARE_ACCOUNT_ID: "acc",
      ...env,
    },
  });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) {
    stream.on("data", (chunk) => {
      output += chunk;
      if (!interruptAt || !output.includes(interruptAt)) return;
      interruptAt = undefined;
      process.kill(-child.pid, "SIGINT"); // what Ctrl-C does
    });
  }
  child.stdin.end(input);
  const status = await new Promise((resolve) => child.on("close", resolve));
  assert.doesNotMatch(output, /the-token/);
  return { status, output, requests };
}

const api = (t, args, options) => run(t, [process.execPath, new URL("../api.mjs", import.meta.url).pathname, ...args], options);

test("a secret is created once and changed after that, and never printed", async (t) => {
  const search = "GET /secrets_store/stores/s/secrets?per_page=100&search=p_KEY";
  const routes = { "GET /secrets_store/stores": [200, [{ id: "s" }]], [search]: [200, [{ id: "other", name: "p_KEY_2" }]] };
  routes["POST /secrets_store/stores/s/secrets"] = [200, []];
  const created = await api(t, ["secret", "p_KEY"], { routes, input: "value" });
  assert.equal(created.status, 0, created.output);
  assert.equal(
    created.requests.at(-1),
    'POST /secrets_store/stores/s/secrets [{"name":"p_KEY","value":"value","scopes":["workers"]}]',
  );

  routes[search][1].push({ id: "mine", name: "p_KEY" });
  routes["PATCH /secrets_store/stores/s/secrets/mine"] = [200, {}];
  const changed = await api(t, ["secret", "p_KEY"], { routes, input: "value" });
  assert.equal(changed.requests.at(-1), 'PATCH /secrets_store/stores/s/secrets/mine {"value":"value"}');
  assert.equal(created.output + changed.output, "");
});

test("an image Cloudflare cannot run stops the deployment", async (t) => {
  const path = "POST /containers/image-preparations";
  assert.equal((await api(t, ["prepare", IMAGE], { routes: { [path]: [200, { status: "ready" }] } })).status, 0);
  const refused = await api(t, ["prepare", IMAGE], { routes: { [path]: [200, { status: "error", reason: "too big" }] } });
  assert.equal(refused.status, 1);
  assert.match(refused.output, /too big/);
});

/** Runs run.sh in a copy of this folder, with a stand-in that records what Terraform is asked to do. */
async function runScript(t, goal, { processes = '["web"]', failing = "nothing", slow = "nothing", ...options } = {}) {
  const folder = mkdtempSync(join(tmpdir(), "pitstop-"));
  t.after(() => rmSync(folder, { recursive: true }));
  for (const name of ["run.sh", "api.mjs", "package.json", "package-lock.json"]) {
    cpSync(new URL(`../${name}`, import.meta.url), join(folder, name));
  }
  mkdirSync(join(folder, "node_modules/.bin"), { recursive: true });
  writeFileSync(join(folder, "node_modules/.package-lock.json"), "{}");
  writeFileSync(join(folder, "node_modules/.bin/esbuild"), "#!/bin/sh\n", { mode: 0o755 });
  mkdirSync(join(folder, "bin"));
  writeFileSync(
    join(folder, "bin/terraform"),
    `#!/bin/sh
echo "$*" >>"${folder}/calls"
case "$*" in
  *"${failing}"*) exit 1 ;;
  "${slow}"*) trap 'sleep 1; echo "state saved"; exit 1' INT; echo working >&2; sleep 5 & wait ;;
  plan* | apply* | destroy*) echo '  - author_email = "someone@demo.example" -> null' ;;
  console*) case "$(cat)" in *account*) echo '"acc"' ;; *) echo '"pitstop-production"' ;; esac ;;
  *"-raw target") echo cloudflare ;;
  *container_application) echo app ;;
  *"-json enabled_processes") echo '${processes}' ;;
esac
`,
    { mode: 0o755 },
  );
  const env = { PATH: `${join(folder, "bin")}:${process.env.PATH}`, ...options.env };
  const result = await run(t, ["bash", join(folder, "run.sh"), goal], { ...options, env });
  const calls = existsSync(join(folder, "calls")) ? readFileSync(join(folder, "calls"), "utf8") : "";
  return { ...result, calls };
}

const ACCOUNT = { "GET /containers/me": [200, {}] };
const LIST = "GET /containers/applications?name=pitstop-production";
const CONFIRMED = { CONFIRM: "cloudflare" };

test("destroy checks with Cloudflare that no container is left", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [200, [{ id: "theirs", name: "other" }]] };
  const { status, output, requests } = await runScript(t, "destroy", { routes, env: CONFIRMED });
  assert.equal(status, 0, output);
  // By name, and by the id it had in the state.
  assert.deepEqual(requests.slice(-2), [LIST, "GET /containers/applications/app"]);
});

test("a container left behind is reported", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [200, [{ id: "ours", name: "pitstop-production" }, { id: "theirs", name: "other" }]] };
  const { status, output } = await runScript(t, "destroy", { routes, env: CONFIRMED });
  assert.equal(status, 1);
  assert.match(output, /still billed: ours /);
});

test("a container is reported even when Terraform failed", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [200, [{ id: "ours", name: "pitstop-production" }]] };
  const { status, output } = await runScript(t, "destroy", { routes, env: CONFIRMED, failing: "destroy" });
  assert.equal(status, 1);
  assert.match(output, /still billed: ours /);
});

test("a failed destroy fails, with no container left either", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [200, []] };
  const { status, output } = await runScript(t, "destroy", { routes, env: CONFIRMED, failing: "destroy" });
  assert.equal(status, 1);
  assert.match(output, /not everything was deleted/);
});

test("Ctrl-C lets Terraform save its state, and still looks for a container", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [200, [{ id: "ours", name: "pitstop-production" }]] };
  const { status, output } = await runScript(t, "destroy", { routes, env: CONFIRMED, slow: "destroy", interruptAt: "working" });
  assert.equal(status, 1);
  assert.match(output, /state saved/);
  assert.match(output, /still billed: ours /);
});

test("destroy does not claim success when it could not look", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [403, null] };
  const { status, output } = await runScript(t, "destroy", { routes, env: CONFIRMED });
  assert.equal(status, 1);
  assert.match(output, /could not check for containers left behind/);
});

test("nothing is destroyed without a yes", async (t) => {
  const { status, calls } = await runScript(t, "destroy", { input: "aws\n" });
  assert.equal(status, 1);
  assert.equal(calls, "");
});

for (const goal of ["deploy", "destroy"]) {
  test(`${goal} from CI needs shared state`, async (t) => {
    const { status, output, calls } = await runScript(t, goal, { env: { ...CONFIRMED, CI: "true" } });
    assert.equal(status, 1);
    assert.match(output, /TF_BACKEND_CONFIG/);
    assert.equal(calls, "");
  });
}

test("an image Terraform would refuse is replaced in a plan, and said so", async (t) => {
  const env = { IMAGE: "ghcr.io/demo/pitstop:abc123" };
  const { status, output, calls } = await runScript(t, "plan", { routes: ACCOUNT, env });
  assert.equal(status, 0, output);
  assert.match(output, /copied to Cloudflare's registry on deploy/);
  assert.match(calls, /^plan .*image=ghcr\.io.* -var image=registry\.cloudflare\.com\/0\/not-copied-yet@/m);
});

test("a digest in Cloudflare's registry is deployed as it is", async (t) => {
  const routes = { ...ACCOUNT, "POST /containers/image-preparations": [200, { status: "ready" }] };
  const { status, output, calls } = await runScript(t, "deploy", { routes, env: { IMAGE } });
  assert.equal(status, 0, output);
  assert.match(calls, /^apply /m);
  assert.doesNotMatch(calls, /not-copied-yet/);
});

test("an image given Terraform's way is used too", async (t) => {
  const prepare = "POST /containers/image-preparations";
  const routes = { ...ACCOUNT, [prepare]: [200, { status: "ready" }] };
  const { status, output, requests } = await runScript(t, "deploy", { routes, env: { TF_VAR_image: IMAGE } });
  assert.equal(status, 0, output);
  assert.equal(requests.at(-1), `${prepare} {"image":"${IMAGE}"}`);
});

test("whose token it was does not reach the log, and a failure still counts", async (t) => {
  const routes = { ...ACCOUNT, [LIST]: [200, []], "POST /containers/image-preparations": [200, { status: "ready" }] };
  const env = { ...CONFIRMED, IMAGE };
  for (const goal of ["plan", "deploy", "destroy"]) {
    const { status, output } = await runScript(t, goal, { routes, env });
    assert.equal(status, 0, output);
    assert.match(output, /author_email = "\(hidden\)" -> null/);
    assert.doesNotMatch(output, /someone@/);
  }
  assert.equal((await runScript(t, "plan", { routes, env, failing: "plan" })).status, 1);
  assert.equal((await runScript(t, "deploy", { routes, env, failing: "apply" })).status, 1);
});

test("status with the web app off is not a failure", async (t) => {
  const { status, output } = await runScript(t, "status", { processes: '["bots"]' });
  assert.equal(status, 0, output);
});

/** The Worker's class, with a container that only records what happens to it. */
async function bot({ version, secret = async () => "value" }) {
  registerHooks({
    resolve: (name, context, next) =>
      name === "cloudflare:workers"
        ? { url: "data:text/javascript,export class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }", shortCircuit: true }
        : next(name, context),
  });
  globalThis.scheduler = { wait: (ms) => scheduler.wait(ms, { ref: false }) }; // Cloudflare has it as a global
  const { Process } = await import("../src/index.ts");
  const events = [];
  const container = {
    running: version !== undefined,
    start({ env }) {
      assert.ok(!this.running, "started twice");
      this.running = true;
      events.push(`start with ${Object.keys(env).filter((name) => PROCESSES.bots.secrets.includes(name))}`);
    },
    signal() {
      this.running = false;
      events.push("stop");
    },
    monitor: async () => {},
    setInactivityTimeout: async () => {},
  };
  const stored = new Map([["version", version]]);
  const storage = { get: async (key) => stored.get(key), put: async (key, value) => void stored.set(key, value) };
  const env = { VERSION: { id: "new" }, IMAGE, SESSION_SECRET: { get: secret } };
  for (const name of PROCESSES.bots.secrets) env[name] = { get: secret };
  const ctx = { container, storage, id: { name: "bots" }, blockConcurrencyWhile: (run) => run() };
  return { process: new Process(ctx, env), container, events };
}

const STARTED = `start with ${PROCESSES.bots.secrets}`;

test("overlapping ticks start one bot, and a later one leaves it alone", async () => {
  const { process, events } = await bot({});
  await Promise.all([process.keepAlive(), process.keepAlive()]);
  await process.keepAlive();
  assert.deepEqual(events, [STARTED]);
});

test("a bot from an older version is stopped before the new one starts", async () => {
  const { process, events } = await bot({ version: "old" });
  await Promise.all([process.keepAlive(), process.keepAlive()]);
  assert.deepEqual(events, ["stop", STARTED]);
});

test("a secret that cannot be read leaves the old bot running", async () => {
  const { process, container, events } = await bot({ version: "old", secret: () => Promise.reject(new Error("gone")) });
  await assert.rejects(process.keepAlive(), /gone/);
  assert.deepEqual([container.running, events], [true, []]);
});

test("each process gets only its own secrets", () => {
  assert.ok(!PROCESSES.web.secrets.includes("DISCORD_BOT_TOKEN"));
  assert.ok(!PROCESSES.bots.secrets.includes("SESSION_SECRET"));
});

test("the bot outlives several missed ticks", () => {
  assert.ok(PROCESSES.bots.idleMinutes >= 15);
});

test("the Worker refuses the passwordless sign-in modes too", () => {
  assert.deepEqual(AUTH_MODES, ["google", "oidc"]);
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
