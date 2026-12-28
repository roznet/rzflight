"""METAR/TAF issued under an airport's previous code are filed under its current one."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from euro_aip.briefing.weather.models import (
    FlightCategory, WeatherFetch, WeatherReport, WeatherType,
)
from euro_aip.briefing.weather.route_weather import RouteWeatherService
from euro_aip.models.airport import Airport
from euro_aip.models.euro_aip_model import EuroAipModel


def _metar(icao):
    return WeatherReport(
        icao=icao,
        report_type=WeatherType.METAR,
        raw_text=f"METAR {icao} 211230Z 24010KT 9999 FEW040 18/09 Q1015",
        flight_category=FlightCategory.VFR,
        source="avwx",
    )


def _fetch(route_icaos, nearby_airports, reports):
    model = MagicMock()
    model.find_airports_near_route.return_value = [
        {"airport": airport, "segment_distance_nm": 0.0, "enroute_distance_nm": 0.0}
        for airport in nearby_airports
    ]
    source = MagicMock()
    source.fetch_weather.return_value = reports
    result = RouteWeatherService(source=source).fetch_route_weather(
        route_icaos, corridor_nm=1, model=model,
    )
    return result, source.fetch_weather.call_args[0][0]


LOGRONO = SimpleNamespace(ident="LERJ", alt_ident="LELO", name="Logroño-Agoncillo Airport")


def test_metar_under_previous_code_is_filed_under_current_code():
    result, requested = _fetch(["LERJ"], [LOGRONO], [_metar("LELO")])

    assert set(requested) == {"LERJ", "LELO"}
    [airport] = result.airports
    assert airport.icao == "LERJ"
    assert airport.latest_metar.raw_text.startswith("METAR LELO")


def test_route_given_by_previous_code_is_not_duplicated():
    result, requested = _fetch(["LELO"], [LOGRONO], [])

    assert [a.icao for a in result.airports] == ["LERJ"]
    assert sorted(requested) == ["LELO", "LERJ"]


def test_airport_without_alias_requests_only_its_code():
    oxford = SimpleNamespace(ident="EGTK", alt_ident=None, name="Oxford")

    _, requested = _fetch(["EGTK"], [oxford], [])

    assert requested == ["EGTK"]


# --- fetch_airports_weather_result: an exact list, not a route ---


def _model(*airports):
    model = EuroAipModel()
    for ident, alt_ident in airports:
        model.add_airport(Airport(ident=ident, alt_ident=alt_ident, name=f"{ident} Field"))
    return model


def test_exact_list_asks_for_nothing_in_between():
    model = _model(("EGLL", None), ("LFPG", None), ("LFAT", None))
    source = MagicMock()
    source.fetch_weather_result.return_value = WeatherFetch(
        reports=[_metar("LFPG")], metar_failed=["EGLL"], taf_failed=[],
    )

    result = RouteWeatherService(source=source).fetch_airports_weather_result(
        ["LFPG", "EGLL", "ZZZZ", "CAL"], model, metar_hours=2,
    )

    source.fetch_weather_result.assert_called_once_with(["LFPG", "EGLL", "ZZZZ"], metar_hours=2)
    assert [a.icao for a in result.airports] == ["LFPG", "EGLL", "ZZZZ"]
    assert [a.icao for a in result.airports_with_weather] == ["LFPG"]
    assert (result.metar_failed, result.taf_failed) == (["EGLL"], [])


def test_exact_list_files_a_previous_code_under_the_current_one():
    model = _model(("LERJ", "LELO"))
    source = MagicMock()
    source.fetch_weather_result.return_value = WeatherFetch(
        reports=[_metar("LELO")], metar_failed=["LELO"], taf_failed=[],
    )

    for icaos in (["LERJ"], ["LELO"], ["LELO", "LERJ"]):
        result = RouteWeatherService(source=source).fetch_airports_weather_result(icaos, model)
        assert source.fetch_weather_result.call_args.args[0] == ["LERJ", "LELO"]
        [airport] = result.airports
        assert airport.icao == "LERJ" and airport.has_weather
        assert result.metar_failed == ["LERJ"]
