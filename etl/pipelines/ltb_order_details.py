"""LTB order PDFs -> one detail event per order (NLP phase, rule-based extraction).

Source: the order PDFs linked from the LTB Order Catalogue CSV
        (column "ContentDownload URL"), Ontario Data Catalogue `ltb-order-catalogue`.
Grain:  one event per order document that has a ltb_orders event (Toronto, 2026).

What is extracted (payload, all numbers or fixed categories, never free text):
    units           rental units listed in the order's "Units affected" schedule
                    (building-wide orders: the partner asked for this, 2026-11)
    agi             above-guideline increase granted, % (L5)
    arrears         rent arrears stated in the order, $
    rent            lawful monthly rent stated in the order, $
    hearing         video | inperson | written | phone | none
    tenantpresent   true / false (tenant or tenant's representative at the hearing)
    outcome         eviction | paymentplan | conditions (tenancy continues on conditions) |
                    discontinued (tenant paid before the hearing) |
                    dismissed | setaside | withdrawn | review (review request or set-aside motion decided; earlier order stands) |
                    rentincrease | money | other
    french          order written in French (rules are English-only: fields may be missed)
    voidable        eviction order the tenant can void by paying (s.74)
    consent         order made on consent or after mediation
    grounds         reasons the landlord gave (list): nonpayment, ownuse, renovation,
                    persistentlate, damage, safety, interference, illegal,
                    overcrowding, breach
    maintenance     tenant raised maintenance or other issues under s.82
    pages           pages in the PDF

Privacy (brief: automated NER must detect and mask PII BEFORE extraction): each
order's text is first passed through etl/redact.py, which masks tenant, landlord and
representative names (the order's party block and citation, spaCy NER repeated until
nothing new is found, and rules for initials, titles and names after role words) and
exact unit numbers. Only then do the rules below read it. analysis/redaction_check.py
verifies on a random sample that nothing is left and that the extraction is unchanged.
The text exists only in memory while one order is parsed; it is never written to the
database, to logs or to disk. Every rule returns a number, a boolean or a word from a
fixed list, so even an unmasked name could not reach an event. Units in a schedule are
counted from the [UNIT] masks, never stored. Raw PDFs are cached in data/nlp/pdf (git-ignored) so a
re-run does not download them again; delete the folder to remove them.

Commands:
    python -m etl.run ltb_order_details --sample         191 building-wide + 1,000 stratified
    python -m etl.run ltb_order_details                  every order (hours; resumes from cache)
    python -m etl.run nlp-review                          sheet for checking extraction by hand
"""
from __future__ import annotations

import csv
import io
import json
import random
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..config import DATA_DIR

SOURCE = "ltb_order_details"
MODALITY = "ltb_order_detail"
PARSER = "rules-v6-ner"   # v6: fixes from the 60-order check (2026-12-04); v5: PII masked before the rules run
PDF_DIR = DATA_DIR / "nlp" / "pdf"
STAGING_DB = DATA_DIR / "nlp" / "full_run.sqlite"
REVIEW_DIR = DATA_DIR / "nlp" / "review"
SAMPLE_SIZE = 1000
SAMPLE_SEED = 20261129
BATCH = 100

OUTCOMES = ("eviction", "paymentplan", "conditions", "discontinued", "dismissed", "setaside", "withdrawn",
            "review", "rentincrease", "money", "other")
GROUNDS = ("nonpayment", "ownuse", "renovation", "persistentlate", "damage", "safety",
           "interference", "illegal", "overcrowding", "breach")
HEARINGS = ("video", "inperson", "written", "phone", "none")


# --------------------------------------------------------------------------- links
def read_links(paths) -> dict[str, str]:
    """Document ID -> PDF URL. Reads ONLY those two columns (by position)."""
    out: dict[str, str] = {}
    for path in paths:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = [h.lstrip("﻿") for h in next(reader)]
            di = next(i for i, h in enumerate(header) if h.startswith("Document ID"))
            ui = next(i for i, h in enumerate(header) if h.startswith("ContentDownload URL"))
            for raw in reader:
                if len(raw) <= max(di, ui):
                    continue
                m = re.search(r'"(https?://[^"]+)"', raw[ui]) or re.match(r"(https?://\S.*)", raw[ui])
                if m:
                    out[raw[di].replace("﻿", "").strip()] = m.group(1).strip()
    return out


# --------------------------------------------------------------------------- text
def pdf_text(data: bytes) -> tuple[str, int]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    text = "\n".join((p.extract_text() or "") for p in reader.pages)
    # pypdf renders curly quotes / bullets from these PDFs as U+FFFD; normalise.
    text = text.replace("�", "'").replace("’", "'").replace("‘", "'")
    return text, len(reader.pages)


def _money(s: str) -> float | None:
    s = s.strip().rstrip(".")
    # "1,330,40" (comma typed for the decimal point) -> 1330.40
    if re.fullmatch(r"\d{1,3}(,\d{3})*,\d{2}", s):
        s = s[: s.rfind(",")] + "." + s[s.rfind(",") + 1:]
    try:
        return float(s.replace(",", "").replace(" ", ""))
    except ValueError:
        return None


MONEY = r"\$\s?(\d{1,3}(?:,\s?\d{3})+(?:\.\d{1,2})?|[\d,]+(?:\.\d{1,2})?)"   # "$1, 314.72" seen once

ARREARS_RULES = [
    re.compile(r"rent arrears owing[^$]{0,60}?(?:are|is|total|totals)\s+" + MONEY, re.I),
    re.compile(r"arrears (?:owing |of rent )?(?:of|totalling|totaling|in the amount of|are|is)\s+" + MONEY, re.I),
    re.compile(r"arrears of rent owing (?:was|is|are|were)\s+" + MONEY, re.I),
    re.compile(r"owes?\s+(?:the Landlords?\s+)?" + MONEY + r"\s+in\s+(?:rent\s+)?arrears", re.I),
    re.compile(MONEY + r"\s+in\s+(?:rent\s+)?arrears", re.I),
    re.compile(MONEY + r",?\s+(?:for|(?:which\s+)?represents?)\s+(?:the\s+)?arrears", re.I),
]
RENT_RULES = [
    re.compile(r"lawful (?:monthly )?rent (?:is|was)[^$.]{0,25}?" + MONEY, re.I),
    re.compile(r"lawful (?:monthly )?rent of\s+" + MONEY, re.I),
    re.compile(r"monthly rent (?:is|was|of|charged is)\s+" + MONEY, re.I),
    re.compile(r"rent (?:is|was)\s+" + MONEY + r"\s+(?:per|a|each)\s+month", re.I),
]
AGI_RULES = [
    re.compile(r"increase the rents? charged by\s+(\d{1,2}(?:\.\d{1,2})?)\s?%", re.I),
    re.compile(r"maximum rent increase above the guideline[^%]{0,80}?is\s+(\d{1,2}(?:\.\d{1,2})?)\s?%", re.I),
]
UNIT_SCHEDULE = re.compile(r"Schedule\s+\w+\s*[-–:]\s*(?:Rental\s+)?Units?\s+(?:affected|Affected)[^\n]*\n", re.I)
UNIT_TOKEN = re.compile(r"^(?:(?:unit\s+|apt\.?\s+|suite\s+|#)?[A-Za-z]?\d{1,5}[A-Za-z]?(?:\s?-\s?[A-Za-z0-9]{1,5})?|(?:unit\s+|apt\.?\s+|suite\s+)?\[UNIT\])$", re.I)   # raw ids, or ids already masked by redact()
ADDRESS_LINE = re.compile(r"\b(Ontario|ON)\b|[A-Z]\d[A-Z]\s?\d[A-Z]\d|\b(Road|Rd|Street|St|Avenue|Ave|Drive|Dr|Boulevard|Blvd|Crescent|Cres)\b", re.I)


def _first(rules, text, conv, lo, hi):
    for rule in rules:
        for m in rule.finditer(text):
            v = conv(m.group(1))
            if v is not None and lo < v < hi:
                return v
    return None


TABLE_ROW = re.compile(r"^\S.*?\d+(?:\.\d+)?\s?%.*\d+(?:\.\d+)?\s?%")


def _count_table_rows(text: str) -> int | None:
    """Above-guideline orders that list units as a table under 'Schedule 1'
    (Rental Unit Address | % for taxes | % for capital expenditures | ...): one row per unit."""
    for m in re.finditer(r"Schedule\s+1\b[^\n]*\n", text):
        seg = text[m.end(): m.end() + 20000]
        if "Rental Unit" not in seg[:600]:
            continue
        stop = re.search(r"\nSchedule\s+2\b", seg)
        seg = seg[: stop.start()] if stop else seg
        n = sum(1 for line in seg.splitlines() if TABLE_ROW.match(line.strip()))
        if n:
            return n
    return None


def count_schedule_units(text: str) -> int | None:
    """Number of units listed under 'Schedule n - Units affected' (a list) or in the
    Schedule 1 unit table. Counted, never stored."""
    m = UNIT_SCHEDULE.search(text)
    if not m:
        return _count_table_rows(text)
    n = 0
    for line in text[m.end():].splitlines():
        s = line.strip()
        if not s or s.startswith(("File Number", "Order Page")):
            continue
        if s.lower().startswith("schedule"):
            break
        if ADDRESS_LINE.search(s) and not UNIT_TOKEN.match(s):
            continue  # building address heading(s) of the schedule
        if UNIT_TOKEN.match(s):
            n += 1
        elif n:
            break  # first non-unit line after the list ends it
    return n or None


# Attendance is stated sentence by sentence in the opening part of the order, in many wordings:
# "the Tenant attended", "the Tenant were present", "participated in the mediation: ... the Tenant",
# "[TENANT] appeared on behalf of both Tenants", "the Co-op Member was not present".
_PARTY = r"(?:tenants?|co-op members?|\[tenant\])"
_ATTEND = r"(?:attended|attend|participated|appeared|(?:was|were) (?:not )?present|engaged in)"
_NEGATED = re.compile(r"\b(?:not present|did not (?:attend|appear|participate)|failed to (?:attend|appear)|"
                      r"not represented|neither)\b")


def tenant_attended(low_body: str) -> bool | None:
    """True if the tenant (or their representative) took part, False if the order says they did not,
    None if it does not say. Hand check (60 orders, 2026-12-04) found the old phrase list missed
    13 of 60; this reads each sentence of the opening part instead."""
    cut = re.search(r"determinations:|it is ordered|ordered on consent|on consent of the parties|agreed facts?:", low_body)
    opening = low_body[: cut.start()] if cut else low_body[:3000]
    opening = re.sub(r"\b([a-z])\.\s", r"\1 ", opening)          # initials ("E. Smith") are not sentence ends
    opening = re.sub(r"(\d)\.(\d)", r"\1:\2", opening)             # "9.31 a.m."
    present = absent = False
    for s in re.split(r"(?<=[.;])\s+", opening):
        if not re.search(_ATTEND, s) or not re.search(_PARTY, s) or "applied for" in s:
            continue
        if re.search(r"\bonly the (?:landlord|co-op)", s) and not re.search(r"\b(?:and|nor) the " + _PARTY, s):
            absent = True
        elif _NEGATED.search(s):
            # "the other named Tenant was not present" after a tenant attended stays True below.
            absent = True
        else:
            present = True
    return True if present else (False if absent else None)


def parse(text: str, applications: list[str] | None = None) -> dict:
    """Rule-based extraction. Returns numbers, booleans and fixed category words only."""
    apps = set(applications or [])
    flat = re.sub(r"\s+", " ", text)
    # The application/grounds part sits before the determinations and the order.
    cut = re.search(r"Determinations:|It is ordered that|it is ordered that|ordered that:", flat)
    head = flat[: cut.start()] if cut else flat[:3000]
    # Important Notes / schedules are boilerplate that mention every outcome.
    body = re.split(r"Important Notes:|Schedule\s+\d\s*[-–]", flat)[0]
    low_body, low_head = body.lower(), head.lower()

    out: dict = {"parser": PARSER}
    out["arrears"] = _first(ARREARS_RULES, body, _money, 0, 500_000)
    out["rent"] = _first(RENT_RULES, body, _money, 100, 20_000)
    out["agi"] = _first(AGI_RULES, body, lambda s: float(s), 0, 50)
    out["french"] = bool(re.search(r"\blocateur\b|\blocataire\b|ordonnance rendue", low_body))
    out["units"] = count_schedule_units(text)

    # Hearing type. An explicit "heard by / took place by" wins over a mention of an
    # earlier order that was issued without a hearing (motions to set aside).
    heard = re.search(r"(?:heard|took place|was held|proceeded)[^.]{0,30}?(videoconference|video conference|"
                      r"in person|in-person|in writing|writing|teleconference|telephone)", low_body)
    if heard:
        hearing = {"videoconference": "video", "video conference": "video", "in person": "inperson",
                   "in-person": "inperson", "in writing": "written", "writing": "written",
                   "teleconference": "phone", "telephone": "phone"}[heard.group(1)]
    elif re.search(r"without a hearing|ex parte|issued without holding a hearing", low_body):
        hearing = "none"
    elif "videoconference" in low_body or "video conference" in low_body or "zoom" in low_body:
        hearing = "video"
    elif re.search(r"written hearing|in writing|written submissions", low_body):
        hearing = "written"
    elif re.search(r"teleconference|by telephone|by phone", low_body):
        hearing = "phone"
    elif re.search(r"in person|in-person", low_body):
        hearing = "inperson"
    else:
        hearing = None
    out["hearing"] = hearing

    out["tenantpresent"] = None if hearing == "none" else tenant_attended(low_body)

    # Outcome. Classified from the operative part ("It is ordered that: ...") when there is
    # one, because the reasons above it quote earlier orders, reviews and other outcomes.
    consent = bool(re.search(r"on consent|parties[^.]{0,30}?(?:agreed|consented)|consent order|"
                                r"consented to the following|through mediation|as a result of the mediation", low_body))
    op = re.search(r"(?:it is ordered|ordered on consent|ordered that)", low_body)
    ops = low_body[op.start():] if op else low_body
    schedule = re.search(r"shall pay[^.]{0,160}(?:on or before|each month|following schedule|as follows)"
                         r"|make the following payments|in accordance with the following schedule", ops)
    default = re.search(r"fail[s]? to make|fails to pay|does not make|fail to pay|not make (?:any|the)", ops)
    terminated = re.search(r"tenancy[^.]{0,80}is terminated|must (?:move out|vacate)|evict the tenants? (?:on|from)", ops)
    continues = re.search(r"tenancy[^.]{0,60}continues if|denied on the condition|is denied on condition|"
                          r"tenancy shall continue|conditions? set out below", ops)
    if re.search(r"motion to set aside[^.]{0,120}is granted|is set aside and cannot be enforced", ops):
        outcome = "setaside"
    elif re.search(r"motion to set aside[^.]{0,120}is denied", ops):
        outcome = "review"   # another decision on an earlier order, which stands
    elif re.search(r"request to review[^.]{0,160}(?:is denied|is dismissed|confirmed and remains unchanged)", ops) \
            and not terminated:
        outcome = "review"
    elif re.search(r"sought to withdraw|application having been withdrawn|request to withdraw the application|"
                   r"application (?:is|was|has been) withdrawn|withdrawn by the landlord", low_body):
        outcome = "withdrawn"
    elif re.search(r"is discontinued|paid all (?:of )?the rent that was in arrears|paid all rent arrears", low_body):
        outcome = "discontinued"
    elif re.search(r"applications? (?:is|are) dismissed|is dismissed\b", ops):
        outcome = "dismissed"
    elif continues:
        outcome = "paymentplan" if schedule else "conditions"
    elif terminated:
        outcome = "eviction"
        if schedule and default and not re.search(r"is terminated (?:as of|on)|must (?:move out|vacate)[^.]{0,40}on or before", ops):
            outcome = "paymentplan"
    elif re.search(r"increase the rents? charged|rent increase above the guideline", ops):
        outcome = "rentincrease"
    elif schedule and default:
        outcome = "paymentplan"
    elif re.search(r"request to review[^.]{0,160}is granted", ops):
        outcome = "review"
    elif re.search(r"shall pay|must pay|owes? the (?:landlord|tenant)", ops):
        outcome = "money"
    else:
        outcome = "other"
    out["outcome"] = outcome
    out["voidable"] = (bool(re.search(r"tenants? may void this order|voids? (?:the|this) order|unless the tenants? void", low_body))
                       and not re.search(r"non-voidable|not have the option to void|cannot void", low_body))
    out["consent"] = consent

    grounds = []
    rules = {
        "nonpayment": r"did not pay the rent|non-payment of rent|nonpayment of rent|arrears of rent|"
                      r"did not pay the regular monthly housing charges",
        "ownuse": r"own use|personal use|residential occupation|purchaser|n12\b",
        "renovation": r"demolish|demolition|repairs or renovations|convert (?:the )?(?:rental unit|residential complex)|n13\b",
        "persistentlate": r"persistently (?:failed to pay|late|paid[^.]{0,20}late)",
        "damage": r"undue damage|wilfully (?:caused|damaged)|wilfully or negligently caused damage",
        "safety": r"impaired the safety|seriously impaired",
        "interference": r"reasonable enjoyment",
        "illegal": r"illegal act|illegal trade|illegal business",
        "overcrowding": r"number of persons occupying",
        "breach": r"did not meet a condition|failed to meet a condition|breach(?:ed)? (?:of )?(?:the|an) (?:order|settlement|agreement)",
    }
    for g, pat in rules.items():
        if re.search(pat, low_head):
            grounds.append(g)
    if "L1" in apps and "nonpayment" not in grounds:
        grounds.append("nonpayment")
    out["grounds"] = grounds
    out["maintenance"] = bool(re.search(r"section 82|s\. ?82\b", low_head + " " + low_body[:6000]))
    return out


# --------------------------------------------------------------------------- download
def _download(url: str, dest: Path, tries: int = 3) -> Path | None:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    import requests

    for i in range(tries):
        try:
            r = requests.get(url.replace(" ", "%20"), timeout=60,
                             headers={"User-Agent": "kinesisiq-pod1-research/1.0"})
            if r.status_code == 200 and r.content[:4] == b"%PDF":
                tmp = dest.with_suffix(".part")
                tmp.write_bytes(r.content)
                tmp.replace(dest)
                return dest
            if r.status_code in (403, 404):
                return None
        except Exception:  # network hiccup: retry with backoff
            pass
        time.sleep(2 * (i + 1))
    return None


def select_documents(con, sample: bool) -> list[dict]:
    """Parent ltb_orders events to process: all, or the sample (all building-wide orders
    plus a stratified random 1,000 by application family, fixed seed)."""
    rows = [dict(r) for r in con.execute(
        "SELECT event_id, anon_id, site_id, zone, event_time, payload, geo_json FROM events "
        "WHERE source='ltb_orders'")]
    for r in rows:
        r["payload"] = json.loads(r["payload"])
        r["geo_json"] = json.loads(r["geo_json"]) if r["geo_json"] else None
    if not sample:
        return rows
    multi = [r for r in rows if r["payload"].get("multiunit")]
    rest = [r for r in rows if not r["payload"].get("multiunit")]

    def family(p):
        a = set(p.get("applications") or [])
        if "L1" in a and len(a & {"L2", "L4"}) == 0:
            return "L1"
        if "L2" in a:
            return "L2"
        if "L4" in a:
            return "L4"
        if p.get("category") == "T" or any(x.startswith("T") for x in a):
            return "T"
        return "otherL"

    groups: dict[str, list] = {}
    for r in rest:
        groups.setdefault(family(r["payload"]), []).append(r)
    rng = random.Random(SAMPLE_SEED)
    picked = []
    total = len(rest)
    # Proportional allocation with a floor of 100 per family so rare grounds (L2) are seen.
    alloc = {g: max(100, round(SAMPLE_SIZE * len(v) / total)) for g, v in groups.items()}
    scale = SAMPLE_SIZE / sum(alloc.values())
    for g, v in sorted(groups.items()):
        k = min(len(v), max(1, round(alloc[g] * scale)))
        chosen = rng.sample(sorted(v, key=lambda r: r["event_id"]), k)
        for r in chosen:
            # Survey weight: orders in the population this sampled order stands for.
            # Families are sampled at different rates (L2 is oversampled), so shares and
            # totals from the sample must be weighted.
            r["_stratum"], r["_weight"] = g, round(len(v) / k, 4)
        picked += chosen
    for r in multi:
        r["_stratum"], r["_weight"] = "multiunit", 1.0
    return multi + picked


def garbled(text: str) -> bool:
    """Text layer made of glyph codes ("/57/54/26 ..."), from PDFs whose fonts have no Unicode map.
    One of the 60 hand-checked orders was like this; it must be read by OCR, not by the rules."""
    words = text.split()
    return bool(words) and len(re.findall(r"/(?:\d{1,3}|i255)(?=/|\s|$)", text)) > len(words)


def _parse_file(path: str, applications) -> tuple[dict | None, str]:
    """Read one cached PDF and return extracted fields only (runs in a child process,
    so pypdf's memory is returned to the system when the child is recycled)."""
    try:
        data = Path(path).read_bytes()
        text, pages = pdf_text(data)
    except Exception:
        return None, "unreadable_pdf"
    ocr = False
    if len(text.strip()) < 200 or garbled(text):
        from etl import ocr as ocr_mod
        if not ocr_mod.available():
            return {"pages": pages, "parsed": False}, "no_text_layer"
        try:   # scanned order: read the page images (etl/ocr.py)
            text, pages = ocr_mod.ocr_pdf(data)
        except Exception:
            return {"pages": pages, "parsed": False}, "ocr_failed"
        if len(text.strip()) < 200:
            return {"pages": pages, "parsed": False}, "ocr_no_text"
        ocr = True
    del data
    from etl.redact import redact
    text, masked = redact(text)   # NER + unit masking BEFORE any rule reads the text
    fields = parse(text, applications)
    del text  # the (masked) text never leaves this function
    fields.update(pages=pages, parsed=True, masked=sum(masked.values()), ocr=ocr)
    return fields, "ocr" if ocr else "ok"


def transform(parents: list[dict], links: dict[str, str], workers: int = 4,
              parse_workers: int = 1) -> tuple[list[dict], dict]:
    from concurrent.futures import ProcessPoolExecutor

    from ..events import make_event

    PDF_DIR.mkdir(parents=True, exist_ok=True)
    stats = Counter()

    def fetch(parent):
        doc = parent["payload"]["documentid"]
        url = links.get(doc)
        if not url:
            return "no_link"
        return _download(url, PDF_DIR / f"{doc}.pdf") or "download_failed"

    # Downloads are I/O: threads. Parsing is memory-heavy: a few child processes,
    # a fresh pool per call (one batch), so memory stays flat over a 17k-order run.
    # (Not max_tasks_per_child: on Windows the pool hangs when it replaces workers.)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        paths = list(pool.map(fetch, parents))
    jobs = [(p, path) for p, path in zip(parents, paths) if isinstance(path, Path)]
    for path in paths:
        if not isinstance(path, Path):
            stats[path] += 1
    with ProcessPoolExecutor(max_workers=parse_workers) as pool:
        results = pool.map(_parse_file, [str(path) for _, path in jobs],
                           [p["payload"].get("applications") for p, _ in jobs])
        done = [(p, *r) for (p, _), r in zip(jobs, results)]

    events = []
    for i, (parent, fields, status) in enumerate(done, 1):
        stats[status] += 1
        if i % 250 == 0:
            print(f"  {i}/{len(parents)} orders processed", flush=True)
        if fields is None:
            continue
        p = parent["payload"]
        payload = {"documentid": p["documentid"], "applications": p.get("applications"),
                   "multiunit": p.get("multiunit"), **fields}
        payload["stratum"] = parent.get("_stratum", "all")
        payload["weight"] = parent.get("_weight", 1.0)
        events.append(make_event(
            source=SOURCE, source_key=p["documentid"], anon_id=parent["anon_id"],
            site_id=parent["site_id"], zone=parent["zone"], event_time=parent["event_time"],
            modality=MODALITY, text_input=fields.get("outcome"), payload=payload,
            geo_json=parent["geo_json"]))
        for k in ("arrears", "rent", "units", "agi", "hearing", "tenantpresent"):
            if fields.get(k) is not None:
                stats[f"found_{k}"] += 1
        stats[f"outcome_{fields.get('outcome')}"] += 1
    stats["events_built"] = len(events)
    return events, dict(stats)


def run(con, refresh: bool = False, limit: int | None = None, sample: bool = False) -> dict:
    from ..db import upsert_events
    from . import ltb_orders

    links = read_links(ltb_orders.extract(refresh))
    parents = select_documents(con, sample)
    if limit:
        parents = parents[:limit]
    stats: Counter = Counter()
    # The full run writes to a staging DB, not the events table, so the weighted sample
    # the reports use stays intact until every order is read. An interrupted run resumes
    # from the staging DB (PDFs are cached too); the swap happens once, at the end.
    target = con
    if not sample and not limit:
        from ..db import connect, init_db

        target = connect(STAGING_DB)
        init_db(target)
        # Resume: skip orders already read by THIS parser version (or with no text layer).
        # Orders read by an older version (e.g. before NER masking) are read again.
        # Once OCR is installed (etl/ocr.py), scans with no text layer are read again too.
        from ..ocr import available as ocr_available
        skip_scans = "" if ocr_available() else " OR json_extract(payload,'$.parsed')=0"
        done = {r[0] for r in target.execute(
            "SELECT json_extract(payload,'$.documentid') FROM events WHERE source=? AND "
            "((json_extract(payload,'$.parser')=? AND json_extract(payload,'$.parsed')=1)"
            + skip_scans + ")", (SOURCE, PARSER))}
        stats["resumed_from_staging"] = len(done)
        parents = [p for p in parents if p["payload"]["documentid"] not in done]
    for i in range(0, len(parents), BATCH):
        events, st = transform(parents[i: i + BATCH], links)
        stats.update(st)
        stats.update(upsert_events(target, events))
        print(f"  saved {min(i + BATCH, len(parents))}/{len(parents)}", flush=True)
    if target is not con:
        stats["swapped_in"] = _swap_in(con, target)
        target.close()
    stats = dict(stats)
    stats["mode"] = "sample" if sample else "all"
    stats["parents"] = len(parents)
    return stats


def _swap_in(con, staging) -> int:
    """Replace the sample's detail events with the full run's, in one transaction."""
    from ..db import COLUMNS

    rows = staging.execute(f"SELECT {', '.join(COLUMNS)} FROM events WHERE source=?", (SOURCE,)).fetchall()
    with con:
        con.execute("DELETE FROM events WHERE source=?", (SOURCE,))
        con.executemany(f"INSERT INTO events ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)})",
                        [tuple(r) for r in rows])
    return len(rows)


# --------------------------------------------------------------------------- review
def review_sheet(con, n: int = 60, seed: int = 7) -> Path:
    """CSV for checking extraction against the PDF by hand (git-ignored data/ folder).

    Lists document id, PDF file and the extracted values only. The reviewer opens
    the PDF, fills the *_ok columns (y/n) and the result goes into the report."""
    rows = [dict(r) for r in con.execute(
        "SELECT payload FROM events WHERE source=? AND json_extract(payload,'$.parsed')=1", (SOURCE,))]
    rng = random.Random(seed)
    rows = rng.sample(rows, min(n, len(rows)))
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    path = REVIEW_DIR / "nlp_review_sheet.csv"
    cols = ["documentid", "pdf", "applications", "outcome", "voidable", "consent", "hearing",
            "tenantpresent", "arrears", "rent", "units", "agi", "grounds", "maintenance"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols + [c + "_ok" for c in cols[3:]])
        for r in rows:
            p = json.loads(r["payload"])
            w.writerow([p["documentid"], str(PDF_DIR / f"{p['documentid']}.pdf"),
                        ";".join(p.get("applications") or [])] +
                       [json.dumps(p.get(c)) if isinstance(p.get(c), list) else p.get(c) for c in cols[3:]] +
                       [""] * len(cols[3:]))
    return path
