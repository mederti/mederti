import { NextResponse } from "next/server";
import { serverError } from "@/lib/security/errors";
import { getSupabaseAdmin } from "@/lib/supabase/admin";
import { requireAdmin } from "@/lib/admin-auth";
import { judgeSource, type FreshnessStatus, type SourceIssue } from "@/lib/admin/source-status";

export const dynamic = "force-dynamic";

// Substrings whose presence in drugs.generic_name marks a row as a recall
// headline mistakenly stored as a drug — kept in sync with
// backend/health/detectors._HEADLINE_SUBSTRINGS.
const HEADLINE_SUBSTRINGS = [
  " and the risk of",
  " due to medication",
  " important safety information",
  " updated labelling for",
  " updated labeling for",
  " updated information for",
  " health canada ",
  " recall of ",
  " warning about ",
  " new safety information",
] as const;

const isHeadlineLike = (name: string | null | undefined): boolean => {
  if (!name) return false;
  const padded = ` ${name.toLowerCase()} `;
  return HEADLINE_SUBSTRINGS.some((s) => padded.includes(s));
};

type SourceRow = {
  id: string;
  abbreviation: string;
  country_code: string;
  region: string | null;
  scrape_frequency_hours: number;
  last_scraped_at: string | null;
  is_active: boolean;
};

type SourceFreshness = {
  abbreviation: string;
  country_code: string;
  region: string | null;
  scrape_frequency_hours: number;
  last_scraped_at: string | null;
  hours_since_scrape: number | null;
  status: FreshnessStatus;
  issue: SourceIssue | null;
};

type HealthFinding = {
  detector: string;
  severity: "ok" | "info" | "warn" | "error";
  headline: string;
  detail?: string;
  metrics?: Record<string, unknown>;
  samples?: unknown[];
};

type HealthRun = {
  id: string;
  run_at: string;
  runner: string;
  overall: "ok" | "warn" | "error";
  errors: number;
  warnings: number;
  findings: HealthFinding[];
  scenarios: unknown;
  duration_s: number | null;
};

type HealthBlock = {
  available: boolean;
  latest: HealthRun | null;
  history: Array<Pick<HealthRun, "id" | "run_at" | "runner" | "overall" | "errors" | "warnings">>;
};


export async function GET() {
  const ctx = await requireAdmin();
  if (!ctx) {
    return NextResponse.json({ error: "Forbidden" }, { status: 403 });
  }

  const admin = getSupabaseAdmin();
  const now = Date.now();

  // ── 1. Data source freshness ───────────────────────────────────────────────
  const { data: sources, error: srcErr } = await admin
    .from("data_sources")
    .select(
      "id, abbreviation, country_code, region, scrape_frequency_hours, last_scraped_at, is_active",
    )
    .eq("is_active", true)
    .order("abbreviation");

  if (srcErr) {
    return serverError(srcErr);
  }

  const enriched: SourceFreshness[] = (sources as SourceRow[] | null ?? []).map(
    (s) => {
      const j = judgeSource(s, now);
      return {
        abbreviation: s.abbreviation,
        country_code: s.country_code,
        region: s.region,
        scrape_frequency_hours: s.scrape_frequency_hours,
        last_scraped_at: s.last_scraped_at,
        hours_since_scrape: j.hours_since,
        status: j.status,
        issue: j.issue,
      };
    },
  );

  const summary = {
    active_sources: enriched.length,
    ok: enriched.filter((s) => s.status === "ok").length,
    stale: enriched.filter((s) => s.status === "stale").length,
    never_scraped: enriched.filter((s) => s.status === "never").length,
    // Stale for a known upstream reason (gone, moved, blocked, needs
    // credentials, down) — not counted as stale above.
    known_issue: enriched.filter((s) => s.issue !== null).length,
  };

  // ── 2. Drug catalogue pollution count ──────────────────────────────────────
  // Pull recall-auto-created rows; filter headline-shaped ones in JS to avoid
  // 10 OR-chained ilike filters in the query string.
  const { data: pollutionRows, error: polluteErr } = await admin
    .from("drugs")
    .select("id, generic_name, therapeutic_category")
    .ilike("therapeutic_category", "Auto-created by%Recall%")
    .limit(5000);

  const polluted_drug_count =
    polluteErr || !pollutionRows
      ? null
      : pollutionRows.filter((r) => isHeadlineLike(r.generic_name)).length;

  // ── 3. Recent shortage event count (rough freshness signal) ────────────────
  const cutoff = new Date(now - 48 * 3_600_000).toISOString();
  const { count: recent_shortages_48h } = await admin
    .from("shortage_events")
    .select("id", { count: "exact", head: true })
    .gte("last_verified_at", cutoff);

  // ── 4. Daily data-quality check (backend.health.daily_check --persist) ────
  // Latest full run + a short history. Table arrives with migration 079;
  // until it exists the page says so instead of erroring.
  let health: HealthBlock = { available: false, latest: null, history: [] };
  const { data: runs, error: runsErr } = await admin
    .from("data_health_runs")
    .select("id, run_at, runner, overall, errors, warnings, findings, scenarios, duration_s")
    .order("run_at", { ascending: false })
    .limit(14);
  if (!runsErr) {
    const list = (runs ?? []) as HealthRun[];
    health = {
      available: true,
      latest: list[0] ?? null,
      history: list.map(({ id, run_at, runner, overall, errors, warnings }) => ({
        id, run_at, runner, overall, errors, warnings,
      })),
    };
  }

  // Annotate each source with its latest-run error from that check, so a
  // stale row says *why* (404 / Cloudflare / timeout) rather than just "stale".
  const failedByAbbr = new Map<string, { error: string; at: string }>();
  const failedFinding = health.latest?.findings?.find((f) => f.detector === "failed_last_run");
  for (const s of (failedFinding?.samples ?? []) as Array<{ abbr: string; error: string; at: string }>) {
    failedByAbbr.set(s.abbr, { error: s.error, at: s.at });
  }
  const sourcesOut = enriched.map((s) => ({ ...s, last_error: failedByAbbr.get(s.abbreviation) ?? null }));

  return NextResponse.json({
    generated_at: new Date().toISOString(),
    summary: {
      ...summary,
      polluted_drug_count,
      recent_shortages_48h: recent_shortages_48h ?? 0,
    },
    sources: sourcesOut,
    health,
  });
}
