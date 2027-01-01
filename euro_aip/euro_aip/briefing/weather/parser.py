"""Weather report parser wrapping metar_taf_parser library."""

import re
import logging
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Optional, List, Dict, Any, Iterator, Tuple

from euro_aip.briefing.weather.models import WeatherReport, WeatherType, FlightCategory

logger = logging.getLogger(__name__)

# Meters to statute miles conversion
_METERS_TO_SM = 0.000621371

# Observation and issue times are always in the recent past; anything further
# ahead of the reference than this is treated as an implausible resolution.
# A few hours of slack absorbs clock skew and delayed collection.
_MAX_REPORT_FUTURE = timedelta(hours=6)

# A TAF's validity window may legitimately open ahead of its issue time.
_MAX_VALIDITY_START_FUTURE = timedelta(days=2)

# Visibility groups in metres. In the report body the first is the prevailing
# visibility; a second one straight after it is the minimum visibility, with
# or without a direction ("9999 1400", "9999 1400SW"). metar_taf_parser reads
# a second group without a direction as the visibility itself, so the body is
# re-read here (see WeatherParser._metar_visibility_groups).
_PREVAILING_VIS_RE = re.compile(r"^(\d{4})(?:NDV)?$")
_MINIMUM_VIS_RE = re.compile(r"^(\d{4})(N|NE|E|SE|S|SW|W|NW)?$")
# Where a METAR's observed body ends: its trend forecast or its remarks.
_METAR_BODY_END_RE = re.compile(r"^(?:TEMPO|BECMG|NOSIG|RMK|PROB\d{2})$")

# Amendment remarks of military TAFs ("LAST NO AMDS AFT 1617 NEXT 1705",
# "LIMITED METWATCH 1106 TIL 1112"). Their day-hour groups look like a
# visibility in metres, and metar_taf_parser gives them to the last group.
_TAF_AMENDMENT_REMARK_RE = re.compile(
    r"\b(?:(?:LAST\s+)?NO\s+AMDS\s+AFT\s+\d{4}(?:\s+(?:NEXT|NXT)\s+\d{4})?"
    r"|(?:LAST\s+)?(?:NEXT|NXT)\s+\d{4}"
    r"|LIMITED\s+METWATCH\s+\d{4}\s+TIL\s+\d{4})\b",
    re.IGNORECASE,
)


def _candidate_months(reference: datetime) -> Iterator[Tuple[int, int]]:
    """Yield (year, month) for the month before, of, and after `reference`."""
    base = reference.year * 12 + (reference.month - 1)
    for delta in (-1, 0, 1):
        year, month = divmod(base + delta, 12)
        yield year, month + 1


def resolve_day_of_month(
    day: int,
    hour: int,
    minute: int,
    reference: datetime,
    *,
    max_future: Optional[timedelta] = _MAX_REPORT_FUTURE,
    day_offset: int = 0,
) -> Optional[datetime]:
    """Resolve a report's day-of-month to a full UTC datetime.

    METAR/TAF timestamps encode only ``DDHHMM`` — the month and year have to
    come from context.  Assuming the *current* month is wrong at every month
    boundary: a METAR collected at 00:00 on 1 August carrying ``312255Z`` is
    from 31 July, not 31 August.

    Considers the previous, current and next month relative to ``reference``,
    discards combinations that aren't real dates (31 June, or a day 32 from an
    hour-24 rollover), drops anything more than ``max_future`` ahead of the
    reference, and returns whichever surviving candidate sits closest to it.

    ``day_offset`` is applied before those checks, so an hour-24 report can be
    resolved on its stated day and then advanced without constructing an
    impossible date.

    Pass ``max_future=None`` for values that may legitimately lie well ahead of
    the reference.

    Returns None when no candidate is plausible.
    """
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)

    best: Optional[datetime] = None
    for year, month in _candidate_months(reference):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            continue
        candidate += timedelta(days=day_offset)
        if max_future is not None and candidate - reference > max_future:
            continue
        if best is None or abs(candidate - reference) < abs(best - reference):
            best = candidate
    return best


def _resolve_day_at_or_after(
    day: int,
    hour: int,
    minute: int,
    not_before: datetime,
    *,
    day_offset: int = 0,
) -> Optional[datetime]:
    """Resolve a day-of-month to the earliest UTC datetime at or after `not_before`.

    Used for a TAF validity end, which always runs forward from the window's
    start — including across a month boundary, where "nearest" would pick the
    preceding month and yield a backwards window.
    """
    if not_before.tzinfo is None:
        not_before = not_before.replace(tzinfo=timezone.utc)

    best: Optional[datetime] = None
    for year, month in _candidate_months(not_before):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            continue
        candidate += timedelta(days=day_offset)
        if candidate < not_before:
            continue
        if best is None or candidate < best:
            best = candidate
    return best


class WeatherParser:
    """
    Parse METAR and TAF reports into WeatherReport objects.

    Uses the metar_taf_parser library for the heavy lifting, then
    extracts fields into our WeatherReport dataclass.

    Example:
        report = WeatherParser.parse_metar(
            "METAR LFPG 211230Z 24015G25KT 9999 FEW040 18/09 Q1015"
        )
    """

    @classmethod
    def parse_metar(
        cls,
        raw_text: str,
        source: str = "",
        reference: Optional[datetime] = None,
    ) -> Optional[WeatherReport]:
        """
        Parse a METAR string.

        Args:
            raw_text: Raw METAR text (may include "METAR" or "SPECI" prefix)
            source: Data source identifier
            reference: Instant the report was seen, used to resolve its
                day-of-month to a full date. Defaults to now (UTC). Pass the
                actual collection time when parsing stored or delayed reports,
                otherwise a report read across a month boundary resolves to
                the wrong month.

        Returns:
            WeatherReport or None if parsing fails
        """
        from metar_taf_parser.parser.parser import MetarParser

        text = raw_text.strip()
        if not text:
            return None

        # Detect report type from prefix
        report_type = WeatherType.METAR
        clean = text
        if clean.upper().startswith("SPECI"):
            report_type = WeatherType.SPECI
            clean = clean[5:].strip()
        elif clean.upper().startswith("METAR"):
            clean = clean[5:].strip()

        # Strip COR prefix
        if clean.upper().startswith("COR"):
            clean = clean[3:].strip()

        # Skip NIL reports
        if "NIL" in clean.upper().split():
            return None

        try:
            parsed = MetarParser().parse(clean)
        except Exception as e:
            logger.debug("Failed to parse METAR: %s - %s", raw_text[:80], e)
            return None

        if parsed.nil:
            return None

        report = cls._build_report_from_metar(
            parsed, report_type, raw_text, source, reference or datetime.now(tz=timezone.utc)
        )
        # Compute flight category
        from euro_aip.briefing.weather.analysis import WeatherAnalyzer
        report.flight_category = WeatherAnalyzer.flight_category(report)
        return report

    @classmethod
    def parse_taf(
        cls,
        raw_text: str,
        source: str = "",
        reference: Optional[datetime] = None,
    ) -> Optional[WeatherReport]:
        """
        Parse a TAF string.

        Args:
            raw_text: Raw TAF text (must include "TAF" prefix for the library)
            source: Data source identifier
            reference: Instant the report was seen, used to resolve its
                day-of-month to a full date. Defaults to now (UTC). See
                :meth:`parse_metar`.

        Returns:
            WeatherReport or None if parsing fails
        """
        from metar_taf_parser.parser.parser import TAFParser

        text = raw_text.strip()
        if not text:
            return None

        # Ensure TAF prefix for the parser
        if not text.upper().startswith("TAF"):
            text = "TAF " + text

        # Skip NIL/CNL reports
        upper = text.upper()
        if " NIL" in upper or " CNL" in upper:
            return None

        text = _TAF_AMENDMENT_REMARK_RE.sub("", text).rstrip()

        try:
            parsed = TAFParser().parse(text)
        except Exception as e:
            logger.debug("Failed to parse TAF: %s - %s", raw_text[:80], e)
            return None

        if parsed.nil or parsed.canceled:
            return None

        report = cls._build_report_from_taf(
            parsed, raw_text, source, reference or datetime.now(tz=timezone.utc)
        )
        return report

    @classmethod
    def parse_auto(
        cls,
        raw_text: str,
        source: str = "",
        reference: Optional[datetime] = None,
    ) -> Optional[WeatherReport]:
        """
        Auto-detect METAR vs TAF and parse accordingly.

        Args:
            raw_text: Raw weather report text
            source: Data source identifier
            reference: Instant the report was seen. See :meth:`parse_metar`.

        Returns:
            WeatherReport or None if parsing fails
        """
        text = raw_text.strip().upper()
        if text.startswith("TAF"):
            return cls.parse_taf(raw_text, source, reference)
        return cls.parse_metar(raw_text, source, reference)

    # --- Internal builders ---

    @classmethod
    def _build_report_from_metar(
        cls,
        parsed,
        report_type: WeatherType,
        raw_text: str,
        source: str,
        reference: datetime,
    ) -> WeatherReport:
        """Build WeatherReport from a parsed Metar object."""
        obs_time = None
        if parsed.day is not None and parsed.time is not None:
            obs_time = resolve_day_of_month(
                parsed.day, parsed.time.hour, parsed.time.minute, reference,
            )
            if obs_time is None:
                logger.warning(
                    "Could not resolve METAR observation time (day=%s) against %s: %s",
                    parsed.day, reference.isoformat(), raw_text[:80],
                )

        wind_dir, wind_speed, wind_gust, wind_var_from, wind_var_to, wind_unit = cls._extract_wind(parsed)
        vis_m, vis_sm, vis_unit = cls._extract_visibility(parsed)
        vis_min_m, vis_min_dir = None, None
        groups = None if parsed.cavok else cls._metar_visibility_groups(raw_text)
        if groups is not None:
            vis_m, vis_min_m, vis_min_dir = groups
            vis_sm = vis_m * _METERS_TO_SM
            vis_unit = "M"
        ceiling = cls._extract_ceiling(parsed)
        clouds = cls._extract_clouds(parsed)
        conditions = cls._extract_weather_conditions(parsed)

        return WeatherReport(
            icao=parsed.station or "",
            report_type=report_type,
            raw_text=raw_text.strip(),
            observation_time=obs_time,
            wind_direction=wind_dir,
            wind_speed=wind_speed,
            wind_gust=wind_gust,
            wind_variable_from=wind_var_from,
            wind_variable_to=wind_var_to,
            wind_unit=wind_unit,
            visibility_meters=vis_m,
            visibility_sm=vis_sm,
            visibility_unit=vis_unit,
            visibility_min_meters=vis_min_m,
            visibility_min_direction=vis_min_dir,
            ceiling_ft=ceiling,
            cavok=parsed.cavok,
            clouds=clouds,
            weather_conditions=conditions,
            temperature=getattr(parsed, 'temperature', None),
            dewpoint=getattr(parsed, 'dew_point', None),
            altimeter=getattr(parsed, 'altimeter', None),
            source=source,
        )

    @classmethod
    def _build_report_from_taf(
        cls,
        parsed,
        raw_text: str,
        source: str,
        reference: datetime,
    ) -> WeatherReport:
        """Build WeatherReport from a parsed TAF object."""
        obs_time = None
        if parsed.day is not None and parsed.time is not None:
            obs_time = resolve_day_of_month(
                parsed.day, parsed.time.hour, parsed.time.minute, reference,
            )
            if obs_time is None:
                logger.warning(
                    "Could not resolve TAF issue time (day=%s) against %s: %s",
                    parsed.day, reference.isoformat(), raw_text[:80],
                )

        validity_start = None
        validity_end = None
        if hasattr(parsed, 'validity') and parsed.validity:
            # Anchor the window on the TAF's own issue time where we have it —
            # a TAF issued on the 31st opens its window within hours, so the
            # issue time disambiguates the month far better than "now" does.
            validity_start, validity_end = cls._extract_validity(
                parsed.validity, obs_time or reference
            )

        wind_dir, wind_speed, wind_gust, wind_var_from, wind_var_to, wind_unit = cls._extract_wind(parsed)
        vis_m, vis_sm, vis_unit = cls._extract_visibility(parsed)
        ceiling = cls._extract_ceiling(parsed)
        clouds = cls._extract_clouds(parsed)
        conditions = cls._extract_weather_conditions(parsed)

        # Build trends from TAF change groups
        trends = cls._build_trends(parsed, source, obs_time or reference)

        report = WeatherReport(
            icao=parsed.station or "",
            report_type=WeatherType.TAF,
            raw_text=raw_text.strip(),
            observation_time=obs_time,
            wind_direction=wind_dir,
            wind_speed=wind_speed,
            wind_gust=wind_gust,
            wind_variable_from=wind_var_from,
            wind_variable_to=wind_var_to,
            wind_unit=wind_unit,
            visibility_meters=vis_m,
            visibility_sm=vis_sm,
            visibility_unit=vis_unit,
            ceiling_ft=ceiling,
            cavok=parsed.cavok,
            clouds=clouds,
            weather_conditions=conditions,
            validity_start=validity_start,
            validity_end=validity_end,
            trends=trends,
            source=source,
        )

        # Compute flight category for main TAF body
        from euro_aip.briefing.weather.analysis import WeatherAnalyzer
        report.flight_category = WeatherAnalyzer.flight_category(report)
        return report

    @classmethod
    def _build_trends(cls, parsed_taf, source: str, reference: datetime) -> List[WeatherReport]:
        """Convert TAF change groups to nested WeatherReport list."""
        trends = []
        if not hasattr(parsed_taf, 'trends') or not parsed_taf.trends:
            return trends

        for trend in parsed_taf.trends:
            trend_type = None
            if hasattr(trend, 'type') and trend.type:
                trend_type = trend.type.name  # e.g., "BECMG", "TEMPO"

            probability = getattr(trend, 'probability', None)

            # Extract validity for this trend
            val_start = None
            val_end = None
            if hasattr(trend, 'validity') and trend.validity:
                val_start, val_end = cls._extract_validity(trend.validity, reference)

            wind_dir, wind_speed, wind_gust, wind_var_from, wind_var_to, wind_unit = cls._extract_wind(trend)
            vis_m, vis_sm, vis_unit = cls._extract_visibility(trend)
            ceiling = cls._extract_ceiling(trend)
            clouds = cls._extract_clouds(trend)
            conditions = cls._extract_weather_conditions(trend)

            trend_report = WeatherReport(
                icao=parsed_taf.station or "",
                report_type=WeatherType.TAF,
                raw_text="",
                wind_direction=wind_dir,
                wind_speed=wind_speed,
                wind_gust=wind_gust,
                wind_variable_from=wind_var_from,
                wind_variable_to=wind_var_to,
                wind_unit=wind_unit,
                visibility_meters=vis_m,
                visibility_sm=vis_sm,
                visibility_unit=vis_unit,
                ceiling_ft=ceiling,
                cavok=getattr(trend, 'cavok', False),
                clouds=clouds,
                weather_conditions=conditions,
                validity_start=val_start,
                validity_end=val_end,
                trend_type=trend_type,
                probability=probability,
                source=source,
            )

            from euro_aip.briefing.weather.analysis import WeatherAnalyzer
            trend_report.flight_category = WeatherAnalyzer.flight_category(trend_report)
            trends.append(trend_report)

        return trends

    # --- Field extraction helpers ---

    @classmethod
    def _extract_wind(cls, parsed) -> tuple:
        """Extract wind data. Returns (dir, speed, gust, var_from, var_to, unit)."""
        wind = getattr(parsed, 'wind', None)
        if not wind:
            return None, None, None, None, None, "KT"

        direction = getattr(wind, 'degrees', None)
        speed = getattr(wind, 'speed', None)
        gust = getattr(wind, 'gust', None)
        var_from = getattr(wind, 'min_variation', None)
        var_to = getattr(wind, 'max_variation', None)
        unit = getattr(wind, 'unit', 'KT') or "KT"

        return direction, speed, gust, var_from, var_to, unit

    @classmethod
    def _extract_visibility(cls, parsed) -> tuple:
        """
        Extract visibility in meters and statute miles.

        Uses safe arithmetic for fraction parsing (no eval()).

        Returns:
            (visibility_meters, visibility_sm, visibility_unit): the unit is
            the one the report was written in, ``"SM"`` or ``"M"`` (metres or
            km), None without a visibility. Both distances are always filled,
            so the unit is the only way to tell a 5SM report from 8000 m.
        """
        if getattr(parsed, 'cavok', False):
            return 10000, 10000 * _METERS_TO_SM, "M"

        vis = getattr(parsed, 'visibility', None)
        if not vis:
            return None, None, None

        distance = getattr(vis, 'distance', None)
        if distance is None:
            return None, None, None

        vis_str = str(distance).replace('>', '').replace('<', '').strip()
        if not vis_str:
            return None, None, None

        vis_m = None
        vis_sm = None

        upper = vis_str.upper()

        # metar_taf_parser >= 1.13 strips the unit off the distance ("10",
        # "1 1/2", "P6") and reports it separately; older versions keep it in
        # the string ("10SM"). Without this a bare "10" falls through to the
        # plain-number branch and 10SM reads as 10 m (LIFR).
        unit = getattr(vis, 'unit', None)
        if str(getattr(unit, 'value', unit) or '').upper() == 'SM' and not upper.endswith('SM'):
            upper += 'SM'

        # Check if value is in statute miles (e.g. "2SM", "1/2SM")
        if upper.endswith('SM'):
            sm_str = upper[:-2].strip()
            vis_sm = cls._safe_parse_fraction(sm_str)
            if vis_sm is not None:
                vis_m = int(vis_sm * 1609.34)
        # Check for km (e.g. "10km" from metar_taf_parser)
        elif upper.endswith('KM'):
            km_str = upper[:-2].strip()
            try:
                km_val = float(km_str)
                vis_m = int(km_val * 1000)
                vis_sm = vis_m * _METERS_TO_SM
            except ValueError:
                pass
        # Check for meters suffix (e.g. "3000m")
        elif upper.endswith('M') and not upper.endswith('SM') and not upper.endswith('KM'):
            m_str = upper[:-1].strip()
            try:
                vis_m = int(float(m_str))
                vis_sm = vis_m * _METERS_TO_SM
            except ValueError:
                pass
        else:
            # Plain number — assume meters
            try:
                vis_m = int(float(vis_str))
                vis_sm = vis_m * _METERS_TO_SM
            except ValueError:
                val = cls._safe_parse_fraction(vis_str)
                if val is not None:
                    vis_m = int(val)
                    vis_sm = vis_m * _METERS_TO_SM

        if vis_m is None and vis_sm is None:
            return None, None, None
        return vis_m, vis_sm, ("SM" if upper.endswith('SM') else "M")

    @classmethod
    def _metar_visibility_groups(
        cls, raw_text: str,
    ) -> Optional[Tuple[int, int, Optional[str]]]:
        """(prevailing m, minimum m, minimum direction) when the METAR body
        reports a minimum visibility after the prevailing one, else None.

        ``9999 1400`` is 10 km prevailing with a 1400 m minimum, not 1400 m:
        metar_taf_parser overwrites the visibility with a second group that
        has no direction. Only the first visibility group of the body counts
        (the trend forecast and remarks are not read). ``9999`` is ≥ 10 km
        and reads as 10000 m, as the library reads it.
        """
        tokens = raw_text.upper().split()
        for i, tok in enumerate(tokens):
            if _METAR_BODY_END_RE.match(tok):
                return None
            prevailing = _PREVAILING_VIS_RE.match(tok)
            if prevailing is None:
                continue
            nxt = _MINIMUM_VIS_RE.match(tokens[i + 1]) if i + 1 < len(tokens) else None
            if nxt is None:
                return None
            prev_m = int(prevailing.group(1))
            return (10000 if prev_m == 9999 else prev_m), int(nxt.group(1)), nxt.group(2)
        return None

    @classmethod
    def _safe_parse_fraction(cls, text: str) -> Optional[float]:
        """
        Safely parse a fractional number string.

        Handles: "1/2", "2 1/2", "1", "0.5", "M1/4" (M = less than)

        Args:
            text: String that may contain a fraction

        Returns:
            Float value or None if unparseable
        """
        text = text.strip()
        if not text:
            return None

        # Strip "M" prefix (less than indicator)
        if text.upper().startswith("M"):
            text = text[1:].strip()

        # Handle "P" prefix (more than indicator)
        if text.upper().startswith("P"):
            text = text[1:].strip()

        try:
            # Simple float
            return float(text)
        except ValueError:
            pass

        # Mixed number: "2 1/2"
        if " " in text and "/" in text:
            parts = text.split(None, 1)
            if len(parts) == 2:
                try:
                    whole = float(parts[0])
                    frac = cls._parse_simple_fraction(parts[1])
                    if frac is not None:
                        return whole + frac
                except ValueError:
                    pass

        # Simple fraction: "1/2"
        if "/" in text:
            return cls._parse_simple_fraction(text)

        return None

    @staticmethod
    def _parse_simple_fraction(text: str) -> Optional[float]:
        """Parse a simple fraction like '1/2' or '3/4'."""
        parts = text.split("/")
        if len(parts) != 2:
            return None
        try:
            num = float(parts[0])
            den = float(parts[1])
            if den == 0:
                return None
            return num / den
        except ValueError:
            return None

    @classmethod
    def _extract_ceiling(cls, parsed) -> Optional[int]:
        """
        Extract ceiling from cloud layers.

        Ceiling is the lowest BKN (broken) or OVC (overcast) layer.

        Returns:
            Ceiling in feet, or None if no ceiling
        """
        clouds = getattr(parsed, 'clouds', None)
        if not clouds:
            return None

        try:
            from metar_taf_parser.model.enum import CloudQuantity
        except ImportError:
            return None

        ceiling = None
        for cloud in clouds:
            quantity = getattr(cloud, 'quantity', None)
            height = getattr(cloud, 'height', None)
            if quantity in (CloudQuantity.BKN, CloudQuantity.OVC) and height is not None:
                if ceiling is None or height < ceiling:
                    ceiling = height

        return ceiling

    @classmethod
    def _extract_clouds(cls, parsed) -> List[Dict[str, Any]]:
        """Extract cloud layers as list of dicts."""
        clouds = getattr(parsed, 'clouds', None)
        if not clouds:
            return []

        result = []
        for cloud in clouds:
            layer = {
                'quantity': getattr(cloud.quantity, 'name', str(cloud.quantity)) if cloud.quantity else None,
                'height': getattr(cloud, 'height', None),
                'type': getattr(cloud.type, 'name', None) if getattr(cloud, 'type', None) else None,
            }
            result.append(layer)
        return result

    @classmethod
    def _extract_weather_conditions(cls, parsed) -> List[str]:
        """Extract weather conditions as human-readable strings."""
        conditions = getattr(parsed, 'weather_conditions', None)
        if not conditions:
            return []

        result = []
        for wc in conditions:
            parts = []
            intensity = getattr(wc, 'intensity', None)
            if intensity:
                parts.append(intensity.value if hasattr(intensity, 'value') else str(intensity))
            descriptive = getattr(wc, 'descriptive', None)
            if descriptive:
                parts.append(descriptive.value if hasattr(descriptive, 'value') else str(descriptive))
            phenomenons = getattr(wc, 'phenomenons', [])
            if phenomenons:
                for p in phenomenons:
                    parts.append(p.value if hasattr(p, 'value') else str(p))
            if parts:
                result.append("".join(parts))
        return result

    @classmethod
    def _extract_validity(cls, validity, reference: datetime) -> tuple:
        """
        Extract validity period as (start_datetime, end_datetime).

        Handles hour-24 rollover and month-crossing. ``reference`` should be
        the TAF's issue time where known, so a window that runs into the next
        month resolves without special-casing: the end is simply the first
        occurrence of its day-of-month at or after the start.
        """
        start_day = getattr(validity, 'start_day', None)
        start_hour = getattr(validity, 'start_hour', None)
        start_minutes = getattr(validity, 'start_minutes', 0) or 0

        if start_day is None or start_hour is None:
            return None, None

        # Hour 24 means midnight ending that day, i.e. 00:00 the next day.
        # Resolve the stated day first and advance afterwards, so the last day
        # of a month rolls over instead of producing an impossible day 32.
        start_offset = 0
        if start_hour == 24:
            start_hour = 0
            start_offset = 1

        val_start = resolve_day_of_month(
            start_day, start_hour, start_minutes, reference,
            max_future=_MAX_VALIDITY_START_FUTURE, day_offset=start_offset,
        )
        if val_start is None:
            return None, None

        # End time (may not exist for FM trends)
        end_day = getattr(validity, 'end_day', None)
        end_hour = getattr(validity, 'end_hour', None)

        if end_day is None or end_hour is None:
            return val_start, None

        end_offset = 0
        if end_hour == 24:
            end_hour = 0
            end_offset = 1

        val_end = _resolve_day_at_or_after(
            end_day, end_hour, 0, val_start, day_offset=end_offset,
        )

        return val_start, val_end
