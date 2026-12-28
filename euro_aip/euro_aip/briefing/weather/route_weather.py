"""Route weather service — spatial airport discovery + weather fetch orchestration."""

import logging
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple, TYPE_CHECKING, Union

from euro_aip.briefing.weather.collection import WeatherCollection
from euro_aip.briefing.weather.models import WeatherFetch, WeatherReport, WeatherType
from euro_aip.models.navpoint import NavPoint

if TYPE_CHECKING:
    from euro_aip.briefing.sources.avwx import AvWxSource
    from euro_aip.models.euro_aip_model import EuroAipModel

logger = logging.getLogger(__name__)

RoutePointLike = Union[str, NavPoint]


def route_point_name(point: RoutePointLike) -> str:
    """The identifier of a route point: the code itself, or a NavPoint's name
    (its coordinates when it has none)."""
    if isinstance(point, NavPoint):
        return point.name or f"{point.latitude:.4f},{point.longitude:.4f}"
    return str(point)


@dataclass
class RouteAirportWeather:
    """Weather data for a single airport along a route.

    Attributes:
        icao: Airport ICAO code.
        name: Airport name (if available).
        distance_from_route_nm: Perpendicular distance to route centerline.
        enroute_distance_nm: ``find_airports_near_route``'s enroute distance
            (closest segment's start + straight distance to the airport; not a
            projection, see there).
        reports: WeatherCollection of all reports for this airport.
        along_track_nm: The airport projected onto the route, NM from departure.
            Signed: negative behind the departure, beyond the route length past
            the destination.
        cross_track_nm: Signed distance off the closest segment's great circle,
            positive right, negative left. Not the segment distance: beyond a
            corner or a route end it is smaller than the distance to the route.
        route_end: "departure" / "destination" when the projection falls off
            that end of the route, else None.
    """

    icao: str
    name: Optional[str]
    distance_from_route_nm: float
    enroute_distance_nm: Optional[float]
    reports: WeatherCollection = field(default_factory=lambda: WeatherCollection([]))
    along_track_nm: Optional[float] = None
    cross_track_nm: Optional[float] = None
    route_end: Optional[str] = None

    @property
    def latest_metar(self) -> Optional[WeatherReport]:
        """Most recent METAR/SPECI for this airport."""
        return self.reports.metars().latest()

    @property
    def latest_taf(self) -> Optional[WeatherReport]:
        """Most recent TAF for this airport."""
        return self.reports.tafs().latest()

    @property
    def has_weather(self) -> bool:
        """Whether any weather reports exist for this airport."""
        return len(self.reports) > 0


@dataclass
class RouteWeatherResult:
    """Weather along a route corridor.

    Attributes:
        route_icaos: ICAO codes defining the route.
        corridor_nm: Corridor width in nautical miles.
        airports: All airports found along the route, sorted by enroute distance.
        metar_failed: Airports (current ident) whose METAR request failed: their
            METARs may be missing, rather than not issued. Empty when all were
            answered; None when the source does not say (it only has
            ``fetch_weather``).
        taf_failed: The same for TAFs.
    """

    route_icaos: List[str]
    corridor_nm: float
    airports: List[RouteAirportWeather] = field(default_factory=list)
    metar_failed: Optional[List[str]] = None
    taf_failed: Optional[List[str]] = None

    @property
    def airports_with_weather(self) -> List[RouteAirportWeather]:
        """Airports that have at least one weather report."""
        return [a for a in self.airports if a.has_weather]

    @property
    def collection(self) -> WeatherCollection:
        """All weather reports merged into a single collection."""
        all_reports = []
        for airport in self.airports:
            all_reports.extend(airport.reports.all())
        return WeatherCollection(all_reports)


class RouteWeatherService:
    """Orchestrates spatial airport discovery and weather fetching for a route.

    Combines EuroAipModel.find_airports_near_route() for spatial queries
    with AvWxSource for live weather data.

    Example:
        from euro_aip import load_model
        from euro_aip.briefing.sources.avwx import AvWxSource
        from euro_aip.briefing.weather.route_weather import RouteWeatherService

        model = load_model("airports.db")
        service = RouteWeatherService()
        result = service.fetch_route_weather(
            ["EGLL", "LFPG"], corridor_nm=25, model=model
        )
        for apt in result.airports_with_weather:
            metar = apt.latest_metar
            print(f"{apt.icao} ({apt.name}): {metar.flight_category}")
    """

    def __init__(self, source: Optional['AvWxSource'] = None):
        """
        Args:
            source: AvWxSource instance. Created automatically if not provided.
        """
        self._source = source

    def _get_source(self) -> 'AvWxSource':
        if self._source is None:
            from euro_aip.briefing.sources.avwx import AvWxSource
            self._source = AvWxSource()
        return self._source

    def fetch_route_weather(
        self,
        route_icaos: Sequence[RoutePointLike],
        corridor_nm: float,
        model: 'EuroAipModel',
        metar_hours: float = 3,
    ) -> RouteWeatherResult:
        """
        Find airports along a route and fetch their weather.

        Args:
            route_icaos: The route waypoints, as codes or NavPoints. A code is
                looked up as an airport; pass NavPoints for navaids, fixes and
                lat/lon points, which the airport table cannot place (an
                unplaceable code is dropped from the route geometry).
            corridor_nm: Corridor width in nautical miles from route centerline.
            model: EuroAipModel with airport database for spatial queries.
            metar_hours: Hours of METAR history to fetch.

        Returns:
            RouteWeatherResult with airports sorted by enroute distance. With a
            source that has ``fetch_weather_result`` (AvWxSource), it also names
            the airports whose request failed (``metar_failed``, ``taf_failed``).
        """
        route_names = [route_point_name(p) for p in route_icaos]

        # 1. Find airports near the route
        nearby = model.find_airports_near_route(list(route_icaos), distance_nm=corridor_nm)
        logger.info(
            "Found %d airports within %dnm of route %s",
            len(nearby), corridor_nm, "-".join(route_names),
        )

        # 2. Build airport info list
        airport_infos = {}
        # Previous code -> current code. An airport renumbered in the AIP can
        # still have its METAR/TAF issued under the old code (Logroño: LERJ in
        # the AIP, LELO on the METAR), so both are requested and the reports
        # are filed under the current one.
        aliases: dict[str, str] = {}
        for entry in nearby:
            airport = entry["airport"]
            icao = airport.ident
            airport_infos[icao] = RouteAirportWeather(
                icao=icao,
                name=getattr(airport, "name", None),
                distance_from_route_nm=entry["segment_distance_nm"],
                enroute_distance_nm=entry.get("enroute_distance_nm"),
                along_track_nm=entry.get("along_track_nm"),
                cross_track_nm=entry.get("cross_track_nm"),
                route_end=entry.get("route_end"),
            )
            alt_ident = getattr(airport, "alt_ident", None)
            if isinstance(alt_ident, str) and alt_ident and alt_ident != icao:
                aliases[alt_ident.upper()] = icao

        # Ensure route airports are always included. Route waypoints may be
        # navaids, intersections or lat/lon points (e.g. "5117N00009E"); only
        # 4-letter ICAO codes are real airports with METAR/TAF — skip the rest.
        for icao in route_names:
            icao_upper = icao.upper()
            if not (len(icao_upper) == 4 and icao_upper.isalpha()):
                continue
            if icao_upper not in airport_infos and icao_upper not in aliases:
                airport_infos[icao_upper] = RouteAirportWeather(
                    icao=icao_upper,
                    name=None,
                    distance_from_route_nm=0.0,
                    enroute_distance_nm=None,
                )

        # 3-4. Fetch weather for all airports, and file it under them
        metar_failed, taf_failed = self._fetch_into(airport_infos, aliases, metar_hours)

        # 5. Sort by enroute distance (None values at end)
        airports_sorted = sorted(
            airport_infos.values(),
            key=lambda a: a.enroute_distance_nm if a.enroute_distance_nm is not None else float("inf"),
        )

        return RouteWeatherResult(
            route_icaos=route_names,
            corridor_nm=corridor_nm,
            airports=airports_sorted,
            metar_failed=metar_failed,
            taf_failed=taf_failed,
        )

    def _fetch_into(
        self,
        airport_infos: dict[str, RouteAirportWeather],
        aliases: dict[str, str],
        metar_hours: float,
    ) -> Tuple[Optional[List[str]], Optional[List[str]]]:
        """Fetch the reports of ``airport_infos`` (by current code) and add them.

        ``aliases`` maps previous codes to current ones: they are requested too,
        and their reports filed under the current code. Returns the airports whose
        METAR / TAF request failed (None: the source does not say).
        """
        # A code that is some airport's own ident is never treated as an alias
        aliases = {alt: icao for alt, icao in aliases.items() if alt not in airport_infos}

        all_icaos = list(airport_infos.keys()) + list(aliases.keys())
        source = self._get_source()
        metar_failed = taf_failed = None
        fetch_result = getattr(source, "fetch_weather_result", None)
        fetched = fetch_result(all_icaos, metar_hours=metar_hours) if callable(fetch_result) else None
        if isinstance(fetched, WeatherFetch):
            reports = fetched.reports
            # Under either code: the reports may be issued under the one that failed.
            metar_failed, taf_failed = (
                list(dict.fromkeys(aliases.get(i, i) for i in failed))
                for failed in (fetched.metar_failed, fetched.taf_failed)
            )
        else:
            # A source with only fetch_weather (or a stub answering anything):
            # its outcome is unknown.
            reports = source.fetch_weather(all_icaos, metar_hours=metar_hours)

        # Distribute reports to airports by ICAO
        for report in reports:
            icao = report.icao.upper()
            icao = aliases.get(icao, icao)
            if icao in airport_infos:
                existing = list(airport_infos[icao].reports.all())
                existing.append(report)
                airport_infos[icao].reports = WeatherCollection(existing)

        return metar_failed, taf_failed

    def fetch_airports_weather_result(
        self,
        icaos: Sequence[str],
        model: 'EuroAipModel',
        metar_hours: float = 3,
    ) -> RouteWeatherResult:
        """
        Fetch weather for exactly these airports, whatever lies between them.

        For a list that is not a route: :meth:`fetch_route_weather` would also
        fetch every airport near the lines from each one to the next. Previous
        codes and failed requests are handled as there.

        Args:
            icaos: Airport codes, in any order; anything but a 4-letter code is
                skipped. An airport is listed once, under its current code.
            model: EuroAipModel, used only to match previous codes to current ones.
            metar_hours: Hours of METAR history to fetch.

        Returns:
            RouteWeatherResult with the airports in the order given, no distances
            and ``corridor_nm`` 0.
        """
        airport_infos: dict[str, RouteAirportWeather] = {}
        aliases: dict[str, str] = {}
        for code in icaos:
            code = code.upper().strip()
            if not (len(code) == 4 and code.isalpha()):
                continue
            airport = model.find_airport_by_code(code)
            icao = airport.ident if airport is not None else code
            airport_infos.setdefault(icao, RouteAirportWeather(
                icao=icao,
                name=getattr(airport, "name", None),
                distance_from_route_nm=0.0,
                enroute_distance_nm=None,
            ))
            alt_ident = getattr(airport, "alt_ident", None)
            if isinstance(alt_ident, str) and alt_ident and alt_ident != icao:
                aliases[alt_ident.upper()] = icao

        metar_failed, taf_failed = self._fetch_into(airport_infos, aliases, metar_hours)
        return RouteWeatherResult(
            route_icaos=list(icaos),
            corridor_nm=0,
            airports=list(airport_infos.values()),
            metar_failed=metar_failed,
            taf_failed=taf_failed,
        )

    def fetch_airports_weather(
        self,
        icaos: List[str],
        metar_hours: float = 3,
    ) -> WeatherCollection:
        """
        Fetch weather for a known list of airports (no spatial query).

        Args:
            icaos: List of ICAO airport codes.
            metar_hours: Hours of METAR history to fetch.

        Returns:
            WeatherCollection with all fetched reports.
        """
        source = self._get_source()
        reports = source.fetch_weather(icaos, metar_hours=metar_hours)
        return WeatherCollection(reports)
