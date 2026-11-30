from datetime import datetime
from pathlib import Path
import pymupdf
import pytest

from src.models.regatta import (
    EventDocument,
    RegattaExtractionResult,
    RegattaInput,
    classify_document,
    load_regattas_from_csv,
    sanitize_filename,
)
from src.tools.discover import parse_event_documents_from_html
from src.tools.documents import (
    convert_pdf_to_markdown,
    write_regatta_manifest,
)


def test_sanitize_and_classify_document():
    assert sanitize_filename("Notice of Race (NOR) - 2026 / v1") == "Notice_of_Race_NOR_-_2026_v1"
    assert sanitize_filename("NOR Amendment #1") == "NOR_Amendment_1"
    assert sanitize_filename("   ***   ") == "document"

    assert classify_document("Notice of Race") == "NOR"
    assert classify_document("2026 NOR PDF") == "NOR"
    assert classify_document("Sailing Instructions") == "SI"
    assert classify_document("Inshore SIs") == "SI"
    assert classify_document("NOR Amendment 1") == "AMENDMENT"
    assert classify_document("SI Addendum B") == "AMENDMENT"
    assert classify_document("Course Chart") == "OTHER"


def test_load_regattas_from_csv(tmp_path: Path):
    csv_file = tmp_path / "regattas.csv"
    csv_file.write_text(
        "regatta_id,name\n"
        " 50577 , Annapolis NOOD Regatta \n"
        "50568,AYC Fall Series\n",
        encoding="utf-8",
    )

    regattas = load_regattas_from_csv(csv_file)
    assert len(regattas) == 2
    assert regattas[0].regatta_id == "50577"
    assert regattas[0].name == "Annapolis NOOD Regatta"
    assert regattas[0].slug == "50577_Annapolis_NOOD_Regatta"
    assert regattas[1].slug == "50568_AYC_Fall_Series"

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("regatta_id,name\nabc,Invalid ID\n", encoding="utf-8")
    with pytest.raises(ValueError, match="regatta_id must contain only digits"):
        load_regattas_from_csv(bad_csv)


def test_duplicate_title_disambiguation_and_filtering():
    html = """
    <html>
      <body>
        <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/doc1.pdf">
          Notice of Race
        </a>
        <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/doc2.pdf">
          Notice of Race
        </a>
        <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/doc1.pdf">
          Duplicate URL Should Be Ignored
        </a>
        <a href="/emenu.cfm?eID=50577">Non-PDF Link</a>
        <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/si.pdf">
          Sailing Instructions
        </a>
      </body>
    </html>
    """
    docs = parse_event_documents_from_html(html, "50577")
    assert len(docs) == 3
    assert docs[0].safe_stem == "Notice_of_Race"
    assert docs[0].category == "NOR"
    assert docs[1].safe_stem == "Notice_of_Race_2"
    assert docs[1].category == "NOR"
    assert docs[2].safe_stem == "Sailing_Instructions"
    assert docs[2].category == "SI"


def test_convert_pdf_to_markdown_and_frontmatter(tmp_path: Path):
    pdf_path = tmp_path / "pdf" / "Notice_of_Race.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    md_dir = tmp_path / "md"

    doc_pdf = pymupdf.open()
    page = doc_pdf.new_page()
    page.insert_text(
        (72, 72),
        "Notice of Race\n\n1. RULES\nThe regatta will be governed by the rules as defined in The Racing Rules of Sailing.",
    )
    doc_pdf.save(str(pdf_path))
    doc_pdf.close()

    regatta = RegattaInput(regatta_id="50577", name="Annapolis NOOD Regatta")
    doc = EventDocument(
        title="Notice of Race",
        safe_stem="Notice_of_Race",
        category="NOR",
        source_url="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/nor.pdf",
        pdf_path=pdf_path,
    )

    md_path, warning = convert_pdf_to_markdown(pdf_path, md_dir, regatta, doc)
    assert warning is None
    assert md_path.exists()

    content = md_path.read_text(encoding="utf-8")
    assert content.startswith("---\n")
    assert 'regatta_id: "50577"' in content
    assert 'regatta_name: "Annapolis NOOD Regatta"' in content
    assert 'document_title: "Notice of Race"' in content
    assert 'category: "NOR"' in content
    assert "Racing Rules of Sailing" in content


def test_scanned_pdf_warning(tmp_path: Path):
    pdf_path = tmp_path / "pdf" / "Scanned_Chart.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    md_dir = tmp_path / "md"

    # Create a blank PDF with no embedded text
    doc_pdf = pymupdf.open()
    doc_pdf.new_page()
    doc_pdf.save(str(pdf_path))
    doc_pdf.close()

    regatta = RegattaInput(regatta_id="50577", name="Annapolis NOOD Regatta")
    doc = EventDocument(
        title="Scanned Chart",
        safe_stem="Scanned_Chart",
        category="OTHER",
        source_url="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/chart.pdf",
        pdf_path=pdf_path,
    )

    md_path, warning = convert_pdf_to_markdown(pdf_path, md_dir, regatta, doc)
    assert warning is not None
    assert "scanned image without embedded text" in warning
    content = md_path.read_text(encoding="utf-8")
    assert "> **Warning:**" in content


def test_write_regatta_manifest_timezone(tmp_path: Path):
    regatta = RegattaInput(regatta_id="50577", name="Annapolis NOOD Regatta")
    doc = EventDocument(
        title="Notice of Race",
        safe_stem="Notice_of_Race",
        category="NOR",
        source_url="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/nor.pdf",
        pdf_path=tmp_path / "pdf" / "Notice_of_Race.pdf",
        md_path=tmp_path / "md" / "Notice_of_Race.md",
    )
    result = RegattaExtractionResult(regatta=regatta, documents=[doc], errors=["Sample warning"])

    index_path = write_regatta_manifest(result, tmp_path)
    content = index_path.read_text(encoding="utf-8")

    assert "# Annapolis NOOD Regatta (`50577`)" in content
    assert "[Markdown](md/Notice_of_Race.md)" in content
    assert "[PDF](pdf/Notice_of_Race.pdf)" in content
    assert "Sample warning" in content

    # Extract ISO timestamp and confirm it has an explicit timezone offset
    for line in content.splitlines():
        if line.startswith("- **Extracted At:**"):
            ts_str = line.split("`")[1]
            parsed = datetime.fromisoformat(ts_str)
            assert parsed.tzinfo is not None
            break
    else:
        pytest.fail("Extracted At timestamp line not found in index.md")
