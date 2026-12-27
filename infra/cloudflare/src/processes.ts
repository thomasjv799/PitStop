// The three things the image can run. Terraform reads the same JSON, so what
// is deployed and what the Worker does cannot disagree.

import table from "./processes.json" with { type: "json" };

export type ProcessName = keyof typeof table;

interface Process {
  command: string[];
  /** Each process is handed only the secrets it reads. */
  secrets: string[];
  /** Passed on when set, but not required to deploy. */
  optionalSecrets?: string[];
  settings?: string[];
  /**
   * In UTC. Nobody ever sends the bot a request, so left alone it would be put
   * to sleep: its tick keeps it up and restarts it if it died. Turning the bots
   * off removes the tick, and the container then stops by itself.
   */
  cron?: string;
  /**
   * How long the container outlives its last visitor or cron tick. For web,
   * long enough that browsing around never waits for a second cold start, short
   * enough that an evening's use does not bill the whole night.
   */
  idleMinutes: number;
}

export const PROCESSES: Record<ProcessName, Process> = table;

// An allow list, so a new passwordless mode is refused here by default.
export const AUTH_MODES = ["google", "oidc"];
