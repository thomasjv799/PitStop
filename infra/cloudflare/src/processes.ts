// The three things the image can run. render.mjs reads this too, so what is
// deployed and what the Worker does cannot disagree.

export type ProcessName = "web" | "bots" | "sweep";

interface Process {
  command: string[];
  /** Each process is handed only the secrets it reads. */
  secrets: string[];
  /** Passed on when set, but not required to deploy. */
  optionalSecrets?: string[];
  settings?: string[];
  cron?: string;
  /** How long the container outlives its last visitor or cron tick. */
  idleMinutes: number;
}

export const PROCESSES: Record<ProcessName, Process> = {
  web: {
    command: ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"],
    secrets: ["DATABASE_URI", "SESSION_SECRET", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"],
    settings: ["AUTH_MODE", "ADMIN_EMAIL", "OIDC_ISSUER", "OIDC_PROVIDER_NAME", "OIDC_REDIRECT_URI"],
    // Long enough that browsing around never waits for a second cold start,
    // short enough that an evening's use does not bill the whole night.
    idleMinutes: 10,
  },
  bots: {
    command: ["python", "main.py"],
    secrets: ["DATABASE_URI", "DISCORD_BOT_TOKEN", "GROQ_API_KEY"],
    // Nobody ever sends the bot a request, so left alone it would be put to
    // sleep. This tick keeps it up and restarts it if it died. Turning the
    // bots off removes the tick, and the container then stops by itself.
    cron: "*/5 * * * *",
    idleMinutes: 15,
  },
  sweep: {
    command: ["python", "-m", "cron.reminder_sweep"],
    secrets: ["DATABASE_URI", "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID"],
    optionalSecrets: ["RESEND_API_KEY"],
    cron: "30 1 * * *", // UTC, 07:00 IST
    idleMinutes: 15,
  },
};

// An allow list, so a new passwordless mode is refused here by default.
export const AUTH_MODES = ["google", "oidc"];
