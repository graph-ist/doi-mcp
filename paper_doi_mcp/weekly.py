#!/usr/bin/env python3
"""The weekly job: what changed in the literature, in the library and in the reading since last
week, plus the maintenance nobody remembers to ask for. Since 2026-12-12 the long report stays on the Pi
(STATE_DIRECTORY/weekly-reports/) and the vault inbox gets only the short Italian recap (recap.py), written to
KNOWLEDGE_DIR/reports (which the Obsidian MCP copies into Inbox/) only when the week brought something new.

Steps, each failing on its own without stopping the others:
1. map_refresh(new_citing=True) on every literature map: new works citing the seeds;
2. check_retractions on every DOI of the Zotero library snapshot;
3. coverage per project (every cited/<project> tag in the library);
4. PhilArchive harvest (incremental);
5. backups: maps.sqlite, philarchive.sqlite and the knowledge directory, keeping the last
   BACKUP_KEEP (8) in BACKUP_DIR (default STATE_DIRECTORY/backups).
Run by deploy/doi-weekly.timer; by hand: weekly.py [--no-backup] [--no-harvest].
Env: STATE_DIRECTORY, KNOWLEDGE_DIR, BACKUP_DIR, BACKUP_KEEP, plus the server's own.
"""
import asyncio
import json
import os
import urllib.request
import shutil
import sqlite3
import sys
import tarfile
import time
from .paths import state_dir

STATE = state_dir()
BACKUP_DIR = os.environ.get("BACKUP_DIR", os.path.join(STATE, "backups"))
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "8"))
LAST = os.path.join(STATE, "weekly-last.json")


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


async def refresh_maps(server) -> dict:
    out = {}
    for m in (await server.map_list()).get("maps", []):
        # no client waits here: the plain tool, without the 100 s answer-or-job layer
        r = await getattr(server.map_refresh, "raw", server.map_refresh)(m["name"], new_citing=True)
        row = {k: r.get(k) for k in ("status", "new_citing", "added", "updated", "retracted", "coverage_gaps", "new") if k in r}
        row["new_citing"] = len(r.get("new") or []) or row.get("new_citing") or 0  # map_refresh returns the list as "new"
        out[m["name"]] = row
    return out


async def retractions(server, knowledge) -> dict:
    dois = sorted(knowledge.by_doi())
    found, not_checked = [], 0
    for i in range(0, len(dois), 1000):
        r = await server.check_retractions(dois=dois[i:i + 1000])
        found += r.get("notices") or r.get("retracted") or r.get("results") or []
        not_checked += len(r.get("not_checked") or [])
    return {"checked": len(dois), "notices": found, "not_checked": not_checked}


def coverage(knowledge) -> dict:
    lib = knowledge.library() or {}
    projects = sorted({t.split("/", 1)[1] for it in lib.get("items", []) for t in it.get("tags", []) if t.startswith("cited/") and "/" in t})
    return {p: knowledge.coverage(project=p) for p in projects}


def harvest() -> dict:
    from . import philarchive
    db = philarchive.connect()
    try:
        return philarchive.harvest(db)
    finally:
        db.close()


def embed(minutes: float = 30.0) -> dict:
    """Embed the passages still without a vector, within a time budget (the rest next week)."""
    from . import corpus
    from . import semantic
    emb = semantic.load_embedder()
    if emb is None:
        return {"status": "disabled", "detail": semantic.available()[1]}
    db = corpus.connect()
    try:
        corpus.sync(db)
        return corpus.embed_pending(db, emb, budget_seconds=minutes * 60)
    finally:
        db.close()


def backup(knowledge_dir: str) -> dict:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    made = []
    for name in ("maps.sqlite", "philarchive.sqlite", "corpus.sqlite"):
        src = os.path.join(STATE, name)
        if not os.path.exists(src):
            continue
        dst = os.path.join(BACKUP_DIR, f"{stamp}-{name}")
        with sqlite3.connect(src) as a, sqlite3.connect(dst) as b:
            a.backup(b)  # consistent copy even while the server writes
        made.append(dst)
    if os.path.isdir(knowledge_dir):
        dst = os.path.join(BACKUP_DIR, f"{stamp}-knowledge.tar.gz")
        with tarfile.open(dst, "w:gz") as tar:
            tar.add(knowledge_dir, arcname="knowledge")
        made.append(dst)
    # rotation: keep the newest BACKUP_KEEP of each kind
    by_kind: dict[str, list[str]] = {}
    for f in sorted(os.listdir(BACKUP_DIR)):
        kind = f.split("-", 2)[-1] if f.count("-") >= 2 else f
        by_kind.setdefault(kind, []).append(f)
    removed = 0
    for files in by_kind.values():
        for f in files[:-BACKUP_KEEP]:
            os.remove(os.path.join(BACKUP_DIR, f))
            removed += 1
    return {"made": made, "removed": removed, "dir": BACKUP_DIR}


def render(results: dict) -> str:
    lines = [f"# Weekly report {today()}", ""]
    maps = results.get("maps") or {}
    lines.append("## Literature maps")
    if isinstance(maps, dict) and maps and "error" not in maps:
        for name, r in maps.items():
            new = r.get("new_citing") or r.get("added") or 0
            lines.append(f"- **{name}**: {new} new citing work(s) since last check" + (f", {r['retracted']} retracted" if r.get("retracted") else ""))
            for g in r.get("coverage_gaps") or []:
                lines.append(f"  - coverage gap: {g.get('title')} has {g['opencitations_cited_by']} citations in OpenCitations, {g['openalex_cited_by']} in OpenAlex")
    else:
        lines.append(f"- {maps.get('error') if isinstance(maps, dict) else 'no maps'}")
    lines += ["", "## Retractions in the library"]
    ret = results.get("retractions") or {}
    notices = ret.get("notices") or []
    if ret.get("error"):
        lines.append(f"- {ret['error']}")
    elif notices:
        for n in notices:
            lines.append(f"- {n.get('doi') or n}: {n.get('type') or n.get('status') or 'notice'}")
    else:
        lines.append(f"- none among {ret.get('checked', 0)} DOIs checked ({ret.get('not_checked', 0)} not checkable)")
    lines += ["", "## Coverage by project"]
    cov = results.get("coverage") or {}
    if isinstance(cov, dict) and "error" in cov:
        lines.append(f"- {cov['error']}")
    for project, c in (cov.items() if isinstance(cov, dict) else []):
        if not isinstance(c, dict) or c.get("status") != "ok":
            continue
        lines.append(f"- **{project}**: {c['items']} items, {c['with_note']} with a note, {len(c['without_pdf'])} without PDF, {len(c['unverified'])} unverified")
        for r in c["without_note"][:15]:
            lines.append(f"  - to read or to write up: {r.get('title')} ({r.get('year') or 'n.d.'}) · zotero://select/library/items/{r['key']}")
        for n in c.get("notes_with_missing_item", [])[:10]:
            lines.append(f"  - note whose item is gone: [[{n['note'].rsplit('/', 1)[-1].removesuffix('.md')}]]")
    lines += ["", "## Searches this week"]
    searches = results.get("searches") or []
    if isinstance(searches, dict) and "error" in searches:
        lines.append(f"- {searches['error']}")
    elif not searches:
        lines.append("- none")
    for e in (searches if isinstance(searches, list) else [])[:30]:
        if e.get("kind") == "map_create":
            lines.append(f"- {e['at'][:10]}: map **{e.get('map')}** created ({e.get('seeds', 0)} seeds)")
        else:
            hits = e.get("hits") or {}
            total = sum(v for v in hits.values() if isinstance(v, int))
            lines.append(f"- {e['at'][:10]}: `{e.get('query')}` on {', '.join(e.get('databases') or [])}: {total} hit(s)" + (" (with errors)" if e.get('errors') else ""))
    lines += ["", "## Maintenance"]
    h = results.get("harvest") or {}
    lines.append(f"- PhilArchive: {h.get('records', 0)} record(s) harvested" if "error" not in h else f"- PhilArchive: {h['error']}")
    e = results.get("embed") or {}
    if e.get("status") == "disabled":
        lines.append(f"- semantic index: off ({e.get('detail')})")
    elif "error" in e:
        lines.append(f"- semantic index: {e['error']}")
    elif e:
        lines.append(f"- semantic index: {e.get('embedded_now', 0)} passage(s) embedded, {e.get('pending', 0)} pending")
    b = results.get("backup") or {}
    lines.append(f"- backups: {len(b.get('made', []))} file(s) in {b.get('dir')}" if "error" not in b else f"- backups: {b['error']}")
    lines += ["", "_Generated by the DOI MCP weekly job; kept on the Pi (the inbox gets the recap)._", ""]
    return "\n".join(lines)


def notify(results: dict, report_path: str) -> dict:
    """Push a short summary to ntfy when NTFY_URL is set (https://ntfy.sh/<topic> or a private
    server; NTFY_TOKEN for a protected topic). The report itself stays in the vault inbox."""
    url = os.environ.get("NTFY_URL", "").strip()
    if not url:
        return {"status": "disabled"}
    maps = results.get("maps") or {}
    new = sum((r.get("new_citing") or r.get("added") or 0) for r in maps.values() if isinstance(r, dict)) if isinstance(maps, dict) else 0
    notices = len((results.get("retractions") or {}).get("notices") or [])
    errors = [k for k, v in results.items() if isinstance(v, dict) and "error" in v]
    body = f"{new} new citing work(s), {notices} retraction notice(s)" + (f"; failed: {', '.join(errors)}" if errors else "")
    headers = {"Title": f"Weekly report {results.get('date')}", "Content-Type": "text/plain; charset=utf-8"}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return {"status": "sent", "http_status": r.status, "body": body}


async def run(server, knowledge, do_backup: bool = True, do_harvest: bool = True) -> dict:
    results: dict = {"date": today()}
    steps = [("maps", lambda: refresh_maps(server)), ("retractions", lambda: retractions(server, knowledge)),
             ("coverage", lambda: asyncio.to_thread(coverage, knowledge)),
             ("searches", lambda: asyncio.to_thread(server._read_search_log, 7))]
    if do_harvest:
        steps.append(("harvest", lambda: asyncio.to_thread(harvest)))
        steps.append(("embed", lambda: asyncio.to_thread(embed)))
    if do_backup:
        steps.append(("backup", lambda: asyncio.to_thread(backup, knowledge.KNOWLEDGE_DIR)))
    for name, step in steps:
        try:
            results[name] = await step()
        except Exception as e:  # noqa: BLE001 - one failed step must not stop the others
            results[name] = {"error": f"{type(e).__name__}: {e}"}
    report = render(results)
    from . import recap
    previous = {}
    try:
        with open(LAST, encoding="utf-8") as f:
            previous = json.load(f)
    except (OSError, ValueError):
        pass
    try:
        recap_text, picked = recap.render(results, knowledge, recent=recap.recent_picks(previous))
    except Exception as e:  # noqa: BLE001 - the recap must not lose the run
        recap_text, picked = None, []
        results["recap"] = {"error": f"{type(e).__name__}: {e}"}
    archive = os.path.join(STATE, "weekly-reports")  # the long report: on the Pi only, not in the vault
    path = os.path.join(archive, f"weekly-{today()}.md")
    old_umask = os.umask(0o027)
    try:
        os.makedirs(archive, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(report)
        history = (previous.get("recap_history") or [])[-7:]
        if recap_text:
            reports = os.path.join(knowledge.KNOWLEDGE_DIR, "reports")
            os.makedirs(reports, exist_ok=True)
            rpath = os.path.join(reports, f"recap-{today()}.md")
            with open(rpath, "w", encoding="utf-8") as f:
                f.write(recap_text)
            results["recap"] = rpath
            history.append({"date": today(), "picked": picked})
        elif "recap" not in results:
            results["recap"] = "nothing new: no recap"
        os.makedirs(STATE, exist_ok=True)
        with open(LAST, "w", encoding="utf-8") as f:
            json.dump({**results, "report": path, "recap_history": history}, f, ensure_ascii=False, default=str)
    finally:
        os.umask(old_umask)
    results["report"] = path
    try:
        results["notify"] = notify(results, path)
    except Exception as e:  # noqa: BLE001
        results["notify"] = {"error": f"{type(e).__name__}: {e}"}
    return results


def main() -> None:
    from . import knowledge
    from . import server
    out = asyncio.run(run(server, knowledge, do_backup="--no-backup" not in sys.argv, do_harvest="--no-harvest" not in sys.argv))
    print(json.dumps({k: (v if k in ("date", "report", "recap") else ("error" if isinstance(v, dict) and "error" in v else "ok")) for k, v in out.items()}))


if __name__ == "__main__":
    main()
