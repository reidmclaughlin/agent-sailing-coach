import hashlib
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pymupdf
import pymupdf4llm
from google import genai
from google.genai import types

from src.models.boat import (
    TUNING_PROFILE_SCHEMA_VERSION,
    BoatConfig,
    ConditionPatternRule,
    DetectedWindPattern,
    ForecastWindAnalysis,
    MatchedPatternGuidance,
    SailSelectionRule,
    TuningGuideProfile,
    WindConditionSetup,
)
from src.models.briefing import BoatSetupBriefing, WeatherBriefing, WeatherTimelineStep
from src.models.regatta import sanitize_filename
from src.tools.boats import normalize_alnum

DEFAULT_TUNING_MODEL = "gemini-3.6-flash"
FALLBACK_TUNING_MODELS = ("gemini-3.5-flash", "gemini-3.7-flash", "gemini-3.8-flash")
MIN_EXTRACTED_PDF_CHARS = 20
MAX_GUIDE_MARKDOWN_CHARS = 90000

BUILDING_DELTA_KTS = 3.0
DYING_DELTA_KTS = -3.0
GUST_SPREAD_THRESHOLD_KTS = 4.0
GUST_RATIO_THRESHOLD = 1.25
SHIFT_OSCILLATING_SPAN_DEG = 20
SHIFT_PERSISTENT_NET_DEG = 15
SHIFT_REVERSAL_STEP_DEG = 8

_TRANSIENT_TOKENS = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND")


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def tuning_cache_dir(boats_dir: Path) -> Path:
    """Return the shared cache directory for converted tuning guide Markdown and JSON profiles."""
    return boats_dir / "_cache" / "tuning_guides"


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                return "\n".join(lines[idx + 1 :]).lstrip("\n")
    return text


def convert_tuning_guide_pdf_to_markdown(
    pdf_path: Path,
    cache_dir: Path,
    *,
    refresh: bool = False,
) -> tuple[Path, str, str, bool, list[str]]:
    """Stage A: Deterministically convert a tuning guide PDF to cached Markdown with YAML frontmatter.

    Returns `(md_path, markdown_body, pdf_sha256, cache_hit, warnings)`.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    pdf_sha = compute_file_sha256(pdf_path)
    cache_stem = f"{sanitize_filename(pdf_path.stem)}_{pdf_sha[:12]}"
    md_path = cache_dir / f"{cache_stem}.md"
    warnings: list[str] = []

    if not refresh and md_path.exists():
        raw_cached = md_path.read_text(encoding="utf-8", errors="replace")
        body = _strip_frontmatter(raw_cached).strip()
        if len(body) >= MIN_EXTRACTED_PDF_CHARS:
            return md_path, body, pdf_sha, True, warnings

    is_text_source = pdf_path.suffix.lower() in (".md", ".markdown", ".txt")
    page_count = 0
    if is_text_source:
        raw_text = pdf_path.read_text(encoding="utf-8", errors="replace")
        extracted_md = _strip_frontmatter(raw_text).strip()
    else:
        try:
            pdf_doc = pymupdf.open(str(pdf_path))
            try:
                page_count = len(pdf_doc)
            finally:
                pdf_doc.close()
        except Exception:
            page_count = 0

        extracted_md = pymupdf4llm.to_markdown(str(pdf_path)).strip()
    if len(extracted_md) < MIN_EXTRACTED_PDF_CHARS:
        kind = "file" if is_text_source else "PDF"
        warn = (
            f"Tuning guide {kind} '{pdf_path.name}' yielded fewer than {MIN_EXTRACTED_PDF_CHARS} characters; "
            "it may be empty or a scanned image without embedded text."
        )
        warnings.append(warn)

    converted_at = datetime.now().astimezone().isoformat()
    safe_name = pdf_path.name.replace('"', '\\"')
    frontmatter = (
        "---\n"
        f'source_pdf: "{safe_name}"\n'
        f'pdf_sha256: "{pdf_sha}"\n'
        f"page_count: {page_count}\n"
        f'converted_at: "{converted_at}"\n'
        "---\n\n"
    )
    full_md = frontmatter + (extracted_md or "*No extractable text found in tuning guide PDF.*") + "\n"
    md_path.write_text(full_md, encoding="utf-8")
    return md_path, extracted_md, pdf_sha, False, warnings


def _build_extraction_prompt(
    markdown_text: str,
    pdf_name: str,
    boat_class_hint: str = "",
    sailmaker_hint: str = "",
) -> str:
    body = markdown_text
    if len(body) > MAX_GUIDE_MARKDOWN_CHARS:
        body = body[:MAX_GUIDE_MARKDOWN_CHARS] + "\n\n...[truncated]..."

    return (
        "Extract a complete, faithful structured `TuningGuideProfile` JSON from the sailing tuning guide Markdown below.\n"
        "CRITICAL EXTRACTION RULES:\n"
        "1. Preserve EVERY numeric rig tension, Loos gauge number, caliper turnbuckle distance (port/stbd), "
        "incremental and cumulative turn offset from base, headstay sag, mast butt, "
        "forestay length, and trim measurement exactly as stated in the guide. Never invent numbers.\n"
        "2. Distinguish STATIC HULL VARIANTS vs DYNAMIC SAIL SUITES:\n"
        "   - If the guide gives dual rig numbers for hull construction (e.g., Doyle 'New Scrim Boats' vs 'Old Pre-Scrim Boats' "
        "shown as `38 (47)`), populate `available_hull_variants` and emit SEPARATE `WindConditionSetup` entries for each hull "
        "variant with `hull_variant` set cleanly (e.g., `'New Scrim Boats'` and `'Old Pre-Scrim Boats'`), keeping `sail_suite='All'`.\n"
        "   - If the guide gives separate rig/trim rows for different sail suites carried aboard (e.g., North Sails 'AP Sails' vs "
        "'Heavy Air Sails'), populate `available_sail_suites` and emit SEPARATE `WindConditionSetup` entries for each sail suite "
        "with `sail_suite` set cleanly (e.g., `'AP Sails'` and `'Heavy Air Sails'`).\n"
        "3. SAIL SELECTION RULES (`sail_selection_rules`): Extract every wind-strength rule for selecting sails, sail suites, "
        "or battens carried aboard — e.g., heavy vs light top full-length batten (such as > 10 kt), AP Sails vs Heavy Air Sails "
        "crossover wind ranges, or jib/spinnaker choices by wind speed.\n"
        "4. WIND CONDITION PROFILES (`wind_profiles`): For every wind speed band in the guide (e.g., 0-6, 6-10, 10-14, 14-18, 18+ "
        "or Light 2-10, Medium 10-20, Heavy 20+), populate `wind_min_kts`, `wind_max_kts` (null for open-ended like 18+/20+), "
        "`rig_settings`, `mainsail_setup`, `jib_setup`, `downwind_setup`, `crew_weight_placement`, and `source_section`.\n"
        "   Consolidate prose trim sections (mainsail, jib, spinnaker/downwind, crew weight) into the corresponding wind bands so "
        "each band gives an actionable complete setup.\n"
        "5. WIND & SEA-STATE CONDITION PATTERNS (`condition_patterns`): Extract every explicit dynamic wind pattern, sea-state "
        "condition, or knot-threshold rule described in the guide using the appropriate `pattern_type`:\n"
        "   - `building_breeze`: what to adjust when breeze builds over a beat or race day (e.g., tighter halyard next beat, increasing backstay/rig tension).\n"
        "   - `dying_breeze`: what to ease when breeze drops.\n"
        "   - `gusty_puffy`: puff & lull handling (e.g., set halyard for lulls and play cunningham in puffs, traveler play vs vang sheeting).\n"
        "   - `steady_breeze`: steady pressure trim notes.\n"
        "   - `shifty_oscillating`: shift/acceleration handling.\n"
        "   - `chop_or_waves`: choppy/lumpy water setup (e.g., open top batten 5 deg, fuller entry, traveler vs mainsheet).\n"
        "   - `flat_water`: flat water pointing setup.\n"
        "   - `speed_threshold`: specific knot-triggered transitions (e.g., heavy top batten > 10 kt, leeward mast sag < 12 kt or 1 inch < 9 kt, "
        "bypass jib turning block in light/moderate vs use in heavy air, headstay max length up to 20 kt, cunningham thresholds).\n"
        "   Populate `wind_min_kts` / `wind_max_kts` on any pattern rule that applies to a specific wind speed range.\n\n"
        f"Source PDF Filename: {pdf_name}\n"
        f"Boat Class Hint: {boat_class_hint or 'Infer from document'}\n"
        f"Sailmaker Hint: {sailmaker_hint or 'Infer from document'}\n\n"
        f"Tuning Guide Markdown:\n{body}"
    )


def _parse_profile_response(response: Any) -> TuningGuideProfile:
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, TuningGuideProfile):
        return parsed
    if isinstance(parsed, dict):
        return TuningGuideProfile.model_validate(parsed)
    raw_text = (getattr(response, "text", None) or "").strip()
    if not raw_text:
        raise ValueError("Empty structured response from Gemini when extracting TuningGuideProfile.")
    return TuningGuideProfile.model_validate_json(raw_text)


def extract_tuning_guide_profile(
    pdf_path: Path,
    cache_dir: Path,
    *,
    boat_class_hint: str = "",
    sailmaker_hint: str = "",
    client: Any | None = None,
    model: str | None = None,
    refresh: bool = False,
) -> tuple[TuningGuideProfile, Path, Path, bool, list[str]]:
    """Two-stage cached tuning guide converter: PDF -> Markdown -> structured TuningGuideProfile JSON.

    Returns `(profile, json_path, md_path, cache_hit, warnings)`.
    """
    md_path, md_body, pdf_sha, _, warnings = convert_tuning_guide_pdf_to_markdown(
        pdf_path, cache_dir, refresh=refresh
    )
    cache_stem = f"{sanitize_filename(pdf_path.stem)}_{pdf_sha[:12]}"
    json_path = cache_dir / f"{cache_stem}.json"

    if not refresh and json_path.exists():
        try:
            cached = TuningGuideProfile.model_validate(
                json.loads(json_path.read_text(encoding="utf-8"))
            )
            if (
                cached.schema_version == TUNING_PROFILE_SCHEMA_VERSION
                and cached.pdf_sha256 == pdf_sha
            ):
                return cached, json_path, md_path, True, warnings
        except Exception as exc:
            warnings.append(f"Cached tuning guide profile '{json_path.name}' was invalid and will be regenerated: {exc}")

    if len(md_body.strip()) < MIN_EXTRACTED_PDF_CHARS:
        empty_profile = TuningGuideProfile(
            schema_version=TUNING_PROFILE_SCHEMA_VERSION,
            title=pdf_path.stem,
            boat_class=boat_class_hint,
            sailmaker=sailmaker_hint,
            source_pdf=pdf_path.name,
            pdf_sha256=pdf_sha,
            extracted_at=datetime.now().astimezone().isoformat(),
        )
        return empty_profile, json_path, md_path, False, warnings

    eff_client = client
    if eff_client is None:
        from src.agent.env import get_gemini_api_key

        api_key = get_gemini_api_key()
        http_options = types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=2, initial_delay=0.5, max_delay=2.0)
        )
        eff_client = genai.Client(api_key=api_key, http_options=http_options)

    primary_model = model or os.environ.get("GEMINI_MODEL") or DEFAULT_TUNING_MODEL
    candidates = [primary_model] + [m for m in FALLBACK_TUNING_MODELS if m != primary_model]

    prompt = _build_extraction_prompt(
        md_body,
        pdf_name=pdf_path.name,
        boat_class_hint=boat_class_hint,
        sailmaker_hint=sailmaker_hint,
    )
    config = types.GenerateContentConfig(
        system_instruction=(
            "You are an expert one-design sailing coach and sailmaker extracting structured boat tuning "
            "settings, wind-driven sail selection rules, and dynamic wind/sea-state adjustment patterns "
            "from an official tuning guide PDF."
        ),
        response_mime_type="application/json",
        response_schema=TuningGuideProfile,
        temperature=0.0,
    )

    response = None
    last_exc: Exception | None = None
    for idx, model_name in enumerate(candidates):
        try:
            response = eff_client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            break
        except Exception as exc:
            msg = str(exc)
            if any(tok in msg for tok in _TRANSIENT_TOKENS) and idx < len(candidates) - 1:
                last_exc = exc
                continue
            raise

    if response is None:
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No Gemini model candidates available for tuning guide extraction.")

    profile = _parse_profile_response(response)
    profile.schema_version = TUNING_PROFILE_SCHEMA_VERSION
    profile.source_pdf = pdf_path.name
    profile.pdf_sha256 = pdf_sha
    profile.extracted_at = datetime.now().astimezone().isoformat()
    if boat_class_hint and not profile.boat_class:
        profile.boat_class = boat_class_hint
    if sailmaker_hint and not profile.sailmaker:
        profile.sailmaker = sailmaker_hint

    # Atomic write to cache
    tmp_path = json_path.with_suffix(".json.tmp")
    tmp_path.write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    tmp_path.replace(json_path)

    return profile, json_path, md_path, False, warnings


def _find_warning_step(
    steps: list[WeatherTimelineStep],
    first_warning_time: str | None,
) -> WeatherTimelineStep:
    if not steps:
        raise ValueError("steps must not be empty")
    if first_warning_time:
        m = re.search(r"(\d{1,2}):(\d{2})", first_warning_time)
        if m:
            target_mins = int(m.group(1)) * 60 + int(m.group(2))
            best_step = steps[0]
            best_diff = 10**9
            for step in steps:
                sm = re.search(r"(\d{1,2}):(\d{2})", step.local_time_label or step.timestamp)
                if not sm:
                    continue
                step_mins = int(sm.group(1)) * 60 + int(sm.group(2))
                diff = abs(step_mins - target_mins)
                if diff < best_diff:
                    best_diff = diff
                    best_step = step
            return best_step
    return steps[0]


def analyze_forecast_wind_patterns(
    weather_briefing: WeatherBriefing | None,
) -> ForecastWindAnalysis:
    """Deterministically analyze a race-window weather timeline to detect wind bands, trends, gusts, and shifts."""
    if weather_briefing is None or not weather_briefing.timeline:
        return ForecastWindAnalysis(forecast_available=False)

    steps = weather_briefing.timeline
    speeds = [float(s.wind_speed_kts) for s in steps]
    gusts = [float(s.wind_gust_kts) for s in steps if s.wind_gust_kts is not None]
    spreads = [
        round(float(s.wind_gust_kts) - float(s.wind_speed_kts), 1)
        for s in steps
        if s.wind_gust_kts is not None
    ]

    min_s = round(min(speeds), 1)
    max_s = round(max(speeds), 1)
    avg_s = round(sum(speeds) / len(speeds), 1)
    warn_step = _find_warning_step(steps, weather_briefing.first_warning_time)
    warn_s = round(float(warn_step.wind_speed_kts), 1)
    gust_max = round(max(gusts), 1) if gusts else None
    max_spread = round(max(spreads), 1) if spreads else None

    detected: list[DetectedWindPattern] = []

    # 1. Sustained wind speed trend (early third vs late third)
    n = len(speeds)
    if n >= 2:
        chunk = max(1, n // 3)
        early_avg = round(sum(speeds[:chunk]) / chunk, 1)
        late_avg = round(sum(speeds[-chunk:]) / chunk, 1)
        delta = round(late_avg - early_avg, 1)
    else:
        early_avg = late_avg = speeds[0]
        delta = 0.0

    start_lbl = steps[0].local_time_label or steps[0].timestamp
    end_lbl = steps[-1].local_time_label or steps[-1].timestamp

    if delta >= BUILDING_DELTA_KTS:
        wind_trend = "building"
        detected.append(
            DetectedWindPattern(
                pattern_type="building_breeze",
                label="Building Breeze",
                evidence=(
                    f"Sustained wind builds from ~{early_avg:.1f} kt ({start_lbl}) to "
                    f"~{late_avg:.1f} kt ({end_lbl}) (+{delta:.1f} kt; range {min_s:.1f}–{max_s:.1f} kt)."
                ),
            )
        )
    elif delta <= DYING_DELTA_KTS:
        wind_trend = "dying"
        detected.append(
            DetectedWindPattern(
                pattern_type="dying_breeze",
                label="Dying Breeze",
                evidence=(
                    f"Sustained wind drops from ~{early_avg:.1f} kt ({start_lbl}) to "
                    f"~{late_avg:.1f} kt ({end_lbl}) ({delta:.1f} kt; range {min_s:.1f}–{max_s:.1f} kt)."
                ),
            )
        )
    else:
        wind_trend = "steady"
        detected.append(
            DetectedWindPattern(
                pattern_type="steady_breeze",
                label="Steady Breeze",
                evidence=(
                    f"Sustained wind holds relatively steady between {min_s:.1f} and {max_s:.1f} kt "
                    f"(avg {avg_s:.1f} kt, net trend {delta:+.1f} kt)."
                ),
            )
        )

    # 2. Gustiness / puff-lull spread
    gust_ratio = (gust_max / avg_s) if (gust_max is not None and avg_s > 0) else 1.0
    if (max_spread is not None and max_spread >= GUST_SPREAD_THRESHOLD_KTS) or (
        gust_max is not None and gust_ratio >= GUST_RATIO_THRESHOLD and (max_spread or 0.0) >= 2.5
    ):
        detected.append(
            DetectedWindPattern(
                pattern_type="gusty_puffy",
                label="Gusty / Puffy Conditions",
                evidence=(
                    f"Forecast gusts peak at {gust_max:.1f} kt with up to {max_spread:.1f} kt spread above sustained "
                    f"wind ({min_s:.1f}–{max_s:.1f} kt)."
                ),
            )
        )

    # 3. Circular wind direction trend & oscillation
    degs = [int(s.wind_deg) % 360 for s in steps]
    offsets = [0]
    step_deltas: list[int] = []
    for i in range(1, len(degs)):
        d = ((degs[i] - degs[i - 1] + 180) % 360) - 180
        step_deltas.append(d)
        offsets.append(offsets[-1] + d)

    span_deg = int(max(offsets) - min(offsets))
    net_deg = int(offsets[-1])

    # Detect directional reversals using significant steps
    sig_signs: list[int] = []
    accum = 0
    for d in step_deltas:
        accum += d
        if abs(accum) >= SHIFT_REVERSAL_STEP_DEG:
            sign = 1 if accum > 0 else -1
            if not sig_signs or sig_signs[-1] != sign:
                sig_signs.append(sign)
            accum = 0
    has_reversal = len(sig_signs) >= 2

    start_deg_lbl = f"{degs[0]:03d}° {steps[0].wind_cardinal}".strip()
    end_deg_lbl = f"{degs[-1]:03d}° {steps[-1].wind_cardinal}".strip()

    if span_deg >= SHIFT_OSCILLATING_SPAN_DEG and (has_reversal or abs(net_deg) < span_deg * 0.6):
        direction_trend = f"Oscillating (~{span_deg}° span)"
        detected.append(
            DetectedWindPattern(
                pattern_type="shifty_oscillating",
                label="Shifty / Oscillating Breeze",
                evidence=(
                    f"Wind direction oscillates across a ~{span_deg}° range from {start_deg_lbl} "
                    f"to {end_deg_lbl} across the race window."
                ),
            )
        )
    elif net_deg >= SHIFT_PERSISTENT_NET_DEG:
        direction_trend = f"Veering right (+{net_deg}°)"
        detected.append(
            DetectedWindPattern(
                pattern_type="shifty_oscillating",
                label="Persistent Right Shift (Veering)",
                evidence=(
                    f"Wind veers right +{net_deg}° from {start_deg_lbl} ({start_lbl}) "
                    f"to {end_deg_lbl} ({end_lbl})."
                ),
            )
        )
    elif net_deg <= -SHIFT_PERSISTENT_NET_DEG:
        direction_trend = f"Backing left ({net_deg}°)"
        detected.append(
            DetectedWindPattern(
                pattern_type="shifty_oscillating",
                label="Persistent Left Shift (Backing)",
                evidence=(
                    f"Wind backs left {net_deg}° from {start_deg_lbl} ({start_lbl}) "
                    f"to {end_deg_lbl} ({end_lbl})."
                ),
            )
        )
    else:
        direction_trend = f"Steady direction (~{span_deg}° variance)"

    return ForecastWindAnalysis(
        forecast_available=True,
        sustained_min_kts=min_s,
        sustained_max_kts=max_s,
        sustained_avg_kts=avg_s,
        first_warning_wind_kts=warn_s,
        gust_max_kts=gust_max,
        max_gust_spread_kts=max_spread,
        wind_trend=wind_trend,
        speed_delta_kts=delta,
        direction_shift_deg=span_deg,
        direction_trend=direction_trend,
        detected_patterns=detected,
    )


def _is_all_scope(val: str | None) -> bool:
    norm = normalize_alnum(val or "")
    return not norm or norm in ("all", "any", "default", "standard", "both")


def _variant_matches(candidate: str | None, desired: str | None) -> bool:
    if _is_all_scope(candidate):
        return True
    if _is_all_scope(desired):
        return True
    c_norm = normalize_alnum(candidate or "")
    d_norm = normalize_alnum(desired or "")
    return c_norm == d_norm or d_norm in c_norm or c_norm in d_norm


def _ranges_overlap(
    a_min: float | None,
    a_max: float | None,
    b_min: float | None,
    b_max: float | None,
) -> bool:
    lo_a = -math.inf if a_min is None else float(a_min)
    hi_a = math.inf if a_max is None else float(a_max)
    lo_b = -math.inf if b_min is None else float(b_min)
    hi_b = math.inf if b_max is None else float(b_max)
    return lo_a <= hi_b and lo_b <= hi_a


def _speed_in_band(speed: float, band: WindConditionSetup) -> bool:
    lo = float(band.wind_min_kts)
    hi = math.inf if band.wind_max_kts is None else float(band.wind_max_kts)
    return lo <= speed <= hi


def _band_distance(speed: float, band: WindConditionSetup) -> float:
    lo = float(band.wind_min_kts)
    hi = math.inf if band.wind_max_kts is None else float(band.wind_max_kts)
    if lo <= speed <= hi:
        return 0.0
    if speed < lo:
        return lo - speed
    return speed - hi


def _band_key(band: WindConditionSetup) -> tuple[str, float, float | None, str, str]:
    return (
        normalize_alnum(band.band_name),
        float(band.wind_min_kts),
        float(band.wind_max_kts) if band.wind_max_kts is not None else None,
        normalize_alnum(band.hull_variant),
        normalize_alnum(band.sail_suite),
    )


def _select_active_sail_suites(
    profile: TuningGuideProfile,
    analysis: ForecastWindAnalysis,
    matched_sail_rules: list[SailSelectionRule],
    sail_selection_mode: str,
) -> tuple[set[str] | None, str]:
    """Dynamically determine which sail suite(s) apply for the forecast wind strength.

    Returns `(allowed_suite_norms_or_None, human_readable_summary)`.
    `None` means keep all suites.
    """
    distinct_suites = [
        s for s in profile.available_sail_suites if not _is_all_scope(s)
    ]
    if not distinct_suites:
        distinct_suites = sorted(
            {b.sail_suite for b in profile.wind_profiles if not _is_all_scope(b.sail_suite)}
        )

    if not analysis.forecast_available:
        if distinct_suites:
            return None, (
                f"Carry all suites ({', '.join(distinct_suites)}); decide at dock-out based on live race-day wind strength."
            )
        if profile.sail_selection_rules:
            rule_names = ", ".join(r.sail_or_suite for r in profile.sail_selection_rules[:4])
            return None, f"Select sails/battens by wind strength ({rule_names}) once race-day forecast is available."
        return None, ""

    s_min = analysis.sustained_min_kts or 0.0
    s_max = analysis.sustained_max_kts or s_min
    wind_txt = f"{s_min:.1f}–{s_max:.1f} kt sustained"

    if sail_selection_mode == "all_suites":
        if distinct_suites:
            return None, f"All suites displayed ({', '.join(distinct_suites)}) for {wind_txt}."
        return None, ""

    # 1. If the guide has multiple sail suites (e.g., AP Sails vs Heavy Air Sails), pick dynamically by wind strength
    if len(distinct_suites) >= 2:
        matched_suite_names: list[str] = []
        for suite in distinct_suites:
            suite_norm = normalize_alnum(suite)
            for rule in matched_sail_rules:
                rule_norm = normalize_alnum(rule.sail_or_suite)
                if suite_norm in rule_norm or rule_norm in suite_norm:
                    if suite not in matched_suite_names:
                        matched_suite_names.append(suite)

        # Fallback heuristic when sail_selection_rules did not explicitly name the suites
        if not matched_suite_names:
            ap_suites = [s for s in distinct_suites if any(k in s.lower() for k in ("ap", "all purpose", "all-purpose", "light", "medium"))]
            ha_suites = [s for s in distinct_suites if any(k in s.lower() for k in ("heavy", "ha", "high wind", "breeze"))]
            if ap_suites and ha_suites:
                if s_max < 14.0:
                    matched_suite_names = ap_suites
                elif s_min >= 16.0:
                    matched_suite_names = ha_suites
                else:
                    matched_suite_names = ap_suites + ha_suites
            else:
                matched_suite_names = distinct_suites

        allowed = {normalize_alnum(s) for s in matched_suite_names}
        if len(matched_suite_names) == 1:
            return allowed, f"Recommended suite: {matched_suite_names[0]} (based on forecast {wind_txt})."
        return allowed, (
            f"Sail crossover window ({wind_txt}): compare {' vs. '.join(matched_suite_names)} "
            "(carry both and confirm hoist on the water)."
        )

    # 2. Single sail suite guide (e.g., Doyle J/105 with light/heavy top batten + class sails)
    if matched_sail_rules:
        picked = "; ".join(
            f"{r.sail_or_suite} ({r.wind_min_kts:g}"
            + (f"–{r.wind_max_kts:g} kt" if r.wind_max_kts is not None else "+ kt")
            + ")"
            for r in matched_sail_rules
        )
        return None, f"Wind-matched sail/batten call ({wind_txt}): {picked}."

    return None, f"Standard class sail inventory for forecast {wind_txt}."


def match_tuning_guide_to_forecast(
    boat_config: BoatConfig,
    profile: TuningGuideProfile,
    weather_briefing: WeatherBriefing | None = None,
    weather_unavailable_reason: str | None = None,
) -> BoatSetupBriefing:
    """Deterministically match a boat's TuningGuideProfile against forecast wind data and patterns."""
    tg_cfg = boat_config.tuning_guide
    desired_hull = (tg_cfg.hull_variant if tg_cfg else "") or boat_config.hull_construction
    sail_mode = tg_cfg.sail_selection_mode if tg_cfg else "auto_by_wind"
    rig_gauge = (tg_cfg.rig_gauge if tg_cfg else "") or profile.rig_gauge_type
    custom_notes = " ".join(
        p for p in [tg_cfg.custom_notes if tg_cfg else "", boat_config.notes] if p
    ).strip()

    notes_parts: list[str] = []

    # 1. Filter by static hull variant
    hull_filtered_bands = [
        b for b in profile.wind_profiles if _variant_matches(b.hull_variant, desired_hull)
    ]
    if not hull_filtered_bands and profile.wind_profiles:
        hull_filtered_bands = list(profile.wind_profiles)
        if desired_hull:
            notes_parts.append(
                f"Configured hull_variant '{desired_hull}' did not match any guide hull variant; displaying all hull variants."
            )

    distinct_hulls = sorted(
        {b.hull_variant for b in hull_filtered_bands if not _is_all_scope(b.hull_variant)}
    )
    if not desired_hull and len(distinct_hulls) > 1:
        notes_parts.append(
            f"Tuning guide includes multiple hull variants ({', '.join(distinct_hulls)}); "
            "set `hull_variant` in boat config to filter to one."
        )

    hull_filtered_patterns = [
        r for r in profile.condition_patterns if _variant_matches(r.hull_variant, desired_hull)
    ]

    # 2. Analyze forecast wind timeline
    analysis = analyze_forecast_wind_patterns(weather_briefing)

    if not analysis.forecast_available:
        _, sail_summary = _select_active_sail_suites(profile, analysis, [], sail_mode)
        reason_text = (weather_unavailable_reason or "").strip()
        if reason_text:
            base_note = (
                f"Live race-window wind forecast is not available ({reason_text}) "
                "Showing Base Rig Setup, Sail Selection Ranges, and Quick-Tune Reference bands."
            )
        else:
            base_note = (
                "Live race-window wind forecast is not available yet (e.g., race is beyond the 48-hour forecast window). "
                "Showing Base Rig Setup, Sail Selection Ranges, and Quick-Tune Reference bands."
            )
        notes_parts.insert(0, base_note)
        return BoatSetupBriefing(
            boat_name=boat_config.boat_name,
            boat_class=boat_config.boat_class,
            sail_number=boat_config.sail_number,
            tuning_guide_title=profile.title,
            sailmaker=profile.sailmaker or (tg_cfg.sailmaker if tg_cfg else ""),
            hull_variant_selected=desired_hull or (", ".join(distinct_hulls) if distinct_hulls else "All"),
            sail_selection_summary=sail_summary,
            rig_gauge_type=rig_gauge,
            source_pdf=profile.source_pdf,
            custom_notes=custom_notes,
            forecast_matched=False,
            forecast_wind_summary="",
            wind_analysis=analysis,
            recommended_sails=list(profile.sail_selection_rules),
            base_rig_setup=profile.base_rig_setup,
            primary_band=None,
            transition_bands=[],
            matched_patterns=[],
            reference_bands=sorted(
                hull_filtered_bands, key=lambda b: (b.wind_min_kts, b.hull_variant, b.sail_suite)
            ),
            availability_note=" ".join(notes_parts),
        )

    # 3. Forecast IS available — use sustained wind [s_min, s_max] for band, sail, and threshold matching
    #    (gusts are handled separately via the gusty_puffy on-water trim pattern, never for rig-band switching)
    s_min = analysis.sustained_min_kts if analysis.sustained_min_kts is not None else 0.0
    s_max = analysis.sustained_max_kts if analysis.sustained_max_kts is not None else s_min
    g_max = analysis.gust_max_kts if analysis.gust_max_kts is not None else s_max
    anchor_kts = (
        analysis.first_warning_wind_kts
        if analysis.first_warning_wind_kts is not None
        else (analysis.sustained_avg_kts if analysis.sustained_avg_kts is not None else s_min)
    )

    # 4. Dynamic wind-strength sail selection (sustained wind only)
    matched_sail_rules = [
        rule
        for rule in profile.sail_selection_rules
        if _ranges_overlap(rule.wind_min_kts, rule.wind_max_kts, s_min, s_max)
    ]
    allowed_suites, sail_summary = _select_active_sail_suites(
        profile, analysis, matched_sail_rules, sail_mode
    )

    candidate_bands = [
        b
        for b in hull_filtered_bands
        if allowed_suites is None
        or _is_all_scope(b.sail_suite)
        or normalize_alnum(b.sail_suite) in allowed_suites
    ]
    if not candidate_bands:
        candidate_bands = hull_filtered_bands

    # 5. Select Primary Band (anchored on warning-signal / dominant sustained wind) & Transition Bands
    ordered_bands = sorted(
        candidate_bands,
        key=lambda b: (
            _band_distance(anchor_kts, b),
            b.wind_min_kts,
            b.hull_variant,
            b.sail_suite,
        ),
    )

    primary_band: WindConditionSetup | None = ordered_bands[0] if ordered_bands else None
    seen_keys: set[tuple[str, float, float | None, str, str]] = set()
    if primary_band is not None:
        seen_keys.add(_band_key(primary_band))

    transition_bands: list[WindConditionSetup] = []
    # Include only bands whose range overlaps the sustained wind range (or alternate hull/suite at anchor)
    for band in sorted(candidate_bands, key=lambda b: (b.wind_min_kts, b.hull_variant, b.sail_suite)):
        k = _band_key(band)
        if k in seen_keys:
            continue
        if _speed_in_band(anchor_kts, band) or _ranges_overlap(
            band.wind_min_kts, band.wind_max_kts, s_min, s_max
        ):
            transition_bands.append(band)
            seen_keys.add(k)

    # 6. Match detected forecast wind patterns & speed thresholds against tuning guide condition_patterns
    candidate_patterns = [
        r
        for r in hull_filtered_patterns
        if allowed_suites is None
        or _is_all_scope(r.sail_suite)
        or normalize_alnum(r.sail_suite) in allowed_suites
    ]

    matched_patterns: list[MatchedPatternGuidance] = []
    seen_rules: set[tuple[str, str]] = set()

    for det in analysis.detected_patterns:
        pat_max = max(s_max, g_max) if det.pattern_type == "gusty_puffy" else s_max
        for rule in candidate_patterns:
            if rule.pattern_type != det.pattern_type:
                continue
            if rule.wind_min_kts is not None or rule.wind_max_kts is not None:
                if not _ranges_overlap(rule.wind_min_kts, rule.wind_max_kts, s_min, pat_max):
                    continue
            rk = (rule.pattern_type, normalize_alnum(rule.title))
            if rk in seen_rules:
                continue
            seen_rules.add(rk)
            matched_patterns.append(
                MatchedPatternGuidance(
                    pattern_type=rule.pattern_type,
                    detected_pattern=det.label,
                    forecast_evidence=det.evidence,
                    matched_rule_title=rule.title,
                    setup_adjustments=list(rule.setup_adjustments),
                    source_section=rule.source_section,
                )
            )

    # Also match wind-speed threshold rules overlapping sustained forecast wind
    for rule in candidate_patterns:
        if rule.pattern_type != "speed_threshold":
            continue
        if rule.wind_min_kts is None and rule.wind_max_kts is None:
            continue
        if not _ranges_overlap(rule.wind_min_kts, rule.wind_max_kts, s_min, s_max):
            continue
        rk = (rule.pattern_type, normalize_alnum(rule.title))
        if rk in seen_rules:
            continue
        seen_rules.add(rk)
        lo_txt = f"{rule.wind_min_kts:g}" if rule.wind_min_kts is not None else "0"
        hi_txt = f"–{rule.wind_max_kts:g} kt" if rule.wind_max_kts is not None else "+ kt"
        matched_patterns.append(
            MatchedPatternGuidance(
                pattern_type="speed_threshold",
                detected_pattern=f"Wind Speed Threshold ({lo_txt}{hi_txt})",
                forecast_evidence=(
                    f"Forecast sustained wind {s_min:.1f}–{s_max:.1f} kt "
                    f"intersects threshold range ({lo_txt}{hi_txt})."
                ),
                matched_rule_title=rule.title,
                setup_adjustments=list(rule.setup_adjustments),
                source_section=rule.source_section,
            )
        )

    # Include sea-state advisories (chop/flat water) if present for this sustained wind range
    for rule in candidate_patterns:
        if rule.pattern_type not in ("chop_or_waves", "flat_water"):
            continue
        if rule.wind_min_kts is not None or rule.wind_max_kts is not None:
            if not _ranges_overlap(rule.wind_min_kts, rule.wind_max_kts, s_min, s_max):
                continue
        rk = (rule.pattern_type, normalize_alnum(rule.title))
        if rk in seen_rules:
            continue
        seen_rules.add(rk)
        label = "Sea State Advisory — Chop / Waves" if rule.pattern_type == "chop_or_waves" else "Sea State Advisory — Flat Water"
        matched_patterns.append(
            MatchedPatternGuidance(
                pattern_type=rule.pattern_type,
                detected_pattern=label,
                forecast_evidence=f"Confirm on-water sea state (forecast sustained {s_min:.1f}–{s_max:.1f} kt).",
                matched_rule_title=rule.title,
                setup_adjustments=list(rule.setup_adjustments),
                source_section=rule.source_section,
            )
        )

    wind_summary_parts = [f"{s_min:.1f}–{s_max:.1f} kt sustained"]
    if g_max > s_max:
        wind_summary_parts.append(f"gusts to {g_max:.1f} kt")
    wind_summary_parts.append(f"{analysis.wind_trend} trend")
    if analysis.direction_trend:
        wind_summary_parts.append(analysis.direction_trend)

    return BoatSetupBriefing(
        boat_name=boat_config.boat_name,
        boat_class=boat_config.boat_class,
        sail_number=boat_config.sail_number,
        tuning_guide_title=profile.title,
        sailmaker=profile.sailmaker or (tg_cfg.sailmaker if tg_cfg else ""),
        hull_variant_selected=desired_hull or (", ".join(distinct_hulls) if distinct_hulls else "All"),
        sail_selection_summary=sail_summary,
        rig_gauge_type=rig_gauge,
        source_pdf=profile.source_pdf,
        custom_notes=custom_notes,
        forecast_matched=True,
        forecast_wind_summary=" · ".join(wind_summary_parts),
        wind_analysis=analysis,
        recommended_sails=matched_sail_rules,
        base_rig_setup=profile.base_rig_setup,
        primary_band=primary_band,
        transition_bands=transition_bands,
        matched_patterns=matched_patterns,
        reference_bands=sorted(
            hull_filtered_bands, key=lambda b: (b.wind_min_kts, b.hull_variant, b.sail_suite)
        ),
        availability_note=" ".join(notes_parts),
    )
