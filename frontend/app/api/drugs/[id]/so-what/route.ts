import { NextResponse } from "next/server";
import { getSupabaseAdmin } from "@/lib/supabase/admin";
import Anthropic from "@anthropic-ai/sdk";
import { recordAiUsage } from "@/lib/ai/usage-log";
import { cleanBrand, cleanBrandNames } from "@/lib/brand";
import { requireAdmin } from "@/lib/admin-auth";
import { extractEventBrand, extractEventMarketExit } from "@/lib/event-brand";
import { checkGrounding, fmtLongDate } from "@/lib/ai/so-what-grounding";
import { scopeShortages, vaccineKeyFor } from "@/lib/vaccine-scope";

export const dynamic = "force-dynamic";

const ROUTE = "/api/drugs/[id]/so-what";
const MODEL = process.env.ANTHROPIC_MODEL || "claude-sonnet-4-6";
const TTL_MS = 12 * 60 * 60 * 1000; // 12h cache
// Bump when the input/prompt/check changes so no instance serves a summary
// written under the old rules (the cache is in-memory, so a deploy also
// flushes it; the version guards against a long-lived warm instance).
const PROMPT_VERSION = "v2-grounded";

// In-memory cache keyed by `${PROMPT_VERSION}:${drug_id}` (per server instance)
const cache = new Map<string, { payload: SoWhatPayload; generated: number }>();

interface SoWhatPayload {
  headline: string;       // 4-8 word noun phrase, the "so what" in one line
  body: string;            // 60-100 word paragraph: news / supporting fact / implication
  signal: "elevated" | "stable" | "improving" | "worsening";
  confidence: "high" | "medium" | "low";
}

/**
 * GET /api/drugs/[id]/so-what
 *
 * Generates a short editorial "So What" interpretation of the drug's current
 * supply situation. Read by the user above the chat column.
 *
 * House style: The Economist (2023). 60-100 word paragraph.
 * Cached 12h in-memory per drug.
 */
export async function GET(req: Request, ctx: { params: Promise<{ id: string }> }) {
  const { id: drugId } = await ctx.params;
  const url = new URL(req.url);
  let force = url.searchParams.get("refresh") === "1";
  // The cache-bypass forces a fresh, billable Claude call. Honour it only for
  // admins so it can't be looped anonymously to run up Anthropic spend;
  // everyone else transparently gets the cached payload.
  if (force && !(await requireAdmin())) force = false;

  if (!force) {
    const c = cache.get(`${PROMPT_VERSION}:${drugId}`);
    if (c && Date.now() - c.generated < TTL_MS) {
      return NextResponse.json({ ...c.payload, cached: true, generated_at: new Date(c.generated).toISOString() });
    }
  }

  if (!process.env.ANTHROPIC_API_KEY) {
    recordAiUsage({ route: ROUTE, model: MODEL, status: "no_key" });
    return NextResponse.json(
      { error: "AI insights unavailable: ANTHROPIC_API_KEY not configured.", reason: "missing_api_key" },
      { status: 503 },
    );
  }
  const client = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });

  const sb = getSupabaseAdmin();

  // Fetch the full drug context in parallel. We wrap each Supabase builder in
  // Promise.resolve(...).catch(...) so a single table failure doesn't 500 the
  // route — failed sub-queries degrade to empty data instead.
  const safe = <T,>(p: PromiseLike<{ data: T | null }>, empty: T) =>
    Promise.resolve(p).catch(() => ({ data: empty }));

  const vaccineKey = await vaccineKeyFor(sb, drugId);
  const { data: vxName } = vaccineKey
    ? await sb.from("drugs").select("vaccine_type_name").eq("id", drugId).maybeSingle()
    : { data: null };
  const vaccineTypeName = (vxName?.vaccine_type_name as string | null) ?? null;

  const [drugRes, shortagesRes, regEventsRes, trialsRes, approvalsRes, alternativesRes] = await Promise.all([
    sb.from("drugs").select("id, generic_name, brand_names, atc_code_full, drug_class, who_essential_medicine, critical_medicine_eu").eq("id", drugId).maybeSingle(),
    // Same notices as the drug page (typed vaccines read by vaccine type —
    // see lib/vaccine-scope.ts), so the summary never contradicts the page.
    scopeShortages(sb.from("shortage_events").select("country_code, status, severity, reason, reason_category, start_date, end_date, notes, data_source_id, raw_data").not("synthetic", "is", true), drugId, vaccineKey),
    sb.from("regulatory_events").select("event_type, event_date, source_country, sponsor, description, outcome").eq("drug_id", drugId).gte("event_date", new Date(Date.now() - 30 * 86400000).toISOString().slice(0, 10)).limit(10),
    sb.from("clinical_trials").select("phase, overall_status, primary_completion_date, sponsor").eq("drug_id", drugId).in("phase", ["Phase 3", "Phase 4"]).limit(15),
    sb.from("drug_approvals").select("authority, te_code").eq("drug_id", drugId).limit(20),
    safe(
      sb.from("drug_alternatives").select("alternative_drug_id").eq("drug_id", drugId).eq("is_approved", true).limit(50) as unknown as PromiseLike<{ data: Array<{ alternative_drug_id: string }> | null }>,
      [] as Array<{ alternative_drug_id: string }>,
    ),
  ]);

  const drug = drugRes.data as { generic_name: string; brand_names: string[] | null; atc_code_full: string | null; drug_class: string | null; who_essential_medicine: boolean; critical_medicine_eu: boolean } | null;
  if (!drug) return NextResponse.json({ error: "Drug not found" }, { status: 404 });

  type ShortageRow = {
    country_code: string; status: string; severity: string; reason: string | null; reason_category: string | null;
    end_date: string | null; notes: string | null; data_source_id: string | null; raw_data: unknown;
  };
  const shortages = (shortagesRes.data ?? []) as ShortageRow[];
  const active = shortages.filter((s) => s.status === "active");
  const resolved = shortages.filter((s) => s.status === "resolved");
  const countriesAffected = Array.from(new Set(active.map((s) => s.country_code)));
  const reasons = Array.from(new Set(active.map((s) => s.reason_category).filter(Boolean)));
  const sevRank: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };
  const worstSev = active.reduce((acc: number, s: ShortageRow) => {
    const r = sevRank[s.severity] ?? 0;
    return r > acc ? r : acc;
  }, 0);

  const recentResolved = resolved.filter((s) => {
    if (!s.end_date) return false;
    return new Date(s.end_date).getTime() > Date.now() - 90 * 86400000;
  }).length;

  // The regulator's own words for each active notice. Without them the model
  // only saw "discontinuation" and narrated a withdrawal as a "supply gap".
  //
  // Each notice is ONE product (a presentation), not a brand: TGA lists
  // "Amoxil 250mg capsule" and "Amoxil Sugar Free Syrup" as two notices of
  // one brand. Without product names the model counted notices as brands
  // ("Two Australian brands leaving") — so the product name, its brand and
  // pre-computed per-country brand/product counts are given explicitly.
  // Dates are given in long form with the tense already resolved against
  // today: with only an ISO date and no "today" the model wrote "by June
  // 2025" for a registration that ended 5 June 2026.
  const todayIso = new Date().toISOString().slice(0, 10);
  const brandOf = (s: ShortageRow): { product: string | null; brand: string | null } => {
    const b = extractEventBrand(s.data_source_id, s.raw_data).brand_name;
    if (!b) return { product: null, brand: null };
    const product = b.replace(/\s+/g, " ").slice(0, 140);
    const cleaned = cleanBrand(b, drug.generic_name);
    const first = ((cleaned || b).split(/\s+/)[0] ?? "").replace(/[/\-,.]+$/, "");
    // TGA writes "BRAND ingredient strength". A first word that recurs in the
    // lowercase ingredient part ("TELMISARTAN/ AMLODIPINE VIATRIS … telmisartan")
    // is a generic-named product, not a brand: leave its brand unknown rather
    // than count "Telmisartan" as a brand.
    const rest = b.slice(b.indexOf(" ") + 1);
    const isGenericWord = !first || new RegExp(`\\b${first.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`, "i").test(rest.replace(/[A-Z]{2,}/g, ""));
    if (isGenericWord) return { product, brand: null };
    return { product, brand: first[0].toUpperCase() + first.slice(1).toLowerCase() };
  };
  const enriched = active.map((s) => ({ s, ...brandOf(s), exit: extractEventMarketExit(s.data_source_id, s.raw_data) }));
  // Notices with a stated market-exit date first: they are the hardest facts.
  const shown = [...enriched].sort((a, b) => Number(!!b.exit.withdrawal_date) - Number(!!a.exit.withdrawal_date)).slice(0, 8);
  const noticeLines = shown.map(({ s, product, brand, exit }) => {
    const wd = exit.withdrawal_date;
    const facts = [
      s.reason_category ?? "unknown",
      product ? `product: "${product}"` : "product: not named by the regulator (ingredient-level notice)",
      brand ? `brand: ${brand}` : null,
      wd ? (wd <= todayIso ? `registration ENDED on ${fmtLongDate(wd)} (in the past)` : `registration ENDS on ${fmtLongDate(wd)} (in the future)`) : null,
      exit.regulator_impact ? `regulator impact rating: ${exit.regulator_impact}` : null,
      s.reason ? `reason: ${s.reason.slice(0, 160)}` : null,
      s.notes ? `notice text: ${s.notes.replace(/\s+/g, " ").slice(0, 320)}` : null,
    ].filter(Boolean);
    return `- ${s.country_code} (${s.severity}): ${facts.join(" | ")}`;
  });

  // Per-country counts, computed here so the model never has to count.
  const byCountry = new Map<string, typeof enriched>();
  for (const e of enriched) byCountry.set(e.s.country_code, [...(byCountry.get(e.s.country_code) ?? []), e]);
  const brandCounts: number[] = [];
  const productCounts: number[] = [active.length, recentResolved, shortages.length];
  const countryLines = [...byCountry.entries()].map(([cc, rows]) => {
    const named = rows.filter((r) => r.brand);
    const brands = [...new Set(named.map((r) => r.brand as string))];
    const disc = rows.filter((r) => r.s.reason_category === "discontinuation").length;
    productCounts.push(rows.length, disc);
    const allNamed = named.length === rows.length && named.length > 0;
    if (allNamed) brandCounts.push(brands.length);
    return `- ${cc}: ${rows.length} active notice${rows.length === 1 ? "" : "s"} = ${rows.length} product${rows.length === 1 ? "" : "s"}`
      + (disc ? ` (${disc} discontinued)` : "")
      + (allNamed
        ? `; distinct brands: ${brands.length} (${brands.join(", ")})`
        : named.length
        ? `; brands named on some notices (${brands.join(", ")}) but not all — do not state a brand count, count products`
        : "; brands: not named by the regulator — do not state a brand count");
    // Brand count is only offered when every notice in the market names a
    // brand we can identify; otherwise any brand count would be a guess.
  });
  const allBrands = new Set(enriched.map((e) => e.brand).filter(Boolean));
  if (allBrands.size && enriched.every((e) => e.brand)) brandCounts.push(allBrands.size);

  const teCodes = ((approvalsRes.data ?? []) as Array<{ te_code: string | null }>).map((a) => a.te_code).filter(Boolean);

  const dataContext = `
DRUG
====
Name: ${drug.generic_name}
${vaccineTypeName ? `Vaccine type: ${vaccineTypeName}. IMPORTANT: the shortage figures below cover EVERY product of this vaccine type (all brands, all regulators), not only ${drug.generic_name}. Write about "${vaccineTypeName}" as the subject and never attribute these counts to ${drug.generic_name} alone.
` : ""}Brands: ${cleanBrandNames(drug.brand_names, drug.generic_name).slice(0, 3).join(", ") || "none on file"}
Class: ${drug.drug_class ?? "n/a"}
ATC: ${drug.atc_code_full ?? "n/a"}
WHO Essential Medicine: ${drug.who_essential_medicine ? "yes" : "no"}
EU Critical Medicine: ${drug.critical_medicine_eu ? "yes" : "no"}

TODAY: ${fmtLongDate(todayIso)}

SHORTAGE STATE
==============
Active shortages: ${active.length}
Countries affected (active): ${countriesAffected.join(", ") || "none"}
Worst severity: ${["", "low", "medium", "high", "critical"][worstSev] || "n/a"}
Active reason categories: ${reasons.join(", ") || "none"}
Resolved in last 90 days (all countries combined): ${recentResolved}${recentResolved > 0 ? " — so never say nothing has resolved" : ""}
Total shortage events on file: ${shortages.length}
Per-country breakdown (counts already computed — copy them, never recount):
${countryLines.join("\n") || "(none)"}
Active notices (verbatim regulator facts${active.length > shown.length ? `; ${shown.length} of ${active.length} shown` : ""}):
${noticeLines.join("\n") || "(none)"}

REGULATORY (last 30 days + upcoming)
=====================================
${(regEventsRes.data ?? []).length === 0 ? "(none)" :
  (regEventsRes.data ?? []).slice(0, 6).map((e) => {
    const r = e as { event_date: string; event_type: string; source_country: string; description: string | null };
    return `- ${r.event_date} | ${r.source_country} ${r.event_type} | ${(r.description ?? "").slice(0, 80)}`;
  }).join("\n")}

ACTIVE PHASE III/IV TRIALS
===========================
${(trialsRes.data ?? []).filter((t) => ["RECRUITING", "ACTIVE_NOT_RECRUITING"].includes((t as { overall_status: string }).overall_status)).length} active
Sample: ${(trialsRes.data ?? []).slice(0, 3).map((t) => (t as { sponsor: string }).sponsor).join("; ") || "n/a"}

MANUFACTURING SIGNALS
=====================
None linked to this drug. Mederti's inspection data (FDA OAI / warning letters) is not mapped to the medicines a site makes, so no facility, inspection or manufacturing-country claim can be made about this drug.

APPROVALS / EQUIVALENCE
========================
Authorities approved: ${Array.from(new Set((approvalsRes.data ?? []).map((a) => (a as { authority: string }).authority))).join(", ") || "n/a"}
Orange Book TE codes present: ${teCodes.length} (${Array.from(new Set(teCodes)).slice(0, 5).join(", ") || "—"})

ALTERNATIVES ON FILE
=====================
${(alternativesRes.data ?? []).length} same-WHO-ATC-class drugs on file (automated classification pairing — NOT clinically reviewed substitutes; never describe them as recommended or equivalent)
`;

  const systemPrompt = `You write Mederti's "So What" insight for a drug page. Strict house style: The Economist (2023).

Voice rules:
- Active voice. Named actors.
- Short, Anglo-Saxon words. Use let > permit, buy > purchase, show > demonstrate, before > prior to.
- Cut hedge adverbs ("very", "extremely", "significantly", "increasingly").
- Banned deplorables: trajectory, leverage, key (adj), major, transformative, stakeholders, going forward, deep dive, ecosystem, narrative, paradigm, supportive (try helpful), critical (as adjective dressing).
- No clichés: perfect storm, tipping point, wake-up call, low-hanging fruit, double down, circle back.
- No first person. No "we should". No "needless to say".
- Cite numbers from the data. Round large ones (1,864 → "about 1,800"). Maximum two figures.

Structure:
- One paragraph, 60-100 words.
- Sentence 1: the news — past tense, named actor, one number that matters most.
- Sentence 2: the most telling supporting fact — names, places, magnitudes.
- Sentence 3: the implication — present tense, plain words, ends on direction not advice.
- The reader has just looked at the drug status numbers. Your job is to tell them why those numbers matter — the "so what".

Output valid JSON only.`;

  const userPrompt = `Write the "So What" insight for this drug.

${dataContext}

Output JSON:

{
  "headline": "4-8 word noun phrase. Examples: 'A worsening cross-border shortage', 'Three products leaving Australia', 'Stable supply, light pipeline'.",
  "body": "ONE paragraph, 60-100 words, three sentences. (1) news. (2) telling fact. (3) implication. Active voice. Plain words. No deplorables.",
  "signal": "elevated" | "stable" | "improving" | "worsening",
  "confidence": "high" | "medium" | "low"
}

Counting and dates — hard rules:
- Each notice is ONE product. A brand can have several products. Say "products" for notices; say "brands" ONLY using the "distinct brands" figure in the per-country breakdown. If it says 1 brand, it is one brand (e.g. "two Amoxil products", never "two brands").
- Copy dates exactly as written above (day, month and year). Never change a year. Use the tense given: ENDED (past) → "ended on …"; ENDS (future) → "ends on …".
- Every number you write must appear in the data above.
- A notice withdraws a PRODUCT, not a brand. Say "two Amoxil products leave Australia", never "Amoxil exits the market" — other products of the same brand may still be sold.
- The notices are NOT the full product register. Never claim what remains: no "the brand holds no other registrations", "no products left on the market", "the full range" or "still listed" — unless the notice text itself says so (e.g. "Alternative brands are available" may be repeated).

Only state facts that appear in the data above — never add manufacturers, facilities, countries, inspections or trials that are not listed. A "discontinuation" is a withdrawal from the market, not a temporary gap: say when it takes effect if a date is given, and never imply the product will return.

If the data is thin (no active shortages, no upcoming events), say so plainly. Don't invent risk that isn't there. The honest reading might be "Supply is stable. There is little forward signal worth flagging." That is fine.

NEVER produce text like:
- "The trajectory of this drug's supply situation paints a concerning picture..."
- "Stakeholders should proactively address the increasingly critical shortage..."
- "It is worth noting that going forward, the pharmaceutical landscape..."

PRODUCE text like:
- "Cisplatin is short in nine countries, including Italy, France and Germany. The cause in most is reported as manufacturing failure, not demand. The European wholesale book will tighten further in the next 60 days."
- "Amoxicillin supply is stable across the markets Mederti monitors. The last European shortage cleared in February. Buyers face no obvious near-term risk on this molecule."`;

  const grounding = {
    inputText: dataContext,
    brandCounts,
    productCounts,
    countryCounts: [countriesAffected.length, Math.max(0, countriesAffected.length - 1)],
    brands: [...allBrands] as string[],
  };

  // Generate, then check the output against the input. One retry with the
  // violations named; if the second draft still states a year, date or count
  // the input does not hold, show nothing rather than a wrong summary.
  const messages: Anthropic.MessageParam[] = [{ role: "user", content: userPrompt }];
  let payload: SoWhatPayload | null = null;
  let violations: string[] = [];
  for (let attempt = 0; attempt < 2; attempt++) {
    const t0 = Date.now();
    const response = await client.messages.create({
      model: MODEL,
      max_tokens: 600,
      system: systemPrompt,
      messages,
    });

    const raw = response.content
      .filter((b) => b.type === "text")
      .map((b) => (b as { text: string }).text)
      .join("")
      .trim();
    const text = raw
      .replace(/^```(?:json)?\s*/i, "")
      .replace(/\s*```\s*$/i, "")
      .trim();

    let draft: SoWhatPayload;
    try {
      draft = JSON.parse(text) as SoWhatPayload;
    } catch {
      recordAiUsage({ route: ROUTE, model: MODEL, response, latency_ms: Date.now() - t0, status: "error", notes: "invalid_json" });
      return NextResponse.json({ error: "AI returned invalid JSON" }, { status: 500 });
    }

    violations = checkGrounding(`${draft.headline ?? ""}\n${draft.body ?? ""}`, grounding);
    recordAiUsage({
      route: ROUTE,
      model: MODEL,
      response,
      latency_ms: Date.now() - t0,
      ...(violations.length ? { notes: `ungrounded_attempt_${attempt + 1}: ${violations.join("; ").slice(0, 400)}` } : {}),
    });
    if (violations.length === 0) {
      payload = draft;
      break;
    }
    messages.push(
      { role: "assistant", content: raw },
      { role: "user", content: `Your draft states facts that are not in the data:\n${violations.map((v) => `- ${v}`).join("\n")}\nRewrite it. Use only the counts and dates exactly as given in the data. Output JSON only.` },
    );
  }

  if (!payload) {
    // 200 with an error: the client renders nothing (honest absence, never a
    // wrong figure). Not cached, so the next view tries again.
    return NextResponse.json({ error: "AI summary withheld: failed grounding check", violations }, { status: 200 });
  }

  cache.set(`${PROMPT_VERSION}:${drugId}`, { payload, generated: Date.now() });
  return NextResponse.json({ ...payload, cached: false, generated_at: new Date().toISOString() });
}
