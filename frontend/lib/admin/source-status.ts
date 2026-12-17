/**
 * Source freshness status for the admin surfaces (/admin/freshness and the
 * control centre). Shared so both pages judge a source the same way.
 *
 * "stale" on its own reads as "our cron is lagging", which is a misleading
 * label for a source whose regulator deleted the page, sits behind Cloudflare,
 * or needs an account we do not have yet. KNOWN_SOURCE_ISSUES records those
 * cases, each with a reason that was verified against the live upstream.
 *
 * Rules:
 *  - A source that is fresh is "ok", whatever this list says. A recovered
 *    upstream therefore shows up as ok on its own; delete its entry then.
 *  - "upstream_down" entries are temporary outages. Once their review_by date
 *    passes they fall back to plain "stale", so a stale outage note can never
 *    hide a source for good.
 *
 * Keyed by data_sources.id (abbreviations are not unique: "AIFA" is two rows).
 * The list itself lives in known-source-issues.json so the Python daily check
 * (backend/health/detectors.py) reads the same one.
 */

import knownIssues from "./known-source-issues.json";

export type SourceIssueKind =
  | "source_gone" // the regulator removed the page and there is no replacement
  | "source_moved" // the data still exists at a new address; scraper rebuild pending
  | "blocked" // bot protection rejects every automated request
  | "needs_credentials" // works once someone creates an account / sets secrets
  | "upstream_down"; // the regulator's host is failing right now (timeouts, expired TLS)

export type FreshnessStatus = "ok" | "stale" | "never" | SourceIssueKind;

export interface SourceIssue {
  kind: SourceIssueKind;
  /** One sentence, shown to admins. Says what is wrong and what fixes it. */
  reason: string;
  /** Date the problem was confirmed (ISO date). */
  since: string;
  /** upstream_down only: after this date the entry is ignored (ISO date). */
  review_by?: string;
}

export const KNOWN_SOURCE_ISSUES: Record<string, SourceIssue> = Object.fromEntries(
  Object.entries(knownIssues)
    .filter(([id]) => !id.startsWith("_"))
    .map(([id, v]) => {
      const { kind, reason, since, review_by } = v as SourceIssue & { source: string };
      return [id, { kind, reason, since, review_by }];
    }),
);

export const STALE_GRACE_HOURS = 12;

export const ISSUE_LABEL: Record<FreshnessStatus, string> = {
  ok: "ok",
  stale: "stale",
  never: "never",
  source_gone: "source gone",
  source_moved: "source moved",
  blocked: "blocked",
  needs_credentials: "needs credentials",
  upstream_down: "upstream down",
};

export function activeIssue(sourceId: string, now: number): SourceIssue | null {
  const issue = KNOWN_SOURCE_ISSUES[sourceId];
  if (!issue) return null;
  if (issue.review_by && now > Date.parse(`${issue.review_by}T23:59:59Z`)) return null;
  return issue;
}

/**
 * Judge one data_sources row. Weekly/monthly sources are judged against their
 * own cadence (never less than 24h) plus a 12h grace.
 */
export function judgeSource(
  row: {
    id: string;
    scrape_frequency_hours: number | null;
    last_scraped_at: string | null;
  },
  now: number,
): { status: FreshnessStatus; hours_since: number | null; issue: SourceIssue | null } {
  const hours = row.last_scraped_at
    ? (now - Date.parse(row.last_scraped_at)) / 3_600_000
    : null;
  const threshold = Math.max(row.scrape_frequency_hours ?? 24, 24) + STALE_GRACE_HOURS;
  const base: "ok" | "stale" | "never" =
    hours === null ? "never" : hours > threshold ? "stale" : "ok";
  const hours_since = hours === null ? null : Number(hours.toFixed(1));
  if (base === "ok") return { status: "ok", hours_since, issue: null };
  const issue = activeIssue(row.id, now);
  return issue
    ? { status: issue.kind, hours_since, issue }
    : { status: base, hours_since, issue: null };
}

/** Statuses that mean "our pipeline is behind" — the ones to act on first. */
export const isLagging = (s: FreshnessStatus) => s === "stale" || s === "never";
