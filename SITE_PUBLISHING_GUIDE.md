# Site Publishing Guide — Exporting & Deploying Static Briefing Sites

This guide explains how **Agent Sailing Coach** packages generated briefings into isolated static websites and publishes them to **Cloudflare Pages** (free HTTPS hosting) via `src/export_boat_site.py` and the `scripts/deploy_*.sh` wrappers.

For related setup steps, see [REGATTA_SETUP_GUIDE.md](REGATTA_SETUP_GUIDE.md) (regatta documents & results), [BOAT_SETUP_GUIDE.md](BOAT_SETUP_GUIDE.md) (boat profiles & hosting config), and [HOW_TO_RUN.md](HOW_TO_RUN.md) (generating & scheduling briefings).

---

## 1. How Publishing Works (End-to-End Pipeline)

Publishing is a three-stage pipeline with **no build server or Git CI required**—everything is rendered locally into self-contained static HTML/CSS/images and uploaded directly to Cloudflare Pages via Wrangler Direct Upload:

```text
1. Generate Briefings           2. Export Isolated Bundle          3. Deploy to Cloudflare Pages
─────────────────────           ─────────────────────────          ─────────────────────────────
src/morning_briefing.py   ───▶  src/export_boat_site.py      ───▶  npx wrangler pages deploy
  └─ regattas/<regatta>/          └─ dist/<target>/                  └─ https://<project>.pages.dev
       ├─ briefings/                   ├─ index.html (master hub)
       ├─ images/                      ├─ robots.txt (disallow all)
       └─ feedback/                    ├─ _headers (noindex/security)
                                       └─ <regatta_slug>/
                                            ├─ briefings/ (re-rendered HTML/MD/JSON)
                                            ├─ images/    (referenced PNGs only)
                                            └─ feedback/  (boat's own notes only)
```

1. **Generate briefings locally (`src/morning_briefing.py`):** Produces structured `.json` briefings, Markdown, HTML, course diagrams, modeled current snapshots, and (for boat-specific runs) Vakaros telemetry track maps under `regattas/<regatta_slug>/`.
2. **Export a clean, isolated static bundle (`src/export_boat_site.py`):**
   - Validates each target `.json` briefing with Pydantic (`RegattaBriefing.model_validate_json`).
   - Re-renders every briefing and its detail pages cleanly at the root of `<regatta_slug>/briefings/` inside `dist/<target>/` (removing any nested `<boat_slug>/` subpaths and cross-boat hub links).
   - Copies **only** the local images and feedback files explicitly referenced by those briefings.
   - Generates root `index.html` and per-regatta `briefings/index.html` navigation hubs (ordered descending: newest day's End-of-Day above Pre-Day, down to Pre-Regatta last).
   - Writes `robots.txt` and Cloudflare Pages `_headers` to block search-engine indexing.
3. **Upload to Cloudflare Pages (`--deploy` or `npx wrangler pages deploy`):** Publishes the `dist/<target>/` directory directly to the target Cloudflare Pages project and branch, updating its stable `https://<project-name>.pages.dev` HTTPS URL.

> **Note:** Both `dist/*` and `.wrangler/` are listed in `.gitignore`. Exported bundles are reproducible build outputs and are never committed to Git.

---

## 2. Two Types of Published Sites

`src/export_boat_site.py` supports two mutually exclusive site modes:

| Mode | Trigger | Source Briefings | Output Bundle Path | Privacy / Isolation |
| --- | --- | --- | --- | --- |
| **Per-Boat Site** *(default)* | `--boat-name "<Boat>"` (or omit to export all boats) | `regattas/*/briefings/<boat_slug>/*.json` (plus legacy root briefings tagged with that exact `boat_name_focus`) | `dist/<boat_slug>/` | Strictly isolated to one boat. Contains zero other boats' briefings, tuning guides, telemetry, or debrief notes. |
| **Shared / Generic Regatta Site** | `--shared` (optionally `--regatta-id <id>`) | Root `regattas/*/briefings/*.json` generated from `regattas.csv` rows with a blank `boat_name` | `dist/<project_name>/` | Never enters per-boat subfolders. Strictly excludes any briefing containing `boat_name_focus`, `competitor_feedback`, `boat_setup_briefing`, `plan_execution_review`, or `race_telemetry`. |

- **Including shared briefings in a boat site:** Pass `--include-shared` when exporting a boat to also include boat-agnostic root briefings (such as a shared `pre_regatta` overview) for regattas where that boat already has briefings, provided those root briefings contain no `competitor_feedback` or `boat_setup_briefing`.
- **Safe cross-page links:** If an `end_of_day` briefing references a morning Written Race Plan (`source_pre_day_file`) that is not present in the exported bundle, the renderer outputs plain text instead of a broken link.

---

## 3. Prerequisites & One-Time Cloudflare Setup

1. **Python environment & Node.js:**
   - Project virtual environment installed at `.venv/` (`pip install -r requirements.txt`).
   - Node.js / `npx` available on your `PATH` (used to invoke `npx wrangler`).
2. **Cloudflare account:** A free Cloudflare account with Cloudflare Pages enabled.
3. **One-time Wrangler authentication:**
   ```bash
   npx wrangler login
   ```
   This opens your browser once to authorize Wrangler via OAuth. Verify your login anytime with:
   ```bash
   npx wrangler whoami
   ```
4. **Creating a Cloudflare Pages project (first deploy of a new site):**
   - When deploying a brand-new `--project-name`, Wrangler will prompt you to create the project interactively, **or** you can pre-create it non-interactively with its production branch set explicitly:
     ```bash
     npx wrangler pages project create my-boat-briefings --production-branch main
     ```

### Production Branch vs. Preview Hash URLs

Every `wrangler pages deploy` run prints a unique immutable **preview deployment URL** (e.g., `https://f58f5e43.velvet-hammer-briefings.pages.dev`).

- When `--branch` matches the Cloudflare Pages project's configured **Production branch**, Cloudflare also updates the permanent crew URL: `https://<project-name>.pages.dev`.
- When `--branch` does **not** match the project's Production branch, Cloudflare publishes to a branch preview URL (`https://<branch>.<project-name>.pages.dev`) and leaves the main `https://<project-name>.pages.dev` URL unchanged.

Always make sure `hosting.branch` in `boats/<boat_slug>/config.json` (or `--branch` for shared sites) matches the Production branch configured for that project in the Cloudflare dashboard.

---

## 4. Configuring Hosting Targets

### A. Per-Boat Hosting (`boats/<boat_slug>/config.json`)

Each boat's `config.json` can define an optional `hosting` block (see `boats/_template/config.json` and `src/models/boat.py`):

```json
{
  "boat_name": "Velvet Hammer",
  "boat_class": "J/105",
  "hosting": {
    "provider": "cloudflare_pages",
    "project_name": "velvet-hammer-briefings",
    "branch": "dev",
    "production_url": "https://velvet-hammer-briefings.pages.dev"
  }
}
```

| Field | Default if Omitted | Purpose |
| --- | --- | --- |
| `provider` | `"cloudflare_pages"` | Hosting provider identifier. |
| `project_name` | `<boat-slug>-briefings` | Cloudflare Pages project name (`[a-z0-9-]`, max 58 chars). |
| `branch` | `"main"` | Branch passed to `npx wrangler pages deploy --branch`. |
| `production_url` | `https://<project_name>.pages.dev` | Stable HTTPS URL printed in the summary table and post-deploy output. |

#### Precedence Rules in `src/export_boat_site.py`

1. **`project_name`:** CLI `--project-name` → `hosting.project_name` in `boats/<slug>/config.json` → sanitized `<boat-slug>-<project-suffix>` (default suffix: `briefings`).
2. **`branch`:** CLI `--branch` → `hosting.branch` in `boats/<slug>/config.json` → `"main"`.
3. **`production_url`:** `hosting.production_url` (unless `--project-name` was overridden on the CLI) → `https://<effective_project_name>.pages.dev`.

### B. Setting Up Hosting & a Deploy Script for a New Boat

Use `src/manage_boats.py init` with the Cloudflare flags to populate `hosting` in `boats/<boat_slug>/config.json` and generate an executable `scripts/deploy_<boat_slug>.sh` in one command:

```bash
.venv/bin/python src/manage_boats.py init \
  --boat-name "My Boat" \
  --boat-class "J/105" \
  --cf-project my-boat-briefings \
  --cf-branch main \
  --create-deploy-script \
  --regatta-id 50577
```

You can also generate a deploy script for an already-configured boat when enrolling it in a regatta:

```bash
.venv/bin/python src/manage_boats.py enroll \
  --boat-name "My Boat" \
  --regatta-id 50577 \
  --create-deploy-script
```

---

## 5. Configured Sites & One-Command Deploy Scripts (`scripts/`)

The repository currently includes four ready-to-run deploy scripts under `scripts/`:

| Script | Site Mode | Target | Cloudflare Project | Branch | Stable Production URL |
| --- | --- | --- | --- | --- | --- |
| `./scripts/deploy_velvet_hammer.sh` | Per-boat | Velvet Hammer (`velvet_hammer`) | `velvet-hammer-briefings` | `dev` | `https://velvet-hammer-briefings.pages.dev` |
| `./scripts/deploy_dragonfly.sh` | Per-boat | Dragonfly (`dragonfly`) | `dragonfly-briefings` | `dev` | `https://dragonfly-briefings.pages.dev` |
| `./scripts/deploy_usa_258.sh` | Per-boat | USA 258 (`usa_258`) | `viper-demo-briefings` | `dev` | `https://viper-demo-briefings.pages.dev` |
| `./scripts/deploy_ayc_frostbite.sh` | Shared (`--shared`) | Regatta `50577` (boat-agnostic) | `ayc-frostbite-1` | `main` | `https://ayc-frostbite-1.pages.dev` |

All deploy scripts forward any extra CLI flags (`"$@"`) straight to `src/export_boat_site.py`. For example:

```bash
# Deploy Velvet Hammer filtered to a single regatta
./scripts/deploy_velvet_hammer.sh --regatta-id 50577

# Deploy Dragonfly and also include shared boat-agnostic briefings (e.g. pre_regatta)
./scripts/deploy_dragonfly.sh --include-shared
```

---

## 6. Step-by-Step Publishing Workflows

All commands assume your working directory is the repository root (`/home/reidm/ag/agent-sailing-coach`).

### A. Routine Update for an Existing Boat Site

```bash
# 1. Generate or refresh the briefing(s)
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --boat-name "Velvet Hammer" \
  --phase pre_day \
  --day 5 \
  --refresh

# 2. Export the isolated bundle to dist/velvet_hammer/ and deploy to Cloudflare Pages
./scripts/deploy_velvet_hammer.sh
```

### B. Export Locally & Preview Before Deploying

Run `src/export_boat_site.py` **without** `--deploy` to build the bundle, inspect the summary table (briefing count, file count, bundle size, and any missing-asset warnings), and preview in your browser:

```bash
# Build local bundle only -> dist/velvet_hammer/
.venv/bin/python src/export_boat_site.py --boat-name "Velvet Hammer"

# Option 1: Open directly in a browser
xdg-open dist/velvet_hammer/index.html

# Option 2: Serve over localhost to test exact relative URLs
python3 -m http.server --directory dist/velvet_hammer 8080
```

When the preview looks right, deploy either via the script (`./scripts/deploy_velvet_hammer.sh`), by re-running with `--deploy`, or by running the exact `npx wrangler pages deploy ...` command printed in the summary table.

### C. Export & Deploy All Boats at Once

Omit `--boat-name` to discover every boat that has generated briefings under `regattas/` and export (or export + deploy) all of them in one pass:

```bash
# Export every boat to dist/<boat_slug>/ (no deploy)
.venv/bin/python src/export_boat_site.py

# Export and deploy every boat to its configured Cloudflare Pages project
.venv/bin/python src/export_boat_site.py --deploy
```

### D. Publishing a Shared (Boat-Agnostic) Regatta Site

1. Ensure `regattas.csv` has a row for the regatta with **`boat_name` left blank** and generate its generic briefings (written to root `regattas/<regatta_slug>/briefings/`):
   ```bash
   .venv/bin/python src/morning_briefing.py \
     --input regattas.csv \
     --regatta-id 50577 \
     --phase pre_day \
     --day 5 \
     --refresh
   ```
2. Export and deploy with `--shared`:
   ```bash
   .venv/bin/python src/export_boat_site.py \
     --shared \
     --regatta-id "50577" \
     --project-name "ayc-frostbite-1" \
     --branch "main" \
     --site-title "AYC Frostbite Series 1 — Regatta Briefings" \
     --deploy
   ```
   *(Or run `./scripts/deploy_ayc_frostbite.sh` for AYC Frostbite Series 1, or copy that script to create a reusable wrapper for another regatta.)*

### E. Publishing a Brand-New Boat Site from Scratch

```bash
# 1. Create boat config, Cloudflare hosting settings, deploy script, and enroll in regatta
.venv/bin/python src/manage_boats.py init \
  --boat-name "New Boat" \
  --boat-class "J/105" \
  --cf-project new-boat-briefings \
  --cf-branch main \
  --create-deploy-script \
  --regatta-id 50577

# 2. Generate at least one briefing for the boat
.venv/bin/python src/morning_briefing.py \
  --input regattas.csv \
  --regatta-id 50577 \
  --boat-name "New Boat" \
  --phase pre_regatta

# 3. Create the Cloudflare Pages project once (skip if you prefer Wrangler's interactive prompt)
npx wrangler pages project create new-boat-briefings --production-branch main

# 4. Export & deploy
./scripts/deploy_new_boat.sh
```

---

## 7. CLI Reference (`src/export_boat_site.py`)

| Flag | Default | Description |
| --- | --- | --- |
| `--regattas-dir` | `regattas` | Source regattas directory containing generated briefings. |
| `--boats-dir` | `boats` | Directory containing per-boat `config.json` files with optional `hosting` targets. |
| `--output-dir` | `dist` | Output root where bundles are written to `<output-dir>/<boat_slug>/` (or `<output-dir>/<project_name>/` for `--shared`). Existing bundle directory is cleaned on each export. |
| `--boat-name` | *(all boats)* | Export only a single boat (e.g., `"Dragonfly"` or `"Velvet Hammer"`). Omit to export all discovered boats. |
| `--regatta-id` | *(all regattas)* | Filter exported briefings to a single `regatta_id` (e.g., `"50577"`). |
| `--shared` | `false` | Export a standalone boat-agnostic regatta site containing only generic root briefings. Cannot be combined with `--boat-name`. |
| `--site-title` | *(auto)* | Custom master hub title when exporting a `--shared` site. |
| `--include-shared` | `false` | For per-boat exports, also include boat-agnostic root briefings (e.g., `pre_regatta`) that contain no private feedback or boat setup. |
| `--project-name` | *(from config or slug)* | Explicit Cloudflare Pages project name. Only valid when exporting a single boat (`--boat-name`) or `--shared`. |
| `--branch` | *(from config or `main`)* | Override the branch passed to `npx wrangler pages deploy --branch`. |
| `--project-suffix` | `briefings` | Suffix appended to `<boat-slug>` when deriving a default project name (e.g., `dragonfly` → `dragonfly-briefings`). |
| `--deploy` | `false` | Immediately run `npx wrangler pages deploy` for each exported bundle after export finishes. |

---

## 8. Exported Bundle Layout & Asset Rules

A typical per-boat exported bundle under `dist/<boat_slug>/` looks like this:

```text
dist/velvet_hammer/
├── index.html                                          # Master hub (title: "<Boat> — Sailing Briefings")
├── robots.txt                                          # Disallow: / (blocks search crawlers)
├── _headers                                            # Cloudflare Pages HTTP security & noindex headers
└── 50577_20262027_AYC_Frostbite_Series_1/
    ├── briefings/
    │   ├── index.html                                  # Regatta hub (descending: newest EOD -> pre_day -> pre_regatta)
    │   ├── courses_marks_diagrams.html                 # Shared course marks & diagrams page (when pre_day exists)
    │   ├── quick_tune_reference.html                   # All-band Quick-Tune & Base Rig Setup (boat sites only)
    │   ├── pre_regatta.{html,md,json}
    │   ├── day_05_2026-12-13_pre_day.{html,md,json}
    │   ├── day_05_2026-12-13_pre_day_forecast_timeline.html
    │   ├── day_05_2026-12-13_pre_day_tides_currents.html
    │   ├── day_05_2026-12-13_pre_day_tuning_patterns.html
    │   ├── day_05_2026-12-13_pre_day_race_plan.html
    │   ├── day_05_2026-12-13_end_of_day.{html,md,json}
    │   └── day_05_2026-12-13_end_of_day_telemetry.html # Vakaros telemetry analysis page (when present)
    ├── images/
    │   ├── SI_Attachment_B_-_Course_Diagrams_page_1.png # Only course diagrams referenced by exported briefings
    │   ├── currents_2026-12-13_<hash>_1200.png          # Only modeled current PNGs referenced by exported briefings
    │   └── velvet_hammer/                               # Only this boat's referenced telemetry GPS track PNGs
    │       └── track_day_04_race_01.png
    └── feedback/                                        # Only feedback files referenced by this boat's briefings
        └── velvet_hammer/
            └── day4-notes.md
```

### What Is Included vs. Excluded

| Included in Bundle | Strictly Excluded from Bundle |
| --- | --- |
| Re-rendered briefing `.html`, `.md`, and `.json` files + detail pages | Other boats' briefings, tuning guides, race plans, feedback, or telemetry |
| Referenced course diagram PNGs (`course_info.diagram_images`) | Unreferenced images under `regattas/<slug>/images/` |
| Referenced modeled current snapshot PNGs (`modeled_currents.snapshot_images`) | Raw OpenWeatherMap/NOAA caches (`weather/`, `.owm_*`, `.geocode_cache.json`) |
| Referenced Vakaros GPS track PNGs belonging strictly to `boat_slug` | Raw Vakaros CSV logs (`telemetry/*.csv`) |
| Feedback `.md`/`.txt` files explicitly referenced by this boat's briefings | Source PDFs, converted Markdown docs, drop folders (`input/`, `pdf/`, `md/`, `results/`) |
| Root `index.html`, per-regatta `briefings/index.html`, `robots.txt`, `_headers` | `boats/`, `.env`, `regattas.csv`, or any path outside the regatta root (path-traversal guarded) |

---

## 9. Privacy, Security & Automated Verification

Every exported bundle automatically ships with two crawler/security controls at the site root:

- **`robots.txt`:**
  ```text
  User-agent: *
  Disallow: /
  ```
- **`_headers` (applied automatically by Cloudflare Pages):**
  ```text
  /*
    X-Robots-Tag: noindex, nofollow
    X-Content-Type-Options: nosniff
    Referrer-Policy: no-referrer
  ```

> **Note on access control:** Sites are unlisted (`noindex`/`nofollow`) and isolated per boat, but Cloudflare Pages URLs are accessible to anyone who has the link unless you also enable **Cloudflare Access** (Zero Trust) on the Pages project in the Cloudflare dashboard.

### Verifying Export Behavior Offline

Run the export test suite (covers cross-boat isolation, shared-site filtering, zero broken local links, hub ordering, project-name sanitization, and Wrangler command construction):

```bash
.venv/bin/pytest tests/test_export_boat_site.py -v
```

---

## 10. Troubleshooting

- **`npx wrangler` authentication error or expired session:**
  Run `npx wrangler login` and retry the deploy script.
- **Deploy succeeded, but `https://<project-name>.pages.dev` still shows old content:**
  Check the branch printed in the deploy command (`--branch <name>`) against the project's **Production branch** in the Cloudflare Pages dashboard (Settings → Builds & deployments). Update `hosting.branch` in `boats/<boat_slug>/config.json` (or pass `--branch`) to match.
- **`No briefings found for boat '...' in regattas`:**
  No `.json` briefings exist yet under `regattas/*/briefings/<boat_slug>/` (or tagged with that `boat_name_focus`). Run `src/morning_briefing.py --boat-name "<Boat>" ...` first.
- **`No generic (boat-agnostic) briefings found` (with `--shared`):**
  Shared exports only read root `regattas/*/briefings/*.json` generated from a `regattas.csv` row with a blank `boat_name`. Add a blank-`boat_name` row to `regattas.csv` and generate briefings for it first.
- **Yellow warning: `N referenced source asset(s) not found on disk`:**
  A briefing `.json` points to an image (course diagram, modeled current map, or telemetry track map) or feedback file that is missing under `regattas/<slug>/`. Re-run `src/manage_manual_regatta.py sync --regatta-id <id>` (for course diagrams) or regenerate the affected briefing with `src/morning_briefing.py`, then re-export.
- **`--shared cannot be combined with --boat-name` / `--project-name` with multiple boats:**
  Use `--shared` without `--boat-name` for generic sites, and pass `--boat-name "<Boat>"` whenever specifying `--project-name` for a per-boat export.
