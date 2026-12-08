from datetime import date, datetime
from pydantic import BaseModel, Field

from src.models.briefing import BriefingPhase, RaceDaySchedule

DEFAULT_END_OF_DAY_HOUR = 15


class BriefingRequest(BaseModel):
    """Concrete briefing target resolved for a regatta."""

    phase: BriefingPhase
    target_date: str | None = None
    day_number: int | None = None
    total_race_days: int | None = None
    reason: str = Field(default="")


def _parse_iso_date(date_str: str) -> date | None:
    try:
        return date.fromisoformat(date_str.strip()[:10])
    except Exception:
        return None


def _sorted_race_days(race_days: list[RaceDaySchedule]) -> list[tuple[date, RaceDaySchedule]]:
    parsed: list[tuple[date, RaceDaySchedule]] = []
    for rd in race_days:
        d = _parse_iso_date(rd.date)
        if d is not None:
            parsed.append((d, rd))
    parsed.sort(key=lambda item: (item[0], item[1].day_number))
    return parsed


def resolve_auto_briefing(
    race_days: list[RaceDaySchedule],
    as_of: datetime | None = None,
    end_of_day_hour: int = DEFAULT_END_OF_DAY_HOUR,
) -> BriefingRequest:
    """Choose the right briefing phase (pre_regatta, pre_day, or end_of_day) for a timestamp.

    Rules:
    - No scheduled race days known -> pre_regatta.
    - More than 1 day before Day 1 -> pre_regatta.
    - The day immediately before Day 1 -> pre_day for Day 1 (planning next day's racing).
    - On a scheduled race day:
        - Before end_of_day_hour (default 15:00 local) -> pre_day for that day.
        - At or after end_of_day_hour -> end_of_day for that day.
    - Between race days in a multi-day or multi-weekend series -> pre_day for the next upcoming race day.
    - After the final race day -> end_of_day for the final race day.
    """
    now = as_of or datetime.now().astimezone()
    today = now.date()
    ordered = _sorted_race_days(race_days)

    if not ordered:
        return BriefingRequest(
            phase="pre_regatta",
            target_date=None,
            day_number=None,
            total_race_days=0,
            reason="No scheduled race dates parsed; defaulting to pre-regatta briefing.",
        )

    total_days = len(ordered)
    first_date, first_rd = ordered[0]
    last_date, last_rd = ordered[-1]

    if today < first_date:
        delta_days = (first_date - today).days
        if delta_days == 1:
            return BriefingRequest(
                phase="pre_day",
                target_date=first_rd.date,
                day_number=first_rd.day_number,
                total_race_days=total_days,
                reason=f"Eve of Day {first_rd.day_number} ({first_rd.date}); generating next-day morning briefing.",
            )
        return BriefingRequest(
            phase="pre_regatta",
            target_date=first_rd.date,
            day_number=None,
            total_race_days=total_days,
            reason=f"{delta_days} days before Day 1 ({first_rd.date}); generating pre-regatta briefing.",
        )

    for rd_date, rd in ordered:
        if today == rd_date:
            if now.hour < end_of_day_hour:
                return BriefingRequest(
                    phase="pre_day",
                    target_date=rd.date,
                    day_number=rd.day_number,
                    total_race_days=total_days,
                    reason=f"Morning of Race Day {rd.day_number} ({rd.date}); generating pre-day briefing.",
                )
            return BriefingRequest(
                phase="end_of_day",
                target_date=rd.date,
                day_number=rd.day_number,
                total_race_days=total_days,
                reason=f"After racing cutoff on Race Day {rd.day_number} ({rd.date}); generating end-of-day briefing.",
            )

    if today > last_date:
        return BriefingRequest(
            phase="end_of_day",
            target_date=last_rd.date,
            day_number=last_rd.day_number,
            total_race_days=total_days,
            reason=f"Regatta concluded after Day {last_rd.day_number} ({last_rd.date}); generating final end-of-day recap.",
        )

    # Between two race days in a multi-day / multi-weekend series
    for rd_date, rd in ordered:
        if rd_date > today:
            return BriefingRequest(
                phase="pre_day",
                target_date=rd.date,
                day_number=rd.day_number,
                total_race_days=total_days,
                reason=f"Between race days; generating pre-day briefing for upcoming Day {rd.day_number} ({rd.date}).",
            )

    return BriefingRequest(
        phase="end_of_day",
        target_date=last_rd.date,
        day_number=last_rd.day_number,
        total_race_days=total_days,
        reason="Defaulting to final end-of-day recap.",
    )


def build_full_schedule(race_days: list[RaceDaySchedule]) -> list[BriefingRequest]:
    """Build the complete lifecycle sequence: pre_regatta + (pre_day & end_of_day) for every race day."""
    ordered = _sorted_race_days(race_days)
    total_days = len(ordered)
    requests: list[BriefingRequest] = [
        BriefingRequest(
            phase="pre_regatta",
            target_date=ordered[0][1].date if ordered else None,
            day_number=None,
            total_race_days=total_days or None,
            reason="Pre-regatta overview briefing before Day 1.",
        )
    ]

    for _, rd in ordered:
        requests.append(
            BriefingRequest(
                phase="pre_day",
                target_date=rd.date,
                day_number=rd.day_number,
                total_race_days=total_days,
                reason=f"Morning/pre-day briefing for Race Day {rd.day_number} ({rd.date}).",
            )
        )
        requests.append(
            BriefingRequest(
                phase="end_of_day",
                target_date=rd.date,
                day_number=rd.day_number,
                total_race_days=total_days,
                reason=f"End-of-day recap for Race Day {rd.day_number} ({rd.date}).",
            )
        )
    return requests


def resolve_explicit_request(
    phase: BriefingPhase,
    race_days: list[RaceDaySchedule],
    target_date: str | None = None,
    day_number: int | None = None,
) -> BriefingRequest:
    """Resolve an explicit --phase request with optional --date or --day matching."""
    ordered = _sorted_race_days(race_days)
    total_days = len(ordered) or None

    if phase == "pre_regatta":
        return BriefingRequest(
            phase="pre_regatta",
            target_date=target_date or (ordered[0][1].date if ordered else None),
            day_number=None,
            total_race_days=total_days,
            reason="Explicit pre-regatta briefing requested.",
        )

    matched_rd: RaceDaySchedule | None = None
    if day_number is not None:
        for _, rd in ordered:
            if rd.day_number == day_number:
                matched_rd = rd
                break
    elif target_date is not None:
        for _, rd in ordered:
            if rd.date == target_date:
                matched_rd = rd
                break

    resolved_date = target_date or (matched_rd.date if matched_rd else (ordered[0][1].date if ordered else None))
    resolved_day = day_number or (matched_rd.day_number if matched_rd else (1 if ordered else None))

    return BriefingRequest(
        phase=phase,
        target_date=resolved_date,
        day_number=resolved_day,
        total_race_days=total_days,
        reason=f"Explicit {phase} briefing requested.",
    )


def validate_briefing_request(
    req: BriefingRequest,
    race_days: list[RaceDaySchedule],
    *,
    as_of: datetime | None = None,
) -> str | None:
    """Validate an explicit briefing request against a regatta's schedule and current date.

    Returns `None` when valid, or a human-readable skip reason when the request does not apply
    to this regatta (e.g., Day 3 requested on a 2-day regatta, unscheduled date, or an
    `end_of_day` recap requested before a future race day has occurred).
    """
    if req.phase == "pre_regatta":
        return None

    ordered = _sorted_race_days(race_days)
    if not ordered:
        return None

    scheduled_day_nums = {rd.day_number for _, rd in ordered}
    scheduled_dates = {d for d, _ in ordered}
    first_date, first_rd = ordered[0]
    last_date, last_rd = ordered[-1]

    if req.day_number is not None and req.day_number not in scheduled_day_nums:
        return (
            f"Day {req.day_number} is not scheduled for this regatta "
            f"(scheduled race days: 1–{len(ordered)}, {first_rd.date} to {last_rd.date})."
        )

    if req.target_date:
        t_date = _parse_iso_date(req.target_date)
        if t_date is not None:
            if t_date not in scheduled_dates:
                return (
                    f"Target date {req.target_date} is not a scheduled race day for this regatta "
                    f"(scheduled: {first_rd.date} to {last_rd.date})."
                )
            if req.phase == "end_of_day":
                today = (as_of or datetime.now().astimezone()).date()
                if t_date > today:
                    return (
                        f"Cannot generate end_of_day recap for future race date {req.target_date} "
                        f"(today is {today.isoformat()}; regatta has not raced yet)."
                    )

    return None


def briefing_filename_stem(req: BriefingRequest) -> str:
    """Produce a deterministic, sortable filename stem for a briefing."""
    if req.phase == "pre_regatta":
        return "pre_regatta"

    parts: list[str] = []
    if req.day_number is not None:
        parts.append(f"day_{req.day_number:02d}")
    if req.target_date:
        parts.append(req.target_date)
    parts.append(req.phase)
    return "_".join(parts)


def results_cutoff_day(req: BriefingRequest) -> int | None:
    """Return the latest completed race day whose results may appear in this briefing.

    Returns:
      - 0: No race results are permitted (`pre_regatta`, or `pre_day` on Day 1).
      - N (>= 1): Results through Day N are permitted (`pre_day` on Day N+1, or `end_of_day` on Day N).
      - None: Results are permitted, but no explicit day number was specified to cap against.
    """
    if req.phase == "pre_regatta":
        return 0
    if req.phase == "pre_day":
        if req.day_number is None or req.day_number <= 1:
            return 0
        return req.day_number - 1
    if req.phase == "end_of_day":
        return req.day_number if req.day_number is not None else None
    return 0


def max_completed_races_through_day(
    race_days: list[RaceDaySchedule],
    through_day: int | None,
) -> int | None:
    """Sum scheduled_races for Days 1..through_day when known, or return None if unknown."""
    if through_day is None:
        return None
    if through_day <= 0:
        return 0
    if not race_days:
        return None

    ordered = _sorted_race_days(race_days)
    relevant = [rd for _, rd in ordered if 1 <= rd.day_number <= through_day]
    if not relevant or any(rd.scheduled_races is None for rd in relevant):
        return None
    return sum(int(rd.scheduled_races or 0) for rd in relevant)
