// The few Cloudflare calls around a deployment that neither Terraform nor
// Wrangler makes in a usable way. run.sh calls this; the token comes from the
// environment and is never printed.
//   node api.mjs check               is the token good for this account?
//   node api.mjs secret <NAME>       store the value on standard input
//   node api.mjs prepare <image>     wait until Cloudflare can start the image
//   node api.mjs left <name> [<id>]  print container applications that still exist

const { CLOUDFLARE_ACCOUNT_ID: account, CLOUDFLARE_API_TOKEN: token } = process.env;
// The variable Wrangler uses too.
const base = process.env.CLOUDFLARE_API_BASE_URL || "https://api.cloudflare.com/client/v4";

/** The result, or undefined for something that does not exist. */
async function call(method, path, body) {
  const response = await fetch(`${base}/accounts/${account}${path}`, {
    method,
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (method === "GET" && response.status === 404) return undefined;
  const answer = await response.json().catch(() => ({}));
  if (!response.ok) {
    const why = answer.errors?.map((e) => e.message).join("; ") || "no reason given";
    throw new Error(`${method} ${path} answered ${response.status}: ${why}`);
  }
  return answer.result;
}

const commands = {
  async check() {
    if (!(await call("GET", "/containers/me"))) throw new Error("this account has no Containers");
  },

  async secret(name) {
    let value = "";
    for await (const chunk of process.stdin) value += chunk;
    const stores = "/secrets_store/stores";
    // An account can have only one, so an existing one is the right one.
    const store = (await call("GET", stores))?.[0] ?? (await call("POST", stores, { name: "default_secrets_store" }));
    const secrets = `${stores}/${store.id}/secrets`;
    const found = await call("GET", `${secrets}?per_page=100&search=${encodeURIComponent(name)}`);
    const old = found?.find((secret) => secret.name === name);
    if (old) await call("PATCH", `${secrets}/${old.id}`, { value });
    else await call("POST", secrets, [{ name, value, scopes: ["workers"] }]);
  },

  /** Wrangler does the same before every deployment, for up to 15 minutes. */
  async prepare(image) {
    for (const deadline = Date.now() + 15 * 60_000; Date.now() < deadline; ) {
      const { status, reason } = await call("POST", "/containers/image-preparations", { image });
      if (status === "ready") return;
      if (status !== "pending") throw new Error(`Cloudflare cannot run this image: ${reason ?? status}`);
      await new Promise((resolve) => setTimeout(resolve, 2_000));
    }
    throw new Error("Cloudflare did not finish preparing the image in 15 minutes");
  },

  async left(name, id) {
    const path = "/containers/applications";
    const found = (await call("GET", `${path}?name=${encodeURIComponent(name)}`)) ?? [];
    // By id as well, in case it goes by another name.
    if (id) found.push(await call("GET", `${path}/${id}`));
    const ids = found.filter((app) => app && (app.name === name || app.id === id)).map((app) => app.id);
    for (const one of new Set(ids)) console.log(one);
  },
};

const [command, ...rest] = process.argv.slice(2);
try {
  await commands[command](...rest);
} catch (error) {
  console.error(`cloudflare: ${error.message}`);
  process.exit(1);
}
