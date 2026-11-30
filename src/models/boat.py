from typing import Literal
from pydantic import BaseModel, Field, field_validator

SailSelectionMode = Literal["auto_by_wind", "all_suites"]
ConditionPatternType = Literal[
    "building_breeze",
    "dying_breeze",
    "gusty_puffy",
    "steady_breeze",
    "shifty_oscillating",
    "chop_or_waves",
    "flat_water",
    "speed_threshold",
    "other",
]
WindTrendType = Literal["building", "dying", "steady", "unknown"]

TUNING_PROFILE_SCHEMA_VERSION = 1


def _strip_str(value: str | None) -> str:
    return (value or "").strip()


class TuningGuideConfig(BaseModel):
    """Tuning guide item within a boat's configuration."""

    pdf_path: str = Field(
        description="Path to the tuning guide PDF (relative to boat folder, project root, or absolute)."
    )
    sailmaker: str = Field(default="", description="Sailmaker or guide publisher (e.g., 'Doyle Sailmakers', 'North Sails').")
    hull_variant: str = Field(
        default="",
        description=(
            "Optional static physical hull/rig variant filter if the guide separates hull types "
            "(e.g., 'New Scrim Boats' vs 'Old Pre-Scrim Boats'). Leave blank if not applicable."
        ),
    )
    sail_selection_mode: SailSelectionMode = Field(
        default="auto_by_wind",
        description=(
            "How sail suites / sail choices are selected: 'auto_by_wind' chooses sails dynamically from "
            "forecast wind strength (default, since boats carry multiple sails); 'all_suites' includes all."
        ),
    )
    rig_gauge: str = Field(default="", description="Optional tension gauge model (e.g., 'Loos RT-10', 'Loos PT-2M').")
    custom_notes: str = Field(
        default="",
        description="Boat-specific rig calibration offsets or setup notes to combine with the tuning guide.",
    )

    @field_validator("pdf_path")
    @classmethod
    def validate_pdf_path(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("tuning_guide.pdf_path must not be empty")
        return cleaned

    @field_validator("sailmaker", "hull_variant", "rig_gauge", "custom_notes", mode="before")
    @classmethod
    def normalize_optional_text(cls, v: str | None) -> str:
        return _strip_str(v)


class HostingConfig(BaseModel):
    """Static site hosting deployment target for a boat's isolated briefing bundle."""

    provider: Literal["cloudflare_pages"] = Field(
        default="cloudflare_pages",
        description="Static hosting provider (currently 'cloudflare_pages').",
    )
    project_name: str = Field(
        default="",
        description="Cloudflare Pages project name (e.g., 'velvet-hammer-briefings').",
    )
    branch: str = Field(
        default="main",
        description="Production branch passed to `wrangler pages deploy --branch`.",
    )
    production_url: str = Field(
        default="",
        description="Stable HTTPS production URL (e.g., 'https://velvet-hammer-briefings.pages.dev').",
    )

    @field_validator("project_name", "branch", "production_url", mode="before")
    @classmethod
    def normalize_hosting_strings(cls, v: str | None) -> str:
        return _strip_str(v)


class BoatConfig(BaseModel):
    """Extensible per-boat configuration linked by (boat_name, boat_class) from regattas.csv."""

    boat_name: str = Field(description="Boat name matching regattas.csv boat_name (case/punctuation-insensitive).")
    boat_class: str = Field(description="Boat class matching regattas.csv boat_class (e.g., 'J/105').")
    sail_number: str = Field(default="", description="Optional sail number (e.g., 'USA 242').")
    hull_construction: str = Field(
        default="",
        description="Optional static hull/build note (e.g., 'New Scrim', 'Old Pre-Scrim').",
    )
    tuning_guide: TuningGuideConfig | None = Field(
        default=None,
        description="Tuning guide PDF configuration associated with this boat.",
    )
    hosting: HostingConfig | None = Field(
        default=None,
        description="Optional static site hosting target (e.g., Cloudflare Pages project and URL).",
    )
    sail_inventory: list[str] = Field(
        default_factory=list,
        description="List of sails/battens carried aboard (used with wind-strength sail selection).",
    )
    polars_path: str | None = Field(
        default=None,
        description="Optional path to boat polars file (reserved for future polar integration).",
    )
    notes: str = Field(default="", description="General boat-specific configuration notes.")

    @field_validator("boat_name", "boat_class")
    @classmethod
    def validate_required_fields(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("boat_name and boat_class must not be empty")
        return cleaned

    @field_validator("sail_number", "hull_construction", "notes", mode="before")
    @classmethod
    def normalize_strings(cls, v: str | None) -> str:
        return _strip_str(v)


class RigSettingEntry(BaseModel):
    """A single named rig, sail, or control setting (typed list entry for reliable Structured Outputs)."""

    control: str = Field(description="Control or shroud name (e.g., 'V1 Caps / Uppers', 'D2 Intermediates', 'Top Batten', 'Cunningham').")
    setting: str = Field(description="Target setting or measurement (e.g., '38 (Loos)', '-1.5 Turns', 'Heavy batten', 'Snug to remove wrinkles').")
    notes: str = Field(default="", description="Optional nuance or alternate condition note.")


class BaseRigSetup(BaseModel):
    """Static / base dockside rig setup specifications extracted from a tuning guide."""

    mast_butt: str = Field(default="", description="Mast butt placement or measurement.")
    j_measurement: str = Field(default="", description="J measurement specification, if given.")
    forestay_length: str = Field(default="", description="Forestay / headstay length specification.")
    mast_rake: str = Field(default="", description="Target mast rake measurement or method.")
    pre_bend: str = Field(default="", description="Base pre-bend / mast column alignment note.")
    base_shroud_settings: list[RigSettingEntry] = Field(
        default_factory=list,
        description="Base / dockside reference shroud tensions before wind-band turn adjustments.",
    )
    preparation_notes: list[str] = Field(
        default_factory=list,
        description="Key rigging preparation or boat-prep highlights from the tuning guide.",
    )


class SailSelectionRule(BaseModel):
    """Wind-strength driven rule for selecting sails, sail suites, or battens carried aboard."""

    sail_or_suite: str = Field(
        description="Sail, sail suite, or batten option (e.g., 'AP Sails', 'Heavy Air Sails', 'Heavy Top Full-Length Batten', 'Light Top Batten')."
    )
    wind_min_kts: float = Field(description="Lower bound true wind speed in knots where this sail/suite applies.")
    wind_max_kts: float | None = Field(
        default=None,
        description="Upper bound true wind speed in knots (null for open-ended upper range, e.g. 16+ kt).",
    )
    conditions: str = Field(
        default="",
        description="Sea state or wind-pattern conditions affecting the sail choice (e.g., 'Flat water vs chop', 'Building breeze').",
    )
    notes: str = Field(default="", description="Practical guidance for hoisting, switching, or setting up this sail.")
    source_section: str = Field(default="", description="Page or section citation in the tuning guide.")


class WindConditionSetup(BaseModel):
    """Structured boat setup extracted from a tuning guide for a specific wind-speed band."""

    band_name: str = Field(description="Wind band label from the guide (e.g., 'Light', 'Light/Medium', 'Medium', 'Heavy').")
    wind_min_kts: float = Field(description="Minimum true wind speed in knots for this band.")
    wind_max_kts: float | None = Field(
        default=None,
        description="Maximum true wind speed in knots for this band (null if open-ended, e.g., 18+ or 20+ kt).",
    )
    hull_variant: str = Field(
        default="All",
        description=(
            "Static physical hull/rig variant if this row applies to a specific hull construction "
            "(e.g., 'New Scrim Boats', 'Old Pre-Scrim Boats', or 'All')."
        ),
    )
    sail_suite: str = Field(
        default="All",
        description=(
            "Sail suite this row applies to if the guide provides separate numbers per sail suite "
            "(e.g., 'AP Sails', 'Heavy Air Sails', or 'All')."
        ),
    )
    rig_settings: list[RigSettingEntry] = Field(
        default_factory=list,
        description="Shroud tensions, turns from base, headstay sag, and backstay settings for this band.",
    )
    mainsail_setup: list[RigSettingEntry] = Field(
        default_factory=list,
        description="Mainsail batten, halyard, cunningham, outhaul, vang, traveler, and sheet guidance.",
    )
    jib_setup: list[RigSettingEntry] = Field(
        default_factory=list,
        description="Jib halyard, lead car position, turning block/inhauler, and sheet trim guidance.",
    )
    downwind_setup: list[RigSettingEntry] = Field(
        default_factory=list,
        description="Downwind / spinnaker tack line, pole/sprit, sheet trim, and sailing angle guidance.",
    )
    crew_weight_placement: str = Field(
        default="",
        description="Recommended crew weight fore/aft and hiking placement for this wind band.",
    )
    source_section: str = Field(default="", description="Page or section reference in the tuning guide PDF.")


class ConditionPatternRule(BaseModel):
    """A dynamic wind, sea-state, or speed-threshold pattern described in the tuning guide."""

    pattern_type: ConditionPatternType = Field(
        description=(
            "Normalized pattern category: 'building_breeze', 'dying_breeze', 'gusty_puffy', 'steady_breeze', "
            "'shifty_oscillating', 'chop_or_waves', 'flat_water', 'speed_threshold', or 'other'."
        )
    )
    title: str = Field(description="Short rule title (e.g., 'Puffs & Lulls Halyard/Cunningham Split', 'Heavy Top Batten > 10 kt').")
    trigger_description: str = Field(
        description="When this pattern applies as described in the tuning guide (e.g., 'Winds above 10 knots', 'Puffy/gusty beat', 'Light air with chop/lump')."
    )
    wind_min_kts: float | None = Field(
        default=None,
        description="Optional minimum wind speed in knots where this pattern rule applies.",
    )
    wind_max_kts: float | None = Field(
        default=None,
        description="Optional maximum wind speed in knots where this pattern rule applies.",
    )
    hull_variant: str = Field(default="All", description="Hull variant scope or 'All'.")
    sail_suite: str = Field(default="All", description="Sail suite scope or 'All'.")
    setup_adjustments: list[str] = Field(
        default_factory=list,
        description="Concrete boat setup and trim adjustments prescribed by the tuning guide when this pattern occurs.",
    )
    source_section: str = Field(default="", description="Page or section reference in the tuning guide PDF.")


class TuningGuideProfile(BaseModel):
    """Cached, structured representation of a tuning guide PDF extracted once per PDF hash."""

    schema_version: int = Field(default=TUNING_PROFILE_SCHEMA_VERSION, description="Extraction schema version.")
    title: str = Field(description="Tuning guide title (e.g., 'Doyle Sailmakers J/105 Tuning Guide').")
    boat_class: str = Field(default="", description="Boat class covered by the guide (e.g., 'J/105').")
    sailmaker: str = Field(default="", description="Sailmaker or publisher (e.g., 'Doyle Sailmakers', 'North Sails').")
    rig_gauge_type: str = Field(
        default="",
        description="Rig tension gauge specified by the guide (e.g., 'Loos RT-10 Rod Gauge').",
    )
    available_hull_variants: list[str] = Field(
        default_factory=list,
        description="Distinct static hull/rig variants described in the guide (e.g., ['New Scrim Boats', 'Old Pre-Scrim Boats']).",
    )
    available_sail_suites: list[str] = Field(
        default_factory=list,
        description="Distinct sail suites described in the guide (e.g., ['AP Sails', 'Heavy Air Sails']).",
    )
    source_pdf: str = Field(default="", description="Original source PDF filename or relative path.")
    pdf_sha256: str = Field(default="", description="SHA-256 hash of the source PDF bytes.")
    extracted_at: str = Field(default="", description="ISO-8601 extraction timestamp with local timezone offset.")
    base_rig_setup: BaseRigSetup = Field(
        default_factory=BaseRigSetup,
        description="Static/base rig measurements and dockside reference tensions.",
    )
    sail_selection_rules: list[SailSelectionRule] = Field(
        default_factory=list,
        description="Wind-strength driven rules for choosing sails, sail suites, or battens.",
    )
    wind_profiles: list[WindConditionSetup] = Field(
        default_factory=list,
        description="Ordered wind-speed band setup profiles extracted from the guide.",
    )
    condition_patterns: list[ConditionPatternRule] = Field(
        default_factory=list,
        description="Dynamic wind, gust, shift, sea-state, and speed-threshold rules from the guide.",
    )
    general_prep_notes: list[str] = Field(
        default_factory=list,
        description="High-impact general boat-prep notes (weight, foils, halyard marks, etc.).",
    )


class DetectedWindPattern(BaseModel):
    """A concrete wind pattern deterministically detected from the forecast timeline."""

    pattern_type: ConditionPatternType = Field(description="Normalized pattern type matching ConditionPatternRule.")
    label: str = Field(description="Human-readable pattern label (e.g., 'Building Breeze', 'Gusty / Puffy').")
    evidence: str = Field(description="Quantified forecast evidence (times, knots, deltas, degrees).")


class ForecastWindAnalysis(BaseModel):
    """Deterministic analysis of the race-window weather forecast timeline for tuning guide matching."""

    forecast_available: bool = Field(default=False, description="True when forecast timeline steps were analyzed.")
    sustained_min_kts: float | None = Field(default=None, description="Minimum sustained wind speed (kt) in race window.")
    sustained_max_kts: float | None = Field(default=None, description="Maximum sustained wind speed (kt) in race window.")
    sustained_avg_kts: float | None = Field(default=None, description="Average sustained wind speed (kt) in race window.")
    first_warning_wind_kts: float | None = Field(
        default=None,
        description="Sustained wind speed (kt) closest to the scheduled first warning signal.",
    )
    gust_max_kts: float | None = Field(default=None, description="Peak forecast wind gust (kt) in race window.")
    max_gust_spread_kts: float | None = Field(
        default=None,
        description="Maximum (gust - sustained) spread in knots across timeline steps.",
    )
    wind_trend: WindTrendType = Field(default="unknown", description="Overall speed trend: building, dying, steady, or unknown.")
    speed_delta_kts: float | None = Field(
        default=None,
        description="Change in average sustained wind from early window to late window (kt).",
    )
    direction_shift_deg: int | None = Field(
        default=None,
        description="Total directional span in degrees across the race window.",
    )
    direction_trend: str = Field(
        default="",
        description="Human-readable directional pattern (e.g., 'Veering right +20 deg', 'Oscillating 25 deg', 'Steady').",
    )
    detected_patterns: list[DetectedWindPattern] = Field(
        default_factory=list,
        description="All deterministic wind patterns detected from the forecast timeline.",
    )


class MatchedPatternGuidance(BaseModel):
    """A tuning guide condition pattern matched against a detected forecast wind pattern or threshold."""

    pattern_type: ConditionPatternType = Field(description="Pattern category matched.")
    detected_pattern: str = Field(description="Human-readable detected wind pattern or threshold trigger.")
    forecast_evidence: str = Field(description="Specific forecast numbers/times that triggered this match.")
    matched_rule_title: str = Field(description="Title of the matched rule from the tuning guide.")
    setup_adjustments: list[str] = Field(
        default_factory=list,
        description="Prescribed setup/trim adjustments from the tuning guide.",
    )
    source_section: str = Field(default="", description="Citation in the tuning guide PDF.")
