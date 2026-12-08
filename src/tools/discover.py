import re
from pathlib import Path
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from src.models.regatta import EventDocument, classify_document, sanitize_filename

YACHTSCORING_BASE_URL = "https://www.yachtscoring.com"


def parse_event_documents_from_html(
    html: str,
    regatta_id: str,
    extra_html_pages: list[str] | None = None,
) -> list[EventDocument]:
    """Extract and deduplicate PDF EventDocument entries from rendered YachtScoring HTML pages."""
    pages = [html] + list(extra_html_pages or [])
    raw_docs: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    for page_html in pages:
        soup = BeautifulSoup(page_html, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"].strip()
            if not href:
                continue
            full_url = urljoin(YACHTSCORING_BASE_URL, href)
            is_event_doc = (
                re.search(rf"/event_documents/{re.escape(regatta_id)}/.*\.pdf", full_url, re.IGNORECASE)
                or full_url.lower().endswith(".pdf")
            )
            if not is_event_doc or full_url in seen_urls:
                continue

            seen_urls.add(full_url)
            title = anchor.get_text(" ", strip=True)
            if not title:
                title = Path(full_url).stem
            raw_docs.append((title, full_url))

    # Disambiguate duplicate titles/stems so files are never silently overwritten
    stem_counts: dict[str, int] = {}
    documents: list[EventDocument] = []
    for title, url in raw_docs:
        base_stem = sanitize_filename(title)
        count = stem_counts.get(base_stem, 0) + 1
        stem_counts[base_stem] = count
        safe_stem = base_stem if count == 1 else f"{base_stem}_{count}"

        documents.append(
            EventDocument(
                title=title,
                safe_stem=safe_stem,
                category=classify_document(title),
                source_url=url,
            )
        )
    return documents


def discover_event_documents(regatta_id: str) -> list[EventDocument]:
    """Render YachtScoring's event menu and Documents & Forms page in headless Chromium to extract all PDF links."""
    from playwright.sync_api import sync_playwright

    menu_url = f"{YACHTSCORING_BASE_URL}/emenu.cfm?eID={regatta_id}"
    spa_menu_url = f"{YACHTSCORING_BASE_URL}/emenu/{regatta_id}"
    docs_url = f"{YACHTSCORING_BASE_URL}/event_documents/{regatta_id}"
    extra_pages: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        page.goto(menu_url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_selector("a[href*='.pdf'], a[href*='event_documents']", timeout=12000)
        except Exception:
            pass
        menu_html = page.content()

        # Also check YachtScoring's newer /emenu/<id> SPA route if legacy emenu.cfm yielded no PDFs
        if not parse_event_documents_from_html(menu_html, regatta_id):
            try:
                page.goto(spa_menu_url, wait_until="domcontentloaded", timeout=25000)
                try:
                    page.wait_for_selector("a[href*='.pdf'], a[href*='event_documents']", timeout=10000)
                except Exception:
                    pass
                extra_pages.append(page.content())
            except Exception:
                pass

        # Also visit Documents & Forms page where SI Attachments, Course Charts, and Class Rules live
        try:
            page.goto(docs_url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.wait_for_selector("a[href*='.pdf'], a[href*='event_documents']", timeout=10000)
            except Exception:
                pass
            extra_pages.append(page.content())
        except Exception:
            pass

        browser.close()

    return parse_event_documents_from_html(menu_html, regatta_id, extra_html_pages=extra_pages)
