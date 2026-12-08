import json
import re
from datetime import datetime
from pathlib import Path
from bs4 import BeautifulSoup

from src.get_regatta_details import process_regatta
from src.models.briefing import EventPageMetadata, FleetEntriesResult, ResultsExtractionResult
from src.models.regatta import (
    EventDocument,
    RegattaExtractionResult,
    RegattaInput,
    classify_document,
)
from src.providers.base import RegattaProvider
from src.tools.discover import YACHTSCORING_BASE_URL
from src.tools.fleet import fetch_yachtscoring_fleet_entries
from src.tools.results import PROJECT_ROOT, extract_yachtscoring_results_from_html

_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


def parse_yachtscoring_overview_html(
    html: str, regatta_id: str, event_url: str
) -> EventPageMetadata:
    """Extract readable header text and official notice board highlights from YachtScoring HTML."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    headings = [
        h.get_text(" ", strip=True)
        for h in soup.find_all(["h1", "h2", "h3", "h4"])
        if h.get_text(" ", strip=True)
    ]

    # Collect compact body lines for dates/venue/notices
    body_lines = [
        line.strip()
        for line in soup.get_text("\n").splitlines()
        if line.strip()
    ]
    header_snippet = "\n".join(headings[:12]) if headings else "\n".join(body_lines[:20])

    notices: list[str] = []
    for line in body_lines:
        lower = line.lower()
        if any(kw in lower for kw in ("amendment", "notice", "postpon", "abandon", "change", "warning", "protest")):
            if 10 <= len(line) <= 240 and line not in notices:
                notices.append(line)
        if len(notices) >= 15:
            break

    return EventPageMetadata(
        provider="yachtscoring",
        regatta_id=regatta_id,
        event_url=event_url,
        page_title=page_title,
        raw_header_text=header_snippet[:3000],
        notices=notices,
        scraped_at=datetime.now().astimezone().isoformat(),
    )


def _load_cached_markdown_documents(regatta: RegattaInput, md_dir: Path) -> list[EventDocument]:
    """Build EventDocument entries from already-converted Markdown files in md_dir."""
    docs: list[EventDocument] = []
    if not md_dir.exists():
        return docs

    for md_file in sorted(md_dir.glob("*.md")):
        content = md_file.read_text(encoding="utf-8", errors="replace")
        title = md_file.stem.replace("_", " ")
        category = classify_document(title)
        source_url = ""

        fm_match = _FRONTMATTER_RE.match(content)
        if fm_match:
            for line in fm_match.group(1).splitlines():
                if ":" not in line:
                    continue
                key, raw_val = line.split(":", 1)
                val = raw_val.strip().strip('"').strip("'")
                if key.strip() == "document_title" and val:
                    title = val
                elif key.strip() == "category" and val in ("NOR", "SI", "AMENDMENT", "OTHER"):
                    category = val  # type: ignore[assignment]
                elif key.strip() == "source_url" and val:
                    source_url = val

        pdf_candidate = md_dir.parent / "pdf" / f"{md_file.stem}.pdf"
        docs.append(
            EventDocument(
                title=title,
                safe_stem=md_file.stem,
                category=category,
                source_url=source_url,
                pdf_path=pdf_candidate if pdf_candidate.exists() else None,
                md_path=md_file,
            )
        )
    return docs


def _find_cached_md_dir(regatta: RegattaInput, regatta_dir: Path) -> Path | None:
    """Locate cached md/ directory in regatta_dir or a sibling <regatta_id>_* folder."""
    primary_md = regatta_dir / "md"
    if primary_md.exists() and list(primary_md.glob("*.md")):
        return primary_md

    output_root = regatta_dir.parent
    if output_root.exists():
        for sibling in sorted(output_root.glob(f"{regatta.regatta_id}_*")):
            sibling_md = sibling / "md"
            if sibling_md.exists() and list(sibling_md.glob("*.md")):
                return sibling_md
    return None


def _has_overview_content(meta: EventPageMetadata) -> bool:
    """Return True if scraped overview metadata contains meaningful page content."""
    return bool(meta.page_title.strip() or meta.raw_header_text.strip() or meta.notices)


class YachtScoringProvider(RegattaProvider):
    """RegattaProvider implementation for YachtScoring (yachtscoring.com)."""

    provider_name = "yachtscoring"

    def event_url(self, regatta: RegattaInput) -> str:
        if regatta.url:
            return regatta.url
        return f"{YACHTSCORING_BASE_URL}/emenu.cfm?eID={regatta.regatta_id}"

    def fetch_event_overview(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> EventPageMetadata:
        url = self.event_url(regatta)
        cache_path = regatta_dir / "overview.json"
        cached_meta: EventPageMetadata | None = None
        if cache_path.exists():
            try:
                parsed = EventPageMetadata.model_validate(
                    json.loads(cache_path.read_text(encoding="utf-8"))
                )
                if _has_overview_content(parsed):
                    cached_meta = parsed
            except Exception:
                pass

        if not refresh and cached_meta is not None:
            return cached_meta

        try:
            from playwright.sync_api import sync_playwright

            candidate_urls = [url]
            if not regatta.url and "emenu.cfm" in url:
                candidate_urls.append(f"{YACHTSCORING_BASE_URL}/emenu/{regatta.regatta_id}")

            meta: EventPageMetadata | None = None
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                for cand_url in candidate_urls:
                    page.goto(cand_url, wait_until="domcontentloaded", timeout=25000)
                    try:
                        page.wait_for_selector("a[href*='.pdf'], a[href*='event_documents'], h1, h2", timeout=8000)
                    except Exception:
                        pass
                    html = page.content()
                    candidate_meta = parse_yachtscoring_overview_html(html, regatta.regatta_id, url)
                    meta = candidate_meta
                    if _has_overview_content(candidate_meta):
                        break
                browser.close()

            if meta is not None and _has_overview_content(meta):
                regatta_dir.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")
                return meta

            empty_warn = (
                f"Live YachtScoring overview scrape returned empty content ({url}); "
                + ("using cached overview.json." if cached_meta is not None else "no cached overview available.")
            )
            if cached_meta is not None:
                fallback = cached_meta.model_copy(deep=True)
                if empty_warn not in fallback.warnings:
                    fallback.warnings.append(empty_warn)
                return fallback
            return EventPageMetadata(
                provider=self.provider_name,
                regatta_id=regatta.regatta_id,
                event_url=url,
                scraped_at=datetime.now().astimezone().isoformat(),
                warnings=[empty_warn],
            )
        except Exception as exc:
            err_warn = f"Could not scrape live YachtScoring overview page ({url}): {exc}"
            if cached_meta is not None:
                fallback = cached_meta.model_copy(deep=True)
                fallback.warnings.append(f"{err_warn} Using cached overview.json.")
                return fallback
            return EventPageMetadata(
                provider=self.provider_name,
                regatta_id=regatta.regatta_id,
                event_url=url,
                scraped_at=datetime.now().astimezone().isoformat(),
                warnings=[err_warn],
            )

    def ensure_documents(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> RegattaExtractionResult:
        cached_md_dir = _find_cached_md_dir(regatta, regatta_dir)
        cached_docs = (
            _load_cached_markdown_documents(regatta, cached_md_dir)
            if cached_md_dir is not None
            else []
        )
        if not refresh and cached_docs:
            return RegattaExtractionResult(regatta=regatta, documents=cached_docs)

        live_result = process_regatta(regatta, regatta_dir.parent)
        if live_result.documents:
            return live_result

        if cached_docs:
            warnings = list(live_result.errors)
            warnings.append(
                f"Live YachtScoring document refresh returned 0 documents; "
                f"fell back to {len(cached_docs)} cached local document(s)."
            )
            return RegattaExtractionResult(
                regatta=regatta,
                documents=cached_docs,
                errors=warnings,
            )
        return live_result

    def ensure_results(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> ResultsExtractionResult:
        results_dir = regatta_dir / "results"
        fallback_dirs = [PROJECT_ROOT / "working" / "get-results" / "results_md"]
        return extract_yachtscoring_results_from_html(
            regatta_id=regatta.regatta_id,
            results_dir=results_dir,
            refresh=refresh,
            fallback_dirs=fallback_dirs,
        )

    def ensure_fleet_entries(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> FleetEntriesResult:
        return fetch_yachtscoring_fleet_entries(
            regatta_id=regatta.regatta_id,
            regatta_dir=regatta_dir,
            refresh=refresh,
        )
