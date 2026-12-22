// Post-generation grounding check for the drug-page "Mederti AI summary"
// (/api/drugs/[id]/so-what). The model writes prose; this rejects prose that
// states a year, a month-and-year, or a brand/product/country count that is
// not in the structured input it was given.
//
// Why: Amoxicillin (AU) was summarised as "Two Australian brands leaving the
// market … by June 2025" when the input held ONE brand (Amoxil, two products)
// whose registrations ended 1 Sep 2026 and 5 Jun 2026. Prompt rules alone do
// not stop a model miscounting or mis-dating; a check on the output does.

const MONTHS = [
  "january", "february", "march", "april", "may", "june",
  "july", "august", "september", "october", "november", "december",
];
const MONTH_ABBR = MONTHS.map((m) => m.slice(0, 3));

const NUMBER_WORDS: Record<string, number> = {
  one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8,
  nine: 9, ten: 10, eleven: 11, twelve: 12, thirteen: 13, fourteen: 14,
  fifteen: 15, sixteen: 16, seventeen: 17, eighteen: 18, nineteen: 19, twenty: 20,
  single: 1, both: 2, pair: 2,
};

/** "2026-06-05" → "5 June 2026" (never guesses: bad input → the input). */
export function fmtLongDate(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (!m) return iso;
  const mi = Number(m[2]) - 1;
  if (mi < 0 || mi > 11) return iso;
  return `${Number(m[3])} ${MONTHS[mi][0].toUpperCase()}${MONTHS[mi].slice(1)} ${m[1]}`;
}

export interface GroundingFacts {
  /** The full text the model was given; every year and ISO date in it is allowed. */
  inputText: string;
  /** Permitted counts of distinct brands (e.g. per-country and overall). */
  brandCounts: number[];
  /** Permitted counts of products / presentations / notices. */
  productCounts: number[];
  /** Permitted counts of countries / markets. */
  countryCounts: number[];
  /** Brands named on the notices. A notice discontinues a PRODUCT; saying
   *  "<Brand> exits the market" claims the whole brand is gone, which the
   *  notices alone never show (Amoxil 500mg stayed registered while two
   *  Amoxil products were cancelled). */
  brands?: string[];
}

function toInt(tok: string): number | null {
  const t = tok.toLowerCase().replace(/,/g, "");
  if (/^\d+$/.test(t)) return Number(t);
  return NUMBER_WORDS[t] ?? null;
}

/**
 * Returns a list of human-readable violations; empty means the text is
 * grounded on the checks we can make mechanically.
 */
export function checkGrounding(text: string, facts: GroundingFacts): string[] {
  const out: string[] = [];
  const input = facts.inputText;

  // ── Years ────────────────────────────────────────────────────────────────
  const allowedYears = new Set(input.match(/\b(?:19|20)\d{2}\b/g) ?? []);
  for (const y of new Set(text.match(/\b(?:19|20)\d{2}\b/g) ?? [])) {
    if (!allowedYears.has(y)) out.push(`year ${y} is not in the input`);
  }

  // ── Month + year ("June 2025", "5 Jun 2026") must match an input date ──
  const allowedMonthYears = new Set<string>();
  for (const m of input.matchAll(/\b((?:19|20)\d{2})-(\d{2})-\d{2}\b/g)) {
    allowedMonthYears.add(`${Number(m[2]) - 1}-${m[1]}`);
  }
  for (const m of input.matchAll(/\b([A-Za-z]{3,9})\s+((?:19|20)\d{2})\b/g)) {
    const i = MONTH_ABBR.indexOf(m[1].slice(0, 3).toLowerCase());
    if (i >= 0 && MONTHS[i].startsWith(m[1].toLowerCase())) allowedMonthYears.add(`${i}-${m[2]}`);
  }
  for (const m of text.matchAll(/\b([A-Za-z]{3,9})\.?\s+((?:19|20)\d{2})\b/g)) {
    const word = m[1].toLowerCase();
    const i = MONTH_ABBR.indexOf(word.slice(0, 3));
    if (i < 0 || !MONTHS[i].startsWith(word)) continue;
    if (!allowedMonthYears.has(`${i}-${m[2]}`)) out.push(`date "${m[0]}" is not in the input`);
  }

  // ── Counts of brands / products / countries ─────────────────────────────
  // "<number> [up to three words] <noun>" — e.g. "Two Australian brands",
  // "2 Amoxil products", "nine countries".
  const numTok = `\\d[\\d,]*|${Object.keys(NUMBER_WORDS).join("|")}`;
  const re = new RegExp(`\\b(${numTok})\\b((?:\\s+[A-Za-z][\\w'-]*){0,3}?)\\s+(brands?|products?|presentations?|formulations?|countries|country|markets?)\\b`, "gi");
  for (const m of text.matchAll(re)) {
    const n = toInt(m[1]);
    if (n == null) continue;
    const noun = m[3].toLowerCase();
    const between = (m[2] ?? "").toLowerCase();
    // "one of the brands", "two of its products" read as partitives; the
    // number is still a claimed count, so it is checked the same way.
    if (/\b(?:per|each|every)\b/.test(between)) continue;
    const pool = noun.startsWith("brand") ? facts.brandCounts
      : noun.startsWith("countr") || noun.startsWith("market") ? facts.countryCounts
      : facts.productCounts;
    if (!pool.includes(n)) {
      out.push(`"${m[0].trim()}" — ${n} ${noun} is not a count in the input (allowed: ${[...new Set(pool)].sort((a, b) => a - b).join(", ") || "none"})`);
    }
  }

  // ── Claims about what is left on the market ────────────────────────────
  // The input is a list of notices, not the product register, so "empties
  // the market" / "no other products" can never be grounded in it.
  const remain = /\b(?:empt(?:y|ies|ied|ying)\s+(?:the\s+)?(?:\w+\s+)?(?:market|shelves)|no (?:other|remaining|registered)\s+(?:[\w-]+\s+){0,3}?(?:products?|brands?|registrations?)|holds no (?:other |active )?registrations?|wip(?:es|ed|ing) out)\b/i.exec(text);
  if (remain) out.push(`"${remain[0]}" claims to know what is left on the market; the notices are not the full register`);

  // ── "<Brand> exits / leaves / quits" — whole-brand exit claims ──────────
  for (const b of facts.brands ?? []) {
    const esc = b.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const m = new RegExp(`\\b${esc}(?:'s)?\\s+(?:brand\\s+)?(?:exits?|leaves|is leaving|quits|withdraws|pulls out)\\b`, "i").exec(text);
    if (m) out.push(`"${m[0]}" claims the whole ${b} brand is leaving; the notices cover specific products only — say "N ${b} products" instead`);
  }

  return out;
}
