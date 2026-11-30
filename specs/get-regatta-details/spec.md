# Feature Spec: Get Regatta Details & Event Documents (`get-regatta-details`)

## 1. Goal
Read a list of regattas (`regatta_id` and `name`) from a CSV input file, scrape all posted event documents (Notice of Race, Sailing Instructions, amendments, course charts, and other event PDFs) from each regatta's YachtScoring page, download the raw PDFs, and convert them into structured Markdown files organized in a per-regatta folder hierarchy.

---

## 2. Data Inputs & Schemas

### 2.1 Input File (`CSV`)
A UTF-8 CSV file with a header row containing at least `regatta_id` and `name`:

```csv
regatta_id,name
50577,Annapolis NOOD Regatta
50568,AYC Fall Series
```

### 2.2 Pydantic Models (`src/models/regatta.py`)
- **`RegattaInput`**
  - `regatta_id: str` — YachtScoring Event ID (`eID`, digits only, stripped of whitespace)
  - `name: str` — Human-readable regatta name
  - `slug: str` — Sanitized folder name formatted as `<regatta_id>_<sanitized_name>` (e.g., `50577_Annapolis_NOOD_Regatta`)
- **`EventDocument`**
  - `title: str` — Document label shown on YachtScoring (e.g., `"Notice of Race"`, `"Sailing Instructions"`, `"SI Amendment 1"`)
  - `category: str` — Classified type (`"NOR"`, `"SI"`, `"AMENDMENT"`, or `"OTHER"`) based on title keywords
  - `source_url: str` — Direct PDF URL (e.g., `https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/<eID>/<uuid>.pdf`)
  - `pdf_path: Path` — Local path to downloaded PDF
  - `md_path: Path` — Local path to converted Markdown file
- **`RegattaExtractionResult`**
  - `regatta: RegattaInput`
  - `documents: list[EventDocument]`
  - `errors: list[str]`

---

## 3. Tool Contracts & Pipeline Steps

1. **`load_regattas_from_csv(csv_path: Path) -> list[RegattaInput]`**
   - Parses and validates each row from the input CSV using `RegattaInput`.
2. **`discover_event_documents(regatta_id: str) -> list[EventDocument]`**
   - Uses headless Chromium (`playwright`) to load the YachtScoring event page (`https://www.yachtscoring.com/emenu.cfm?eID=<regatta_id>`).
   - Waits for the React document list / links to render and extracts all PDF document links (`href` matching `/event_documents/<regatta_id>/.*\.pdf` or `.pdf` links within the Event Documents section) along with their display titles.
3. **`download_document(doc: EventDocument, pdf_dir: Path) -> Path`**
   - Downloads the PDF using `httpx` with an explicit `10s` timeout and saves it to `pdf_dir/<sanitized_title>.pdf`.
4. **`convert_pdf_to_markdown(pdf_path: Path, md_dir: Path, metadata: EventDocument) -> Path`**
   - Uses `pymupdf4llm` (`to_markdown`) to convert the PDF into GitHub-flavored Markdown, preserving headings and tables.
   - Prepends a YAML frontmatter block with `regatta_id`, `regatta_name`, `document_title`, `category`, and `source_url`.
   - Writes the resulting Markdown to `md_dir/<sanitized_title>.md`.

---

## 4. Output Format & Folder Structure

By default, output is written under an output root directory (default: `regattas/`), structured per regatta with `pdf/` and `md/` subdirectories and an `index.md` manifest:

```text
regattas/
└── 50577_Annapolis_NOOD_Regatta/
    ├── index.md
    ├── pdf/
    │   ├── Notice_of_Race.pdf
    │   ├── Sailing_Instructions.pdf
    │   └── SI_Amendment_1.pdf
    └── md/
        ├── Notice_of_Race.md
        ├── Sailing_Instructions.md
        └── SI_Amendment_1.md
```

### `index.md` Manifest
Each regatta folder includes an `index.md` summarizing the regatta metadata, extraction timestamp (ISO-8601 with local timezone offset), and links to all downloaded PDFs and converted Markdown files.

---

## 5. Edge Cases & Constraints
- **JavaScript Rendering Delay:** YachtScoring pages are client-rendered; Playwright must wait for document links or network idle before inspecting the DOM, with a clear fallback warning if no documents are posted for an `eID`.
- **Duplicate Document Titles:** If multiple links share the same display title on YachtScoring, append a numeric suffix (e.g., `Notice_of_Race_2.pdf`) so files are never silently overwritten.
- **Scanned / Image-Only PDFs:** If `pymupdf4llm` extracts empty or near-empty text (`< 20` characters) from a non-empty PDF, log a warning in `RegattaExtractionResult.errors` and note in the Markdown file that the source PDF appears to be a scanned image without embedded text.
- **Network / HTTP Failures:** Use a strict `10s` timeout on PDF downloads; if one document fails to download or convert, record the error and continue processing remaining documents and regattas.
- **Non-PDF Links:** Ignore non-PDF links on the event page unless they resolve to an `event_documents` PDF asset.

---

## 6. Acceptance Criteria
- [x] Running `python src/get_regatta_details.py --input regattas.csv --output-dir regattas` reads all regattas from `regattas.csv` and creates `<output_dir>/<regatta_id>_<sanitized_name>/pdf/` and `md/` directories.
- [x] For a valid YachtScoring event (e.g., `50577`), all posted event PDFs (including Notice of Race, Sailing Instructions, and any posted amendments/attachments) are downloaded to `pdf/` and converted to Markdown in `md/`.
- [x] Each generated `.md` file contains valid YAML frontmatter (`regatta_id`, `regatta_name`, `document_title`, `category`, `source_url`) followed by the extracted Markdown content.
- [x] Per-regatta `index.md` manifest is generated with ISO-8601 local-timezone timestamps and relative links to both PDF and Markdown files.
- [x] Unit tests verify CSV parsing, filename sanitization, duplicate title disambiguation, and PDF-to-Markdown conversion.
