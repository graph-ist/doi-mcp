import json

from paper_doi_mcp import zotero_tidy as zt


def test_year_only():
    assert zt.year_only("03/2013") == "2013"
    assert zt.year_only("2016-04-07") == "2016"
    assert zt.year_only("1986") == "1986"
    assert zt.year_only("n.d.") is None


def test_extra_keeps_only_verified_line():
    extra = "Citation Key: stolte_tracking_2020\nVerified: 2026-12-15 match verify_doi registered_match"
    assert zt.extra_only_verified(extra) == "Verified: 2026-12-15 match verify_doi registered_match"
    assert zt.extra_only_verified("Citation Key: x") == ""
    assert zt.verified_of(extra)["status"] == "match"


def test_vocabulary_variants_and_loose_match():
    rules = {"publisher": {"canonical": ["Elsevier", "Association for Computing Machinery"], "variants": {"ACM": "Association for Computing Machinery"}},
             "place": {}, "journal": {}, "proceedings": {}}
    v = zt.Vocabulary(rules, {"publisher": {"variants": {"Elsevier Science": "Elsevier"}}})
    assert v.resolve("publisher", "ACM") == ("Association for Computing Machinery", "variant")
    assert v.resolve("publisher", "Elsevier B.V.") == ("Elsevier", "match")
    assert v.resolve("publisher", "Association for Computing Machinery (ACM)")[0] == "Association for Computing Machinery"
    assert v.resolve("publisher", "Elsevier Science") == ("Elsevier", "variant")
    assert v.resolve("publisher", "Brand New Press") == (None, "unknown")


def test_normalise_fields():
    rules = json.load(open(zt.RULES_PATH))
    v = zt.Vocabulary(rules)
    data = {"itemType": "journalArticle", "date": "05/2025", "language": "en", "libraryCatalog": "DOI.org (Crossref)",
            "url": "https://dl.acm.org/x", "DOI": "10.1/x", "extra": "Citation Key: a\nVerified: 2026-12-15 match ok",
            "publisher": "Elsevier BV", "publicationTitle": "A journal nobody has", "place": "Munich, Germany"}
    out, unknown = zt.normalise_fields(data, rules, v)
    assert out["date"] == "2025" and out["language"] == "" and out["libraryCatalog"] == "" and out["url"] == ""
    assert out["extra"] == "Verified: 2026-12-15 match ok"
    assert out["publisher"] == "Elsevier" and out["place"] == "München"
    assert unknown == [{"field": "publicationTitle", "kind": "journal", "value": "A journal nobody has"}]
    # already clean: nothing to do
    clean = {"itemType": "journalArticle", "date": "2025", "publisher": "Elsevier", "extra": "Verified: 2026-12-15 match ok"}
    assert zt.normalise_fields(clean, rules, v) == ({}, [])


def test_article_numbers_and_title_case():
    assert zt.is_article_number("e0199661") and zt.is_article_number("102376") and zt.is_article_number("art20")
    assert not zt.is_article_number("491–513") and not zt.is_article_number("S65-S70") and not zt.is_article_number("")
    assert zt.needs_sentence_case("Toward a Theory of Situation Awareness in Dynamic Systems")
    assert not zt.needs_sentence_case("Toward a theory of situation awareness in dynamic systems")
    assert not zt.needs_sentence_case("HCI theory: Classical, modern, and contemporary")


def test_expand_first_name():
    c = [("Taylor", "Richard"), ("Sheridan", "Thomas B."), ("Pinto", "Edilcilene da Silva Albarado"), ("Rivers", "W.H.R.")]
    assert zt.expand_first_name("Taylor", "R. M.", c) == "Richard M."
    assert zt.expand_first_name("Sheridan", "T.B.", c) == "Thomas B."
    assert zt.expand_first_name("Pinto", "E.", c) is None          # more than three words: another person
    assert zt.expand_first_name("Rivers", "W. H. R.", c) is None    # initials again
    assert zt.expand_first_name("Taylor", "Richard", c) is None     # already a full name
    assert zt.expand_first_name("Taylor", "J.", c) is None          # initial does not match


def test_rules_file_is_consistent():
    rules = json.load(open(zt.RULES_PATH))
    for kind in ("publisher", "place", "journal", "proceedings"):
        canon = set(rules[kind]["canonical"])
        assert all(v in canon for v in rules[kind]["variants"].values()), kind
    assert "libraryCatalog" in rules["clear_fields"]


class FakeServer:
    async def find_doi(self, title, first_author=None, year=None):
        if title.startswith("Found"):
            return {"status": "match", "best": {"doi": "10.1/found"}, "agreement": {"competing_dois": []}}
        return {"status": "no_confident_match", "best": None}

    async def verify_doi(self, doi, expected_title=None, expected_first_author=None, expected_year=None):
        return {"status": "registered_match", "is_retracted": False}

    async def verify_book(self, title, first_author=None, year=None, publisher=None, isbn=None):
        return {"status": "verified"}

    async def paper_table(self, ids):
        return {"rows": [{"doi": ids[0], "abstract": "An abstract.", "abstract_source": "openalex"}]}

    async def _crossref_work(self, d):
        return 200, {"page": "10-20", "author": [{"family": "Smith", "given": "John"}]}

    async def openalex_entity(self, entity, entity_id=None, params=None):
        return {"data": {"authorships": []}}


def _item(key, version, **data):
    base = {"itemType": "journalArticle", "title": "Untitled", "creators": [], "tags": [], "extra": ""}
    return {"key": key, "version": version, "data": {**base, **data, "key": key}}


def test_run_end_to_end(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(zt, "TIDY_DIR", str(tmp_path))
    items = [
        _item("NEW1", 5, title="Found a paper", creators=[{"creatorType": "author", "firstName": "J.", "lastName": "Smith"}],
              date="03/2020", publisher="Elsevier BV"),
        _item("NEW2", 6, title="Nothing to find", tags=[{"tag": "sub/460806-hci"}]),
        _item("BOOK", 7, itemType="book", title="A book", ISBN="9780262640374", abstractNote="x", tags=[{"tag": "sub/460806-hci"}]),
        _item("OLD1", 8, title="Old", extra="Citation Key: k\nVerified: 2026-12-15 match ok", libraryCatalog="Zotero",
              tags=[{"tag": "sub/460806-hci"}]),
    ]
    patches = []

    def all_top(self):
        return [json.loads(json.dumps(i)) for i in items], 8

    def patch(self, it, fields, step):
        patches.append((it["key"], step, fields))
        it["data"].update(fields)
        self.writes += 1
        return True

    monkeypatch.setattr(zt.Zotero, "all_top", all_top)
    monkeypatch.setattr(zt.Zotero, "children", lambda self, k: [])
    monkeypatch.setattr(zt.Zotero, "patch", patch)
    monkeypatch.setenv("ZOTERO_USER_ID", "1")
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    (tmp_path / "state.json").write_text(json.dumps({"library_version": 7}))
    out = asyncio.run(zt.run(FakeServer()))
    by = {}
    for k, step, f in patches:
        by.setdefault(k, {}).update(f)
    assert by["NEW1"]["DOI"] == "10.1/found" and by["NEW1"]["date"] == "2020" and by["NEW1"]["publisher"] == "Elsevier"
    assert by["NEW1"]["pages"] == "10–20"
    assert by["NEW1"]["creators"][0]["firstName"] == "John"
    assert by["NEW1"]["extra"].startswith("Verified: ") and "DOI added" in by["NEW1"]["extra"]
    assert {"tag": "na/doi"} in by["NEW2"]["tags"] and "unverified" in by["NEW2"]["extra"]
    assert "ISBN ok" in by["BOOK"]["extra"]
    assert by["OLD1"] == {"extra": "Verified: 2026-12-15 match ok", "libraryCatalog": ""}
    q = out["queue"]
    assert [e["key"] for e in q["classify"]] == ["NEW1"]
    assert [e["key"] for e in q["abstract_review"]] == ["NEW1"]
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["library_version"] == 8 and (tmp_path / f"queue-{zt.today()}.json").exists()
