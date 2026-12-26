"""The sample a visitor can upload when they have no bid at hand."""

import pymupdf
import pytest

from scripts import make_try_files as sample


def pdf(path, pages, **metadata):
    with pymupdf.open() as doc:
        for text in pages:
            doc.new_page().insert_text((72, 72), text)
        doc.set_metadata(metadata)
        doc.save(path)


def package(folder, specs, rfp=("Request for proposals",)):
    folder.mkdir()
    pdf(folder / "rfp.pdf", rfp, author="/Users/someone/work", title="made by someone")
    pdf(folder / "specs.pdf", specs)
    pdf(folder / "addendum_1.pdf", ["Addendum 1"])
    return folder


SPECS = ("LAKEVIEW SPECIFICATIONS", "SECTION 01 33 00\nSUBMITTALS", "more about submittals", "SECTION 03 30 00\nCONCRETE",
         "more about concrete", "SECTION 46 21 00\nSCREENS", "SECTION 46 43 00\nCLARIFIERS", "more about clarifiers", "SECTION 46 51 00\nAERATION")


def test_a_section_runs_until_the_next_one_starts(tmp_path):
    pdf(tmp_path / "specs.pdf", SPECS)
    with pymupdf.open(tmp_path / "specs.pdf") as doc:
        assert sample.section_pages(doc, ("SECTION 01 33 00", "SECTION 46 43 00")) == [1, 2, 6, 7]


def test_the_sample_holds_the_cover_and_the_chosen_sections_and_nothing_of_who_made_it(tmp_path, monkeypatch):
    monkeypatch.setattr(sample, "PAGES", 8)
    counts = sample.make(package(tmp_path / "in", SPECS), tmp_path / "out")
    assert counts == {"rfp.pdf": 1, "specs.pdf": 6, "addendum_1.pdf": 1}
    with pymupdf.open(tmp_path / "out" / "specs.pdf") as doc:
        text = " ".join(page.get_text() for page in doc)
    assert "SPECIFICATIONS" in text and "clarifiers" in text and "concrete" not in text and "AERATION" not in text
    with pymupdf.open(tmp_path / "out" / "rfp.pdf") as doc:
        assert "fictional" in doc.metadata["title"] and not doc.metadata["author"]


def test_a_section_that_is_not_there_stops_it(tmp_path):
    with pytest.raises(SystemExit, match="SECTION 46 43 00"):
        sample.make(package(tmp_path / "in", SPECS[:6]), tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_a_sample_of_another_length_than_the_page_promises_stops_it(tmp_path):
    with pytest.raises(SystemExit, match="16"):
        sample.make(package(tmp_path / "in", SPECS), tmp_path / "out")
    assert not (tmp_path / "out").exists()
