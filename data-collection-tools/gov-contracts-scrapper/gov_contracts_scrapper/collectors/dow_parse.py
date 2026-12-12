"""Parsing of the Department of War daily contract list (war.gov/News/Contracts).

Pure functions: HTML in, rows out. Nothing here touches the network or the disk.
Checked against the live site on 2026-11-15 (layouts of 2020, 2024 and 2026).

Listing pages carry one <listing-titles-only> element per list with attributes
article-id, article-title, article-url and publish-date-jss (posting time, Eastern).

An article's awards are in <div class="body">. Older articles use one <p> per award;
newer ones put several awards in a <p> separated by <br /><br />. Agency headings are
centred bold paragraphs. Footnotes ("*Small business", "**Mandatory source") end the list.
"""

from __future__ import annotations

import html as htmllib
import re
from datetime import date

# Listing ---------------------------------------------------------------------------
_ITEM = re.compile(r'article-id="(\d+)"[\s\S]{0,400}?article-title="(Contracts [Ff]or [^"]*)"')
_ITEM_URL = re.compile(r'article-url="([^"]+)"')
_ITEM_PUBLISHED = re.compile(r'publish-date-jss="([^"]+)"')
_TITLE_DATE = re.compile(r"Contracts\s+[Ff]or\s+([A-Za-z]+)\.?,?\s+(\d{1,2}),?\s+(\d{4})")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

ARTICLE_URL = "https://www.war.gov/News/Contracts/Contract/Article/{id}/"


def parse_title_date(title: str) -> str | None:
    """'Contracts For May. 15, 2024' / 'Contracts for Sept. 8, 2026' -> '2024-05-15'."""
    m = _TITLE_DATE.search(htmllib.unescape(title or ""))
    if not m:
        return None
    month = _MONTHS.get(m.group(1)[:3].lower())
    if not month:
        return None
    try:
        return date(int(m.group(3)), month, int(m.group(2))).isoformat()
    except ValueError:
        return None


def parse_listing(page: str) -> list[dict]:
    """Contract lists on one listing page, newest first as the page shows them."""
    out, seen = [], set()
    matches = list(_ITEM.finditer(page))
    for i, m in enumerate(matches):
        aid, title = m.group(1), htmllib.unescape(m.group(2))
        if aid in seen:
            continue
        seen.add(aid)
        # The item's other attributes follow, up to the next item.
        chunk = page[m.start(): matches[i + 1].start() if i + 1 < len(matches) else m.start() + 4000]
        url = _ITEM_URL.search(chunk)
        pub = _ITEM_PUBLISHED.search(chunk)
        out.append({
            "article_id": aid,
            "title": title,
            "list_date": parse_title_date(title),
            "url": htmllib.unescape(url.group(1)) if url else ARTICLE_URL.format(id=aid),
            "published_date": pub.group(1) if pub else None,     # e.g. 2026-11-13T17:02:16 (Eastern)
        })
    return out


# Article -> paragraphs -----------------------------------------------------------
_BODY = re.compile(r'<div[^>]*class="body"[^>]*>([\s\S]*?)</div>')
_TITLE = re.compile(r"<title>\s*([\s\S]*?)\s*</title>", re.IGNORECASE)
_PARA_BREAK = re.compile(r"<br\s*/?>\s*<br\s*/?>|</p\s*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def article_title(page: str) -> str:
    m = _TITLE.search(page)
    return _WS.sub(" ", htmllib.unescape(m.group(1))).split(" > ")[0].strip() if m else ""


def article_body(page: str) -> str:
    """The HTML of the award list (the whole page if the body block is not found)."""
    m = _BODY.search(page)
    return m.group(1) if m else page


def compact_page(page: str) -> str:
    """Title + body only, for the raw cache (about 3% of the full page)."""
    m = _BODY.search(page)
    if not m:
        return page
    return f"<title>{article_title(page)}</title>\n<div class=\"body\">{m.group(1)}</div>\n"


def paragraphs(page: str) -> list[str]:
    """The article's text paragraphs, in order."""
    text = _PARA_BREAK.sub("\n\n", article_body(page))
    text = htmllib.unescape(_TAG.sub("", text)).replace("\xa0", " ")
    return [p for p in (_WS.sub(" ", part).strip() for part in re.split(r"\n\s*\n", text)) if p]


# Paragraph -> awards -------------------------------------------------------------
_MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)(?:\s?(million|billion))?", re.IGNORECASE)
_BIG_MONEY = re.compile(r"\$\s?[\d,]{6,}")
# Contract numbers: W912EE-27-D-A001, FA8615-17-C-6047, N0001925C0104, HT001126CE001
CONTRACT_NO = re.compile(r"\b[A-Z0-9]{5,6}-?\d{2}-?[A-Z]-?[A-Z0-9]{4}\b")
_PAREN = re.compile(r"\(([^()]*)\)")
_HEAD_END = re.compile(
    r",?\s(?:was|were|has been|have been|have each been|has each been|is being|are being|is|are|will|each)"
    r"\s(?:awarded|compete|been|receiving|being|sharing|each)\b")
_MODIFICATION = re.compile(
    r"modification|exercis(?:e|es|ed|ing)\b.{0,60}?\boption|option (?:period|year) of performance|"
    r"option year (?:\d|one|two|three|four|five)|undefinitized|increases the .{0,40}?value|previously awarded",
    re.IGNORECASE)
# "no option periods" / "three one-year option periods" describe a new contract, so a bare
# "option period" is not treated as a modification.
_IDIQ = re.compile(r"indefinite-delivery|\bIDIQ\b|\bceiling\b", re.IGNORECASE)
_MULTI = re.compile(r"will compete for each order|multiple[- ]award|are sharing|(?:have|has) each been awarded|"
                    r"\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten) (?:companies|firms|awardees)\b",
                    re.IGNORECASE)
_COMPETITION = re.compile(r"solicit|competitive|sole[- ]source|competitively|bids? (?:was|were)|"
                          r"offers? (?:was|were) received|proposals? (?:was|were)", re.IGNORECASE)
_ACTIVITY_A = re.compile(r"contracting activity is (?:the )?(.+?)\s*(?:\(|\.?$)", re.IGNORECASE)
_ACTIVITY_B = re.compile(r"^(?:The )?(.+?),? (?:is|are) the contracting activit", re.IGNORECASE)
_LOCATION_PCT = re.compile(r"([A-Z][^;()%]*?)\s*\((\d+(?:\.\d+)?)%\)")
_MONTH = r"(?:Jan|Feb|March|April|May|June|July|Aug|Sept?|Oct|Nov|Dec)[a-z]*\.?"
_DATE = rf"{_MONTH} (?:\d{{1,2}}, )?\d{{4}}"
_COMPLETION = re.compile(
    rf"(?:completed|completion date(?: of| is)?|end date(?: of| is)?)\s+(?:by |in |on )?({_DATE})|"
    rf"with an? ({_DATE}),? (?:ordering period end|performance completion) date", re.IGNORECASE)
# A full stop ends a sentence unless it follows one of these.
_ABBREV = {"inc", "corp", "co", "ltd", "llc", "jan", "feb", "aug", "sept", "sep", "oct", "nov", "dec",
           "u.s", "st", "no", "mt", "ft", "d.c", "gen", "lt", "col", "adm", "dr", "jr", "sr", "bros",
           "mfg", "intl", "assoc", "dept", "u.k", "l.p", "plc", "gov", "jv", "s.a", "u.s.c", "sec"}
_FOOTNOTE = re.compile(r"^(\*+)\s*(.{2,80})$")
_STRIP_LEAD = re.compile(r"^(?:;|,|and\b|\s)+", re.IGNORECASE)


def money(m: re.Match) -> float:
    value = float(m.group(1).replace(",", "") or 0)
    scale = (m.group(2) or "").lower()
    return value * (1e9 if scale == "billion" else 1e6 if scale == "million" else 1)


def amounts(text: str) -> list[float]:
    return [money(m) for m in _MONEY.finditer(text) if m.group(1).strip(",")]


def sentences(text: str) -> list[str]:
    out, start = [], 0
    for m in re.finditer(r"\.\)?\s+(?=[A-Z(])", text):
        word = text[start:m.start()].rsplit(" ", 1)[-1].lower().strip("(,*")
        if word in _ABBREV or len(word) == 1:
            continue
        out.append(text[start:m.end()].strip())
        start = m.end()
    if text[start:].strip():
        out.append(text[start:].strip())
    return out


def normalise_contract(number: str) -> str:
    """Contract number for linking across sources: no dashes, upper case."""
    return re.sub(r"[^A-Z0-9]", "", (number or "").upper())


def is_heading(p: str) -> bool:
    return len(p) < 80 and "$" not in p and p == p.upper() and sum(c.isalpha() for c in p) >= 3 \
        and not p.startswith("*")


def footnotes(paras: list[str]) -> dict[str, str]:
    """Marker -> meaning, e.g. {"*": "small business", "**": "mandatory source"}."""
    out = {}
    for p in paras:
        for line in re.split(r"(?<=[a-z])\s+(?=\*)", p):
            m = _FOOTNOTE.match(line.strip())
            if m and "$" not in line:
                out[m.group(1)] = m.group(2).strip().lower()
    return out


def split_name(segment: str) -> tuple[str, str, str]:
    """'LC Industries Inc.,** Durham, North Carolina' -> (name, location, marker)."""
    seg = _STRIP_LEAD.sub("", segment).strip().rstrip(",;").strip()
    marker = "".join(re.findall(r"\*+", seg)[:1])
    seg = _WS.sub(" ", seg.replace("*", "")).replace(" ,", ",").strip()
    parts = [x.strip() for x in seg.split(", ") if x.strip()]
    if len(parts) >= 3:
        return ", ".join(parts[:-2]), ", ".join(parts[-2:]), marker
    if len(parts) == 2:
        return parts[0], parts[1], marker
    return seg, "", marker


def _awardees(head: str) -> list[dict]:
    """Every awardee named in the paragraph's head, with its own contract number/amount."""
    out, pos = [], 0
    for m in _PAREN.finditer(head):
        numbers = CONTRACT_NO.findall(m.group(1))
        if not numbers:
            continue
        name, location, marker = split_name(head[pos:m.start()])
        pos = m.end()
        if not name:
            continue
        own = amounts(m.group(1))
        out.append({"awardee": name, "awardee_location": location, "marker": marker,
                    "contract_number": numbers[0], "own_amount": own[0] if own else None})
    if out:
        return out
    name, location, marker = split_name(head)
    return [{"awardee": name, "awardee_location": location, "marker": marker,
             "contract_number": None, "own_amount": None}]


def _obligated(sents: list[str]) -> tuple[float | None, str]:
    """(amount obligated at award, the funding sentences)."""
    funding = [s for s in sents if re.search(r"obligat", s, re.IGNORECASE)]
    total, found = 0.0, False
    for s in funding:
        named = [money(m) for m in _MONEY.finditer(s)
                 if s[max(0, m.start() - 17):m.start()].lower().endswith("in the amount of ")]
        vals = named or (amounts(s) if len(amounts(s)) == 1 else [])
        if vals:
            total += sum(vals)
            found = True
        elif re.search(r"\bno funds\b.{0,40}obligated", s, re.IGNORECASE) and not found:
            found = True
    return (total if found else None), " ".join(funding)


def _work_locations(sents: list[str]) -> str:
    for s in sents:
        if re.search(r"work will be performed|locations? of performance", s, re.IGNORECASE):
            pcts = _LOCATION_PCT.findall(s)
            if pcts:
                return "; ".join(f"{_STRIP_LEAD.sub('', re.sub(r'^.*performed (?:in|at) ', '', loc)).strip(' ,')} ({pct}%)"
                                 for loc, pct in pcts)
            m = re.search(r"(?:performed(?: in| at)?|performance (?:is|are)) (.+?)(?:, (?:and is|with an?|and will)\b|\.$)", s)
            if m:
                return m.group(1).strip()
        elif re.search(r"work locations? .{0,40}determined with each order", s, re.IGNORECASE):
            return "determined with each order"
    return ""


def parse_paragraph(p: str, notes: dict[str, str] | None = None) -> list[dict]:
    """One award paragraph -> one row per awardee. [] if the paragraph is not an award."""
    notes = notes or {"*": "small business"}
    upper = p.lstrip()[:12].upper()
    kind = "correction" if upper.startswith("CORRECTION") else "update" if upper.startswith("UPDATE") else "award"
    if kind == "award" and not (_BIG_MONEY.search(p) and len(p) > 120):
        return []
    if kind != "award" and len(p) < 60:
        return []
    text = re.sub(r"^(?:CORRECTION|UPDATE)\s*:?\s*", "", p, flags=re.IGNORECASE) if kind != "award" else p
    m = _HEAD_END.search(text)
    head = text[:m.start()] if m else text[:200]
    if kind == "correction":
        # "The contract announced on Nov. 12, 2026, for <name>, <city>, <state>, for a $..."
        named = re.search(r"\bfor ([A-Z][^$]*?),? (?:for an?|was|were|to|should)\b", text)
        head = named.group(1) if named else head
    awardees = _awardees(head)
    sents = sentences(text)
    all_amounts = [a for a in amounts(text)]
    big = [money(x) for x in _MONEY.finditer(text) if x.group(2) or len(x.group(1).replace(",", "").split(".")[0]) >= 6]
    headline = big[0] if big else (all_amounts[0] if all_amounts else None)
    own = [a["own_amount"] for a in awardees if a["own_amount"]]
    if own and len(own) == len(awardees):
        headline = sum(own)                       # "(SPE605-24-D-4002, $442,052,621); and (...)": no overall figure
    obligated, funding = _obligated(sents)
    numbers = list(dict.fromkeys(CONTRACT_NO.findall(text)))
    # Solicitation numbers (…-R-…/…-Q-…) are not contract numbers.
    contracts = [n for n in numbers if not re.search(r"-?\d{2}-?[RQ]-?[A-Z0-9]{4}$", n)] or numbers
    n = len(awardees)
    activity = ""
    for s in sents:
        if "contracting activit" in s.lower():
            ma = _ACTIVITY_A.search(s) or _ACTIVITY_B.search(s)
            activity = ma.group(1).strip() if ma else s
            break
    mc = _COMPLETION.search(text)
    rows = []
    for i, a in enumerate(awardees):
        eff = a["own_amount"] if a["own_amount"] else (headline / n if headline is not None else None)
        rows.append({
            "awardee_index": i,
            "awardee": a["awardee"],
            "awardee_location": a["awardee_location"],
            "small_business": "small business" in notes.get(a["marker"], "") if a["marker"] else False,
            "contract_number": a["contract_number"] or (contracts[0] if contracts and n == 1 else None),
            "contract_numbers": ";".join(contracts),
            "amount_headline": headline,
            "amount_obligated": obligated,
            "n_awardees": n,
            "effective_amount": eff,
            "is_modification": bool(_MODIFICATION.search(text)),
            "is_idiq": bool(_IDIQ.search(text)),
            "is_multiple_award": n > 1 or bool(_MULTI.search(text)),
            "is_correction": kind == "correction",
            "note_type": kind,
            "competition": " ".join(s for s in sents[1:] if _COMPETITION.search(s)),
            "contracting_activity": activity,
            "work_locations": _work_locations(sents),
            "completion_date": (mc.group(1) or mc.group(2)) if mc else "",
            "funding": funding,
            "raw_paragraph": p,
        })
    return rows


def parse_article(page: str, article_id: str, list_date: str | None = None, url: str | None = None) -> dict:
    """An article -> {"title", "list_date", "n_paragraphs", "awards": [rows]}.

    Rows get source_record_id "dow:<article>:<paragraph>:<awardee>" and the agency heading
    they sit under. A CORRECTION is linked to an award of the same article when the contract
    number matches; links to earlier days are made by the collector, which can see them.
    """
    paras = paragraphs(page)
    notes = footnotes(paras) or {"*": "small business"}
    title = article_title(page)
    list_date = list_date or parse_title_date(title)
    agency, awards = "", []
    for idx, p in enumerate(paras):
        if is_heading(p):
            agency = p
            continue
        for row in parse_paragraph(p, notes):
            row.update({
                "source": "dow", "source_record_id": f"dow:{article_id}:{idx}:{row['awardee_index']}",
                "article_id": str(article_id), "list_date": list_date, "para_index": idx,
                "agency": agency, "url": url or ARTICLE_URL.format(id=article_id),
            })
            awards.append(row)
    by_contract = {}
    for r in awards:
        if not r["is_correction"] and r["contract_number"]:
            by_contract.setdefault(normalise_contract(r["contract_number"]), r["source_record_id"])
    for r in awards:
        if r["is_correction"]:
            for num in r["contract_numbers"].split(";"):
                if normalise_contract(num) in by_contract:
                    r["corrects_record_id"] = by_contract[normalise_contract(num)]
                    break
    n_award_paras = len({r["para_index"] for r in awards if r["note_type"] == "award"})
    return {"title": title, "list_date": list_date, "n_paragraphs": n_award_paras, "awards": awards}
