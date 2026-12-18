from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import json
import pymupdf
import pytest

from src.agent.briefing_agent import MorningBriefingAgent
from src.briefing.scheduler import BriefingRequest
from src.get_regatta_details import process_regatta
from src.manage_manual_regatta import main as manual_cli_main
from src.models.briefing import (
    DivisionStandingSummary,
    LogisticsChecklist,
    RaceDaySchedule,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    VenueLocation,
)
from src.models.regatta import RegattaInput, load_regattas_from_csv
from src.providers.manual import (
    DocumentOverride,
    ManualProvider,
    ManualRegattaConfig,
    save_manual_config,
)
from src.providers.registry import get_provider, list_supported_providers
from src.tools.documents import extract_course_diagram_images
from src.tools.fleet import filter_fleet_entries_for_briefing
from src.tools.results import filter_results_for_briefing, normalize_race_column_header


def _create_text_pdf(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(str(path))
    doc.close()
    return path


def _create_results_table_pdf(path: Path, rows: list[list[str]]) -> Path:
    """Draw a real ruled grid table in a PDF so PyMuPDF page.find_tables() extracts it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    x0, y0 = 40, 60
    col_w = 85
    row_h = 24
    ncols = len(rows[0])
    nrows = len(rows)

    shape = page.new_shape()
    for r in range(nrows + 1):
        y = y0 + r * row_h
        shape.draw_line((x0, y), (x0 + ncols * col_w, y))
    for c in range(ncols + 1):
        x = x0 + c * col_w
        shape.draw_line((x, y0), (x, y0 + nrows * row_h))
    shape.finish(color=(0, 0, 0), width=0.8)
    shape.commit()

    for r_idx, row in enumerate(rows):
        for c_idx, cell in enumerate(row):
            page.insert_text((x0 + c_idx * col_w + 5, y0 + r_idx * row_h + 16), cell, fontsize=10)

    doc.save(str(path))
    doc.close()
    return path


def test_registry_and_csv_non_numeric_id_for_manual(tmp_path: Path):
    supported = list_supported_providers()
    assert "manual" in supported
    assert "local" in supported

    p_manual = get_provider("manual")
    p_local = get_provider("local")
    assert isinstance(p_manual, ManualProvider)
    assert isinstance(p_local, ManualProvider)
    assert p_manual.provider_name == "manual"

    csv_file = tmp_path / "regattas.csv"
    csv_file.write_text(
        "regatta_id,name,provider,url,boat_class,boat_name\n"
        "2026-club-spring,2026 Club Spring Series,manual,https://myclub.org/spring,J/105,Velvet Hammer\n"
        "club-fall-26,Club Fall Local,local,,J/105,Dragonfly\n",
        encoding="utf-8",
    )
    regattas = load_regattas_from_csv(csv_file)
    assert len(regattas) == 2
    assert regattas[0].regatta_id == "2026-club-spring"
    assert regattas[0].provider == "manual"
    assert regattas[0].slug == "2026-club-spring_2026_Club_Spring_Series"
    assert regattas[1].provider == "local"


def test_manual_documents_ingestion_diagrams_overrides_and_change_detection(tmp_path: Path):
    regatta = RegattaInput(
        regatta_id="2026-spring",
        name="2026 Club Spring Series",
        provider="manual",
        url="https://myclub.org/spring",
        boat_class="J/105",
    )
    regatta_dir = tmp_path / regatta.slug
    docs_dir = regatta_dir / "input" / "documents"
    docs_dir.mkdir(parents=True)

    # Create PDF NOR, PDF Course Diagram, MD amendment, TXT notice, HTML SI, and ignored files
    _create_text_pdf(
        docs_dir / "Notice_of_Race.pdf",
        "NOTICE OF RACE\n1. RULES\nGoverned by the Racing Rules of Sailing.\nVenue: Annapolis Yacht Club (38° 58.42' N, 076° 28.87' W).",
    )
    _create_text_pdf(
        docs_dir / "SI_Attachment_B_Course_Diagrams.pdf",
        "COURSE DIAGRAMS\nCourse W4: Start - Mark 1 - Mark 2 - Finish.",
    )
    (docs_dir / "SI_Amendment_1.md").write_text(
        "# SI Amendment 1\nFirst warning signal moved to 1130 on Day 2.\n",
        encoding="utf-8",
    )
    (docs_dir / "RC_Notice_01.txt").write_text(
        "VHF Channel 72 will be used for courtesy broadcasts.\n",
        encoding="utf-8",
    )
    (docs_dir / "Club_Rules_2026.html").write_text(
        "<html><body><h1>Sailing Instructions</h1><p>Check-in required prior to first warning.</p></body></html>",
        encoding="utf-8",
    )
    # Ignored helper/hidden files
    (docs_dir / "_README.md").write_text("Ignored readme", encoding="utf-8")
    (docs_dir / ".DS_Store").write_bytes(b"\x00\x01")

    save_manual_config(
        ManualRegattaConfig(
            venue_name="Annapolis Yacht Club",
            notices=["Check-in on VHF 72 before 11:30"],
            document_overrides={
                "Club_Rules_2026.html": DocumentOverride(title="Sailing Instructions", category="SI"),
            },
        ),
        regatta_dir,
    )

    provider = ManualProvider()
    res = provider.ensure_documents(regatta, regatta_dir, refresh=False)

    assert len(res.documents) == 5
    by_title = {d.title: d for d in res.documents}
    assert by_title["Notice of Race"].category == "NOR"
    assert by_title["Sailing Instructions"].category == "SI"
    assert by_title["SI Amendment 1"].category == "AMENDMENT"
    assert by_title["Notice of Race"].pdf_path == regatta_dir / "pdf" / "Notice_of_Race.pdf"
    assert by_title["Notice of Race"].pdf_path.exists()
    assert by_title["Notice of Race"].md_path.exists()

    # Check YAML frontmatter and provider-agnostic manifest
    nor_md = by_title["Notice of Race"].md_path.read_text(encoding="utf-8")
    assert 'regatta_id: "2026-spring"' in nor_md
    assert 'category: "NOR"' in nor_md

    manifest = (regatta_dir / "index.md").read_text(encoding="utf-8")
    assert "Provider:** `manual`" in manifest
    assert "YachtScoring Page" not in manifest
    assert "Notice of Race" in manifest

    # Course diagram PNG rendering works identically to YachtScoring
    diagrams = extract_course_diagram_images(res.documents, regatta_dir / "images")
    assert len(diagrams) == 1
    assert (regatta_dir / "images" / "SI_Attachment_B_Course_Diagrams_page_1.png").exists()

    # Overview synthesis works with zero network calls
    overview = provider.fetch_event_overview(regatta, regatta_dir)
    assert overview.provider == "manual"
    assert overview.event_url == "https://myclub.org/spring"
    assert "Annapolis Yacht Club" in overview.raw_header_text
    assert "Check-in on VHF 72 before 11:30" in overview.notices
    assert (regatta_dir / "overview.json").exists()

    # Incremental update: modify amendment and add a new doc, remove RC_Notice_01.txt
    (docs_dir / "SI_Amendment_1.md").write_text(
        "# SI Amendment 1 (Updated)\nFirst warning signal moved to 1100 on Day 2.\n",
        encoding="utf-8",
    )
    (docs_dir / "NOR_Amendment_2.txt").write_text("Throwout after 4 races.\n", encoding="utf-8")
    (docs_dir / "RC_Notice_01.txt").unlink()

    res2 = provider.ensure_documents(regatta, regatta_dir, refresh=False)
    titles2 = {d.title for d in res2.documents}
    assert "NOR Amendment 2" in titles2
    assert "RC Notice 01" not in titles2
    assert not (regatta_dir / "md" / "RC_Notice_01.md").exists()
    assert "1100 on Day 2" in (regatta_dir / "md" / "SI_Amendment_1.md").read_text(encoding="utf-8")


def test_manual_external_configured_folders_and_pdf_fallback(tmp_path: Path):
    regatta = RegattaInput(
        regatta_id="ext-regatta",
        name="External Folders Regatta",
        provider="manual",
        boat_class="J/105",
    )
    regatta_dir = tmp_path / "regattas" / regatta.slug
    ext_docs = tmp_path / "downloads" / "my_docs"
    ext_results = tmp_path / "downloads" / "my_results"
    ext_docs.mkdir(parents=True)
    ext_results.mkdir(parents=True)

    _create_text_pdf(ext_docs / "NOR_2026.pdf", "Notice of Race for External Folders Regatta. First warning 12:00.")
    (ext_results / "J105_standings.csv").write_text(
        "Pos,Sail Number,Boat Name,Skipper,R1,R2,R3,Total\n"
        "1,USA 303,Velvet Hammer,Brian Robinson,1,2,1,4\n"
        "2,USA 343,Dragonfly,Jamie Gregory,2,1,3,6\n",
        encoding="utf-8",
    )

    save_manual_config(
        ManualRegattaConfig(
            documents_dir=str(ext_docs),
            results_dir=str(ext_results),
        ),
        regatta_dir,
    )

    provider = ManualProvider()
    doc_res = provider.ensure_documents(regatta, regatta_dir)
    assert len(doc_res.documents) == 1
    assert doc_res.documents[0].category == "NOR"

    res = provider.ensure_results(regatta, regatta_dir)
    assert len(res.divisions) == 1
    div = res.divisions[0]
    assert div.races_completed == 3
    assert "R 1" in div.headers and "R 3" in div.headers

    # Test fallback when no input/documents/ exists and PDFs are dropped straight into regatta_dir/pdf/
    regatta2 = RegattaInput(regatta_id="direct-pdf", name="Direct PDF Event", provider="manual")
    dir2 = tmp_path / "regattas" / regatta2.slug
    _create_text_pdf(dir2 / "pdf" / "Sailing_Instructions.pdf", "Sailing Instructions direct in pdf folder.")
    doc_res2 = provider.ensure_documents(regatta2, dir2)
    assert len(doc_res2.documents) == 1
    assert doc_res2.documents[0].category == "SI"
    assert (dir2 / "md" / "Sailing_Instructions.md").exists()


def test_manual_results_all_formats_and_day_slicing(tmp_path: Path):
    assert normalize_race_column_header("R1") == "R 1"
    assert normalize_race_column_header("Race 2") == "R 2"
    assert normalize_race_column_header("R-10") == "R 10"
    assert normalize_race_column_header("Total") == "Total"

    regatta = RegattaInput(
        regatta_id="multi-fmt",
        name="Multi Format Results Test",
        provider="manual",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    regatta_dir = tmp_path / regatta.slug
    in_results = regatta_dir / "input" / "results"
    in_results.mkdir(parents=True)
    provider = ManualProvider()

    # 1. Multi-division CSV
    (in_results / "spring_standings.csv").write_text(
        "Division,Pos,Sail Number,Boat Name,Owner/Skipper,Race 1,Race 2,Race 3,Race 4,Total\n"
        "J/105,1,USA 303,Velvet Hammer,Brian Robinson,1,2,1,2,6\n"
        "J/105,2,USA 343,Dragonfly,Jamie Gregory,2,1,3,1,7\n"
        "J/70,1,USA 111,Zephyr,Alex Smith,1,1,2,1,5\n",
        encoding="utf-8",
    )

    res = provider.ensure_results(regatta, regatta_dir)
    assert len(res.divisions) == 2
    # Verify class filtering and day-slicing parity (max_races=2 strips R 3, R 4 and Total)
    filtered = filter_results_for_briefing(
        res, division_filter="J/105", boat_name="Velvet Hammer", max_races=2, through_day=1
    )
    assert filtered["divisions_returned"] == 1
    j105 = filtered["divisions"][0]
    assert j105["races_completed"] == 2
    assert "R 1" in j105["headers"] and "R 2" in j105["headers"]
    assert "R 3" not in j105["headers"] and "Total" not in j105["headers"]
    assert len(j105["highlighted_boat_rows"]) == 1

    # 2. YachtScoring-style saved HTML multi-division table
    (in_results / "spring_standings.csv").unlink()
    (in_results / "saved_ys.html").write_text(
        """
        <html><body><table>
          <tr><th></th><th>Sail Number</th><th>Boat Name</th><th>Total</th><th>R 1</th><th>R 2</th></tr>
          <tr><td colspan="6">J/105</td></tr>
          <tr><td>1.</td><td>USA 303</td><td>Velvet Hammer</td><td>3.0</td><td>1.0</td><td>2.0</td></tr>
          <tr><td colspan="6">ORC 1</td></tr>
          <tr><td>1.</td><td>USA 99</td><td>Valkyrie</td><td>2.0</td><td>1.0</td><td>1.0</td></tr>
        </table></body></html>
        """,
        encoding="utf-8",
    )
    res_html = provider.ensure_results(regatta, regatta_dir)
    div_names = {d.division for d in res_html.divisions}
    assert div_names == {"J/105", "ORC 1"}

    # 3. Sailwave-style HTML with heading + table
    (in_results / "saved_ys.html").unlink()
    (in_results / "sailwave.html").write_text(
        """
        <html><body>
          <h3>J/105 Fleet</h3>
          <table>
            <tr><th>Rank</th><th>SailNo</th><th>Boat</th><th>R1</th><th>R2</th><th>Nett</th></tr>
            <tr><td>1st</td><td>USA 303</td><td>Velvet Hammer</td><td>2.0</td><td>1.0</td><td>3.0</td></tr>
          </table>
        </body></html>
        """,
        encoding="utf-8",
    )
    res_sw = provider.ensure_results(regatta, regatta_dir)
    assert len(res_sw.divisions) == 1
    assert res_sw.divisions[0].division == "J/105 Fleet"
    assert res_sw.divisions[0].races_completed == 2

    # 4. PDF ruled results table
    (in_results / "sailwave.html").unlink()
    _create_results_table_pdf(
        in_results / "J105.pdf",
        [
            ["Pos", "Sail", "Boat Name", "R1", "R2", "Total"],
            ["1", "USA 303", "Velvet Hammer", "1", "1", "2"],
            ["2", "USA 343", "Dragonfly", "2", "2", "4"],
        ],
    )
    res_pdf = provider.ensure_results(regatta, regatta_dir)
    assert len(res_pdf.divisions) == 1
    assert res_pdf.divisions[0].boats_count == 2
    assert res_pdf.divisions[0].races_completed == 2


def test_manual_fleet_entries_csv_and_empty_graceful(tmp_path: Path):
    regatta = RegattaInput(
        regatta_id="fleet-test",
        name="Fleet Test Regatta",
        provider="manual",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    regatta_dir = tmp_path / regatta.slug
    provider = ManualProvider()

    # Empty folder degrades gracefully with no scraping
    empty_fleet = provider.ensure_fleet_entries(regatta, regatta_dir)
    assert empty_fleet.provider == "manual"
    assert empty_fleet.divisions == []
    assert empty_fleet.warnings

    # Drop a CSV scratch sheet into input/fleet/
    fleet_dir = regatta_dir / "input" / "fleet"
    fleet_dir.mkdir(parents=True)
    (fleet_dir / "entries.csv").write_text(
        "Division,Sail Number,Boat Name,Owner/Skipper,Yacht Club\n"
        "J/105,USA 303,Velvet Hammer,Brian Robinson,AYC\n"
        "J/105,USA 343,Dragonfly,Jamie Gregory,AYC\n"
        "PHRF,USA 55,Impulse,Jane Doe,EYC\n",
        encoding="utf-8",
    )
    fleet = provider.ensure_fleet_entries(regatta, regatta_dir)
    assert len(fleet.divisions) == 2
    assert (regatta_dir / "fleet_entries.json").exists()

    filtered = filter_fleet_entries_for_briefing(fleet, division_filter="J/105", boat_name="Velvet Hammer")
    assert filtered["total_regatta_boats"] == 3
    assert len(filtered["divisions"]) == 1
    assert filtered["divisions"][0]["boats_count"] == 2
    assert len(filtered["highlighted_boat_entries"]) == 1

    # RegattaNetwork-style nested HTML registration list (Skipper / Bow/Sail# / Class / Hometown / Yacht Club)
    rn_regatta = RegattaInput(
        regatta_id="2027-viper-winter-series-1",
        name="2027 Viper Winter Series 1",
        provider="manual",
        boat_class="Viper",
    )
    rn_dir = tmp_path / rn_regatta.slug
    rn_fleet_dir = rn_dir / "input" / "fleet"
    rn_fleet_dir.mkdir(parents=True)
    (rn_fleet_dir / "Registration List.html").write_text(
        """<html><body>
        <table id="mainTable"><tr><td>
          <table><tr><td>
            <table>
              <tr>
                <td>&nbsp;</td>
                <td><a href="#">Skipper</a></td>
                <td><a href="#">Bow/Sail#</a></td>
                <td><a href="#">Class</a></td>
                <td>Hometown</td>
                <td><a href="#">Yacht Club</a></td>
              </tr>
              <tr>
                <td>1.</td><td> Travis Yates </td><td> -  244 </td><td> Viper </td>
                <td> Sarasota, Florida </td><td> Sarasota Sailing Squadron </td>
              </tr>
              <tr>
                <td>2.</td><td> Henry Amthor </td><td> -  USA 227 </td><td> Viper </td>
                <td> Hampton, VA </td><td> Hampton YC </td>
              </tr>
            </table>
          </td></tr></table>
        </td></tr></table>
        </body></html>""",
        encoding="utf-8",
    )
    rn_fleet = provider.ensure_fleet_entries(rn_regatta, rn_dir)
    assert len(rn_fleet.divisions) == 1
    assert rn_fleet.divisions[0].division == "Viper"
    assert rn_fleet.divisions[0].boats_count == 2
    assert rn_fleet.divisions[0].entries[0].owner_skipper == "Travis Yates"
    assert rn_fleet.divisions[0].entries[0].sail_number == "244"
    assert rn_fleet.divisions[0].entries[0].home_port == "Sarasota, Florida"
    assert rn_fleet.divisions[0].entries[0].yacht_club == "Sarasota Sailing Squadron"
    assert rn_fleet.divisions[0].entries[1].sail_number == "USA 227"

    rn_filtered = filter_fleet_entries_for_briefing(rn_fleet, division_filter="Viper 640")
    assert rn_filtered["total_regatta_boats"] == 2
    assert len(rn_filtered["divisions"]) == 1


def test_manual_fleet_csv_boat_class_header_mixed_spellings_and_boat_type_only(tmp_path: Path):
    provider = ManualProvider()

    # 1. CSV with "Boat Class" header and inconsistent J/105 spellings merges into one J/105 division
    reg1 = RegattaInput(
        regatta_id="csv-boat-class",
        name="CSV Boat Class Regatta",
        provider="manual",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    dir1 = tmp_path / reg1.slug
    (dir1 / "input" / "fleet").mkdir(parents=True)
    (dir1 / "input" / "fleet" / "entries.csv").write_text(
        "Boat Class,Sail Number,Boat Name,Owner/Skipper,Yacht Club\n"
        "J105,USA 67,MAYHEM,Doug Stryker,AYC\n"
        "J 105,USA 629,Kestrel,Chuck McCarthy,HHC\n"
        "J/105,USA 303,Velvet Hammer,Kristen & Brian Robinson,AYC\n"
        "J/44,USA 44007,Beagle,Willets Meyer,NYYC\n",
        encoding="utf-8",
    )
    fleet1 = provider.ensure_fleet_entries(reg1, dir1)
    assert len(fleet1.divisions) == 2
    j105_div = next(d for d in fleet1.divisions if d.division == "J/105")
    assert j105_div.boats_count == 3
    assert [e.boat_name for e in j105_div.entries] == ["MAYHEM", "Kestrel", "Velvet Hammer"]

    f1 = filter_fleet_entries_for_briefing(fleet1, division_filter="J/105", boat_name="Velvet Hammer")
    assert len(f1["divisions"]) == 1
    assert f1["divisions"][0]["division"] == "J/105"
    assert f1["divisions"][0]["boats_count"] == 3
    assert len(f1["highlighted_boat_entries"]) == 1

    # 2. Multi-class CSV with NO Class/Division column, only Boat Type: must not lump non-J/105s into J/105
    reg2 = RegattaInput(
        regatta_id="csv-boat-type-only",
        name="CSV Boat Type Only Regatta",
        provider="manual",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    dir2 = tmp_path / reg2.slug
    (dir2 / "input" / "fleet").mkdir(parents=True)
    (dir2 / "input" / "fleet" / "entries.csv").write_text(
        "Sail Number,Boat Name,Owner/Skipper,Boat Type\n"
        "USA 67,MAYHEM,Doug Stryker,J105\n"
        "USA 303,Velvet Hammer,Kristen & Brian Robinson,J/105\n"
        "USA 44007,Beagle,Willets Meyer,J/44\n"
        "USA 266,Vento Solare,Bill Kneller,J/109\n",
        encoding="utf-8",
    )
    fleet2 = provider.ensure_fleet_entries(reg2, dir2)
    assert len(fleet2.divisions) == 1
    assert fleet2.divisions[0].division == "All Entries"
    assert fleet2.divisions[0].boats_count == 4

    f2 = filter_fleet_entries_for_briefing(fleet2, division_filter="J/105", boat_name="Velvet Hammer")
    assert f2["warnings"] == []
    assert len(f2["divisions"]) == 1
    assert f2["divisions"][0]["division"] == "All Entries — J/105"
    assert f2["divisions"][0]["boats_count"] == 2
    assert [e["boat_name"] for e in f2["divisions"][0]["entries"]] == ["MAYHEM", "Velvet Hammer"]
    assert len(f2["highlighted_boat_entries"]) == 1


def test_notice_board_url_never_renders_manual_pseudo_uri():
    from src.models.briefing import LogisticsChecklist, RegattaBriefing, RegattaSummary, VenueLocation
    from src.render.briefing_renderer import (
        render_briefing_html,
        render_briefing_markdown,
        safe_notice_board_url,
    )

    def _make_briefing(event_url: str, nb_url: str) -> RegattaBriefing:
        return RegattaBriefing(
            regatta_id="2027-viper-winter-series-1",
            regatta_name="2027 Viper Winter Series 1",
            provider="manual",
            event_url=event_url,
            phase="pre_regatta",
            generated_at="2026-12-08T16:40:00-05:00",
            headline="Pre-Regatta Briefing",
            executive_summary="Racing on Sarasota Bay.",
            regatta_summary=RegattaSummary(
                regatta_name="2027 Viper Winter Series 1",
                venue=VenueLocation(venue_name="Sarasota Sailing Squadron"),
                official_notice_board_url=nb_url,
            ),
            next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 72"]),
        )

    # 1. manual:// event_url + real https:// notice board URL -> uses https:// everywhere
    b_mixed = _make_briefing("manual://2027-viper-winter-series-1", "https://www.regattanetwork.com/event/31919#_home")
    assert safe_notice_board_url(b_mixed) == "https://www.regattanetwork.com/event/31919#_home"
    html_mixed = render_briefing_html(b_mixed, stem="pre_regatta")
    assert 'href="manual://' not in html_mixed
    assert html_mixed.count('href="https://www.regattanetwork.com/event/31919#_home"') == 2

    # 2. Specific event_url beats bare homepage official_notice_board_url
    b_specific = _make_briefing("https://www.regattanetwork.com/event/31919#_home", "https://www.regattanetwork.com")
    assert safe_notice_board_url(b_specific) == "https://www.regattanetwork.com/event/31919#_home"

    # 3. Only manual:// -> omits broken link completely
    b_none = _make_briefing("manual://2027-viper-winter-series-1", "")
    assert safe_notice_board_url(b_none) == ""
    html_none = render_briefing_html(b_none, stem="pre_regatta")
    assert 'href="manual://' not in html_none
    assert "Official Notice Board</a>" not in html_none
    assert "manual://" not in render_briefing_markdown(b_none)


def test_manual_cli_init_sync_and_get_regatta_details(tmp_path: Path):
    csv_path = tmp_path / "regattas.csv"
    out_dir = tmp_path / "regattas"

    rc = manual_cli_main([
        "init",
        "--regatta-id", "2026-club-cup",
        "--name", "2026 Club Cup",
        "--output-dir", str(out_dir),
        "--input", str(csv_path),
        "--url", "https://myclub.org/cup",
        "--venue", "Annapolis Yacht Club",
        "--boat-class", "J/105",
        "--boat-name", "Velvet Hammer",
        "--add-to-csv",
    ])
    assert rc == 0
    assert csv_path.exists()

    regatta_dir = out_dir / "2026-club-cup_2026_Club_Cup"
    assert (regatta_dir / "manual_config.json").exists()
    assert (regatta_dir / "input" / "documents").is_dir()
    assert (regatta_dir / "input" / "results").is_dir()

    _create_text_pdf(
        regatta_dir / "input" / "documents" / "Notice_of_Race.pdf",
        "Notice of Race for 2026 Club Cup. Racing on May 16, 2026.",
    )
    (regatta_dir / "input" / "results" / "J105.csv").write_text(
        "Pos,Sail,Boat Name,R1,Total\n1,USA 303,Velvet Hammer,1,1\n",
        encoding="utf-8",
    )

    rc_sync = manual_cli_main([
        "sync",
        "--input", str(csv_path),
        "--output-dir", str(out_dir),
        "--regatta-id", "2026-club-cup",
    ])
    assert rc_sync == 0
    assert (regatta_dir / "md" / "Notice_of_Race.md").exists()
    assert (regatta_dir / "results" / "2026-club-cup_J105.md").exists()

    # Verify get_regatta_details.process_regatta also dispatches cleanly to ManualProvider
    loaded = load_regattas_from_csv(csv_path)[0]
    ext_res = process_regatta(loaded, out_dir)
    assert len(ext_res.documents) == 1
    assert ext_res.documents[0].category == "NOR"


def test_end_to_end_mocked_agent_with_manual_provider(tmp_path: Path):
    regatta = RegattaInput(
        regatta_id="2026-manual-e2e",
        name="2026 Manual E2E Regatta",
        provider="manual",
        url="https://myclub.org/e2e",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    regatta_dir = tmp_path / regatta.slug
    docs_dir = regatta_dir / "input" / "documents"
    results_dir = regatta_dir / "input" / "results"
    docs_dir.mkdir(parents=True)
    results_dir.mkdir(parents=True)

    _create_text_pdf(
        docs_dir / "Sailing_Instructions.pdf",
        "Sailing Instructions\nAnnapolis Yacht Club, Spa Creek.\nMark coordinates: 38° 58.42' N, 076° 28.87' W.\nVHF 72. First warning 1200.",
    )
    (results_dir / "J105.csv").write_text(
        "Pos,Sail Number,Boat Name,Owner/Skipper,R1,R2,Total\n"
        "1,USA 303,Velvet Hammer,Brian Robinson,1,2,3\n"
        "2,USA 343,Dragonfly,Jamie Gregory,2,1,3\n",
        encoding="utf-8",
    )

    sample = RegattaBriefing(
        regatta_id="2026-manual-e2e",
        regatta_name="2026 Manual E2E Regatta",
        provider="manual",
        event_url="https://myclub.org/e2e",
        phase="end_of_day",
        generated_at="2026-05-16T17:00:00-04:00",
        target_date="2026-05-16",
        day_number=1,
        total_race_days=2,
        boat_class_focus="J/105",
        boat_name_focus="Velvet Hammer",
        headline="Day 1 Recap — 2026 Manual E2E Regatta",
        executive_summary="Two races completed in J/105 with Velvet Hammer tied for 1st on 3 points.",
        regatta_summary=RegattaSummary(
            regatta_name="2026 Manual E2E Regatta",
            start_date="2026-05-16",
            end_date="2026-05-17",
            race_days=[
                RaceDaySchedule(
                    day_number=1,
                    date="2026-05-16",
                    day_of_week="Saturday",
                    first_warning_time="12:00 EDT",
                    scheduled_races=2,
                )
            ],
            venue=VenueLocation(
                venue_name="Annapolis Yacht Club",
                latitude=38.9737,
                longitude=-76.4811,
                coordinate_source="document",
                timezone="America/New_York",
            ),
            eligible_classes=["J/105"],
            official_notice_board_url="https://myclub.org/e2e",
        ),
        next_day_logistics=LogisticsChecklist(),
        action_items=["Review protest deadline."],
        results_recap=[
            DivisionStandingSummary(
                division="J/105",
                boats_count=2,
                races_completed=2,
                top_boats=["1. Velvet Hammer - 3 pts", "2. Dragonfly - 3 pts"],
                highlighted_boat_summary="Velvet Hammer leads on tiebreaker (1, 2).",
            )
        ],
    )

    call_counter = {"n": 0}

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            call_counter["n"] += 1
            if call_counter["n"] == 1:
                return SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(name="get_regatta_overview", args={}),
                        SimpleNamespace(name="get_event_documents", args={}),
                        SimpleNamespace(name="get_race_results", args={"division_filter": "J/105"}),
                    ],
                    candidates=[SimpleNamespace(content={"role": "model", "parts": []})],
                    text="",
                )
            if call_counter["n"] == 2:
                return SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            name="resolve_venue_coordinates",
                            args={"venue_query": "Annapolis Yacht Club, Annapolis, MD"},
                        )
                    ],
                    candidates=[SimpleNamespace(content={"role": "model", "parts": []})],
                    text="",
                )
            if call_counter["n"] == 3:
                return SimpleNamespace(function_calls=[], candidates=[], text="Grounded research complete.")
            assert config.response_schema is RegattaBriefingSynthesis
            return SimpleNamespace(parsed=sample, text=sample.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_FakeModels()))
    provider = get_provider("manual")
    req = BriefingRequest(
        phase="end_of_day",
        target_date="2026-05-16",
        day_number=1,
        total_race_days=2,
        reason="Manual E2E test",
    )

    briefing = agent.generate_briefing(regatta, provider, regatta_dir, req, refresh=True)
    assert briefing.provider == "manual"
    assert any("manual cumulative results" in s for s in briefing.sources_used)
    assert any("Sailing Instructions" in s for s in briefing.sources_used)
    assert any("Coordinates extracted directly" in s for s in briefing.sources_used)
    parsed_ts = datetime.fromisoformat(briefing.generated_at)
    assert parsed_ts.tzinfo is not None
