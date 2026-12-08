import argparse
import sys
from pathlib import Path

# Allow running directly via `python src/get_regatta_details.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models.regatta import RegattaExtractionResult, RegattaInput, load_regattas_from_csv
from src.tools.discover import discover_event_documents
from src.tools.documents import (
    convert_pdf_to_markdown,
    download_document,
    write_regatta_manifest,
)


def process_regatta(regatta: RegattaInput, output_root: Path) -> RegattaExtractionResult:
    """Run discovery, download/ingest, conversion, and manifest creation for a single regatta."""
    regatta_dir = output_root / regatta.slug
    if regatta.provider != "yachtscoring":
        from src.providers.registry import get_provider

        provider = get_provider(regatta.provider)
        print(f"Processing regatta via '{regatta.provider}': {regatta.name} ({regatta.regatta_id}) -> {regatta_dir}")
        result = provider.ensure_documents(regatta, regatta_dir, refresh=True)
        for doc in result.documents:
            print(f"  Processed '{doc.title}' ({doc.category}) -> {doc.md_path.name if doc.md_path else 'N/A'}")
        for err in result.errors:
            print(f"  [WARN] {err}")
        return result

    result = RegattaExtractionResult(regatta=regatta)
    pdf_dir = regatta_dir / "pdf"
    md_dir = regatta_dir / "md"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    md_dir.mkdir(parents=True, exist_ok=True)

    print(f"Processing regatta: {regatta.name} (eID={regatta.regatta_id}) -> {regatta_dir}")

    has_existing_cached_docs = bool(list(md_dir.glob("*.md")))

    try:
        docs = discover_event_documents(regatta.regatta_id)
    except Exception as exc:
        err_msg = f"Failed to discover documents for eID {regatta.regatta_id}: {exc}"
        print(f"  [ERROR] {err_msg}")
        result.errors.append(err_msg)
        if not (has_existing_cached_docs and (regatta_dir / "index.md").exists()):
            write_regatta_manifest(result, regatta_dir)
        return result

    if not docs:
        warn_msg = f"No event PDF documents found on YachtScoring for eID {regatta.regatta_id}."
        print(f"  [WARN] {warn_msg}")
        result.errors.append(warn_msg)

    for doc in docs:
        try:
            print(f"  Downloading '{doc.title}' ({doc.category}) -> {doc.safe_stem}.pdf")
            pdf_path = download_document(doc, pdf_dir)
            md_path, warning = convert_pdf_to_markdown(pdf_path, md_dir, regatta, doc)
            print(f"  Converted to Markdown -> {md_path.name}")
            if warning:
                print(f"  [WARN] {warning}")
                result.errors.append(warning)
            result.documents.append(doc)
        except Exception as exc:
            err_msg = f"Failed processing document '{doc.title}' ({doc.source_url}): {exc}"
            print(f"  [ERROR] {err_msg}")
            result.errors.append(err_msg)

    if result.documents or not (has_existing_cached_docs and (regatta_dir / "index.md").exists()):
        manifest_path = write_regatta_manifest(result, regatta_dir)
        print(f"  Wrote manifest: {manifest_path}")
    else:
        print(f"  Preserved existing manifest and cached documents in {md_dir}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download YachtScoring event PDFs (NOR, SI, amendments) and convert to Markdown."
    )
    parser.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Path to input CSV file containing regatta_id and name columns.",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("regattas"),
        type=Path,
        help="Root directory for per-regatta output folders (default: regattas).",
    )
    args = parser.parse_args(argv)

    regattas = load_regattas_from_csv(args.input)
    for regatta in regattas:
        process_regatta(regatta, args.output_dir)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
