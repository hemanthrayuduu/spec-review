"""A company pack: one manufacturer's knowledge in a folder of its own (public demo, 2026-12-24).

The reference knowledge base mixes fictional rows with one manufacturer's public brochures. The demo is for any
manufacturer, so it runs on a pack: a fictional company, only its own rows, and its name on the letter.
"""

import csv
import json
from pathlib import Path
from typing import Any

import docx
import httpx
import pytest

from pdf_fixtures import make_pdf
from run_fixtures import make_package
from spec_review.config import Settings
from spec_review.filter.relevance import decide, load_product_map, product_map_for
from spec_review.knowledge import index as index_module
from spec_review.knowledge.azure_search import AzureSearchIndex
from spec_review.knowledge.capabilities import KnowledgeError, guard_problems, load_capabilities
from spec_review.knowledge.company import load_company
from spec_review.knowledge.index import MemoryIndex, load_knowledge
from spec_review.llm.client import LLMClient, get_client
from spec_review.llm.mock import MockProvider
from spec_review.outputs.letter_docx import write_letter
from spec_review.pipeline import run_package
from spec_review.review.run_view import load_run
from spec_review.runs import RunWriter
from test_azure_search import AzureNamedEmbedder
from test_knowledge import ROW, cap, write_csv
from tests.block_fixtures import sec

ROOT = Path(__file__).parents[1]
LARKMERE = ROOT / "data/packs/larkmere"
LETTERHEAD = "Larkmere Process Equipment (fictional demo company)"


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    return Settings(_env_file=None, knowledge_dir=LARKMERE, raw_dir=ROOT / "data/raw", runs_dir=tmp_path / "runs", **kw)  # type: ignore[call-arg]


def test_the_larkmere_pack_is_all_fictional_and_names_no_real_company() -> None:
    company = load_company(LARKMERE)
    assert company is not None and company.fictional and company.letterhead == LETTERHEAD
    with (LARKMERE / "capabilities.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 64 and {r["origin"] for r in rows} == {"synthetic"}
    text = "".join((LARKMERE / n).read_text(encoding="utf-8").lower() for n in ("capabilities.csv", "past_exceptions.csv"))
    assert "ovivo" not in text


def test_a_folder_without_company_json_has_no_company(tmp_path: Path) -> None:
    assert load_company(ROOT / "data/knowledge") is None  # the reference knowledge base
    (tmp_path / "company.json").write_text(json.dumps({"name": "X", "slogan": "?"}))
    with pytest.raises(ValueError, match="company.json"):  # a typo is reported, not ignored
        load_company(tmp_path)


def test_a_pack_searches_only_its_own_rows(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    kb = load_knowledge(settings, get_client(settings))
    assert len(kb.items) == 84 and all(e.origin == "synthetic" for e in kb.items.values())
    assert any("Larkmere" in n for n in kb.notes)


class FakeSearch:
    """Azure AI Search behind its REST interface: the documents of each index, by name."""

    def __init__(self, down: bool = False) -> None:
        self.indexes: dict[str, dict[str, dict[str, Any]]] = {}
        self.down = down

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(403, text="the service is gone")
        name, action = r.url.path.split("/")[2], "/".join(r.url.path.split("/")[3:])
        if action == "":
            if r.method == "PUT":
                self.indexes.setdefault(name, {})
            return httpx.Response(200 if name in self.indexes else 404, json={})
        body, docs = json.loads(r.content), self.indexes[name]
        if action == "docs/index":
            for d in body["value"]:
                docs.pop(d["key"], None) if d["@search.action"] == "delete" else docs.update({d["key"]: d})
            return httpx.Response(200, json={"value": [{"key": d["key"], "status": True} for d in body["value"]]})
        return httpx.Response(200, json={"value": [{"key": k, "evidence_id": d["evidence_id"], "@search.score": 0.5}
                                                   for k, d in docs.items()][:body["top"]]})


def _on_azure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: FakeSearch) -> tuple[Settings, LLMClient]:
    transport = httpx.MockTransport(service)
    monkeypatch.setattr(index_module, "AzureSearchIndex",
                        lambda *a, **kw: AzureSearchIndex(*a, **kw, http_client=httpx.Client(transport=transport)))
    settings = _settings(tmp_path, provider_search="azure", azure_search_endpoint="https://srch.example.net", azure_search_key="k")
    return settings, LLMClient(MockProvider(tmp_path), embedder=AzureNamedEmbedder())


def test_a_pack_on_azure_search_has_an_index_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One index per company, so no company's rows can turn up as another's evidence."""
    service = FakeSearch()
    service.indexes["idx-knowledge"] = {"theirs": {"evidence_id": "doc:reference"}}
    settings, client = _on_azure(tmp_path, monkeypatch, service)
    built = load_knowledge(settings, client, upload=True)
    assert built.index == "idx-larkmere" and len(service.indexes["idx-larkmere"]) == len(built.items) == 84
    assert service.indexes["idx-knowledge"] == {"theirs": {"evidence_id": "doc:reference"}}  # untouched
    kb = load_knowledge(settings, client)
    assert isinstance(kb.vectors, AzureSearchIndex) and kb.vectors.index == "idx-larkmere"
    assert {i for i, _ in kb.vectors.search([1.0, 0.0, 0.0], 5)} <= set(kb.items)


@pytest.mark.parametrize("state", ["down", "never built", "other rows"])
def test_a_pack_whose_index_cannot_be_used_is_searched_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    """Free search services are removed when idle. The memory search is exact too, so the review goes on and says so."""
    service = FakeSearch(down=state == "down")
    if state == "other rows":
        service.indexes["idx-larkmere"] = {"x": {"evidence_id": "cap:OLD"}}
    elif state == "never built":
        service.indexes["idx-larkmere"] = {}
    kb = load_knowledge(*_on_azure(tmp_path, monkeypatch, service))
    assert isinstance(kb.vectors, MemoryIndex) and kb.index is None
    assert any("idx-larkmere" in n and "in memory" in n for n in kb.notes)


@pytest.mark.parametrize(("folder", "name"), [("larkmere", "idx-larkmere"), ("Acme Pumps_2", "idx-acme-pumps-2"), ("--", "idx-pack")])
def test_an_index_is_named_after_its_packs_folder(folder: str, name: str) -> None:
    assert index_module.pack_index(Path("/packs") / folder) == name


def test_the_run_and_the_letter_name_the_company(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    run_package(make_package(tmp_path), RunWriter("r1", root=settings.runs_dir), settings, cache_dir=None)
    view = load_run(settings.runs_dir / "r1", {})
    assert view.info is not None and view.info.company == LETTERHEAD
    paragraphs = [p.text for p in docx.Document(write_letter(view, tmp_path / "l.docx")).paragraphs]
    assert paragraphs[0] == LETTERHEAD and "[Manufacturer name]" not in "\n".join(paragraphs)


GENERATORS = """product_lines:
  generators:
    section_prefixes: ["26 32"]
    keywords: ["engine generator", "standby power"]
"""


def _pack(root: Path, *, product_map: str | None = None, company: bool = True) -> Path:
    folder = root / "pack"
    folder.mkdir()
    write_csv(folder / "capabilities.csv", [ROW])
    (folder / "past_exceptions.csv").write_text((LARKMERE / "past_exceptions.csv").read_text().splitlines()[0] + "\n")
    if company:
        (folder / "company.json").write_text(json.dumps({"name": "Volt Works", "fictional": True}))
    if product_map is not None:
        (folder / "product_map.yaml").write_text(product_map)
    return folder


def test_a_packs_own_product_lines_decide_which_sections_are_read(tmp_path: Path) -> None:
    """The built-in lines are one manufacturer's. A generator maker's own section was dropped under them, so swapping
    the folder was not enough to review for another company (branch review, 2026-12-24)."""
    generator, clarifier = sec("26 32 13", "ENGINE GENERATORS"), sec("46 43 13", "CLARIFIER MECHANISMS")
    assert [d.keep for d in decide([generator], [], load_product_map())] == [False]
    pmap = product_map_for(_pack(tmp_path, product_map=GENERATORS))
    [ours, theirs] = decide([generator, clarifier], [], pmap)
    assert ours.keep and ours.product_lines == ["generators"]
    assert theirs.product_lines == []  # kept only because an unclear process section always is
    assert pmap.always_include == load_product_map().always_include and pmap.permits == load_product_map().permits


def test_the_pipeline_reads_with_the_packs_product_lines(tmp_path: Path) -> None:
    package = tmp_path / "bid"
    make_pdf(package / "specs.pdf", ["<p>SECTION 26 32 13</p><p>ENGINE GENERATORS</p><p>PART 1 - GENERAL</p>"
                                     "<p>1.01 A. The generator shall start within 10 seconds.</p>"])
    kept = {}
    for name, folder in (("larkmere", LARKMERE), ("volt", _pack(tmp_path, product_map=GENERATORS))):
        settings = _settings(tmp_path).model_copy(update={"knowledge_dir": folder})
        run_package(package, RunWriter(name, root=settings.runs_dir), settings, cache_dir=None)
        decisions = json.loads((settings.runs_dir / name / "filter.json").read_text())["decisions"]
        kept[name] = {d["number"]: d["product_lines"] for d in decisions if d["keep"]}
    assert "26 32 13" not in kept["larkmere"] and kept["volt"]["26 32 13"] == ["generators"]


@pytest.mark.parametrize("text", ["product_lines: {}", "product_line:\n  pumps: {}", "- pumps", "product_lines:\n  pumps:\n    keyword: [x]"])
def test_a_broken_product_map_is_reported(tmp_path: Path, text: str) -> None:
    with pytest.raises(ValueError, match="product_map.yaml"):
        product_map_for(_pack(tmp_path, product_map=text))


def test_the_knowledge_check_knows_the_packs_product_lines() -> None:
    rows = [cap(product_line="generators", origin="public")]
    assert any("generators" in p for p in guard_problems(rows))
    assert not guard_problems(rows, ("generators", "general"))


def test_a_folder_that_names_no_company_never_gets_the_reference_brochures(tmp_path: Path) -> None:
    """A copied pack without company.json got one real manufacturer's brochures as its own evidence, in silence."""
    settings = _settings(tmp_path).model_copy(update={"knowledge_dir": _pack(tmp_path, company=False)})
    with pytest.raises(KnowledgeError, match="company.json"):
        load_knowledge(settings, get_client(settings))
    assert load_capabilities(settings.knowledge_dir / "capabilities.csv")  # the rows themselves are fine
