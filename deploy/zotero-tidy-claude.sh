#!/bin/bash
# Phase 2 of the Zotero tidy-up: Claude Code (skill zotero-tidy) works through the queue written by
# `paper-doi-zotero-tidy run`, then the ntfy summary is sent whatever happened.
# Unattended runs need a long-lived token: `claude setup-token`, then CLAUDE_CODE_OAUTH_TOKEN in
# /etc/zotero-tidy/env (an interactive sign-in expires).
set -uo pipefail
DIR="${TIDY_DIR:-/var/lib/zotero-tidy}"
PY=/home/pi/mcp/doi-mcp/.venv/bin/python
QUEUE=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("queue",""))' "$DIR/state.json" 2>/dev/null)
N=$("$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(sum(len(v) for k,v in d["queue"].items() if k!="errors"))' "$DIR/$QUEUE" 2>/dev/null || echo 0)
if [ -n "$QUEUE" ] && [ "${N:-0}" -gt 0 ]; then
  TOOLS="Read,Edit(//var/lib/zotero-tidy/**),WebSearch,WebFetch"
  for t in get_item search_items find_dois list_collections create_collection get_fulltext get_outline update_item update_item_links set_verification; do TOOLS="$TOOLS,mcp__zotero__$t"; done
  for t in find_doi verify_doi verify_book google_books paper_table openalex_entity; do TOOLS="$TOOLS,mcp__doi__$t"; done
  timeout 110m claude -p "Usa la skill zotero-tidy: lavora tutta la coda $DIR/$QUEUE (sono $N voci) e alla fine scrivi il file done." \
    --mcp-config /etc/zotero-tidy/mcp.json --strict-mcp-config --allowedTools "$TOOLS" \
    --add-dir "$DIR" --add-dir /home/pi/mcp/doi-mcp/paper_doi_mcp > "$DIR/claude-${QUEUE#queue-}.log" 2>&1
  echo "claude exit $?"
fi
cd /home/pi/mcp/doi-mcp && "$PY" -m paper_doi_mcp.zotero_tidy notify
