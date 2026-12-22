"""
Guards on the scrapers' first-word prefix match (BaseScraper._find_or_create_drug).
──────────────────────────────────────────────────────────────────────────────
The resolver tries an exact generic-name match, then falls back to "any drug
whose name starts with the query's first word". That tier exists for salt
forms ("amoxicillin trihydrate" → "amoxicillin") and is right for them.

It is wrong when the first word says nothing about the molecule. Vaccine
names start with "Vaccino", "Vaccin", "Vaccinum", "Vacuna", "Virus"…, so the
fallback filed notices for unrelated vaccines on whichever record happened to
start with that word: on 2026-11-23, 69 of 213 live vaccine notices sat on
another vaccine's record (the Italian "Vaccino Haemophilus influenzae B…"
record held Vaxigrip, Fluenz, Nimenrix, Verorab …; the Latvian "Vaccinum
Hepatitidis A…" record held flu, HPV and hexavalent notices). Brand prefixes
do the same within a family: "Boostrix Polio" (DTaP-IPV) landed on "Boostrix"
(DTaP), "Priorix" (MMR) on "Priorix-Tetra" (MMRV).

Two guards, both pure functions so the repair script
(backend/scripts/repair_vaccine_misfiling.py) predicts the resolver exactly:

  1. prefix_first_word(): no prefix tier at all when the first word is a
     generic word (a stop-list of multilingual vaccine / toxoid / antigen
     words). Such a name falls through to auto-create, like any new drug.
  2. prefix_match_allowed(): when either side is a vaccine, the candidate the
     prefix query returns must be the SAME vaccine type as the query
     (drugs.vaccine_type vs vaccine_types.vaccine_type(query)). A non-vaccine
     query never lands on a typed vaccine record, a vaccine query never lands
     on an untyped or differently-typed one.

Non-vaccine names whose prefix candidate is not a typed vaccine resolve
exactly as before — same query, same first row — so no existing shortage_id
outside vaccines moves.
"""

from __future__ import annotations

from backend.utils.vaccine_types import NOT_A_VACCINE, is_vaccine_text, vaccine_type

# Minimum first-word length for the prefix tier (unchanged from the resolver).
MIN_PREFIX_LEN = 4

# First words that name a product class, not a molecule. Lowercase, compared
# after stripping trailing punctuation. Only words that START real vaccine /
# toxoid / antigen names in our sources; generic words elsewhere (insulin,
# immunoglobulin …) are a separate, wider change — see the PR.
GENERIC_FIRST_WORDS: frozenset[str] = frozenset({
    # "vaccine" — en, fr, nl, it, ro, la, es, pt, de, cs/sk/lv/lt, no, hr/sl, fi, pl, is, da/sv
    "vaccine", "vaccines", "vaccin", "vaccins", "vaccino", "vaccini", "vaccinum",
    "vaccinul", "vaccinuri", "vacuna", "vacunas", "vacina", "vacinas", "vakzine",
    "impfstoff", "vakcína", "vakcina", "vakcíny", "vakcinas", "vakcīna", "vaksine",
    "vaksin", "cjepivo", "cepivo", "rokote", "szczepionka", "bóluefni",
    "vaccination",
    # Antigen-class words that open a vaccine's INN-style name
    "virus", "viruses", "vírus", "virusul", "toxoid", "toxoide", "toxoïde",
    "tossoide", "tossoidi", "toksoid", "anatoxine", "antigen", "antigene",
    "antigène", "antígeno", "antigeno", "polysaccharide", "polisaccaride",
    "polisacárido",
})


def _first_word(normalised: str) -> str:
    parts = normalised.split()
    return parts[0].rstrip(";,") if parts else ""


def prefix_first_word(normalised: str) -> str | None:
    """The word to prefix-match on, or None when the prefix tier must not run
    (too short, or a generic word that says nothing about the molecule)."""
    word = _first_word(normalised)
    if len(word) < MIN_PREFIX_LEN:
        return None
    if word.rstrip(".:-") in GENERIC_FIRST_WORDS:
        return None
    return word


def query_vaccine_type(normalised: str) -> tuple[bool, str | None]:
    """(is the query a vaccine?, its vaccine type or None)."""
    if not is_vaccine_text(normalised):
        return False, None
    return True, vaccine_type(normalised)


def _candidate_type(candidate: dict) -> str | None:
    vt = candidate.get("vaccine_type")
    return None if vt in (None, "", NOT_A_VACCINE) else vt


def prefix_match_allowed(normalised: str, candidate: dict) -> bool:
    """May the prefix tier return `candidate` (a drugs row with at least
    id, vaccine_type) for the query `normalised`?"""
    is_vax, q_type = query_vaccine_type(normalised)
    c_type = _candidate_type(candidate)
    if not is_vax and c_type is None:
        return True                      # the original salt-form case
    return q_type is not None and q_type == c_type
