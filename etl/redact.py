"""PII redaction for LTB order text: runs BEFORE any extraction rule sees the text.

Brief (Architectural & Privacy Standards): "Automated Named Entity Recognition (NER) must
explicitly detect and mask PII, including tenant names, representative names, and exact
unit numbers before extracting root eviction causes, estimated rents, or financial arrears."

Three layers, in this order:

1. Structural NER (the order's own layout). LTB orders name the parties in fixed places:
   the citation line ("... v Surname, 2026 ONLTB 123"), the "In the matter of:" address,
   and the "Between: <landlord> Landlord and <tenants> Tenant(s)" block. Those spans are
   masked, and every later mention of the same names is masked too (this catches names in
   capitals, which statistical NER often misses).
2. Unit numbers: "Unit 1204", "Apt. 5B", "Suite 3", "#12", the "1204-55 King St" address
   form, and the bare unit numbers listed in a "Units affected" schedule.
3. Statistical NER: spaCy `en_core_web_sm`, repeated until it finds no new PERSON entity
   (masking one name changes the context of the next); every name found is also masked
   wherever else it appears.

Masks are fixed tokens: [PERSON], [TENANT], [LANDLORD], [ADDRESS], [UNIT]. Schedules keep
one [UNIT] token per listed unit, so units can still be COUNTED after redaction.
Role words the rules depend on ("the Tenant", "the Landlord", "Member") are never masked,
and a single surname only masks words with the same capitalisation, so an ordinary
lower-case word the rules read is never touched.

`redact(text)` returns the masked text and counts of what was masked (never the values).
Checked by `python -m analysis.redaction_check` (extraction unchanged, nothing left).
"""
from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache

MODEL = "en_core_web_sm"
MAX_PASSES = 4
# Words spaCy sometimes tags PERSON that are roles or legal terms in these orders.
KEEP = {"tenant", "tenants", "landlord", "landlords", "member", "board", "order", "interim",
        "vice chair", "the tenant", "the landlord", "ltb", "rta", "residential tenancies act",
        "hearing", "schedule", "section", "file number", "toronto", "ontario", "o. reg", "o.reg", "reg",
        "hearings officer", "hearing officer"}
# Never a name on their own inside a party block.
STOP = {"the", "and", "of", "for", "inc", "ltd", "limited", "corp", "corporation", "company", "co",
        "et", "al", "mr", "mrs", "ms", "dr", "estate", "trustee", "in", "trust", "o/a", "c/o"}
# Single words never propagated as names: they are also ordinary words in these orders.
COMMON = {"will", "may", "mark", "page", "rent", "hall", "bay", "king", "queen", "court", "street", "road",
          "date", "order", "said", "under", "paid", "price", "rose", "grant", "young", "long", "best"}

UNIT_WORD = re.compile(r"\b(Unit|Apt\.?|Apartment|Suite|Ste\.?|Room|Rm\.?)\s*#?\s*([A-Za-z]?\d{1,5}[A-Za-z]?(?:\s?-\s?[A-Za-z0-9]{1,5})?)\b")
UNIT_HASH = re.compile(r"(?<![\w$])#\s?([A-Za-z]?\d{1,5}[A-Za-z]?)\b")
# "1204-55 King St" / "B12 - 300 Queen St W": unit, dash, street number, street name.
UNIT_ADDR = re.compile(r"\b([A-Za-z]?\d{1,5}[A-Za-z]?)\s?-\s?(\d{1,6}[A-Za-z]?\s+[A-Z][A-Za-z]+)")
UNIT_SCHEDULE = re.compile(r"Schedule\s+\w+\s*[-–:]\s*(?:Rental\s+)?Units?\s+(?:affected|Affected)[^\n]*\n", re.I)
BARE_UNIT = re.compile(r"^(?:unit\s+|apt\.?\s+|suite\s+|#)?[A-Za-z]?\d{1,5}[A-Za-z]?(?:\s?-\s?[A-Za-z0-9]{1,5})?$", re.I)
# "Citation: Applicant v Respondent, 2026 ONLTB 123": either side can be a tenant (T orders
# are brought by tenants), so both sides are masked.
CITATION = re.compile(r"(Citation:\s*)([^\n]{2,160}?)(\s+v\.?\s+)([^,\n]{2,160}?)(,\s*\d{4}\s+ONLTB)")
# English "In the matter of:" and French "Dans l'affaire du logement :" (either may break across lines).
MATTER = re.compile(r"((?:In the matter\s+of|Dans l['’]affaire\s+(?:du|de la|des)\s+\w+)\s*:\s*)([^\n]{0,200}\n?[^\n]{0,200}?)(\b[A-Z]\d[A-Z]\s?\d[A-Z]\d\b|\n\s*\n)")
# "Between: X Landlord(s) and Y Tenant(s)" (L orders) or "Between: X Tenant(s) and Y Landlord(s)"
# (T orders). Each party block is capped at 300 characters so a missing role word can never
# make the match run on into the body of the order.
BETWEEN = re.compile(r"Between:\s*([\s\S]{1,300}?)\s+(Landlords?|Tenants?)\b\s+and\s+([\s\S]{1,300}?)\s+(Tenants?|Landlords?)\b",
                     re.I)
PARTY_SPLIT = re.compile(r"\s*(?:,|\band\b|&|\n)\s*")
# Name shapes statistical NER often misses: "D. Alton", "J.K. Lee", "Ms. Ng", "Mr Smith-Jones".
INITIAL_NAME = re.compile(r"\b[A-Z]\.(?:\s?[A-Z]\.)*\s?(?!Reg\b)[A-Z][a-z]+(?:[-'’][A-Z][a-z]+)?\b")
HONORIFIC = re.compile(r"\b(Mr|Mrs|Ms|Miss|Mx|Dr)\.?\s+(?:[A-Z]\.\s?)?[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?")
# A capitalised name right after a role word: "legal representative, Sam Okafor, attended".
ROLE_NAME = re.compile(r"((?i:representative|agent|paralegal|lawyer|counsel|Member|Vice[- ]Chair|Adjudicator|"
                       r"support person|witness|interpreter|superintendent|manager|manager of supports)s?['’]?,?\s+)"
                       r"((?:[A-Z][a-z][\w'’-]*|[A-Z]\.)(?:\s+(?:[A-Z][a-z][\w'’-]*|[A-Z]\.)){0,3})"
                       r"(?=\s*[,.(]|\s+(?:attended|appeared|participated|and|was|who|also)\b)")
ROLE_SKIP = {"The", "Tenant", "Tenants", "Landlord", "Landlords", "Board", "On", "For", "Of", "Who", "I",
             "Landlord's", "Tenant's", "Co-op", "Dispute", "Resolution", "Officer", "Hearing", "Hearings", "And"}
# Found by the 60-order hand check (2026-12-04): names the layers above missed.
# The member's name on the "Date Issued" line, on the same line or the next one.
DATE_ISSUED = re.compile(r"(Date (?:Issued|Amended)[ \t]*(?:\n[ \t]*){0,3})((?:[A-Z][\w'’.-]+[ \t]+){1,3}[A-Z][\w'’-]+)(?=[ \t]*(?:\n|$))")
# A capitalised word right before or after a mask is usually the rest of that name ("Henok [TENANT]").
NEAR_MASK_SKIP = {"Tenant", "Tenants", "Landlord", "Landlords", "Member", "Members", "Inc", "Ltd", "Limited",
                  "Corporation", "Board", "Hearing", "Hearings", "Officer", "Representative", "Legal", "Agent",
                  "Issued", "Date", "The", "And", "Vice", "Chair", "Dispute", "Resolution", "Order", "Page",
                  "Street", "Toronto", "Ontario", "Schedule", "Summary", "Paralegal", "Counsel", "Lawyer",
                  "Associate", "Adjudicator", "Sheriff", "Between", "Only", "Both", "Co-op", "Citation",
                  "Mediator", "Interpreter", "Witness", "Support", "Trust", "Applicant", "Respondent",
                  "January", "February", "March", "April", "May", "June", "July", "August", "September",
                  "October", "November", "December", "See", "Less", "Plus", "Total", "Amount", "Rent",
                  "Superintendent", "Manager", "Property", "Housing", "Homes", "Cst", "Constable"}
BEFORE_MASK = re.compile(r"\b([A-Z][a-z][\w'’-]+)(?=[ \t]+\[(?:TENANT|PERSON|LANDLORD)\])")
AFTER_MASK = re.compile(r"(\[(?:TENANT|PERSON)\])([ \t]+)([A-Z][a-z][\w'’-]+)\b")
BEFORE_ROLE_VERB = re.compile(r"\b([A-Z][a-z]+[ \t]+[A-Z][a-z]+)(?=[ \t]+appeared as\b)")
# Bare unit numbers: "202 - T. [PERSON]" in attendance lists, and "the following units: 0106, 0111, ...".
UNIT_BEFORE_NAME = re.compile(r"(?<![\w$.,/])([A-Za-z]?\d{2,5}[A-Za-z]?)[ \t]?-[ \t]?(?=(?:[A-Z]\.[ \t]?)?\[(?:PERSON|TENANT)\])")
_NM = r"(?:[A-Z][a-z][\w'’-]+|\[(?:PERSON|TENANT)\])"
ATTEND_LIST = re.compile(r"(?<=[:;,][ \t])[A-Za-z]?\d{2,5}[A-Za-z]?[ \t]?-[ \t]?(?:[A-Z]\.[ \t]?)?" + _NM +
                         r"(?:[ \t]+(?:and[ \t]+)?" + _NM + r"){0,3}")
UNIT_LIST = re.compile(r"((?i:following (?:rental )?units?):[ \t]*)([^.]{1,3000})")
POSTAL = re.compile(r"\b([A-Z]\d[A-Z])\s?\d[A-Z]\d\b")
# Rent-increase (L5) orders: "Schedule 2 - Tenants who are Affected" lists every tenant by name, and
# the rent table starts each row with "0101, 24 Some Road" (unit, street address) before the percentages.
TENANT_SCHEDULE = re.compile(r"Schedule\s+\w+\s*[-–:]\s*Tenants?\s+who\s+are\s+Affected[^\n]*\n", re.I)
UNIT_ADDR_ROW = re.compile(r"(?m)^([ \t]*)[A-Za-z]?\d{1,5}[A-Za-z]?,[ \t]*\d{1,6}[A-Za-z]?[ \t]+(?:[A-Z][\w.'’-]*[ \t]+){1,5}?(?=\d+(?:\.\d+)?[ \t]?%)")


def _shapes(text: str, c: Counter) -> str:
    """Rule layer for names statistical NER misses (initials, titles, names after role words)."""
    text, k = INITIAL_NAME.subn("[PERSON]", text)
    c["person_rule"] += k
    text, k = HONORIFIC.subn(lambda m: f"{m.group(1)}. [PERSON]", text)
    c["person_rule"] += k

    def role(m):
        if m.group(2).split()[0] in ROLE_SKIP:
            return m.group(0)
        c["person_rule"] += 1
        return m.group(1) + "[PERSON]"
    return ROLE_NAME.sub(role, text)


def shapes_left(text: str) -> int:
    """Name-shaped strings still present (used by the leak check)."""
    roles = sum(1 for m in ROLE_NAME.finditer(text) if m.group(2).split()[0] not in ROLE_SKIP)
    return len(INITIAL_NAME.findall(text)) + len(HONORIFIC.findall(text)) + roles
BOUNDARY_L, BOUNDARY_R = r"(?<![\w\[])", r"(?![\w\]])"


@lru_cache(maxsize=1)
def _nlp():
    import spacy
    return spacy.load(MODEL, disable=["parser", "lemmatizer", "tagger", "attribute_ruler", "morphologizer"])


def _name_word(w: str, min_len: int = 4) -> bool:
    """A single word that may stand alone as a name. 4+ letters for names spaCy found; tenant
    names from the order's own party block go down to 2 letters (Li, Ng, Doe), matched only
    with the same capitalisation."""
    w = w.strip(".,;:'\"()")
    return (len(w) >= min_len and w[0].isupper() and re.fullmatch(r"[^\W\d_][^\W\d_'’-]*(?:['’-][^\W\d_]+)*", w)
            and w.lower() not in KEEP and w.lower() not in STOP and w.lower() not in COMMON)


def _name_parts(span: str, words: bool = True) -> list[str]:
    """Names inside a party block, longest first, so 'Jane Doe' is replaced before 'Jane'.
    words=True also returns single given names / surnames for later bare mentions (tenants);
    landlords are often companies, whose single words ('Housing', 'Corporation') are not names."""
    out = set()
    for p in PARTY_SPLIT.split(span):
        p = re.sub(r"\s+", " ", p).strip(" .;:'\"")
        if len(p) >= 3 and p.lower() not in KEEP and p.lower() not in STOP and not re.fullmatch(r"[\d\W]+", p):
            out.add(p)
            if words:
                out.update(w.strip(".,;:'\"()") for w in p.split() if _name_word(w, min_len=2))
    return sorted(out, key=len, reverse=True)


def _mask_name(text: str, name: str, token: str, min_len: int = 4) -> tuple[str, int]:
    """Multi-word names: any case, any spacing. Single words: exact case or capitals only."""
    ws = name.split()
    if len(ws) > 1:
        pat = BOUNDARY_L + r"\s+".join(map(re.escape, ws)) + BOUNDARY_R
        return re.subn(pat, token, text, flags=re.I)
    if not _name_word(name, min_len):
        return text, 0
    total = 0
    for form in {name, name.upper()}:
        text, k = re.subn(BOUNDARY_L + re.escape(form) + BOUNDARY_R, token, text)
        total += k
    return text, total


def _mask_known(text: str, names: list[str], token: str, c: Counter, key: str, min_len: int = 4) -> str:
    for n in names:
        text, k = _mask_name(text, n, token, min_len)
        c[key] += k
    return text


def _units(text: str, c: Counter) -> str:
    # Bare numbers listed in a units-affected schedule: one [UNIT] per listed unit.
    m = UNIT_SCHEDULE.search(text)
    if m:
        head, tail = text[: m.end()], text[m.end():]
        lines = tail.split("\n")
        for i, line in enumerate(lines):
            s = line.strip()
            if s.lower().startswith("schedule"):
                break
            if s and BARE_UNIT.match(s):
                lines[i] = line.replace(s, "[UNIT]")
                c["unit"] += 1
        text = head + "\n".join(lines)
    text, k = UNIT_WORD.subn(lambda m: f"{m.group(1)} [UNIT]", text)
    c["unit"] += k
    text, k = UNIT_ADDR.subn(lambda m: f"[UNIT]-{m.group(2)}", text)
    c["unit"] += k
    text, k = UNIT_HASH.subn("[UNIT]", text)
    c["unit"] += k
    return text


def persons_left(text: str) -> list[tuple[int, int]]:
    """PERSON spans spaCy still finds, ignoring role words and existing masks."""
    out = []
    for e in _nlp()(text).ents:
        t = re.sub(r"\s+", " ", e.text).strip()
        touches_mask = ("[" in t or "]" in t or text[max(0, e.start_char - 1):e.start_char] == "["
                        or text[e.end_char:e.end_char + 1] == "]")
        if e.label_ == "PERSON" and not touches_mask and t.lower() not in KEEP and len(t) > 1:
            out.append((e.start_char, e.end_char))
    return out


def _between(text: str):
    """The party block and which side is the tenant: (match, landlord group, tenant group)."""
    b = BETWEEN.search(text)
    if not b or b.group(2)[0].lower() == b.group(4)[0].lower():
        return None, None, None
    return (b, 1, 3) if b.group(2).lower().startswith("landlord") else (b, 3, 1)


def party_names(text: str) -> tuple[list[str], list[str]]:
    """Tenant and landlord names named in the order's own layout (party block and citation).
    Tenant names include single given names / surnames (2+ letters); landlord names are
    kept whole, because landlords are often companies. Used by redact() and by the leak check."""
    tenants, landlords = [], []
    b, lg, tg = _between(text)
    # Tenant applications (file LTB-T-…) name the tenant first in the citation.
    tenant_first = (tg == 1) if b else bool(re.search(r"LTB-T-\d", text[:3000]))
    if b:
        landlords += _name_parts(b.group(lg), words=False)
        tenants += _name_parts(b.group(tg))
    m = CITATION.search(text)
    if m:
        tg_c = 2 if tenant_first else 4
        tenants += _name_parts(m.group(tg_c))
        landlords += _name_parts(m.group(6 - tg_c), words=False)
    key = lambda n: (-len(n), n)  # noqa: E731
    return sorted(set(tenants), key=key), sorted(set(landlords), key=key)


def _form_fields(text: str, c: Counter) -> str:
    """LTB discontinuance forms put the filled-in fields (names in capitals, the address, dates,
    the file number) as bare lines after the last "Page 1 of 1". Every such line with letters is
    masked, except file numbers."""
    if "DISCONTINUANCE ORDER" not in text.upper():
        return text
    i = text.rfind("Page 1 of 1")
    if i < 0:
        return text
    head, tail = text[: i + len("Page 1 of 1")], text[i + len("Page 1 of 1"):]
    lines = tail.split("\n")
    for k, line in enumerate(lines):
        if re.search(r"[A-Za-z]", line) and not re.search(r"L\s?T\s?B\s?-", line):
            lines[k] = "[ADDRESS]" if POSTAL.search(line) or re.search(r"\d+\s+\w+", line) else "[PERSON]"
            c["form_field"] += 1
    return head + "\n".join(lines)


def _l5_schedules(text: str, c: Counter) -> str:
    """Mask the tenant-name schedule and the unit/address column of the rent table (L5 orders).
    The table rows keep their percentages, so rows can still be counted."""
    m = TENANT_SCHEDULE.search(text)
    if m:
        head, tail = text[: m.end()], text[m.end():]
        lines = tail.split("\n")
        for k, line in enumerate(lines):
            if line.strip().lower().startswith("schedule"):
                break
            if re.search(r"[A-Za-z]", line):
                lines[k] = "[TENANT]"
                c["tenant_schedule"] += 1
        text = head + "\n".join(lines)
    text, k = UNIT_ADDR_ROW.subn(lambda m: m.group(1) + "[UNIT], [ADDRESS] ", text)
    c["unit"] += k
    return text


def _near_masks(text: str, c: Counter) -> str:
    """Last pass: words next to a mask that complete a name, names before 'appeared as', member names
    on the 'Date Issued' line, and bare unit numbers next to names or in unit lists."""
    def name(m, g=1):
        w = m.group(g)
        if w in NEAR_MASK_SKIP or w.lower() in KEEP or w.lower() in STOP:
            return m.group(0)
        c["person_near_mask"] += 1
        return m.group(0).replace(w, "[PERSON]")
    text = DATE_ISSUED.sub(lambda m: m.group(0) if any(w in NEAR_MASK_SKIP for w in m.group(2).split())
                           else m.group(1) + "[PERSON]", text)
    text = BEFORE_ROLE_VERB.sub("[PERSON]", text)
    for _ in range(2):   # "Marck Smith [PERSON]" needs two steps
        text = BEFORE_MASK.sub(name, text)
        text = AFTER_MASK.sub(lambda m: name(m, 3), text)
    text, k = ATTEND_LIST.subn("[UNIT] - [PERSON]", text)   # "; 514 - Ilse Brandvold" in L5 attendance lists
    c["unit"] += k
    text, k = UNIT_BEFORE_NAME.subn("[UNIT] - ", text)
    c["unit"] += k
    text = UNIT_LIST.sub(lambda m: m.group(1) + re.sub(r"\b[A-Za-z]?\d{1,5}[A-Za-z]?\b", "[UNIT]", m.group(2)), text)
    return text


# Fixed layout lines that never hold a name but that the rules rely on: page footers, file numbers
# and schedule headings. spaCy has tagged "Order Page 4" and a "Schedule 1 - Units Affected" heading
# as PERSON, which broke unit counting, so these lines are set aside before masking and put back after.
LAYOUT_LINE = re.compile(r"^[ \t]*(?:Order Page \d+ (?:out )?of \d+|File Number:[ \t]*\S+|Schedule[ \t]+\w+[ \t]*[-–:][^\n]{0,120})[ \t]*$",
                         re.M | re.I)


def redact(text: str) -> tuple[str, dict]:
    c: Counter = Counter()
    # 1. structural parties: names first (from the raw layout), then the spans themselves
    tenants, landlords = party_names(text)
    b, lg, tg = _between(text)
    if b:
        repl = {lg: "[LANDLORD]", tg: "[TENANT]"}
        text = text[: b.start(1)] + repl[1] + text[b.end(1): b.start(3)] + repl[3] + text[b.end(3):]
        c["party_block"] += 1
    m = CITATION.search(text)
    if m:
        # Applicant and respondent: either may be a person, so both sides are masked.
        text = text[: m.start(2)] + "[PARTY]" + m.group(3) + "[PARTY]" + text[m.end(4):]
        c["citation"] += 1
    m = MATTER.search(text)
    if m:
        fsa = POSTAL.match(m.group(3))   # keep the forward sortation area only, never the full postal code
        text = text[: m.start(2)] + "[ADDRESS] " + (fsa.group(1) if fsa else m.group(3)) + text[m.end(3):]
        c["address"] += 1
    text = _form_fields(text, c)
    text = _l5_schedules(text, c)
    text = _mask_known(text, tenants, "[TENANT]", c, "tenant_mention", min_len=2)
    text = _mask_known(text, landlords, "[LANDLORD]", c, "landlord_mention")
    # 2. unit numbers, before spaCy, so it never reads them as anything else
    text = _units(text, c)
    # 2b. name shapes NER tends to miss (initials, titles, names right after a role word)
    text = _shapes(text, c)
    # 3. statistical NER until nothing new is found; each name is masked everywhere.
    # Layout lines are set aside first (after units are masked, so schedules are still found above).
    kept: list[str] = []

    def _keep(m):
        kept.append(m.group(0))
        return f"{len(kept) - 1}"

    text = LAYOUT_LINE.sub(_keep, text)
    for _ in range(MAX_PASSES):
        spans = persons_left(text)
        if not spans:
            break
        found = set()
        for s, e in reversed(spans):
            found.add(re.sub(r"\s+", " ", text[s:e]).strip())
            text = text[:s] + "[PERSON]" + text[e:]
        c["person_ner"] += len(spans)
        for n in sorted(found, key=len, reverse=True):
            for part in [n] + n.split():
                text, k = _mask_name(text, part, "[PERSON]")
                c["person_mention"] += k
    c["ner_unresolved"] += bool(persons_left(text))
    text = re.sub(r"(\d+)", lambda m: kept[int(m.group(1))], text)
    text = _near_masks(text, c)
    return text, dict(c)
