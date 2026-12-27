// The Worker in front of the PitStop container. It forwards web requests,
// keeps the bot alive and starts the daily sweep.

import { DurableObject } from "cloudflare:workers";
import { forContainer, isLocal } from "./forward.ts";
import { AUTH_MODES, PROCESSES, type ProcessName } from "./processes.ts";

interface Env {
  VERSION: WorkerVersionMetadata;
  /** Digest reference in Cloudflare's own registry. */
  IMAGE: string;
  /** Comma-separated names from PROCESSES. */
  ENABLED: string;
  AUTH_MODE: string;
}

declare global {
  namespace Cloudflare {
    interface GlobalProps {
      mainModule: typeof import("./index.ts");
      durableNamespaces: "Process";
    }
  }
}

const PORT = 8000;
const SIGTERM = 15;

function enabled(env: Env, name: ProcessName): boolean {
  return env.ENABLED.split(",").includes(name);
}

/**
 * One container. The object's name says which process it runs, and there is
 * only ever one object with a given name, so there is only ever one bot.
 */
export class Process extends DurableObject<Env> {
  private readonly container = this.ctx.container!;
  private readonly spec = PROCESSES[this.ctx.id.name as ProcessName];
  private starting: Promise<void> | undefined;
  private launching: Promise<void> | undefined;
  private ready = false;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    // The timeout is forgotten whenever this object restarts.
    if (this.container.running) void ctx.blockConcurrencyWhile(() => this.setIdleTimeout());
  }

  /** Web: start if needed, wait until it answers, pass the request on. */
  async fetch(request: Request): Promise<Response> {
    if (!this.ready || !this.container.running) {
      // Everyone who arrives during a cold start waits for the same one.
      this.starting ??= this.startWeb().finally(() => (this.starting = undefined));
      await this.starting;
    }
    return this.container.getTcpPort(PORT).fetch(request);
  }

  /** Bots: called by every tick. */
  async keepAlive(): Promise<void> {
    await this.ensureRunning();
  }

  /** Sweep: resolves when it finishes and rejects if it fails. */
  async runToCompletion(): Promise<void> {
    await this.ensureRunning();
    await this.container.monitor();
  }

  private async startWeb(): Promise<void> {
    this.ready = false;
    await this.ensureRunning();
    const port = this.container.getTcpPort(PORT);
    const deadline = Date.now() + 45_000;
    while (Date.now() < deadline) {
      if (!this.container.running) throw new Error("the web process exited while starting");
      try {
        const response = await port.fetch("http://container/healthz", { signal: AbortSignal.timeout(2_000) });
        await response.body?.cancel();
        // A misconfigured app also answers 200 here, on purpose: it then
        // serves a page naming what is missing, which beats an error from us.
        if (response.ok) {
          this.ready = true;
          return;
        }
      } catch {
        // Not listening yet.
      }
      await scheduler.wait(250);
    }
    throw new Error("the web process did not answer in time");
  }

  /** One at a time, or two overlapping ticks could both start a container. */
  private ensureRunning(): Promise<void> {
    return (this.launching ??= this.launch().finally(() => (this.launching = undefined)));
  }

  /**
   * A deployment does not touch running containers. A new image, setting or
   * secret makes a new version, so a container that another version started is
   * stopped here, and then started again with the new ones.
   */
  private async launch(): Promise<void> {
    if (this.container.running && (await this.ctx.storage.get("version")) === this.env.VERSION.id) return;
    // Read first, so a secret that cannot be read leaves an old container running.
    const env = await this.environment();
    await this.stop();
    this.container.start({
      // Wrangler would supply container.images; Terraform has no field for it.
      image: this.env.IMAGE,
      instance: "basic",
      entrypoint: this.spec.command,
      env,
      enableInternet: true, // off by default; the database and Discord are out there
    });
    await this.ctx.storage.put("version", this.env.VERSION.id);
    await this.setIdleTimeout();
  }

  private async stop(): Promise<void> {
    if (!this.container.running) return;
    this.container.signal(SIGTERM);
    await Promise.race([this.container.monitor().catch(() => {}), scheduler.wait(10_000)]);
    if (this.container.running) await this.container.destroy();
  }

  private async environment(): Promise<Record<string, string>> {
    const env: Record<string, string> = {
      PYTHONUNBUFFERED: "1",
      SESSION_HTTPS_ONLY: "1",
      // uvicorn believes X-Forwarded-* only from the addresses listed here.
      // Any is safe: the container has no address of its own, and forContainer
      // has already replaced whatever the visitor sent.
      FORWARDED_ALLOW_IPS: "*",
    };
    const source = this.env as unknown as Record<string, unknown>;
    const { secrets, optionalSecrets = [], settings = [] } = this.spec;
    for (const name of settings) {
      const value = source[name];
      if (typeof value === "string" && value) env[name] = value;
    }
    for (const name of [...secrets, ...optionalSecrets]) {
      const secret = source[name] as SecretsStoreSecret | undefined;
      // One that cannot be read throws, which beats starting without it.
      if (secret) env[name] = await secret.get();
    }
    return env;
  }

  private setIdleTimeout(): Promise<void> {
    return this.container.setInactivityTimeout(this.spec.idleMinutes * 60_000);
  }
}

export default {
  // ctx.exports, not a binding: Cloudflare refuses a version that binds a class
  // which no deployment has created yet, and that is every first version.
  async fetch(request, env, ctx): Promise<Response> {
    if (!enabled(env, "web")) return new Response("Not found", { status: 404 });
    // Terraform refuses these too; this covers a value edited in the dashboard.
    if (!AUTH_MODES.includes(env.AUTH_MODE)) {
      return new Response("PitStop will not run here with this AUTH_MODE.", { status: 503 });
    }

    const url = new URL(request.url);
    if (url.protocol === "http:" && !isLocal(url)) {
      url.protocol = "https:";
      return Response.redirect(url.href, 308);
    }

    try {
      return await ctx.exports.Process.getByName("web").fetch(forContainer(request));
    } catch (error) {
      console.error("web request failed", error);
      return new Response("PitStop is starting. Try again in a moment.", {
        status: 503,
        headers: { "Retry-After": "10" },
      });
    }
  },

  async scheduled(controller, env, ctx): Promise<void> {
    if (controller.cron === PROCESSES.bots.cron && enabled(env, "bots")) {
      await ctx.exports.Process.getByName("bots").keepAlive();
    }
    if (controller.cron === PROCESSES.sweep.cron && enabled(env, "sweep")) {
      await ctx.exports.Process.getByName("sweep").runToCompletion();
    }
  },
} satisfies ExportedHandler<Env>;
