from typing import Literal
from pydantic import BaseModel, Field

from src.models.boat import (
    BaseRigSetup,
    ForecastWindAnalysis,
    MatchedPatternGuidance,
    SailSelectionRule,
    WindConditionSetup,
)

BriefingPhase = Literal["pre_regatta", "pre_day", "end_of_day"]
CoordinateSource = Literal["document", "geocoded", "unresolved"]


class CoordinateMatch(BaseModel):
    """A geographic coordinate extracted from regatta text and normalized to signed decimal degrees."""

    raw_text: str = Field(description="Original coordinate text as found in the source document.")
    latitude: float = Field(description="Signed decimal latitude (-90 to 90).")
    longitude: float = Field(description="Signed decimal longitude (-180 to 180).")
    context: str = Field(default="", description="Surrounding text snippet identifying the mark or area.")


class VenueLocation(BaseModel):
    """Normalized regatta venue and racing area location with decimal degrees."""

    venue_name: str = Field(description="Primary venue or host club name (e.g., Annapolis Yacht Club).")
    organizing_authority: str = Field(default="", description="Organizing authority running the event.")
    racing_area: str = Field(default="", description="Body of water or racing area (e.g., Spa Creek & Severn River).")
    city_region: str = Field(default="", description="City, state/province, and country.")
    latitude: float | None = Field(
        default=None,
        description="Signed decimal latitude (e.g., 38.9737). Null only if completely unresolvable.",
    )
    longitude: float | None = Field(
        default=None,
        description="Signed decimal longitude (e.g., -76.4811). Null only if completely unresolvable.",
    )
    coordinate_source: CoordinateSource = Field(
        default="unresolved",
        description="How the coordinates were determined: document, geocoded, or unresolved.",
    )
    timezone: str = Field(
        default="America/New_York",
        description="IANA timezone identifier for the venue (e.g., America/New_York).",
    )


class RaceDaySchedule(BaseModel):
    """Schedule details for a single racing day within a regatta or series."""

    day_number: int = Field(description="1-based racing day number within the regatta or series.")
    date: str = Field(description="ISO calendar date YYYY-MM-DD.")
    day_of_week: str = Field(default="", description="Day of week (e.g., Sunday, Saturday).")
    first_warning_time: str | None = Field(
        default=None,
        description="Scheduled first warning signal in local time (e.g., 12:00 EST or 2026-11-15T12:00:00-05:00).",
    )
    scheduled_races: int | None = Field(
        default=None,
        description="Number of races scheduled for this day, if stated.",
    )
    notes: str = Field(default="", description="Key notes for this day (e.g., harbor start, lunch break, awards).")


class RegattaSummary(BaseModel):
    """Core factual overview of the regatta extracted from official documents and web pages."""

    regatta_name: str = Field(description="Official regatta or series name.")
    series_or_edition: str = Field(default="", description="Edition, year, or series identifier.")
    start_date: str | None = Field(default=None, description="First scheduled race date (YYYY-MM-DD).")
    end_date: str | None = Field(default=None, description="Last scheduled race date (YYYY-MM-DD).")
    race_days: list[RaceDaySchedule] = Field(
        default_factory=list,
        description="Ordered list of all scheduled race days for the regatta or series.",
    )
    venue: VenueLocation = Field(description="Venue and racing area location with decimal lat/lon.")
    eligible_classes: list[str] = Field(
        default_factory=list,
        description="Classes or divisions invited/competing in the regatta.",
    )
    scoring_and_discards: str = Field(
        default="",
        description="Scoring system (e.g., RRS A4 Low Point) and discard/throwout rules.",
    )
    official_notice_board_url: str = Field(
        default="",
        description="URL of the official notice board or event page.",
    )


class LogisticsChecklist(BaseModel):
    """Actionable logistics details for race-day planning."""

    vhf_channels: list[str] = Field(default_factory=list)
    check_in_and_signals: list[str] = Field(default_factory=list)
    safety_and_equipment: list[str] = Field(default_factory=list)
    course_and_marks: list[str] = Field(default_factory=list)
    docking_parking_and_social: list[str] = Field(default_factory=list)
    penalties_and_protests: list[str] = Field(default_factory=list)
    time_limits: list[str] = Field(default_factory=list)
    amendment_alerts: list[str] = Field(default_factory=list)


class RaceImpactNote(BaseModel):
    """Per-race standings impact."""

    race_label: str
    overall_impact: str
    target_boat_impact: str | None = None


class DivisionStandingSummary(BaseModel):
    """Standings recap for one division."""

    division: str
    boats_count: int = 0
    races_completed: int = 0
    top_boats: list[str] = Field(default_factory=list)
    highlighted_boat_summary: str | None = None
    target_boat_day_impact: str | None = None
    race_by_race_impact: list[RaceImpactNote] = Field(default_factory=list)
    key_takeaways: str = ""


class BoatToWatch(BaseModel):
    """Competitor boat to watch on the water."""

    boat_name: str
    standing_or_context: str = ""
    watch_category: str = ""
    tactical_guidance: str


class StrategicConsiderations(BaseModel):
    """Pre-race coach written race plan, process goals, and boats to watch."""

    coach_overview: str = ""
    start_strategy: list[str] = Field(default_factory=list)
    beat_plan: list[str] = Field(default_factory=list)
    run_plan: list[str] = Field(default_factory=list)
    process_goals: list[str] = Field(default_factory=list)
    weather_strategy: list[str] = Field(default_factory=list)
    boats_to_watch: list[BoatToWatch] = Field(default_factory=list)


class StrategicConsiderationsDraft(BaseModel):
    """Slim Stage 2 LLM schema for pre-race written race plan."""

    coach_overview: str = Field(description="2-3 sentence overarching tactical game plan.")
    start_strategy: list[str] = Field(description="2-4 concrete pre-start and starting calls.")
    beat_plan: list[str] = Field(description="2-4 concrete upwind beat tactical calls.")
    run_plan: list[str] = Field(description="2-4 concrete downwind run tactical calls.")
    process_goals: list[str] = Field(description="3-5 controllable execution goals (no finish-place targets).")
    boats_to_watch: list[BoatToWatch] = Field(description="2-5 prioritized competitor boats to watch.")


class ProcessGoalCheck(BaseModel):
    """Post-race evaluation of one morning process goal."""

    goal: str
    status: Literal["achieved", "partial", "missed", "unobserved"] = "unobserved"
    assessment: str


class PlanExecutionReview(BaseModel):
    """Post-race review measuring execution against the morning written race plan."""

    source_pre_day_file: str = ""
    overall_execution_summary: str = ""
    start_execution: str = ""
    beat_execution: str = ""
    run_execution: str = ""
    process_goal_checks: list[ProcessGoalCheck] = Field(default_factory=list)
    carry_forward_focus: list[str] = Field(default_factory=list)


class PlanExecutionReviewDraft(BaseModel):
    """Slim Stage 2 LLM schema for post-race plan execution review."""

    overall_execution_summary: str = Field(description="2-3 sentence synthesis vs. morning plan.")
    start_execution: str = Field(description="Evaluation of starts vs. morning start_strategy.")
    beat_execution: str = Field(description="Evaluation of upwind beats vs. morning beat_plan.")
    run_execution: str = Field(description="Evaluation of downwind runs vs. morning run_plan.")
    process_goal_checks: list[ProcessGoalCheck] = Field(description="One check per morning process goal.")
    carry_forward_focus: list[str] = Field(description="2-3 concrete process adjustments for next race day.")


class FleetSummary(BaseModel):
    """Pre-regatta summary of the entered fleet/class (from scratch sheet, without race scores)."""

    class_name: str = Field(description="Designated boat class or fleet summarized (e.g., J/105).")
    total_boats_entered: int = Field(default=0, description="Number of boats entered in this class/fleet.")
    start_sequence_note: str = Field(
        default="",
        description="Starting order/sequence details from scratch sheet or SI Attachment A (e.g., Start #2, One Design).",
    )
    fleet_overview: str = Field(
        default="",
        description="Concise 2-3 sentence summary of fleet size, clubs/home ports represented, and class depth.",
    )
    entered_boats: list[str] = Field(
        default_factory=list,
        description="Formatted list of entered boats (e.g., 'USA 242 — Patriot (Ray Wulff, Annapolis YC)').",
    )


class CourseMark(BaseModel):
    """A single mark used on the race course."""

    mark_id: str = Field(description="Mark letter, number, or short name (e.g., 'Mark A', 'G \"1\"', 'Start Pin').")
    description: str = Field(default="", description="Mark appearance/type (e.g., 'Orange inflatable', 'Green Gong #1').")
    location_or_coordinates: str = Field(
        default="",
        description="Approximate location or normalized signed decimal coordinates, if stated.",
    )
    rounding_note: str = Field(default="", description="Required rounding side or special restriction, if stated.")


class CourseDiagramRef(BaseModel):
    """Reference to an extracted course diagram image rendered from a regatta PDF."""

    title: str = Field(description="Human-readable diagram title.")
    image_path: str = Field(description="Relative path from briefings/ to the PNG image (e.g., '../images/SI_Attachment_B_page_1.png').")
    source_document: str = Field(default="", description="Source PDF title or filename.")
    caption: str = Field(default="", description="Short caption explaining what the diagram depicts.")


class CourseInfo(BaseModel):
    """Detailed course, marks, and diagram information for pre-race planning."""

    course_area: str = Field(default="", description="Body of water / racing area for the day's courses.")
    course_selection_procedure: str = Field(
        default="",
        description="How and when the Race Committee announces the course (e.g., VHF Ch 71 + starboard whiteboard).",
    )
    marks_list: list[CourseMark] = Field(
        default_factory=list,
        description="List of marks used for the course (government marks, inflatables/MarkSetBots, start/finish).",
    )
    course_descriptions: list[str] = Field(
        default_factory=list,
        description="Named courses / course letters / rounding sequences described in SI Attachment B or SIs.",
    )
    diagram_images: list[CourseDiagramRef] = Field(
        default_factory=list,
        description="Extracted course diagram image references (populated deterministically from course PDFs).",
    )


class WeatherAlert(BaseModel):
    """Official national/marine weather alert active during the race window."""

    alert_id: str = Field(default="", description="Unique provider alert identifier.")
    event: str = Field(description="Alert event title (e.g., Small Craft Advisory, Gale Warning).")
    sender_name: str = Field(default="", description="Issuing meteorological agency (e.g., NWS Baltimore/Washington).")
    start_time: str = Field(default="", description="ISO-8601 alert start time with local timezone offset.")
    end_time: str = Field(default="", description="ISO-8601 alert expiration time with local timezone offset.")
    description: str = Field(default="", description="Full official warning description.")
    tags: list[str] = Field(default_factory=list, description="Hazard tags (e.g., Wind, Thunderstorm, Marine).")


class WeatherTimelineStep(BaseModel):
    """A single normalized sailing forecast step (15-minute for pre-race, 1-hour for next-day lookahead)."""

    timestamp: str = Field(description="ISO-8601 timestamp with explicit local venue timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local time (e.g., 12:00 EST).")
    wind_speed_kts: float = Field(description="Sustained wind speed in knots.")
    wind_gust_kts: float | None = Field(default=None, description="Wind gust speed in knots, if available.")
    wind_deg: int = Field(description="True meteorological wind direction in degrees (0-359, direction wind blows FROM).")
    wind_cardinal: str = Field(default="", description="16-point compass direction (e.g., NW, SSW).")
    temp_f: float = Field(description="Air temperature in degrees Fahrenheit.")
    temp_c: float = Field(description="Air temperature in degrees Celsius.")
    feels_like_f: float | None = Field(default=None, description="Apparent/feels-like temperature in degrees Fahrenheit.")
    visibility_nm: float | None = Field(default=None, description="Visibility in nautical miles.")
    visibility_m: int | None = Field(default=None, description="Visibility in meters.")
    weather_main: str = Field(default="", description="Short general weather group (e.g., Clear, Clouds, Rain).")
    weather_description: str = Field(default="", description="Detailed weather condition (e.g., scattered clouds).")
    precip_prob_pct: int | None = Field(default=None, description="Probability of precipitation (0-100%).")
    rain_mm_h: float | None = Field(default=None, description="Rain intensity equivalent in mm/h, if present.")
    pressure_hpa: int | None = Field(default=None, description="Sea-level atmospheric pressure in hPa.")
    humidity_pct: int | None = Field(default=None, description="Relative humidity (%).")
    clouds_pct: int | None = Field(default=None, description="Cloud cover (%).")
    alert_ids: list[str] = Field(default_factory=list, description="Active alert IDs applying to this 15-minute step.")


class WeatherBriefing(BaseModel):
    """Structured pre-race / lookahead weather briefing with 15-minute or 1-hour sailing forecast timeline."""

    provider: str = Field(default="openweathermap_onecall_4.0", description="Weather data provider identifier.")
    timeline_resolution: Literal["15min", "1h"] = Field(
        default="15min",
        description="Timeline step resolution: '15min' for pre-race briefings, '1h' for end-of-day next-day lookahead.",
    )
    target_date: str = Field(default="", description="ISO race date (YYYY-MM-DD) covered by this forecast.")
    forecast_context: str = Field(
        default="",
        description="Context label (e.g., 'Race Day 2 Forecast' or 'Next-Day Weather Lookahead').",
    )
    first_warning_time: str | None = Field(
        default=None,
        description="Scheduled first warning time used to anchor the race window (e.g., 12:00 EST).",
    )
    fetched_at: str = Field(default="", description="ISO-8601 timestamp with local timezone offset when forecast was fetched.")
    latitude: float | None = Field(default=None, description="Signed decimal latitude queried.")
    longitude: float | None = Field(default=None, description="Signed decimal longitude queried.")
    timezone: str = Field(default="America/New_York", description="IANA timezone identifier for all local timestamps.")
    window_start: str = Field(default="", description="ISO-8601 local start of the forecast window.")
    window_end: str = Field(default="", description="ISO-8601 local end of the forecast window.")
    headline_summary: str = Field(
        default="",
        description="2-3 sentence sailing weather overview synthesizing wind range/trend, shifts, temp, visibility, and gear calls.",
    )
    tactical_notes: list[str] = Field(
        default_factory=list,
        description="Concise sailing/tactical weather takeaways (wind shift trend, gusts, squalls, visibility, clothing/sails).",
    )
    wind_range_kts: str = Field(default="", description="Deterministic wind speed summary (e.g., '10.5–15.8 kt (gusts to 21.0 kt)').")
    dominant_wind_dir: str = Field(default="", description="Deterministic wind direction summary (e.g., 'NW (305°–330°)').")
    temp_range_f: str = Field(default="", description="Deterministic temperature range (e.g., '44°F–51°F').")
    min_visibility_nm: float | None = Field(default=None, description="Minimum visibility across the window in nautical miles.")
    alerts: list[WeatherAlert] = Field(
        default_factory=list,
        description="Active official weather alerts resolved for the race window (populated deterministically).",
    )
    timeline: list[WeatherTimelineStep] = Field(
        default_factory=list,
        description="15-minute step forecast timeline across the race window (populated deterministically).",
    )
    availability_note: str = Field(
        default="",
        description="Explicit note if forecast is unavailable, cached, or outside the 48-hour 15-minute horizon.",
    )


class DailyAggregationDay(BaseModel):
    """Daily aggregated weather data for a single scheduled regatta day (OWM One Call API 4.0 timeline/1day)."""

    day_number: int | None = Field(default=None, description="Scheduled race day number (1-based).")
    date: str = Field(description="Scheduled race date in ISO format (YYYY-MM-DD).")
    day_of_week: str = Field(default="", description="Day of week (e.g., Saturday).")

    # Temperature (°F and °C)
    temp_min_f: float | None = Field(default=None, description="Daily minimum temperature (°F).")
    temp_max_f: float | None = Field(default=None, description="Daily maximum temperature (°F).")
    temp_day_f: float | None = Field(default=None, description="Daytime temperature (°F).")
    temp_morn_f: float | None = Field(default=None, description="Morning temperature (°F).")
    temp_eve_f: float | None = Field(default=None, description="Evening temperature (°F).")
    temp_night_f: float | None = Field(default=None, description="Nighttime temperature (°F).")
    temp_min_c: float | None = Field(default=None, description="Daily minimum temperature (°C).")
    temp_max_c: float | None = Field(default=None, description="Daily maximum temperature (°C).")
    temp_day_c: float | None = Field(default=None, description="Daytime temperature (°C).")
    feels_like_day_f: float | None = Field(default=None, description="Daytime feels-like temperature (°F).")

    # Wind (knots and compass direction)
    wind_speed_kts: float | None = Field(default=None, description="Daily wind speed (kt).")
    wind_gust_kts: float | None = Field(default=None, description="Daily wind gust speed (kt), if reported.")
    wind_deg: int | None = Field(default=None, description="Wind direction in degrees (0-359, FROM).")
    wind_cardinal: str = Field(default="", description="16-point compass wind direction (e.g., S, W, NW).")

    # Precipitation (mm, inches, and probability %)
    precip_mm: float = Field(default=0.0, description="Total daily precipitation (rain + snow) in mm.")
    precip_in: float = Field(default=0.0, description="Total daily precipitation (rain + snow) in inches.")
    rain_mm: float | None = Field(default=None, description="Daily rain volume in mm, if reported.")
    snow_mm: float | None = Field(default=None, description="Daily snow volume in mm, if reported.")
    precip_prob_pct: int | None = Field(default=None, description="Probability of precipitation (0-100%), if reported.")

    # Supporting daily weather descriptors
    weather_main: str = Field(default="", description="Short weather group (e.g., Clear, Clouds, Rain).")
    weather_description: str = Field(default="", description="Detailed weather condition (e.g., moderate rain).")
    clouds_pct: int | None = Field(default=None, description="Cloud cover (%).")
    humidity_pct: int | None = Field(default=None, description="Relative humidity (%).")
    pressure_hpa: int | None = Field(default=None, description="Sea-level atmospheric pressure (hPa).")


class DailyWeatherBriefing(BaseModel):
    """Daily aggregated weather outlook for scheduled regatta days (pre_regatta only, OWM One Call 4.0)."""

    provider: str = Field(
        default="openweathermap_onecall_4.0_daily",
        description="Weather data provider identifier.",
    )
    fetched_at: str = Field(default="", description="ISO-8601 timestamp when daily aggregation data was fetched.")
    latitude: float | None = Field(default=None, description="Signed decimal latitude queried.")
    longitude: float | None = Field(default=None, description="Signed decimal longitude queried.")
    timezone: str = Field(default="America/New_York", description="IANA timezone identifier.")
    headline_summary: str = Field(
        default="",
        description="2-3 sentence pre-regatta weather outlook summarizing wind, temperature, and precipitation.",
    )
    tactical_notes: list[str] = Field(
        default_factory=list,
        description="Pre-regatta preparation notes driven by daily temperature, precipitation, and wind data.",
    )
    temp_summary_f: str = Field(default="", description="Deterministic temperature range across regatta days.")
    wind_summary_kts: str = Field(default="", description="Deterministic wind speed summary across regatta days.")
    precip_summary: str = Field(default="", description="Deterministic precipitation summary across regatta days.")
    days: list[DailyAggregationDay] = Field(
        default_factory=list,
        description="Per-race-day daily aggregated weather data.",
    )
    availability_note: str = Field(default="", description="Explicit cache/availability metadata note.")


class NOAAStationInfo(BaseModel):
    """Metadata for a selected NOAA CO-OPS tide, current prediction, or live PORTS station."""

    station_id: str = Field(description="NOAA CO-OPS station identifier (e.g., '8575512', 'cb0301', 'ACT4176').")
    name: str = Field(default="", description="Human-readable NOAA station name.")
    station_type: str = Field(
        default="",
        description="Station classification from NOAA metadata ('R' Reference, 'S' Subordinate, or catalog role).",
    )
    state: str = Field(default="", description="US state or territory abbreviation, if provided.")
    latitude: float = Field(description="Signed decimal latitude of the station.")
    longitude: float = Field(description="Signed decimal longitude of the station.")
    distance_nm: float = Field(description="Great-circle Haversine distance from query coordinates in nautical miles.")
    currbin: int | None = Field(
        default=None,
        description="Current prediction bin number from NOAA metadata, if applicable.",
    )
    depth_ft: float | None = Field(
        default=None,
        description="Sensor/prediction depth in feet below surface, if reported by NOAA.",
    )


class TideEvent(BaseModel):
    """A single NOAA CO-OPS predicted High or Low tide event (MLLW)."""

    timestamp: str = Field(description="ISO-8601 timestamp with explicit local venue timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local time (e.g., '10:42 EST').")
    event_type: Literal["H", "L"] = Field(description="Tide extremum type: 'H' (High) or 'L' (Low).")
    height_ft: float = Field(description="Predicted tide height in feet relative to MLLW.")
    in_race_window: bool = Field(
        default=False,
        description="True when the tide event occurs within [window_start, window_end].",
    )


class CurrentTurnEvent(BaseModel):
    """A single NOAA CO-OPS predicted max flood, max ebb, or slack water event."""

    timestamp: str = Field(description="ISO-8601 timestamp with explicit local venue timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local time (e.g., '11:15 EST').")
    event_type: Literal["flood", "ebb", "slack"] = Field(description="Current turn type: flood, ebb, or slack.")
    velocity_kts: float = Field(description="Current speed magnitude in knots (>= 0).")
    signed_velocity_kts: float = Field(
        default=0.0,
        description="Signed Velocity_Major from NOAA in knots (+ flood, - ebb, 0 slack).",
    )
    direction_deg: float | None = Field(
        default=None,
        description="Current set direction in degrees true (direction current flows TOWARD), null for slack.",
    )
    mean_flood_dir_deg: float | None = Field(default=None, description="Station mean flood direction in degrees true.")
    mean_ebb_dir_deg: float | None = Field(default=None, description="Station mean ebb direction in degrees true.")
    in_race_window: bool = Field(
        default=False,
        description="True when the event occurs within [window_start, window_end].",
    )


class HourlyCurrentPoint(BaseModel):
    """A single hourly predicted current vector from a Reference ('R') NOAA current station."""

    timestamp: str = Field(description="ISO-8601 timestamp with explicit local venue timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local time (e.g., '12:00 EST').")
    state: Literal["flood", "ebb", "slack"] = Field(description="Derived current state: flood, ebb, or slack.")
    velocity_kts: float = Field(description="Current speed magnitude in knots (>= 0).")
    signed_velocity_kts: float = Field(
        default=0.0,
        description="Signed Velocity_Major from NOAA in knots (+ flood, - ebb).",
    )
    direction_deg: float | None = Field(
        default=None,
        description="Current set direction in degrees true (direction current flows TOWARD).",
    )
    in_race_window: bool = Field(
        default=False,
        description="True when this hourly point falls within [window_start, window_end].",
    )


class CurrentStationPredictions(BaseModel):
    """Predicted current turns (and optional hourly curve for Reference stations) for one NOAA station."""

    station: NOAAStationInfo = Field(description="Selected NOAA current prediction station metadata.")
    is_local_to_course: bool = Field(
        default=False,
        description="True when station.distance_nm <= current_proximity_threshold_nm (default 0.25 nm).",
    )
    proximity_note: str = Field(
        default="",
        description="Human-readable proximity classification (local on-course vs. distant regional reference).",
    )
    max_slack_events: list[CurrentTurnEvent] = Field(
        default_factory=list,
        description="Predicted max flood, max ebb, and slack events for the race date.",
    )
    hourly_curve_supported: bool = Field(
        default=False,
        description="True only for Reference ('R') stations; False for Subordinate ('S') stations.",
    )
    hourly_curve: list[HourlyCurrentPoint] = Field(
        default_factory=list,
        description="All hourly current predictions for the race date (Reference stations only).",
    )
    hourly_race_window: list[HourlyCurrentPoint] = Field(
        default_factory=list,
        description="Filtered hourly current predictions falling within [window_start, window_end].",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Station-specific warnings or NOAA API error messages.",
    )


class LiveCurrentObservation(BaseModel):
    """Real-time observed current vector from the nearest live NOAA PORTS meter (within 15 nm)."""

    station: NOAAStationInfo = Field(description="Selected live NOAA PORTS current station metadata.")
    timestamp: str = Field(description="ISO-8601 observation timestamp with explicit local timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local observation time.")
    speed_kts: float = Field(description="Observed current speed in knots.")
    direction_deg: float | None = Field(
        default=None,
        description="Observed current set direction in degrees true (direction current flows TOWARD).",
    )
    bin_number: int = Field(default=1, description="PORTS acoustic bin number queried (default 1).")


class CourseMarkLocation(BaseModel):
    """A resolved geographic coordinate for a race course mark or probe zone."""

    mark_id: str = Field(description="Short mark identifier (e.g., '1', '13', 'X1', 'Main Channel').")
    name: str = Field(default="", description="Human-readable mark or zone label.")
    latitude: float = Field(description="Signed decimal latitude (-90 to 90).")
    longitude: float = Field(description="Signed decimal longitude (-180 to 180).")
    source: Literal["document_coord", "noaa_enc", "relative_offset", "config_override", "auto_zone"] = Field(
        default="noaa_enc",
        description="How the mark coordinates were resolved.",
    )
    raw_reference: str = Field(default="", description="Original SI text snippet or ENC feature reference.")


class CourseAreaSpec(BaseModel):
    """Resolved spatial bounding box, marks, and optional hydraulic overrides for a regatta racing area."""

    regatta_slug: str = Field(default="", description="Regatta directory slug.")
    area_name: str = Field(default="", description="Human-readable racing area or waterway name.")
    boat_class_focus: str | None = Field(
        default=None,
        description="Optional class focus used to select a specific racing circle when SIs split circles by class.",
    )
    min_lat: float = Field(description="Southern bounding box latitude in signed decimal degrees.")
    max_lat: float = Field(description="Northern bounding box latitude in signed decimal degrees.")
    min_lon: float = Field(description="Western bounding box longitude in signed decimal degrees.")
    max_lon: float = Field(description="Eastern bounding box longitude in signed decimal degrees.")
    marks: list[CourseMarkLocation] = Field(
        default_factory=list,
        description="Resolved race course marks within or anchoring the bounding box.",
    )
    upstream_area_km2: float | None = Field(
        default=None,
        description="Optional explicit upstream tidal basin area in km^2 (overrides auto coarse DEM estimation).",
    )
    deep_channel_lag_min: float = Field(
        default=60.0,
        description="Maximum deep-channel current turn lag in minutes (saturating near 12 m depth).",
    )
    bbox_source: Literal["config_override", "si_marks", "si_coords", "venue_fallback"] = Field(
        default="venue_fallback",
        description="How the racing area bounding box was derived.",
    )
    warnings: list[str] = Field(default_factory=list, description="Non-fatal warnings during course area resolution.")


class ModeledVectorSample(BaseModel):
    """Modeled current vector at a specific local race-window timestamp."""

    slot: Literal["start", "mid", "finish"] = Field(description="Race-window snapshot slot: start, mid, or finish.")
    timestamp: str = Field(description="ISO-8601 timestamp with explicit local timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local time label (e.g., '12:00 EST').")
    speed_kts: float = Field(description="Modeled current speed in knots (>= 0).")
    set_deg: float | None = Field(
        default=None,
        description="Modeled current set direction in degrees true (direction water flows TOWARD), null when slack.",
    )
    set_cardinal: str = Field(default="", description="16-point compass set direction (e.g., 'NW', 'ESE').")
    stage: Literal["flood", "ebb", "slack"] = Field(default="slack", description="Local flow stage at this spot.")


class ModeledSpotCurrent(BaseModel):
    """Race-window modeled current summary for one course mark or channel/shoreline probe zone."""

    name: str = Field(description="Human-readable mark or zone name.")
    mark_id: str = Field(default="", description="Short mark label if this spot corresponds to a course mark.")
    latitude: float = Field(description="Signed decimal latitude.")
    longitude: float = Field(description="Signed decimal longitude.")
    depth_m: float = Field(description="Modeled bathymetry water depth in meters.")
    depth_ft: float = Field(description="Modeled bathymetry water depth in feet.")
    turn_lag_min: float = Field(default=0.0, description="Depth-dependent turn lag in minutes at this location.")
    samples: list[ModeledVectorSample] = Field(
        default_factory=list,
        description="Ordered Start, Mid-Race, and Finish modeled current vectors.",
    )
    peak_speed_kts: float = Field(default=0.0, description="Peak modeled speed (kt) during the race window.")
    peak_time_label: str = Field(default="", description="Local time label of peak modeled speed in the race window.")
    local_slack_time_label: str = Field(
        default="",
        description="Local time label of modeled slack/minimum speed during the race window, if any.",
    )


class ModeledCurrentSnapshotRef(BaseModel):
    """Reference to a rendered static PNG current map snapshot for an hour in the race window."""

    slot: str = Field(description="Snapshot slot identifier (e.g., '1200', '1300', or legacy 'start'/'mid'/'finish').")
    title: str = Field(description="Human-readable date and time title above the image (e.g., '2026-12-13 — 12:00 EST').")
    timestamp: str = Field(description="ISO-8601 timestamp with explicit local timezone offset.")
    local_time_label: str = Field(default="", description="Human-readable local time label.")
    tide_height_ft: float | None = Field(default=None, description="NOAA predicted tide height (ft MLLW) at snapshot.")
    tide_trend: str = Field(default="", description="Tide trend at snapshot ('rising', 'falling', or 'slack').")
    stage_label: str = Field(default="", description="Concise flow stage description at snapshot time.")
    image_path: str = Field(
        description="Relative path from briefings/ to the PNG snapshot (e.g., '../images/currents_2026-12-06_abcd1234_start.png')."
    )
    caption: str = Field(default="", description="Short caption explaining the snapshot.")


class ModeledCurrentFieldSummary(BaseModel):
    """Complete deterministic output of the 2D bathymetry current model for a race window."""

    model_version: str = Field(default="bathymetry_h53_v1", description="Hydraulic model identifier.")
    dem_source: str = Field(default="NOAA NCEI DEM_all", description="Source bathymetry DEM service.")
    regime: Literal["estuary_river", "open_bay_blended"] = Field(
        default="estuary_river",
        description="Detected domain hydraulic regime.",
    )
    area_name: str = Field(default="", description="Racing area name covered by this model.")
    bbox: tuple[float, float, float, float] = Field(
        description="Modeled bounding box as (min_lon, min_lat, max_lon, max_lat)."
    )
    grid_resolution_m: float = Field(description="Approximate grid cell size in meters.")
    wet_cell_count: int = Field(description="Number of active connected wet cells in the PDE domain.")
    tide_station_id: str = Field(default="", description="NOAA tide station ID used for 6-minute rate forcing.")
    bay_current_station_id: str = Field(
        default="",
        description="NOAA current prediction station ID used for open-boundary regional forcing.",
    )
    upstream_area_km2: float | None = Field(
        default=None,
        description="Upstream tidal basin area (km^2) applied at inland river boundary, if any.",
    )
    upstream_area_source: Literal["config", "auto_coarse_dem", "none"] = Field(
        default="none",
        description="Source of upstream_area_km2.",
    )
    deep_channel_lag_min: float = Field(
        default=60.0,
        description="Configured deep-channel turn lag (minutes) applied to depth-dependent lag curve.",
    )
    shallow_mean_kts: float = Field(
        default=0.0,
        description="Mean race-window speed (kt) across shallow nearshore water (0.5–2.5 m).",
    )
    deep_channel_mean_kts: float = Field(
        default=0.0,
        description="Mean race-window speed (kt) across deep channel water (top depth quartile).",
    )
    shoreline_relief_pct: float = Field(
        default=0.0,
        description="Estimated percentage current speed reduction in shallow water vs. deep channel.",
    )
    turn_lag_spread_min: float = Field(
        default=0.0,
        description="Difference in turn lag (minutes) between deep channel and shallow nearshore water.",
    )
    spot_currents: list[ModeledSpotCurrent] = Field(
        default_factory=list,
        description="Modeled race-window current summaries at resolved course marks and channel/shoreline zones.",
    )
    snapshot_images: list[ModeledCurrentSnapshotRef] = Field(
        default_factory=list,
        description="Static PNG current map snapshots (Start, Mid-Race, Finish) for the detailed Tides & Currents page.",
    )
    disclaimer: str = Field(
        default=(
            "Bathymetry-modeled current estimates (unvalidated by an in-course meter; planning illustration only, "
            "not for navigation). Confirm actual set/drift on the water before the start."
        ),
        description="Explicit model-estimate caveat.",
    )
    warnings: list[str] = Field(default_factory=list, description="Non-fatal warnings from DEM, ENC, or solver steps.")


class TacticalTideCurrentAnalysis(BaseModel):
    """Four-section Tactical Tide & Current Brief."""

    race_window_timeline: str = ""
    starting_strategy_and_line_bias: str = ""
    upwind_downwind_relief_strategy: str = ""
    observed_vs_predicted_anomaly: str = ""


class TidalCurrentBriefing(BaseModel):
    """Structured NOAA CO-OPS tidal and current payload plus tactical race-day synthesis."""

    provider: str = Field(default="noaa_coops", description="Tide & current data provider identifier.")
    query_lat: float = Field(description="Signed decimal latitude queried.")
    query_lon: float = Field(description="Signed decimal longitude queried.")
    race_date: str = Field(description="Canonical ISO race date (YYYY-MM-DD).")
    timezone: str = Field(default="America/New_York", description="IANA timezone identifier for local timestamps.")
    window_start: str = Field(description="ISO-8601 local start timestamp of the racing window.")
    window_end: str = Field(description="ISO-8601 local end timestamp of the racing window.")
    window_start_hhmm: str = Field(default="09:00", description="Local HH:MM start of the racing window.")
    window_end_hhmm: str = Field(default="16:30", description="Local HH:MM end of the racing window.")
    fetched_at: str = Field(description="ISO-8601 timestamp with local timezone offset when data was retrieved.")
    tide_station: NOAAStationInfo | None = Field(
        default=None,
        description="Nearest NOAA CO-OPS tide prediction station.",
    )
    tide_events: list[TideEvent] = Field(
        default_factory=list,
        description="Predicted High/Low tide events (MLLW, feet) for the race date.",
    )
    current_stations: list[CurrentStationPredictions] = Field(
        default_factory=list,
        description="Predictions for up to the 2 nearest distinct NOAA current prediction stations.",
    )
    current_proximity_threshold_nm: float = Field(
        default=0.25,
        description="Distance threshold in nautical miles distinguishing local on-course vs. distant current stations.",
    )
    has_local_current_station: bool = Field(
        default=False,
        description="True when at least one current prediction station lies within current_proximity_threshold_nm.",
    )
    nearest_current_distance_nm: float | None = Field(
        default=None,
        description="Haversine distance in nautical miles to the nearest NOAA current prediction station.",
    )
    tactical_weighting: Literal[
        "current_and_tide",
        "bathymetry_modeled_current",
        "tide_primary_current_summary",
    ] = Field(
        default="current_and_tide",
        description=(
            "Tactical synthesis weighting: 'current_and_tide' when a current station is within 0.25 nm; "
            "'bathymetry_modeled_current' when no station is within 0.25 nm and a boat-briefing 2D bathymetry "
            "current model is available; 'tide_primary_current_summary' otherwise."
        ),
    )
    modeled_currents: ModeledCurrentFieldSummary | None = Field(
        default=None,
        description="Optional 2D bathymetry-modeled spatial current summary and static map snapshots (boat briefings).",
    )
    live_nowcast: LiveCurrentObservation | None = Field(
        default=None,
        description="Latest live PORTS current observation if a meter is within 15 nm and race_date is today.",
    )
    tactical_analysis: TacticalTideCurrentAnalysis | None = Field(
        default=None,
        description="Gemini-synthesized four-section Tactical Tide & Current Brief.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-fatal warnings, cache fallbacks, or NOAA API error messages.",
    )


class CompetitorFeedbackNote(BaseModel):
    """Structured coaching summary of one competitor debrief submission."""

    boat_name: str
    day_number: int | None = None
    race_date: str | None = None
    source_file: str = ""
    author: str = ""
    crew_summary: str = ""
    conditions_observed: str = ""
    race_highlights: list[str] = Field(default_factory=list)
    key_takeaways: list[str] = Field(default_factory=list)


class CompetitorFeedbackSection(BaseModel):
    """Synthesized competitor feedback section for post-race (Day N) and pre-race (Days 1..N-1) briefings."""

    scope: Literal["race_day", "previous_days"] = Field(
        default="race_day",
        description="'race_day' for end_of_day debriefs; 'previous_days' for cumulative prior-day lessons on pre_day Day 2+.",
    )
    days_covered: list[int] = Field(
        default_factory=list,
        description="Sorted 1-based race day numbers covered by the loaded feedback files (populated deterministically).",
    )
    target_date: str | None = Field(
        default=None,
        description="ISO date (YYYY-MM-DD) of the briefing target day.",
    )
    submissions_count: int = Field(
        default=0,
        description="Total competitor feedback files incorporated (populated deterministically).",
    )
    source_files: list[str] = Field(
        default_factory=list,
        description="List of feedback filenames loaded from regattas/<slug>/feedback/ (populated deterministically).",
    )
    summary: str = Field(
        default="",
        description="Concise synthesis tying competitor on-water observations to official standings and tactical priorities.",
    )
    observed_conditions: list[str] = Field(
        default_factory=list,
        description="Consolidated on-water wind, shift, puff, current, and local course observations.",
    )
    tactical_and_execution_themes: list[str] = Field(
        default_factory=list,
        description="Synthesized themes across starts, line bias, upwind/downwind lanes, trim, boat speed, and traffic.",
    )
    coaching_recommendations: list[str] = Field(
        default_factory=list,
        description="Actionable coaching adjustments and priorities to carry into the next/upcoming race day.",
    )
    competitor_notes: list[CompetitorFeedbackNote] = Field(
        default_factory=list,
        description="Attributed per-boat / per-day debrief entries.",
    )


class CompetitorFeedbackDraft(BaseModel):
    """Slim Stage 2 LLM schema for competitor feedback."""

    summary: str = ""
    observed_conditions: list[str] = Field(default_factory=list)
    tactical_and_execution_themes: list[str] = Field(default_factory=list)
    coaching_recommendations: list[str] = Field(default_factory=list)
    competitor_notes: list[CompetitorFeedbackNote] = Field(default_factory=list)


class BoatSetupCommentaryDraft(BaseModel):
    """Slim Stage 2 LLM schema for boat setup commentary."""

    setup_headline: str = ""
    dock_out_rig_plan: list[str] = Field(default_factory=list)
    on_water_transition_plan: list[str] = Field(default_factory=list)
    sail_and_crew_setup: list[str] = Field(default_factory=list)


class BoatSetupBriefing(BaseModel):
    """Structured pre-race boat setup & tuning recommendations linked from a boat's configuration and tuning guide."""

    boat_name: str = Field(description="Configured boat name linked from regattas.csv.")
    boat_class: str = Field(default="", description="Configured boat class (e.g., 'J/105').")
    sail_number: str = Field(default="", description="Optional boat sail number.")
    tuning_guide_title: str = Field(default="", description="Title of the linked tuning guide.")
    sailmaker: str = Field(default="", description="Sailmaker / tuning guide publisher.")
    hull_variant_selected: str = Field(default="", description="Static hull variant applied, if any.")
    sail_selection_summary: str = Field(
        default="",
        description="Dynamic wind-driven sail/suite/batten selection summary for the forecast wind strength.",
    )
    rig_gauge_type: str = Field(default="", description="Rig tension gauge specified by the tuning guide or boat config.")
    source_pdf: str = Field(default="", description="Source tuning guide PDF filename.")
    custom_notes: str = Field(default="", description="Boat-specific tuning/calibration notes from boat config.")
    forecast_matched: bool = Field(
        default=False,
        description="True when matched against a live weather forecast; False when showing base rig & quick-tune reference.",
    )
    forecast_wind_summary: str = Field(
        default="",
        description="Concise summary of the forecast wind range and trend used for matching.",
    )
    wind_analysis: ForecastWindAnalysis | None = Field(
        default=None,
        description="Deterministic race-window wind analysis and detected wind patterns.",
    )
    setup_headline: str = Field(
        default="",
        description="Gemini-synthesized 2-3 sentence dock-out setup call.",
    )
    dock_out_rig_plan: list[str] = Field(
        default_factory=list,
        description="Gemini-synthesized dock-side rig & setup checklist.",
    )
    on_water_transition_plan: list[str] = Field(
        default_factory=list,
        description="Gemini-synthesized on-water trim/rig adaptation plan for forecast patterns.",
    )
    sail_and_crew_setup: list[str] = Field(
        default_factory=list,
        description="Gemini-synthesized sail selection, trim, and crew placement highlights.",
    )
    recommended_sails: list[SailSelectionRule] = Field(
        default_factory=list,
        description="Deterministically matched wind-strength sail / suite / batten selection rules.",
    )
    base_rig_setup: BaseRigSetup | None = Field(
        default=None,
        description="Static/base rig measurements and dockside reference settings from the tuning guide.",
    )
    primary_band: WindConditionSetup | None = Field(
        default=None,
        description="Primary tuning guide wind band matching forecast warning-signal / dominant wind.",
    )
    transition_bands: list[WindConditionSetup] = Field(
        default_factory=list,
        description="Additional wind bands crossed during the race window (or alternate hull/sail-crossover bands).",
    )
    matched_patterns: list[MatchedPatternGuidance] = Field(
        default_factory=list,
        description="Tuning guide pattern rules deterministically matched against detected forecast wind patterns.",
    )
    reference_bands: list[WindConditionSetup] = Field(
        default_factory=list,
        description="Full Quick-Tune reference bands (populated when forecast_matched is False).",
    )
    availability_note: str = Field(
        default="",
        description="Explicit note when forecast wind is unavailable or multiple hull/sail variants are displayed.",
    )


class TelemetryTrackMapRef(BaseModel):
    """Reference to a rendered static PNG GPS track map for a race."""

    race_label: str = ""
    title: str = ""
    image_path: str = ""
    caption: str = ""


class TelemetryChartPoint(BaseModel):
    """Downsampled time-series telemetry point for interactive SVG charts."""

    elapsed_sec: float = 0.0
    local_time_label: str = ""
    sog_kts: float = 0.0
    hdg_true: float = 0.0
    cog: float = 0.0
    drift_deg: float | None = None
    heel: float = 0.0
    trim: float = 0.0
    leg_label: str = ""
    latitude: float | None = None
    longitude: float | None = None


class TelemetryMarkRounding(BaseModel):
    """Detected closest approach / rounding of a resolved course mark."""

    mark_id: str
    mark_name: str = ""
    timestamp: str = ""
    local_time_label: str = ""
    elapsed_sec: float = 0.0
    distance_m: float = 0.0
    sog_kts: float = 0.0
    hdg_true: float = 0.0


class TelemetryManeuver(BaseModel):
    """Detected tack, gybe, mark rounding, or major course change."""

    timestamp: str
    local_time_label: str = ""
    elapsed_sec: float = 0.0
    maneuver_type: Literal["tack", "gybe", "mark_rounding", "course_change"] = "tack"
    mark_id: str = ""
    hdg_before: float = 0.0
    hdg_after: float = 0.0
    turn_angle_deg: float = 0.0
    entry_sog_kts: float = 0.0
    min_sog_kts: float = 0.0
    exit_sog_kts: float = 0.0
    speed_loss_kts: float = 0.0
    recovery_sec: float | None = None
    heel_before: float = 0.0
    heel_after: float = 0.0


class TelemetryLegSummary(BaseModel):
    """Leg-by-leg performance summary between detected marks or start/finish."""

    leg_number: int
    leg_label: str
    start_time_label: str = ""
    end_time_label: str = ""
    duration_sec: float = 0.0
    distance_sailed_nm: float = 0.0
    rhumb_distance_nm: float | None = None
    distance_ratio: float | None = None
    avg_sog_kts: float = 0.0
    p90_sog_kts: float = 0.0
    max_sog_kts: float = 0.0
    pct_above_target: float | None = None
    avg_abs_heel_deg: float = 0.0
    p90_abs_heel_deg: float = 0.0
    avg_trim_deg: float = 0.0
    median_drift_deg: float | None = None
    maneuvers_count: int = 0


class TelemetryStartMetrics(BaseModel):
    """Start-window execution metrics (-60s to +60s around race start)."""

    start_timestamp: str = ""
    local_start_label: str = ""
    sog_at_start_kts: float = 0.0
    pre_start_min_sog_kts: float = 0.0
    pre_start_max_sog_kts: float = 0.0
    sog_plus_30s_kts: float = 0.0
    accel_30s_kts: float = 0.0
    hdg_at_start: float = 0.0
    drift_at_start_deg: float | None = None
    anomaly_flag: str = ""
    notes: str = ""


class TelemetryRaceSummary(BaseModel):
    """Deterministic per-race analytics reconstructed from Vakaros GPS/IMU telemetry."""

    race_index: int
    race_label: str
    course_name: str = ""
    marks_sequence: list[str] = Field(default_factory=list)
    detection_source: Literal["auto", "sidecar"] = "auto"
    start_timestamp: str
    finish_timestamp: str
    start_local_label: str = ""
    finish_local_label: str = ""
    duration_sec: float = 0.0
    distance_sailed_nm: float = 0.0
    rhumb_distance_nm: float | None = None
    distance_ratio: float | None = None
    avg_sog_kts: float = 0.0
    p90_sog_kts: float = 0.0
    max_sog_kts: float = 0.0
    target_speed_kts: float | None = None
    pct_above_target: float | None = None
    avg_abs_heel_deg: float = 0.0
    p90_abs_heel_deg: float = 0.0
    port_board_pct: float = 0.0
    stbd_board_pct: float = 0.0
    port_avg_sog_kts: float | None = None
    stbd_avg_sog_kts: float | None = None
    avg_trim_deg: float = 0.0
    median_abs_drift_deg: float | None = None
    max_abs_drift_deg: float | None = None
    tacks_count: int = 0
    gybes_count: int = 0
    roundings_count: int = 0
    avg_tack_speed_loss_kts: float | None = None
    avg_tack_recovery_sec: float | None = None
    start_metrics: TelemetryStartMetrics | None = None
    mark_roundings: list[TelemetryMarkRounding] = Field(default_factory=list)
    legs: list[TelemetryLegSummary] = Field(default_factory=list)
    maneuvers: list[TelemetryManeuver] = Field(default_factory=list)
    chart_points: list[TelemetryChartPoint] = Field(default_factory=list)
    track_map: TelemetryTrackMapRef | None = None
    notes: str = ""


class TelemetryDockBreak(BaseModel):
    """Detected stationary/dock break excluded from active racing averages."""

    start_local_label: str
    end_local_label: str
    duration_min: float
    latitude: float
    longitude: float


class RaceTelemetryBriefing(BaseModel):
    """Complete deterministic post-race Vakaros telemetry payload plus coach synthesis."""

    source_system: str = "Vakaros Atlas"
    boat_name: str = ""
    race_date: str = ""
    timezone: str = "America/New_York"
    source_files: list[str] = Field(default_factory=list)
    sidecar_used: bool = False
    sidecar_file: str = ""
    recording_start: str = ""
    recording_end: str = ""
    recording_duration_min: float = 0.0
    sample_rate_hz: float = 2.0
    total_samples: int = 0
    total_distance_nm: float = 0.0
    active_racing_min: float = 0.0
    racing_distance_nm: float = 0.0
    overall_avg_sog_kts: float = 0.0
    overall_max_sog_kts: float = 0.0
    total_maneuvers: int = 0
    avg_tack_speed_loss_kts: float | None = None
    peak_abs_drift_deg: float | None = None
    target_speed_kts: float | None = None
    dock_breaks: list[TelemetryDockBreak] = Field(default_factory=list)
    races: list[TelemetryRaceSummary] = Field(default_factory=list)
    headline_summary: str = ""
    execution_highlights: list[str] = Field(default_factory=list)
    coaching_observations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class RaceTelemetryCommentaryDraft(BaseModel):
    """Slim Stage 2 LLM schema for post-race telemetry commentary."""

    headline_summary: str = ""
    execution_highlights: list[str] = Field(default_factory=list)
    coaching_observations: list[str] = Field(default_factory=list)


class RegattaBriefing(BaseModel):
    """Top-level structured output generated by the Gemini Morning Briefing Agent."""

    regatta_id: str = Field(description="Regatta identifier from regattas.csv.")
    regatta_name: str = Field(description="Regatta name.")
    provider: str = Field(default="yachtscoring", description="Regatta management platform provider.")
    event_url: str = Field(description="URL to the regatta event page.")
    phase: BriefingPhase = Field(description="Briefing phase: pre_regatta, pre_day, or end_of_day.")
    generated_at: str = Field(
        description="ISO-8601 generation timestamp with explicit local timezone offset."
    )
    target_date: str | None = Field(
        default=None,
        description="ISO date (YYYY-MM-DD) of the specific race day this briefing targets, if applicable.",
    )
    day_number: int | None = Field(
        default=None,
        description="1-based racing day number for pre_day or end_of_day briefings.",
    )
    total_race_days: int | None = Field(
        default=None,
        description="Total scheduled race days in the regatta or series.",
    )
    boat_class_focus: str | None = Field(
        default=None,
        description="Optional class focus configured for this briefing.",
    )
    boat_name_focus: str | None = Field(
        default=None,
        description="Optional boat name highlighted in this briefing.",
    )
    headline: str = Field(description="Short, punchy title for this briefing.")
    executive_summary: str = Field(
        description="2-4 sentence executive overview tailored to the briefing phase."
    )
    regatta_summary: RegattaSummary = Field(description="Core regatta dates, schedule, and venue coordinates.")
    fleet_summary: FleetSummary | None = Field(
        default=None,
        description="Summary of the entered fleet/boats for the designated class (pre_regatta briefings only).",
    )
    previous_day_summary: str = Field(
        default="",
        description="Dedicated recap of the previous completed race day(s) for Day 2+ pre_day briefings only (keep out of executive_summary).",
    )
    course_info: CourseInfo | None = Field(
        default=None,
        description="Marks list, course configurations, and course diagram references for race planning.",
    )
    weather_briefing: WeatherBriefing | None = Field(
        default=None,
        description="Pre-race or next-day lookahead 15-minute sailing weather forecast, tactical notes, and active alerts.",
    )
    daily_weather: DailyWeatherBriefing | None = Field(
        default=None,
        description=(
            "Daily aggregated weather data (temperature, precipitation, wind) for scheduled "
            "regatta days from One Call API 4.0 timeline/1day (pre_regatta briefings only)."
        ),
    )
    tidal_current_briefing: TidalCurrentBriefing | None = Field(
        default=None,
        description="NOAA CO-OPS tides, current turns/hourly curve, live PORTS nowcast, and 4-section tactical brief.",
    )
    boat_setup_briefing: BoatSetupBriefing | None = Field(
        default=None,
        description="Pre-race boat setup & tuning recommendations matched from the linked boat's tuning guide and wind forecast (populated for pre_day briefings only).",
    )
    strategic_considerations: StrategicConsiderations | None = Field(
        default=None,
        description=(
            "Coach-authored pre-race written race plan, process goals, and boats to watch "
            "(populated for pre_day briefings only)."
        ),
    )
    plan_execution_review: PlanExecutionReview | None = Field(
        default=None,
        description=(
            "Post-race review measuring execution against Day N's morning written race plan and process goals "
            "(populated for end_of_day briefings when a same-day pre_day plan exists)."
        ),
    )
    race_telemetry: RaceTelemetryBriefing | None = Field(
        default=None,
        description=(
            "Deterministic Vakaros GPS/IMU post-race telemetry summary, leg/maneuver metrics, track maps, "
            "and coaching commentary (populated for end_of_day boat briefings when telemetry exists)."
        ),
    )
    next_day_logistics: LogisticsChecklist = Field(
        description="Structured racer logistics for the upcoming race day (or regatta preparation)."
    )
    action_items: list[str] = Field(
        default_factory=list,
        description="Ordered, actionable checklist items for skipper and crew before leaving the dock or after racing.",
    )
    results_recap: list[DivisionStandingSummary] = Field(
        default_factory=list,
        description="Division standings summary (populated for end_of_day and Day 2+ pre_day briefings when results exist).",
    )
    competitor_feedback: CompetitorFeedbackSection | None = Field(
        default=None,
        description=(
            "Synthesized competitor on-water feedback (current race day on end_of_day; "
            "all previous completed race days on Day 2+ pre_day briefings)."
        ),
    )
    post_race_deadlines: list[str] = Field(
        default_factory=list,
        description="Time-sensitive post-race deadlines (protests, penalty forms, scoring inquiries, hearings).",
    )
    next_day_preview: str = Field(
        default="",
        description="Preview of the next scheduled race day (or final wrap-up/awards summary if final day).",
    )
    data_warnings: list[str] = Field(
        default_factory=list,
        description="Explicit warnings about missing documents, unposted results, scanned PDFs, or coordinate fallbacks.",
    )
    sources_used: list[str] = Field(
        default_factory=list,
        description="List of documents, web pages, and tools used to produce this briefing.",
    )


class CourseInfoDraft(BaseModel):
    """Slim LLM-authored course info schema (diagram_images are attached deterministically in Python)."""

    course_area: str = ""
    course_selection_procedure: str = ""
    marks_list: list[CourseMark] = Field(default_factory=list)
    course_descriptions: list[str] = Field(default_factory=list)


class WeatherCommentaryDraft(BaseModel):
    """Slim Stage 2 LLM schema for weather commentary."""

    headline_summary: str = ""
    tactical_notes: list[str] = Field(default_factory=list)


class RegattaBriefingSynthesis(BaseModel):
    """Slim Stage 2 Structured Outputs schema for Gemini.

    Excludes large deterministically-attached telemetry arrays (15-min weather timelines, alerts,
    NOAA station/tide/current arrays, and course diagram refs) so Gemini's constrained-decoding
    grammar stays compact and fast. Converted into `RegattaBriefing` in Python after Stage 2.
    """

    regatta_id: str
    regatta_name: str
    provider: str = "yachtscoring"
    event_url: str
    phase: BriefingPhase
    generated_at: str
    target_date: str | None = None
    day_number: int | None = None
    total_race_days: int | None = None
    boat_class_focus: str | None = None
    boat_name_focus: str | None = None
    headline: str
    executive_summary: str
    regatta_summary: RegattaSummary
    fleet_summary: FleetSummary | None = None
    previous_day_summary: str = ""
    course_info: CourseInfoDraft | None = None
    weather_commentary: WeatherCommentaryDraft | None = None
    tidal_tactical_analysis: TacticalTideCurrentAnalysis | None = None
    boat_setup_commentary: BoatSetupCommentaryDraft | None = None
    strategic_considerations: StrategicConsiderationsDraft | None = None
    plan_execution_review: PlanExecutionReviewDraft | None = None
    telemetry_commentary: RaceTelemetryCommentaryDraft | None = None
    next_day_logistics: LogisticsChecklist
    action_items: list[str] = Field(default_factory=list)
    results_recap: list[DivisionStandingSummary] = Field(default_factory=list)
    competitor_feedback: CompetitorFeedbackDraft | None = None
    post_race_deadlines: list[str] = Field(default_factory=list)
    next_day_preview: str = ""
    data_warnings: list[str] = Field(default_factory=list)
    sources_used: list[str] = Field(default_factory=list)

    def to_regatta_briefing(self) -> RegattaBriefing:
        """Convert this slim LLM synthesis draft into the full RegattaBriefing model."""
        course_info = (
            CourseInfo(
                course_area=self.course_info.course_area,
                course_selection_procedure=self.course_info.course_selection_procedure,
                marks_list=list(self.course_info.marks_list),
                course_descriptions=list(self.course_info.course_descriptions),
            )
            if self.course_info is not None
            else None
        )
        competitor_feedback = (
            CompetitorFeedbackSection(
                summary=self.competitor_feedback.summary,
                observed_conditions=list(self.competitor_feedback.observed_conditions),
                tactical_and_execution_themes=list(self.competitor_feedback.tactical_and_execution_themes),
                coaching_recommendations=list(self.competitor_feedback.coaching_recommendations),
                competitor_notes=list(self.competitor_feedback.competitor_notes),
            )
            if self.competitor_feedback is not None
            else None
        )
        strategic_considerations = (
            StrategicConsiderations(
                coach_overview=self.strategic_considerations.coach_overview,
                start_strategy=list(self.strategic_considerations.start_strategy),
                beat_plan=list(self.strategic_considerations.beat_plan),
                run_plan=list(self.strategic_considerations.run_plan),
                process_goals=list(self.strategic_considerations.process_goals),
                boats_to_watch=[b.model_copy(deep=True) for b in self.strategic_considerations.boats_to_watch],
            )
            if self.strategic_considerations is not None
            else None
        )
        plan_execution_review = (
            PlanExecutionReview(
                overall_execution_summary=self.plan_execution_review.overall_execution_summary,
                start_execution=self.plan_execution_review.start_execution,
                beat_execution=self.plan_execution_review.beat_execution,
                run_execution=self.plan_execution_review.run_execution,
                process_goal_checks=[
                    c.model_copy(deep=True) for c in self.plan_execution_review.process_goal_checks
                ],
                carry_forward_focus=list(self.plan_execution_review.carry_forward_focus),
            )
            if self.plan_execution_review is not None
            else None
        )
        return RegattaBriefing(
            regatta_id=self.regatta_id,
            regatta_name=self.regatta_name,
            provider=self.provider,
            event_url=self.event_url,
            phase=self.phase,
            generated_at=self.generated_at,
            target_date=self.target_date,
            day_number=self.day_number,
            total_race_days=self.total_race_days,
            boat_class_focus=self.boat_class_focus,
            boat_name_focus=self.boat_name_focus,
            headline=self.headline,
            executive_summary=self.executive_summary,
            regatta_summary=self.regatta_summary,
            fleet_summary=self.fleet_summary,
            previous_day_summary=self.previous_day_summary,
            course_info=course_info,
            weather_briefing=None,
            daily_weather=None,
            tidal_current_briefing=None,
            boat_setup_briefing=None,
            strategic_considerations=strategic_considerations,
            plan_execution_review=plan_execution_review,
            race_telemetry=None,
            next_day_logistics=self.next_day_logistics,
            action_items=list(self.action_items),
            results_recap=list(self.results_recap),
            competitor_feedback=competitor_feedback,
            post_race_deadlines=list(self.post_race_deadlines),
            next_day_preview=self.next_day_preview,
            data_warnings=list(self.data_warnings),
            sources_used=list(self.sources_used),
        )


class RegattaScheduleExtraction(BaseModel):
    """Lightweight structured schedule extracted from NOR/SIs to plan multi-day briefings."""

    regatta_name: str
    start_date: str | None = None
    end_date: str | None = None
    timezone: str = "America/New_York"
    race_days: list[RaceDaySchedule] = Field(default_factory=list)


class EventPageMetadata(BaseModel):
    """Structured metadata scraped from the regatta website overview page."""

    provider: str
    regatta_id: str
    event_url: str
    page_title: str = ""
    raw_header_text: str = ""
    notices: list[str] = Field(default_factory=list)
    scraped_at: str = ""
    warnings: list[str] = Field(default_factory=list)


class DivisionResultTable(BaseModel):
    """Parsed results table for a single division from race_extract.py Markdown output."""

    division: str
    source_file: str = ""
    headers: list[str] = Field(default_factory=list)
    rows: list[dict[str, str]] = Field(default_factory=list)
    boats_count: int = 0
    races_completed: int = 0


class ResultsExtractionResult(BaseModel):
    """Aggregated race results for a regatta."""

    regatta_id: str
    provider: str
    results_url: str = ""
    extracted_at: str = ""
    divisions: list[DivisionResultTable] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class BoatEntry(BaseModel):
    """A single boat entered on the regatta scratch sheet (entry list, no race scores)."""

    sail_number: str = ""
    boat_name: str = ""
    owner_skipper: str = ""
    yacht_club: str = ""
    home_port: str = ""
    boat_type: str = ""
    length: str = ""
    rating: str = ""


class StartingSequenceEntry(BaseModel):
    """A single row from the regatta's initial starting sequence table."""

    start_number: str = ""
    division: str = ""
    rating_system: str = ""


class FleetDivisionEntries(BaseModel):
    """All boats entered in a single division on the scratch sheet."""

    division: str
    boats_count: int = 0
    entries: list[BoatEntry] = Field(default_factory=list)


class FleetEntriesResult(BaseModel):
    """Aggregated scratch sheet / entered fleet data for a regatta (no race results)."""

    regatta_id: str
    provider: str
    scratch_sheet_url: str = ""
    extracted_at: str = ""
    starting_sequence: list[StartingSequenceEntry] = Field(default_factory=list)
    divisions: list[FleetDivisionEntries] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
