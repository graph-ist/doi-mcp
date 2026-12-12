"""The weekly recap for the Obsidian inbox (approved by the user on 2026-12-12), in place of the long weekly report.

One screen in Italian, written as KNOWLEDGE_DIR/reports/recap-YYYY-MM-DD.md (the Obsidian MCP copies every report
into Inbox/) and ONLY when the last 7 days brought something new: a new work citing a map's seeds, a retraction
notice on a library DOI, or a podcast episode. Sections, each left out when empty:

- Novità: new citing works (title, link, the map they entered);
- Ritiri: retraction notices on DOIs of the library;
- Da leggere: three items of the active projects (cited/* tags or the "What am I currently working on?"
  collections), core/seminal first, with a PDF and no note, not proposed in the last two recaps;
- Ascoltato: the podcast episodes of the last 7 days, by season, each linked to its Obsidian note;
- Da sistemare: one line per failure (a weekly step, backups, a stalled semantic index, blocked podcast parts).

The podcast data come read-only from the audio job's files (NLM_STATE_FILE, NLM_NOTES_DIR); without them the
Ascoltato section is simply absent. `python -m paper_doi_mcp.recap --preview` prints the recap of the last saved
weekly run (weekly-last.json) and the podcast files, without writing anything.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
          "ottobre", "novembre", "dicembre"]
WORK = "What am I currently working on?"
NLM_STATE = Path(os.environ.get("NLM_STATE_FILE", "/var/lib/nlm-audio/state.json"))
NLM_NOTES = Path(os.environ.get("NLM_NOTES_DIR", "/var/lib/nlm-audio-notes"))


def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _span(end: datetime) -> str:
    start = end - timedelta(days=6)
    if start.month == end.month:
        return f"{start.day}–{end.day} {MONTHS[end.month - 1]} {end.year}"
    return f"{start.day} {MONTHS[start.month - 1]} – {end.day} {MONTHS[end.month - 1]} {end.year}"


def _authors(creators: list[str]) -> str:
    c = [x for x in creators if x]
    if not c:
        return ""
    if len(c) == 1:
        return c[0]
    if len(c) == 2:
        return f"{c[0]} & {c[1]}"
    return f"{c[0]} e altri"


# ---------------------------------------------------------------- sections

def novita(results: dict) -> list[str]:
    out = []
    for name, r in (results.get("maps") or {}).items():
        if not isinstance(r, dict):
            continue
        for w in r.get("new") or []:
            link = f"https://doi.org/{w['doi']}" if w.get("doi") else (w.get("id") or "")
            who = w.get("first_author") or ""
            head = f"{who} ({w.get('year')})" if who and w.get("year") else who or str(w.get("year") or "")
            out.append(f"- **{head + ', ' if head else ''}*{w.get('title') or 'senza titolo'}*** · [link]({link}). "
                       f"Cita uno dei testi di partenza della mappa *{name}*: è entrato tra i candidati da valutare.")
    return out


def ritiri(results: dict, by_doi: dict) -> list[str]:
    out = []
    for n in (results.get("retractions") or {}).get("notices") or []:
        doi = n.get("doi") if isinstance(n, dict) else str(n)
        from .knowledge import norm_doi
        it = by_doi.get(norm_doi(doi) or "", {})
        kind = (n.get("type") or n.get("status") or "avviso") if isinstance(n, dict) else "avviso"
        title = it.get("title") or doi
        link = f"zotero://select/library/items/{it['key']}" if it.get("key") else f"https://doi.org/{doi}"
        out.append(f"- **{title}** · [link]({link}): per questo DOI c'è un avviso di tipo «{kind}». "
                   f"Controlla prima di citarlo.")
    return out


def da_leggere(lib: dict | None, notes_by_key: dict, recent: set[str], n: int = 3) -> tuple[list[str], list[str]]:
    if not lib:
        return [], []
    cands = []
    for it in lib.get("items", []):
        projects = [t[6:] for t in it.get("tags", []) if t.startswith("cited/") and len(t) > 6]
        projects += [c.split(" › ", 1)[1] for c in it.get("collections", []) if c.startswith(WORK + " › ")]
        if not projects or it["key"] in recent or notes_by_key.get(it["key"]):
            continue
        if not any(a.get("contentType") == "application/pdf" for a in it.get("attachments", [])):
            continue
        seminal = "core/seminal" in it.get("tags", [])
        cands.append((0 if seminal else 1, -(it.get("year") or 0) if not seminal else 0, it, projects, seminal))
    cands.sort(key=lambda c: (c[0], c[1], c[2].get("title") or ""))
    picked, seen_projects, lines = [], set(), []
    for pass_ in (0, 1):  # first one per project, then fill
        for prio, _, it, projects, seminal in cands:
            if len(picked) >= n:
                break
            if it["key"] in picked or (pass_ == 0 and projects[0] in seen_projects):
                continue
            picked.append(it["key"])
            seen_projects.add(projects[0])
            who, yr = _authors(it.get("creators") or []), it.get("year")
            head = f"{who} ({yr})" if who and yr else who or str(yr or "")
            proj = projects[0].replace("-", " ").title() if projects[0].islower() else projects[0]
            why = ("è un testo di riferimento del progetto, il PDF c'è e manca ancora la nota" if seminal
                   else "il PDF c'è e manca ancora la nota")
            lines.append(f"- **{head + ', ' if head else ''}*{it.get('title')}*** · "
                         f"[Zotero](zotero://select/library/items/{it['key']}). Per *{proj}*: {why}.")
    return lines, picked


def ascoltato(now: datetime) -> list[str]:
    state = _load(NLM_STATE, None)
    if not state:
        return []
    ledger = _load(NLM_NOTES / "notes.json", {})
    since = now - timedelta(days=7)
    eps = [e for e in state.get("episodes", [])
           if e.get("published") and datetime.fromisoformat(e["published"]) >= since]
    if not eps:
        return []
    seasons = (state.get("feeds", {}).get("storia", {}) or {}).get("season_info", {})
    parts: dict[str, dict] = {}
    other = []
    for e in sorted(eps, key=lambda e: e["published"]):
        t = e.get("twin")
        if not t:
            other.append(e)
            continue
        p = parts.setdefault(t, {"season": e.get("season"), "langs": set(), "title": None})
        p["langs"].add(e.get("feed", "main"))
        if e.get("feed") == "storia" or not p["title"]:
            p["title"] = e.get("title") or t
    lines = []
    if parts:
        en = sum(1 for p in parts.values() if "main" in p["langs"])
        lines.append(f"{len(parts)} letture di *Synthetica: on Design*" + (f", {en} anche in inglese." if en else "."))
        by_season: dict = {}
        for pid, p in parts.items():
            by_season.setdefault(p["season"], []).append((pid, p))
        for s in sorted(by_season, key=lambda x: (x is None, x)):
            items = by_season[s]
            short = [p["title"].split(":")[0].strip() for _, p in items]
            links = []
            for (pid, p), alias in zip(items, short):
                if short.count(alias) > 1:
                    alias = p["title"]
                path = ledger.get(pid, "")
                if path and not path.startswith("covered-by:"):
                    links.append(f"[[{Path(path).stem}|{alias}]]")
                else:
                    links.append(alias)
            name = (seasons.get(str(s)) or {}).get("name") or (f"Stagione {s}" if s else "Senza stagione")
            lines.append(f"- **{name}:** " + " · ".join(links))
    for e in other:
        lines.append(f"- {e.get('title')}")
    return lines


def da_sistemare(results: dict) -> list[str]:
    out = []
    names = {"maps": "aggiornamento delle mappe", "retractions": "controllo dei ritiri", "coverage": "copertura dei progetti",
             "harvest": "raccolta PhilArchive", "backup": "backup", "searches": "registro delle ricerche"}
    for k, label in names.items():
        v = results.get(k)
        if isinstance(v, dict) and "error" in v:
            out.append(f"- Lavoro del lunedì: {label} non riuscito ({str(v['error'])[:80]}).")
    b = results.get("backup")
    if isinstance(b, dict) and "error" not in b and not b.get("made"):
        out.append("- Backup: questa settimana non è stato fatto nessun file.")
    e = results.get("embed") or {}
    if isinstance(e, dict) and "error" not in e and e.get("pending"):
        done, pending = int(e.get("embedded_now") or 0), int(e["pending"])
        if done * 52 < pending:
            fmt = lambda x: f"{x:,}".replace(",", ".")
            out.append(f"- Indice semantico: {fmt(done)} passi fatti, {fmt(pending)} in attesa. A questo ritmo non "
                       "finisce: va ridotto o lasciato girare più a lungo.")
    state = _load(NLM_STATE, {}) or {}
    blocked = [k for k, v in (state.get("twin_fail") or {}).items() if (v if isinstance(v, int) else 0) >= 3]
    blocked += [k for k, v in (state.get("items") or {}).items() if v.get("failures", 0) >= 3]
    for f in ("prep-fail.json", "write-fail.json", "annotate-fail.json"):
        blocked += [k for k, v in _load(NLM_NOTES / f, {}).items() if v >= 3]
    if blocked:
        out.append(f"- Podcast: {len(blocked)} parti bloccate dopo 3 tentativi ({', '.join(sorted(set(blocked))[:5])}).")
    return out


# ---------------------------------------------------------------- the note

def render(results: dict, knowledge, now: datetime | None = None, recent: set[str] = frozenset()) -> tuple[str | None, list[str]]:
    """The recap, or None when nothing new happened in the last 7 days; and the keys proposed under Da leggere."""
    now = now or datetime.now(timezone.utc)
    nov = novita(results)
    rit = ritiri(results, knowledge.by_doi())
    asc = ascoltato(now)
    if not (nov or rit or asc):
        return None, []
    lettura, picked = da_leggere(knowledge.library(), knowledge.notes_by_key(), set(recent))
    fix = da_sistemare(results)
    lines = [f"# Recap della settimana · {_span(now.astimezone())}", ""]
    for title, body in (("Novità", nov), ("Ritiri", rit), ("Ascoltato", asc), ("Da leggere", lettura),
                        ("Da sistemare", fix)):
        if body:
            lines += [f"## {title}"] + body + [""]
    return "\n".join(lines), picked


def recent_picks(last: dict) -> set[str]:
    """Keys proposed in the last two recaps, not to propose again."""
    hist = last.get("recap_history") or []
    return {k for h in hist[-2:] for k in h.get("picked", [])}


def main() -> None:
    from . import knowledge
    from .weekly import LAST
    last = _load(Path(LAST), {})
    if "--preview" not in sys.argv:
        print("uso: python -m paper_doi_mcp.recap --preview")
        return
    text, picked = render(last, knowledge, recent=recent_picks(last))
    print(text if text else "(nessuna novità negli ultimi 7 giorni: il recap non verrebbe scritto)")


if __name__ == "__main__":
    main()
