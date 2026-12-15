#!/usr/bin/env python3
"""Weekly tidy-up of the Zotero library: the mechanical half of the clean-up rules, plus a queue
of the cases that need judgement for a second, LLM-driven phase (skills/zotero-tidy).

Selection (top-level items only):
- items whose Extra has no "Verified:" line get the full treatment (DOI or ISBN, verification,
  abstract candidates, pages, author first names, and queue entries for the rest);
- items modified since the last run get only the field normalisation.

Field normalisation: empty the fields listed in the rules (Rights, Access Date, Short Title,
Journal Abbr., Language, Series…, Library Catalog) and the URL when there is a DOI; Date becomes
the year; Extra keeps only the Verified line; publisher, place, journal and proceedings titles are
mapped to the vocabulary (zotero_tidy_rules.json + rules-local.json in TIDY_DIR).

Never deletes, trashes or merges items and never removes tags other than na/*.
Every write is appended to TIDY_DIR/log.jsonl with the value before.

Usage: paper-doi-zotero-tidy run [--dry-run] [--limit N]
       paper-doi-zotero-tidy notify          (ntfy summary of the last run and of the LLM phase)
Env: ZOTERO_USER_ID, ZOTERO_API_KEY, TIDY_DIR (default /var/lib/zotero-tidy), KNOWLEDGE_DIR,
     NTFY_URL, NTFY_TOKEN, plus the server's own keys (OpenAlex, Google Books…).
"""
import asyncio
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request

import httpx

TIDY_DIR = os.environ.get("TIDY_DIR", "/var/lib/zotero-tidy")
RULES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zotero_tidy_rules.json")
API = "https://api.zotero.org"
VERIFIED_RE = re.compile(r"^Verified:\s*(\d{4}-\d{2}-\d{2})\s+(match|mismatch|retracted|unverified)\b\s*(.*)$", re.I)
INITIALS_RE = re.compile(r"^([A-ZÀ-Ý]\.?\s*-?\s*)+$")
VENUE_FIELDS = {"publisher": "publisher", "place": "place", "publicationTitle": "journal", "proceedingsTitle": "proceedings"}
LEGAL = r"\b(the|inc|ltd|limited|bv|b\.v|gmbh|llc|ag|s\.?p\.?a|srl|co|corp|plc)\b\.?"


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


# ---- pure helpers (tested) ---------------------------------------------------------------------
def year_only(date: str | None) -> str | None:
    """'03/2013' → '2013', '2016-04-07' → '2016'; None when there is no plausible year."""
    m = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", date or "")
    return m.group(1) if m else None


def verified_of(extra: str | None) -> dict | None:
    for line in (extra or "").splitlines():
        m = VERIFIED_RE.match(line.strip())
        if m:
            return {"date": m.group(1), "status": m.group(2).lower(), "detail": m.group(3).strip(), "line": line.strip()}
    return None


def extra_only_verified(extra: str | None) -> str:
    v = verified_of(extra)
    return v["line"] if v else ""


def verified_line(status: str, detail: str, date: str | None = None) -> str:
    return f"Verified: {date or today()} {status} {detail}".rstrip()


def norm_key(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\([^)]*\)", " ", s).replace("&", " and ")
    s = re.sub(LEGAL, " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def is_article_number(pages: str | None) -> bool:
    """A single token that is not a page range: e-locators (e0199661), article numbers (102376,
    art20, pqaf031, V003T15A005). A lone small number is ambiguous and also counts."""
    p = (pages or "").strip()
    return bool(p) and not re.search(r"[-–—]", p)


def needs_sentence_case(title: str) -> bool:
    """Title Case heuristic: most words of 4+ letters start with a capital (acronyms excluded)."""
    words = [w for w in re.findall(r"[A-Za-zÀ-ÿ][\w'’-]*", title or "") if len(w) >= 4 and not w.isupper()]
    if len(words) < 3:
        return False
    return sum(w[0].isupper() for w in words[1:]) / max(1, len(words) - 1) > 0.6


def initials(s: str) -> list[str]:
    return [w[0].upper() for w in re.split(r"[\s.\-]+", s or "") if w]


def fold(s: str) -> str:
    return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())


def expand_first_name(last: str, first: str, candidates: list[tuple[str, str]]) -> str | None:
    """Full first name for an author recorded with initials only, from (family, given) candidates.
    Same family name and same first initial; given names that are only initials, longer than three
    words or ambiguous are refused; missing middle initials are kept ('R. M.' + 'Richard' → 'Richard M.')."""
    if not first or not INITIALS_RE.match(first.strip()):
        return None
    fi = initials(first)
    found = []
    for fam, given in candidates:
        g = (given or "").strip()
        if fold(fam) != fold(last) or not g or INITIALS_RE.match(g) or len(g.split()) > 3:
            continue
        if not any(len(re.sub(r"[^A-Za-zÀ-ÿ]", "", w)) >= 3 for w in g.split()):
            continue
        gi = initials(g)
        if gi[0] != fi[0] or gi[:len(fi)] != fi[:len(gi)]:
            continue
        found.append(g)
    if not found:
        return None
    best = max(found, key=len)
    if any(not (fold(best).startswith(fold(g)) or fold(g) in fold(best)) for g in found):
        return None
    gi = initials(best)
    if len(gi) < len(fi):
        best += " " + " ".join(x + "." for x in fi[len(gi):])
    return best


class Vocabulary:
    """Canonical values per venue field: repo rules + local decisions (rules-local.json)."""

    def __init__(self, rules: dict, local: dict | None = None):
        self.maps: dict[str, tuple[set, dict, dict]] = {}
        for kind in ("publisher", "place", "journal", "proceedings"):
            canon = set(rules.get(kind, {}).get("canonical", [])) | set((local or {}).get(kind, {}).get("canonical", []))
            variants = {**rules.get(kind, {}).get("variants", {}), **(local or {}).get(kind, {}).get("variants", {})}
            by_key = {}
            for c in sorted(canon):
                by_key.setdefault(norm_key(c), c)
            self.maps[kind] = (canon, variants, by_key)

    def resolve(self, kind: str, value: str) -> tuple[str | None, str]:
        """(canonical, how): how is 'same', 'variant', 'match' (same key once case, punctuation,
        'The', legal forms and parenthesised acronyms are ignored) or 'unknown' (canonical None)."""
        v = (value or "").strip()
        canon, variants, by_key = self.maps[kind]
        if v in canon:
            return v, "same"
        if v in variants:
            return variants[v], "variant"
        k = norm_key(v)
        if k and k in by_key:
            return by_key[k], "match"
        return None, "unknown"


def normalise_fields(data: dict, rules: dict, vocab: Vocabulary) -> tuple[dict, list[dict]]:
    """Field changes for one item (Zotero 'data' dict) and the venue values left for review."""
    out, unknown = {}, []
    for f in rules["clear_fields"]:
        if data.get(f):
            out[f] = ""
    if data.get("url") and data.get("DOI"):
        out["url"] = ""
    if data.get("date"):
        y = year_only(data["date"])
        if y and y != data["date"].strip():
            out["date"] = y
    extra = data.get("extra") or ""
    if extra and extra_only_verified(extra) != extra.strip():
        out["extra"] = extra_only_verified(extra)
    for field, kind in VENUE_FIELDS.items():
        if field == "publicationTitle" and data.get("itemType") != "journalArticle":
            continue
        val = (data.get(field) or "").strip()
        if not val:
            continue
        canon, how = vocab.resolve(kind, val)
        if canon and canon != data.get(field):
            out[field] = canon
        elif canon is None:
            unknown.append({"field": field, "kind": kind, "value": val})
    return out, unknown


# ---- Zotero Web API ----------------------------------------------------------------------------
class Zotero:
    def __init__(self, user_id: str, key: str, dry_run: bool = False):
        self.base = f"{API}/users/{user_id}"
        self.h = {"Zotero-API-Version": "3", "Zotero-API-Key": key}
        self.c = httpx.Client(timeout=60)
        self.dry = dry_run
        self.log = open(os.path.join(TIDY_DIR, "dryrun.jsonl" if dry_run else "log.jsonl"), "a")
        self.writes = 0

    def all_top(self) -> tuple[list[dict], int]:
        items, start, version = [], 0, 0
        while True:
            r = self.c.get(f"{self.base}/items/top", headers=self.h, params={"limit": 100, "start": start, "format": "json"})
            r.raise_for_status()
            version = int(r.headers.get("Last-Modified-Version", "0"))
            batch = r.json()
            items += batch
            if len(batch) < 100:
                return items, version
            start += 100

    def item(self, key: str) -> dict:
        r = self.c.get(f"{self.base}/items/{key}", headers=self.h)
        r.raise_for_status()
        return r.json()

    def children(self, key: str) -> list[dict]:
        r = self.c.get(f"{self.base}/items/{key}/children", headers=self.h)
        r.raise_for_status()
        return r.json()

    def patch(self, it: dict, fields: dict, step: str) -> bool:
        before = {k: it["data"].get(k) for k in fields}
        self.log.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "key": it["key"], "step": step,
                                   "fields": fields, "before": before, "dry_run": self.dry}, ensure_ascii=False) + "\n")
        self.log.flush()
        if self.dry:
            it["data"].update(fields)
            return True
        for attempt in range(3):
            r = self.c.patch(f"{self.base}/items/{it['key']}", headers={**self.h, "If-Unmodified-Since-Version": str(it["version"])},
                             json=fields)
            if r.status_code == 204:
                it["data"].update(fields)
                it["version"] = int(r.headers.get("Last-Modified-Version", it["version"]))
                self.writes += 1
                return True
            if r.status_code == 412:  # changed meanwhile (sync): reload and retry
                fresh = self.item(it["key"])
                it.update({"version": fresh["version"], "data": fresh["data"]})
                continue
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", "5")))
                continue
            break
        return False

    def set_tags(self, it: dict, add: list[str] = (), remove: list[str] = (), step: str = "tags") -> bool:
        tags = [t for t in it["data"].get("tags", []) if t["tag"] not in set(remove)]
        have = {t["tag"] for t in tags}
        tags += [{"tag": t} for t in add if t not in have]
        if [t["tag"] for t in tags] == [t["tag"] for t in it["data"].get("tags", [])]:
            return True
        return self.patch(it, {"tags": tags}, step)

    def set_verified(self, it: dict, status: str, detail: str) -> bool:
        return self.patch(it, {"extra": verified_line(status, detail)}, "verified")


# ---- the full treatment of a never-verified item -----------------------------------------------
async def _crossref_names(server, doi: str) -> list[tuple[str, str]]:
    out = []
    try:
        code, m = await server._crossref_work(doi)
        for a in (m or {}).get("author", []) if code == 200 else []:
            if a.get("family") and a.get("given"):
                out.append((a["family"], a["given"]))
    except Exception:  # noqa: BLE001 - names are a bonus
        pass
    try:
        r = await server.openalex_entity("works", "doi:" + doi, params={"select": "authorships"})
        for a in (r.get("data") or {}).get("authorships", []):
            parts = ((a.get("author") or {}).get("display_name") or "").split()
            for n in (1, 2):
                if len(parts) > n:
                    out.append((" ".join(parts[-n:]), " ".join(parts[:-n])))
    except Exception:  # noqa: BLE001
        pass
    return out


async def _crossref_pages(server, doi: str) -> str | None:
    try:
        code, m = await server._crossref_work(doi)
        p = (m or {}).get("page") if code == 200 else None
        return p.replace("-", "–") if p and re.fullmatch(r"\d+-\d+", p) else p
    except Exception:  # noqa: BLE001
        return None


async def full_treatment(server, z: Zotero, it: dict, rules: dict, in_library: dict, queue: dict, stats: dict) -> None:
    d = it["data"]
    key, typ = it["key"], d["itemType"]
    tags = {t["tag"] for t in d.get("tags", [])}
    kids = await asyncio.to_thread(z.children, key)
    pdf = any(c["data"].get("contentType") == "application/pdf" for c in kids if c["data"]["itemType"] == "attachment")
    base = {"key": key, "type": typ, "title": d.get("title"), "year": d.get("date"), "has_pdf": pdf}
    first = next((c.get("lastName") or c.get("name") for c in d.get("creators", [])), None)

    if not any(t.startswith(rules["for_tag_prefix"]) for t in tags):
        queue["classify"].append(base)
    if needs_sentence_case(d.get("title", "")):
        queue["title"].append(base)

    doi = (d.get("DOI") or "").strip()
    detail, status = [], "unverified"
    if typ in rules["doi_excluded_types"]:
        if typ == "book":
            isbn = re.sub(r"[^0-9Xx]", "", (d.get("ISBN") or "").split(" ")[0]) or None
            vb = await server.verify_book(d.get("title", ""), first_author=first, year=int(year_only(d.get("date")) or 0) or None,
                                          publisher=d.get("publisher") or None, isbn=isbn)
            s = vb.get("status")
            if isbn and s in ("verified", "single_source"):
                status, detail = "match", [f"verify_book {s}: ISBN ok"]
            elif not isbn and s == "not_found":
                detail = ["verify_book not_found: no ISBN found"]
                await asyncio.to_thread(z.set_tags, it, ["na/isbn"], (), "na-isbn")
                stats["na_isbn"] += 1
            else:
                queue["isbn"].append({**base, "isbn": isbn, "verify_book": {k: vb.get(k) for k in ("status", "best", "editions")}})
                detail = [f"verify_book {s}: queued"]
            if not (d.get("abstractNote") or "").strip():
                queue["abstract_book"].append(base)
        else:
            queue["identifier"].append(base)
            detail = ["identifier: queued"]
            if not (d.get("abstractNote") or "").strip() and pdf:
                queue["abstract_pdf"].append(base)
        await asyncio.to_thread(z.set_verified, it, status, "; ".join(detail))
        return

    if not doi:
        fd = await server.find_doi(d.get("title", ""), first_author=first, year=int(year_only(d.get("date")) or 0) or None)
        best = fd.get("best") or {}
        competing = (fd.get("agreement") or {}).get("competing_dois")
        if fd.get("status") == "match" and not competing and best.get("doi") not in in_library:
            vd = await server.verify_doi(best["doi"], expected_title=d.get("title"), expected_first_author=first,
                                         expected_year=int(year_only(d.get("date")) or 0) or None)
            if vd.get("status") == "registered_match":
                await asyncio.to_thread(z.patch, it, {"DOI": best["doi"]}, "doi")
                await asyncio.to_thread(z.set_tags, it, (), ["na/doi"], "doi")
                doi, status, detail = best["doi"], "match", ["find_doi + verify_doi: DOI added"]
                stats["doi_added"] += 1
            else:
                queue["doi"].append({**base, "find_doi": best, "verify_doi": vd.get("status")})
                detail = ["find_doi match not confirmed: queued"]
        elif fd.get("status") == "match":
            queue["doi"].append({**base, "find_doi": best, "competing": competing, "duplicate": best.get("doi") in in_library})
            detail = ["find_doi: competing or duplicate DOI, queued"]
        else:
            await asyncio.to_thread(z.set_tags, it, ["na/doi"], (), "na-doi")
            detail = ["find_doi: no DOI found (no confident match)"]
            stats["na_doi"] += 1
    else:
        vd = await server.verify_doi(doi, expected_title=d.get("title"), expected_first_author=first,
                                     expected_year=int(year_only(d.get("date")) or 0) or None)
        s = vd.get("status")
        status = "retracted" if vd.get("is_retracted") else "match" if s in ("registered_match", "registered_unsupported_agency") else "mismatch"
        detail = [f"verify_doi {s}"]
        if status == "mismatch":
            queue["doi"].append({**base, "doi": doi, "verify_doi": s})

    if doi:
        if not (d.get("pages") or "").strip():
            p = await _crossref_pages(server, doi)
            if p and not is_article_number(p):
                await asyncio.to_thread(z.patch, it, {"pages": p}, "pages")
                stats["pages"] += 1
        names = None
        new = []
        for c in d.get("creators", []):
            c2 = dict(c)
            if c.get("firstName") and INITIALS_RE.match(c["firstName"].strip()):
                names = names if names is not None else await _crossref_names(server, doi)
                full = expand_first_name(c.get("lastName", ""), c["firstName"], names)
                if full:
                    c2["firstName"] = full
            new.append(c2)
        if new != d.get("creators", []):
            await asyncio.to_thread(z.patch, it, {"creators": new}, "authors")
            stats["authors"] += 1
        if not (d.get("abstractNote") or "").strip():
            pt = await server.paper_table([doi])
            row = (pt.get("rows") or [{}])[0]
            if row.get("abstract"):
                queue["abstract_review"].append({**base, "doi": doi, "source": row.get("abstract_source"), "abstract": row["abstract"][:4000]})
            elif pdf:
                queue["abstract_pdf"].append(base)
            else:
                detail.append("no abstract")
                await asyncio.to_thread(z.set_tags, it, ["na/abstract"], (), "na-abstract")
    elif not (d.get("abstractNote") or "").strip():
        if pdf:
            queue["abstract_pdf"].append(base)
        else:
            detail.append("no abstract")
            await asyncio.to_thread(z.set_tags, it, ["na/abstract"], (), "na-abstract")
    if is_article_number(d.get("pages")) and pdf:
        queue["pages"].append({**base, "pages": d.get("pages")})
    await asyncio.to_thread(z.set_verified, it, status, "; ".join(detail))


# ---- run -------------------------------------------------------------------------------------------
def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


async def run(server, dry_run: bool = False, limit: int = 200) -> dict:
    os.makedirs(TIDY_DIR, exist_ok=True)
    rules = load_json(RULES_PATH, {})
    local = load_json(os.path.join(TIDY_DIR, "rules-local.json"), {})
    vocab = Vocabulary(rules, local)
    state = load_json(os.path.join(TIDY_DIR, "state.json"), {})
    z = Zotero(os.environ["ZOTERO_USER_ID"], os.environ["ZOTERO_API_KEY"], dry_run=dry_run)
    items, lib_version = await asyncio.to_thread(z.all_top)
    items = [i for i in items if i["data"]["itemType"] not in ("attachment", "note", "annotation")]
    since = int(state.get("library_version", 0))
    in_library = {(i["data"].get("DOI") or "").lower(): i["key"] for i in items if i["data"].get("DOI")}
    never = [i for i in items if not verified_of(i["data"].get("extra"))]
    changed = [i for i in items if i["version"] > since] if since else []
    queue = {k: [] for k in ("classify", "title", "doi", "isbn", "identifier", "abstract_review", "abstract_pdf",
                              "abstract_book", "pages", "venue")}
    stats = {"items": len(items), "new": len(never), "changed": len(changed), "normalised": 0, "doi_added": 0,
             "na_doi": 0, "na_isbn": 0, "pages": 0, "authors": 0, "errors": 0, "skipped_over_limit": max(0, len(never) - limit)}
    seen = set()
    for it in never[:limit] + changed:
        if it["key"] in seen:
            continue
        seen.add(it["key"])
        try:
            fields, unknown = normalise_fields(it["data"], rules, vocab)
            if fields and await asyncio.to_thread(z.patch, it, fields, "normalise"):
                stats["normalised"] += 1
            for u in unknown:
                queue["venue"].append({"key": it["key"], **u})
        except Exception as e:  # noqa: BLE001 - one item must not stop the run
            stats["errors"] += 1
            queue.setdefault("errors", []).append({"key": it["key"], "step": "normalise", "error": f"{type(e).__name__}: {e}"})
    for it in never[:limit]:
        try:
            await full_treatment(server, z, it, rules, in_library, queue, stats)
        except Exception as e:  # noqa: BLE001
            stats["errors"] += 1
            queue.setdefault("errors", []).append({"key": it["key"], "step": "full", "error": f"{type(e).__name__}: {e}"})
    stats["queued"] = {k: len(v) for k, v in queue.items() if v}
    stats["writes"] = z.writes
    out = {"date": today(), "dry_run": dry_run, "stats": stats, "queue": queue}
    name = f"{'dryrun' if dry_run else 'queue'}-{today()}.json"
    with open(os.path.join(TIDY_DIR, name), "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    if not dry_run:
        with open(os.path.join(TIDY_DIR, "state.json"), "w") as f:
            # after our own writes, so next week they do not count as changes made by someone else
            json.dump({"library_version": max([lib_version] + [i["version"] for i in items]), "last_run": today(), "queue": name}, f)
    return out


def notify() -> dict:
    """ntfy summary of the last run (state.json → queue file) and of the LLM phase (done-<date>.json)."""
    url = os.environ.get("NTFY_URL", "").strip()
    state = load_json(os.path.join(TIDY_DIR, "state.json"), {})
    run_out = load_json(os.path.join(TIDY_DIR, state.get("queue", "")), {}) if state.get("queue") else {}
    s = run_out.get("stats", {})
    done = load_json(os.path.join(TIDY_DIR, f"done-{state.get('last_run', today())}.json"), {})
    parts = [f"{s.get('new', 0)} nuovi, {s.get('changed', 0)} modificati, {s.get('normalised', 0)} normalizzati",
             f"DOI aggiunti {s.get('doi_added', 0)}, na/doi {s.get('na_doi', 0)}, na/isbn {s.get('na_isbn', 0)}"]
    q = sum((s.get("queued") or {}).values())
    if done:
        parts.append("Claude: " + ", ".join(f"{k} {v}" for k, v in (done.get("counts") or {}).items()))
        if done.get("vocabulary_added"):
            parts.append(f"vocabolario: {done['vocabulary_added']} voci nuove")
    elif q:
        parts.append(f"in coda per Claude: {q}")
    if s.get("errors"):
        parts.append(f"errori: {s['errors']}")
    body = "\n".join(parts)
    if not url:
        return {"status": "disabled", "body": body}
    headers = {"Title": f"Zotero, pulizia {state.get('last_run', today())}", "Content-Type": "text/plain; charset=utf-8"}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return {"status": "sent", "http_status": r.status, "body": body}


def main() -> None:
    args = sys.argv[1:]
    cmd = args[0] if args and not args[0].startswith("-") else "run"
    if cmd == "notify":
        print(json.dumps(notify(), ensure_ascii=False))
        return
    from . import server
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else int(os.environ.get("TIDY_LIMIT", "200"))
    out = asyncio.run(run(server, dry_run="--dry-run" in args, limit=limit))
    print(json.dumps(out["stats"], ensure_ascii=False))


if __name__ == "__main__":
    main()
