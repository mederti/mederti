// Regression check for the drug-page AI summary grounding guard.
// Run: npx tsx scripts/check-so-what-grounding.ts
//
// Fixture: Amoxicillin (AU), 2026-12-17 — the summary read "Two Australian
// brands leaving the market … by June 2025" while the input held one brand
// (Amoxil, two products) whose registrations ended 1 Sep and 5 Jun 2026.
import assert from "node:assert/strict";
import { checkGrounding, fmtLongDate } from "../lib/ai/so-what-grounding";

const input = `TODAY: 17 December 2026
- AU: 2 active notices = 2 products (2 discontinued); distinct brands: 1 (Amoxil)
- AU (high): discontinuation | registration ENDED on 1 September 2026 (in the past)
- AU (high): discontinuation | registration ENDED on 5 June 2026 (in the past)`;
const facts = { inputText: input, brandCounts: [1], productCounts: [2], countryCounts: [1, 0], brands: ["Amoxil"] };

assert.equal(fmtLongDate("2026-06-05"), "5 June 2026");

const bad = checkGrounding("Two Australian brands leaving the market\nThe second withdrawal takes effect by June 2025.", facts);
assert.ok(bad.some((v) => v.includes("year 2025")), "rejects a year absent from the input");
assert.ok(bad.some((v) => v.includes('"June 2025"')), "rejects a month-year absent from the input");
assert.ok(bad.some((v) => v.includes("2 brands")), "rejects a brand count absent from the input");

assert.ok(checkGrounding("Amoxil exits the Australian market", facts).length > 0, "rejects a whole-brand exit claim");
assert.ok(checkGrounding("Australia now has no registered amoxicillin products", facts).length > 0, "rejects a claim about what remains");
assert.ok(checkGrounding("short in nine countries", facts).length > 0, "rejects a country count absent from the input");

assert.deepEqual(
  checkGrounding("Two Amoxil products leave Australia\nThe syrup's registration ended on 5 June 2026 and the capsule's on 1 September 2026. Alternative brands are available.", facts),
  [],
  "accepts a summary grounded in the input",
);

console.log("so-what grounding checks: all passed");
