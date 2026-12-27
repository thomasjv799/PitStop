// Turns the shared settings into a Wrangler config.
//   node render.mjs          write .wrangler/pitstop/wrangler.json
//   node render.mjs plan     the same, without needing the image to exist yet
//   node render.mjs sample   the same in .wrangler/sample, with made-up settings
//   node render.mjs output   print the shared outputs
//   node render.mjs name | url | email | secrets   print one of them

import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { AUTH_MODES, PROCESSES } from "./src/processes.ts";

const HERE = new URL("./", import.meta.url);

const MANAGED_IMAGE = /^registry\.cloudflare\.com\/[^/]+\/.+@sha256:[0-9a-f]{64}$/;

/** Reads the settings and collects every problem, so one run names them all. */
export function readSettings(env) {
  const problems = [];
  const text = (name, fallback = "") =>
    env[name]?.trim() || env[`TF_VAR_${name.toLowerCase()}`]?.trim() || fallback;
  const flag = (name, fallback) => {
    const value = text(name, String(fallback)).toLowerCase();
    if (["true", "1", "yes", "on"].includes(value)) return true;
    if (["false", "0", "no", "off"].includes(value)) return false;
    problems.push(`${name} must be true or false`);
    return fallback;
  };

  const settings = {
    appName: text("APP_NAME", "pitstop"),
    environment: text("ENVIRONMENT", "production"),
    domain: text("DOMAIN"),
    image: text("IMAGE"),
    authMode: text("AUTH_MODE", "google"),
    adminEmail: text("ADMIN_EMAIL"),
    oidcIssuer: text("OIDC_ISSUER"),
    oidcProviderName: text("OIDC_PROVIDER_NAME"),
    // *.workers.dev only: the account's subdomain, needed to know the address.
    workersSubdomain: text("WORKERS_SUBDOMAIN"),
    web: flag("ENABLE_WEB", true),
    bots: flag("ENABLE_BOTS", false),
    sweep: flag("ENABLE_SWEEP", false),
  };
  const processes = Object.keys(PROCESSES).filter((name) => settings[name]);

  for (const [name, value] of [["APP_NAME", settings.appName], ["ENVIRONMENT", settings.environment]]) {
    if (!/^[a-z][a-z0-9-]{0,18}[a-z0-9]$/.test(value)) {
      problems.push(`${name} must be 2 to 20 lowercase letters, digits or hyphens, starting with a letter`);
    }
  }
  if (settings.domain && !/^[a-z0-9.-]+\.[a-z]{2,}$/.test(settings.domain)) {
    problems.push("DOMAIN is a bare host name such as fleet.example.com, with no https:// and no path");
  }
  if (!AUTH_MODES.includes(settings.authMode)) {
    problems.push(
      "AUTH_MODE must be google or oidc. dev and mock sign people in with no password and must never be on the internet",
    );
  }
  if (settings.authMode === "oidc" && !settings.oidcIssuer) {
    problems.push("OIDC_ISSUER is required when AUTH_MODE is oidc");
  }
  if (settings.oidcIssuer && !settings.oidcIssuer.startsWith("https://")) {
    problems.push("OIDC_ISSUER must start with https://");
  }
  if (settings.web && !settings.adminEmail) {
    problems.push("ADMIN_EMAIL is required while ENABLE_WEB is on");
  }
  if (!settings.image) problems.push("IMAGE is required");

  if (problems.length) {
    throw new Error(`settings are missing or wrong:\n${problems.map((p) => `  - ${p}`).join("\n")}`);
  }
  return { ...settings, processes, name: `${settings.appName}-${settings.environment}` };
}

export function secretsFor(settings) {
  return [...new Set(settings.processes.flatMap((name) => PROCESSES[name].secrets))];
}

export function outputs(settings) {
  let url = "";
  if (settings.web && settings.domain) url = `https://${settings.domain}`;
  else if (settings.web && settings.workersSubdomain) {
    url = `https://${settings.name}.${settings.workersSubdomain}.workers.dev`;
  }
  return { web_url: url, target: "cloudflare", enabled_processes: settings.processes };
}

/** `toRoot` is the path from the written config back to this folder. */
export function render(base, settings, toRoot) {
  const vars = Object.fromEntries(
    Object.entries({
      ENABLED: settings.processes.join(","),
      AUTH_MODE: settings.authMode,
      ADMIN_EMAIL: settings.adminEmail,
      OIDC_ISSUER: settings.oidcIssuer,
      OIDC_PROVIDER_NAME: settings.oidcProviderName,
      OIDC_REDIRECT_URI: settings.domain && `https://${settings.domain}/auth/callback`,
    }).filter(([, value]) => value),
  );
  const image = MANAGED_IMAGE.test(settings.image)
    ? { image: settings.image }
    : { dockerfile: `${toRoot}Dockerfile`, build_vars: { IMAGE: settings.image } };

  const { $schema, ...rest } = base;
  return {
    ...rest,
    name: settings.name,
    main: `${toRoot}${base.main}`,
    containers: base.containers.map((c) => ({ ...c, name: settings.name, images: { app: image } })),
    vars,
    // Deploying stops with their names if any is missing.
    secrets: { required: secretsFor(settings) },
    // One address only: two would mean two sign-in callbacks to register.
    workers_dev: settings.web && !settings.domain,
    routes: settings.web && settings.domain ? [{ pattern: settings.domain, custom_domain: true }] : [],
    // Always written. Leaving it out keeps whatever schedule was there before.
    triggers: { crons: settings.processes.map((name) => PROCESSES[name].cron).filter(Boolean) },
  };
}

/** Just enough JSONC: whole-line // comments, which is all that file uses. */
export function readBase() {
  const text = readFileSync(new URL("wrangler.base.jsonc", HERE), "utf8");
  return JSON.parse(text.replace(/^\s*\/\/.*$/gm, ""));
}

const SAMPLE = {
  IMAGE: `registry.cloudflare.com/0/pitstop@sha256:${"0".repeat(64)}`,
  ADMIN_EMAIL: "owner@demo.example",
  DOMAIN: "fleet.demo.example",
  ENABLE_BOTS: "true",
  ENABLE_SWEEP: "true",
};

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const what = process.argv[2];
    const settings = readSettings(what === "sample" ? SAMPLE : process.env);
    if (what === "output") console.log(JSON.stringify(outputs(settings), null, 2));
    else if (what === "name") console.log(settings.name);
    else if (what === "url") console.log(outputs(settings).web_url);
    else if (what === "email") console.log(settings.adminEmail);
    else if (what === "secrets") console.log(secretsFor(settings).join("\n"));
    else {
      // A dry run builds from the image, which a plan for a new commit does not have yet.
      if (what === "plan") settings.image = SAMPLE.IMAGE;
      // Kept apart, so a check never replaces the config of a real deployment.
      const folder = new URL(what === "sample" ? ".wrangler/sample/" : ".wrangler/pitstop/", HERE);
      mkdirSync(folder, { recursive: true });
      const config = render(readBase(), settings, "../../");
      writeFileSync(new URL("wrangler.json", folder), `${JSON.stringify(config, null, 2)}\n`);
    }
  } catch (error) {
    console.error(`cloudflare: ${error.message}`);
    process.exit(1);
  }
}
