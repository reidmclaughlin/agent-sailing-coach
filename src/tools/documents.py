import re
from datetime import datetime
from pathlib import Path
from bs4 import BeautifulSoup
import httpx
import pymupdf
import pymupdf4llm
from src.models.briefing import CourseDiagramRef
from src.models.regatta import EventDocument, RegattaExtractionResult, RegattaInput

HTTP_TIMEOUT_SECONDS = 10.0
MIN_EXTRACTED_TEXT_CHARS = 20
COURSE_DIAGRAM_KEYWORDS = ("diagram", "course", "chart", "mark", "attachment_b", "attachment b")
MAX_DIAGRAM_PAGES_PER_PDF = 16
_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


def download_document(doc: EventDocument, pdf_dir: Path) -> Path:
    """Download an event PDF with a strict 10s timeout."""
    pdf_dir.mkdir(parents=True, exist_ok=True)
    stem = doc.safe_stem or "document"
    target_path = pdf_dir / f"{stem}.pdf"

    with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
        response = client.get(doc.source_url)
        response.raise_for_status()
        target_path.write_bytes(response.content)

    doc.pdf_path = target_path
    return target_path


def format_frontmatter(regatta: RegattaInput, doc: EventDocument) -> str:
    """Build YAML frontmatter for the converted Markdown file."""
    safe_title = doc.title.replace('"', '\\"')
    safe_regatta = regatta.name.replace('"', '\\"')
    return (
        "---\n"
        f'regatta_id: "{regatta.regatta_id}"\n'
        f'regatta_name: "{safe_regatta}"\n'
        f'document_title: "{safe_title}"\n'
        f'category: "{doc.category}"\n'
        f'source_url: "{doc.source_url}"\n'
        "---\n\n"
    )


def convert_pdf_to_markdown(
    pdf_path: Path,
    md_dir: Path,
    regatta: RegattaInput,
    doc: EventDocument,
) -> tuple[Path, str | None]:
    """Convert a downloaded PDF to Markdown with YAML frontmatter. Returns (md_path, warning_or_none)."""
    md_dir.mkdir(parents=True, exist_ok=True)
    stem = doc.safe_stem or pdf_path.stem
    md_path = md_dir / f"{stem}.md"

    extracted_md = pymupdf4llm.to_markdown(str(pdf_path))
    warning: str | None = None

    if len(extracted_md.strip()) < MIN_EXTRACTED_TEXT_CHARS:
        warning = (
            f"Document '{doc.title}' ({pdf_path.name}) yielded fewer than "
            f"{MIN_EXTRACTED_TEXT_CHARS} characters; source PDF appears to be a scanned image without embedded text."
        )
        body = (
            f"> **Warning:** {warning}\n\n"
            + (extracted_md.strip() if extracted_md.strip() else "*No extractable text found in PDF.*")
            + "\n"
        )
    else:
        body = extracted_md.strip() + "\n"

    full_content = format_frontmatter(regatta, doc) + body
    md_path.write_text(full_content, encoding="utf-8")
    doc.md_path = md_path
    return md_path, warning


def convert_text_or_html_to_markdown(
    source_path: Path,
    md_dir: Path,
    regatta: RegattaInput,
    doc: EventDocument,
) -> tuple[Path, str | None]:
    """Convert a local .md, .txt, or .html/.htm document to normalized Markdown with YAML frontmatter."""
    md_dir.mkdir(parents=True, exist_ok=True)
    stem = doc.safe_stem or source_path.stem
    md_path = md_dir / f"{stem}.md"

    raw_text = source_path.read_text(encoding="utf-8", errors="replace")
    suffix = source_path.suffix.lower()
    warning: str | None = None

    if suffix in (".html", ".htm"):
        soup = BeautifulSoup(raw_text, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
        body_text = "\n\n".join(lines).strip()
    elif suffix == ".md":
        fm_match = _FRONTMATTER_RE.match(raw_text)
        body_text = raw_text[fm_match.end():].strip() if fm_match else raw_text.strip()
    else:
        body_text = raw_text.strip()

    if not body_text:
        warning = f"Document '{doc.title}' ({source_path.name}) contained no extractable text."
        body = f"> **Warning:** {warning}\n\n*No text content found.*\n"
    else:
        body = body_text + "\n"

    full_content = format_frontmatter(regatta, doc) + body
    md_path.write_text(full_content, encoding="utf-8")
    doc.md_path = md_path
    return md_path, warning


def write_regatta_manifest(
    result: RegattaExtractionResult,
    regatta_dir: Path,
    *,
    event_url: str | None = None,
    source_label: str | None = None,
) -> Path:
    """Write index.md manifest with ISO-8601 local timezone offset and relative links."""
    regatta_dir.mkdir(parents=True, exist_ok=True)
    index_path = regatta_dir / "index.md"
    extracted_at = datetime.now().astimezone().isoformat()

    lines = [
        f"# {result.regatta.name} (`{result.regatta.regatta_id}`)",
        "",
        f"- **Regatta ID:** `{result.regatta.regatta_id}`",
        f"- **Extracted At:** `{extracted_at}`",
    ]
    if result.regatta.provider == "yachtscoring" and event_url is None and source_label is None:
        lines.append(
            f"- **YachtScoring Page:** https://www.yachtscoring.com/emenu.cfm?eID={result.regatta.regatta_id}"
        )
    else:
        lines.append(f"- **Provider:** `{result.regatta.provider}`")
        if source_label:
            lines.append(f"- **Source:** {source_label}")
        if event_url:
            lines.append(f"- **Event Page:** {event_url}")

    lines.extend([
        "",
        "## Event Documents",
        "",
    ])

    if result.documents:
        lines.append("| Title | Category | Markdown | Raw PDF | Source |")
        lines.append("| --- | --- | --- | --- | --- |")
        for doc in result.documents:
            md_rel = f"[Markdown](md/{doc.md_path.name})" if doc.md_path else "N/A"
            pdf_rel = f"[PDF](pdf/{doc.pdf_path.name})" if doc.pdf_path else "N/A"
            if doc.source_url.startswith(("http://", "https://")):
                src_col = f"[Source]({doc.source_url})"
            elif doc.source_url:
                src_col = f"`{doc.source_url}`"
            else:
                src_col = "Local"
            lines.append(
                f"| {doc.title} | `{doc.category}` | {md_rel} | {pdf_rel} | {src_col} |"
            )
    else:
        lines.append("*No event documents found.*")

    if result.errors:
        lines.extend(["", "## Warnings & Errors", ""])
        for err in result.errors:
            lines.append(f"- {err}")

    lines.append("")
    index_path.write_text("\n".join(lines), encoding="utf-8")
    return index_path


def is_course_diagram_document(title: str, stem: str = "") -> bool:
    """Return True if a document title/stem likely contains course diagrams, charts, or mark illustrations."""
    combined = f"{title} {stem}".lower()
    if any(kw in combined for kw in ("diagram", "chart", "graphic")):
        return True
    if "course" in combined and ("attachment" in combined or "map" in combined or "illustration" in combined):
        return True
    return False


def extract_course_diagram_images(
    documents: list[EventDocument],
    images_dir: Path,
    *,
    dpi: int = 150,
    max_pages_per_pdf: int = MAX_DIAGRAM_PAGES_PER_PDF,
) -> list[CourseDiagramRef]:
    """Render pages of course-diagram / chart PDFs into PNGs under regattas/<slug>/images/.

    Returns deterministic CourseDiagramRef objects with relative paths (`../images/<file>.png`)
    ready for Markdown and standalone HTML embedding.
    """
    refs: list[CourseDiagramRef] = []
    for doc in documents:
        if not doc.pdf_path or not doc.pdf_path.exists():
            continue
        stem = doc.safe_stem or doc.pdf_path.stem
        if not is_course_diagram_document(doc.title, stem):
            continue

        images_dir.mkdir(parents=True, exist_ok=True)
        try:
            pdf = pymupdf.open(str(doc.pdf_path))
        except Exception:
            continue

        try:
            page_count = min(len(pdf), max_pages_per_pdf)
            for idx in range(page_count):
                page = pdf[idx]
                img_name = f"{stem}_page_{idx + 1}.png"
                img_path = images_dir / img_name
                if not img_path.exists():
                    pix = page.get_pixmap(dpi=dpi)
                    pix.save(str(img_path))

                page_label = f"{doc.title} (Page {idx + 1})" if page_count > 1 else doc.title
                refs.append(
                    CourseDiagramRef(
                        title=page_label,
                        image_path=f"../images/{img_name}",
                        source_document=doc.title,
                        caption=f"Rendered from {doc.pdf_path.name} (page {idx + 1} of {len(pdf)}).",
                    )
                )
        finally:
            pdf.close()

    return refs
