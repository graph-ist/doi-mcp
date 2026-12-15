---
name: zotero-tidy
description: Weekly second phase of the Zotero clean-up. Work through the queue left by paper-doi-zotero-tidy (classification, sentence case, abstracts, uncertain DOIs and ISBNs, article-number pages, new venue names) and apply the library rules. Use when asked to finish the Zotero tidy queue.
---

# Zotero tidy, phase 2

The script `paper-doi-zotero-tidy run` (doi-mcp) has already done the mechanical part and wrote a
queue: `/var/lib/zotero-tidy/queue-<date>.json` (the newest one; `state.json` names it). Each
section is a list of items `{key, type, title, year, has_pdf, ...}`. Work through every section,
then write `/var/lib/zotero-tidy/done-<date>.json`.

Servers: Zotero MCP (`get_item`, `search_items`, `find_dois`, `list_collections`, `create_collection`,
`get_fulltext`, `get_outline`, `update_item`, `update_item_links`, `set_verification`), DOI MCP
(`find_doi`, `verify_doi`, `verify_book`, `google_books`, `paper_table`, `openalex_entity`).

## Never
- delete, trash or merge items; remove tags other than `na/*`; touch attachments, notes or annotations;
- overwrite a non-empty DOI, ISBN, URL or abstract (except where a rule below says so);
- fill any field that is not named here; write anything in Extra except the single `Verified:` line
  (always through `set_verification`, which replaces it).

## Sections
### classify (items without a FoR tag)
- Choose 1–3 ANZSRC FoR 2020 **6-digit** fields. One field is fine and common: add a second (or third)
  only when the work makes a substantial contribution to that field too (e.g. trust in automated driving =
  520104 human factors + 400703 autonomous vehicles), not for a passing theme, an application domain or a
  method used incidentally. If in doubt, one. Never add a field just to reach two, nor a near-synonym of one
  already chosen. A field used by no other item is fine if it is the right code: do not swap it for a more
  common but less accurate one. The official list is
  `/home/pi/mcp/doi-mcp/paper_doi_mcp/anzsrc_for2020.json`. Prefer codes already used in the library
  (`for_tags` in `/home/pi/mcp/doi-mcp/paper_doi_mcp/zotero_tidy_rules.json`) and reuse their exact tag.
- Tag: `sub/<code>-<slug>`, slug of 2–4 lowercase words joined by hyphens, like the existing ones
  ("Philosophy of mind (excl. cognition)" → `philosophy-mind`, "… not elsewhere classified" → `…-nec`).
- Also put the item in the collection `Standard Research Classification › <division> › <group> › <field>`
  (names exactly as in the official list; divisions in sentence case, e.g. "46 Information and computing
  sciences"). Create a missing group or field collection under the right parent with `create_collection`.
  One `update_item_links` call with `add_tags` and `add_collections`.

### title (Title Case titles)
- Sentence case: lowercase everything except the first word, the first word after a colon (not in Italian
  titles), proper nouns and adjectives from them, acronyms (HCI, VR, NASA-TLX, SAE, CHI, UI, 3D…), words
  with inner capitals (DeepGaze, iPhone), roman numerals, titles of works cited inside the title.
- German titles stay as they are. Only letter case may change (`new.lower() == old.lower()`).

### abstract_review (candidate from OpenAlex / Semantic Scholar / Crossref, in `abstract`)
- Accept only a real abstract of THIS work. Trim leading/trailing junk only (copyright lines, "Abstract",
  keywords, author bios, "Highlights"); never rewrite. Reject body text, publisher blurbs, other works.
- Accepted → `update_item` `abstractNote` and remove `na/abstract`. Rejected and `has_pdf` → as abstract_pdf.

### abstract_pdf (no abstract, PDF attached)
- `get_fulltext` pages 1–3 (theses 1–8). Copy the labelled abstract verbatim (join lines, re-join
  hyphenated words, fix ligatures). The English one if there are two languages. No abstract in the PDF
  (essays, chapters, interviews) → tag `na/abstract`.

### abstract_book (books without abstract)
- `google_books` (`isbn:<ISBN>`, else `intitle:"…" inauthor:…`): the description of THIS work (any
  edition), without review quotes or author bio at the end. Else the back cover or flap in the PDF
  (`get_outline` for the page count, then the first and last pages). Else tag `na/abstract`.

### doi (uncertain DOI)
- Decide with the `find_doi` candidates, `verify_doi` and the item metadata. Write a DOI only if it is THIS
  work in THIS form (not a reprint, a dataset, the arXiv copy of a proceedings paper, a review), it
  resolves at doi.org, and it is not already in the library (`find_dois`). Else tag `na/doi`.
- A DOI already present that does not match: `set_verification` `mismatch` with the reason; never change it.

### isbn (books where verify_book was not conclusive)
- The ISBN must be the edition in Zotero (publisher + year). Check the colophon in the PDF
  (`get_fulltext` 1–6), then catalogues and the web. Add it if two sources agree; replace a wrong ISBN
  only if two sources from different groups give the right one. Books from before ISBN (≈1970) or
  without one: tag `na/isbn` and say why in the Verified line (an ASIN or a Gutenberg number may go there).
- Never give a book an ISBN that another `book` in the library already has (`search_items` on the ISBN):
  Zotero would list the two as duplicates. The EAN of a multi-volume set sold as one pack (e.g. tomi 1A+1B)
  is not the ISBN of each tome: keep it on one tome at most and tag the others `na/isbn`. A chapter
  (`bookSection`) sharing its host book's ISBN is correct.

### identifier (book sections, theses, reports, patents)
- Book sections: chapter DOI (`find_doi`, `verify_doi`); host book ISBN (`verify_book` on `bookTitle`).
- Theses and reports: DOI if one exists (DataCite, repository); else the stable landing page in `url`,
  only if `url` is empty. No DOI → tag `na/doi`.

### pages (single token: article number or e-locator)
- Replace with the PDF page range `1–N` (N = `pages` of `get_outline`). If the PDF shows printed journal
  page numbers, use the printed range instead. No readable page count → leave it.

### venue (publisher / place / journal / proceedings value not in the vocabulary)
- Decide the canonical form: publisher = full name without legal form ("Association for Computing
  Machinery", "Elsevier", "Springer", "Taylor & Francis", "MIT Press"); place = city in its own language,
  US cities with the state ("München", "Cambridge, MA"); journal = official title; proceedings = Crossref
  container title without "(Cat. No. …)" or " - CHI '08" tails, one pattern per series
  ("Proceedings of the YYYY CHI Conference on Human Factors in Computing Systems").
- Update the item, then record the decision in `/var/lib/zotero-tidy/rules-local.json`
  (`{kind: {"canonical": [...], "variants": {old: new}}}`; merge with what is there, keep valid JSON)
  so that next week the script resolves it alone.

## Verified line
After working on an item, `set_verification` with the whole outcome in one line, keeping what the script
wrote and adding yours, e.g. `match find_doi + verify_doi: DOI added; abstract added (PDF p. 1)` or
`unverified find_doi: no DOI found (no confident match); no abstract`.

## Finish
Write `/var/lib/zotero-tidy/done-<date>.json` (same date as the queue):
`{"date": "...", "counts": {"classified": n, "titles": n, "abstracts": n, "doi": n, "isbn": n, "pages": n, "venues": n},
"vocabulary_added": n, "left": [{"key": "...", "why": "..."}]}` and stop. No other files.
