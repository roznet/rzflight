"""Tests for AvWxSource — aviationweather.gov API fetcher."""

from unittest.mock import MagicMock, patch
import pytest
from requests.exceptions import Timeout

from euro_aip.briefing.sources.avwx import AvWxSource
from euro_aip.briefing.weather.models import WeatherType, FlightCategory


class MockResponse:
    """Minimal mock for requests.Response."""

    def __init__(self, text="", status_code=200, json_data=None):
        self.text = text
        self.status_code = status_code
        self._json_data = json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            from requests.exceptions import HTTPError
            raise HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if self._json_data is None:
            import json
            return json.loads(self.text)
        return self._json_data


def make_session(response_text="", status_code=200):
    """Create a mock session returning a fixed response."""
    session = MagicMock()
    session.headers = {}
    session.get.return_value = MockResponse(response_text, status_code)
    return session


def make_json_session(json_data, status_code=200):
    """Create a mock session returning a fixed JSON payload."""
    session = MagicMock()
    session.headers = {}
    session.get.return_value = MockResponse(status_code=status_code, json_data=json_data)
    return session


def synthetic_icaos(n):
    """Generate n unique, valid (4-letter, all-alpha) ICAO-shaped codes."""
    import string
    a = string.ascii_uppercase
    return ["Q" + a[i // 676 % 26] + a[i // 26 % 26] + a[i % 26] for i in range(n)]


SAMPLE_ISIGMET = [
    {
        "icaoId": "EGTT",
        "firId": "EGTT",
        "firName": "LONDON",
        "validTimeFrom": "2026-05-20 10:00:00",
        "validTimeTo": "2026-05-20 14:00:00",
        "dir": "NE",
        "spd": 15,
        "hazard": "TURB",
        "qualifier": "SEV",
        "base": 10000,
        "top": 24000,
        "coords": [
            {"lat": 51.0, "lon": -2.0},
            {"lat": 52.0, "lon": -2.0},
            {"lat": 52.0, "lon": 0.0},
            {"lat": 51.0, "lon": 0.0},
            {"lat": 51.0, "lon": -2.0},
        ],
        "rawSigmet": "EGTT SIGMET 01 VALID 201000/201400 SEV TURB",
    }
]


class TestFetchIsigmet:
    """Test SIGMET fetching and parsing."""

    def test_single_sigmet(self):
        session = make_json_session(SAMPLE_ISIGMET)
        source = AvWxSource(session=session)

        sigmets = source.fetch_isigmet()

        assert len(sigmets) == 1
        assert sigmets[0].fir_id == "EGTT"
        assert sigmets[0].hazard == "TURB"
        assert sigmets[0].source == "avwx"

    def test_default_params(self):
        session = make_json_session([])
        source = AvWxSource(session=session)
        source.fetch_isigmet()

        params = session.get.call_args[1]["params"]
        assert params["format"] == "json"
        assert params["region"] == "eur"

    def test_hazard_param_forwarded(self):
        session = make_json_session([])
        source = AvWxSource(session=session)
        source.fetch_isigmet(hazard="turb")

        params = session.get.call_args[1]["params"]
        assert params["hazard"] == "turb"

    def test_level_param_forwarded(self):
        session = make_json_session([])
        source = AvWxSource(session=session)
        source.fetch_isigmet(level=10000)

        params = session.get.call_args[1]["params"]
        assert params["level"] == "10000"

    def test_204_no_content(self):
        session = make_session("", status_code=204)
        source = AvWxSource(session=session)
        assert source.fetch_isigmet() == []

    def test_http_error_returns_empty(self):
        session = make_json_session([], status_code=500)
        source = AvWxSource(session=session)
        assert source.fetch_isigmet() == []

    def test_unexpected_payload_returns_empty(self):
        session = make_json_session({"error": "bad request"})
        source = AvWxSource(session=session)
        assert source.fetch_isigmet() == []

    def test_skips_non_dict_entries(self):
        session = make_json_session([SAMPLE_ISIGMET[0], "garbage", 42])
        source = AvWxSource(session=session)
        sigmets = source.fetch_isigmet()
        assert len(sigmets) == 1


def _awc_sigmet(fir, series, start, end):
    """An isigmet JSON object; times are datetimes, sent as epoch seconds."""
    return {
        "firId": fir, "seriesId": series, "hazard": "TS", "qualifier": "EMBD",
        "validTimeFrom": int(start.timestamp()), "validTimeTo": int(end.timestamp()),
        "coords": [{"lat": 39.0, "lon": 2.0}, {"lat": 40.0, "lon": 2.0}, {"lat": 40.0, "lon": 3.0}],
        "rawSigmet": f"{fir} SIGMET {series} VALID",
    }


class _IsigmetQueryHelpers:
    """A mock isigmet endpoint that answers each query by its ``date``. No
    tests here, so subclasses don't re-run each other's."""

    BASE = "2026-10-05T06:36:00Z"

    @staticmethod
    def _at(minutes):
        from datetime import datetime, timedelta, timezone
        return datetime(2026, 10, 5, 6, 36, tzinfo=timezone.utc) + timedelta(minutes=minutes)

    def _session(self, sigmets, fail_at=()):
        """Answer each query with the SIGMETs valid at its ``date``; raise a
        timeout for the dates in ``fail_at`` (minutes after BASE)."""
        from datetime import datetime

        fail_dates = {self._at(m).strftime("%Y-%m-%dT%H:%M:%SZ") for m in fail_at}

        def get(url, params=None, timeout=None):
            date = params["date"]
            if date in fail_dates:
                raise Timeout("read timed out")
            t = datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp()
            valid = [s for s in sigmets if s["validTimeFrom"] <= t <= s["validTimeTo"]]
            return MockResponse(status_code=200, json_data=valid)

        session = MagicMock()
        session.headers = {}
        session.get.side_effect = get
        return session

    def _fetch(self, session, **kw):
        from datetime import timedelta
        source = AvWxSource(session=session, retry_backoff=0)
        return source.fetch_isigmet(date=self.BASE, lookahead=timedelta(hours=4), **kw)


class TestFetchIsigmetLookahead(_IsigmetQueryHelpers):
    """isigmet lists only SIGMETs valid at the query time; the lookahead adds
    shifted queries for the ones issued but not yet valid (#683)."""

    def test_expiring_soon_and_pending_both_kept(self):
        expiring = _awc_sigmet("LECB", "2", self._at(-120), self._at(30))
        pending = _awc_sigmet("LECB", "3", self._at(90), self._at(330))
        sigmets = self._fetch(self._session([expiring, pending]))
        assert [s.raw_text for s in sigmets] == ["LECB SIGMET 2 VALID", "LECB SIGMET 3 VALID"]

    def test_queries_every_step_up_to_the_horizon(self):
        session = self._session([])
        self._fetch(session)
        dates = [c.kwargs["params"]["date"] for c in session.get.call_args_list]
        assert dates[0] == self.BASE
        assert dates[1:] == [
            self._at(30 * k).strftime("%Y-%m-%dT%H:%M:%SZ") for k in range(1, 9)
        ]

    def test_duplicates_across_steps_merged(self):
        long_lived = _awc_sigmet("LFMM", "T01", self._at(-60), self._at(300))
        sigmets = self._fetch(self._session([long_lived]))
        assert len(sigmets) == 1

    def test_same_series_new_validity_kept_apart(self):
        # Same FIR + series but a new validity start is a different SIGMET.
        a = _awc_sigmet("LECB", "3", self._at(-30), self._at(60))
        b = _awc_sigmet("LECB", "3", self._at(120), self._at(240))
        b["rawSigmet"] = "LECB SIGMET 3 VALID LATER"
        assert len(self._fetch(self._session([a, b]))) == 2

    def test_dedupe_falls_back_to_raw_text(self):
        s = _awc_sigmet("EGTT", "1", self._at(-60), self._at(300))
        del s["seriesId"]
        assert len(self._fetch(self._session([s]))) == 1

    def test_failing_lookahead_step_keeps_now_and_earlier_steps(self):
        now_sigmet = _awc_sigmet("LECB", "2", self._at(-120), self._at(20))
        early = _awc_sigmet("LECB", "3", self._at(25), self._at(100))
        late = _awc_sigmet("LECB", "4", self._at(150), self._at(300))
        session = self._session([now_sigmet, early, late], fail_at=(60,))
        sigmets = self._fetch(session)
        assert [s.raw_text for s in sigmets] == ["LECB SIGMET 2 VALID", "LECB SIGMET 3 VALID"]
        # The failed step is not retried, and it ends the lookahead.
        assert session.get.call_count == 3

    def test_failing_now_query_behaves_as_before(self):
        pending = _awc_sigmet("LECB", "3", self._at(90), self._at(330))
        session = self._session([pending], fail_at=(0,))
        assert self._fetch(session) == []
        # Retried as before, and no lookahead query is made.
        assert session.get.call_count == AvWxSource.DEFAULT_MAX_RETRIES + 1

    def test_no_lookahead_is_one_query(self):
        session = make_json_session([])
        AvWxSource(session=session).fetch_isigmet()
        assert session.get.call_count == 1
        assert "date" not in session.get.call_args[1]["params"]

    def test_lookahead_from_now_without_date(self):
        from datetime import datetime, timedelta, timezone
        session = make_json_session([])
        before = datetime.now(timezone.utc)
        AvWxSource(session=session).fetch_isigmet(lookahead=timedelta(hours=1))
        dates = [c.kwargs["params"].get("date") for c in session.get.call_args_list]
        assert dates[0] is None and len(dates) == 3
        first = datetime.fromisoformat(dates[1].replace("Z", "+00:00"))
        assert timedelta(minutes=29) <= first - before <= timedelta(minutes=31)


class TestFetchIsigmetResult(_IsigmetQueryHelpers):
    """fetch_isigmet_result tells a failed fetch from "none listed" and says
    which query times succeeded (#686 in flyfun-weather)."""

    def _result(self, session, **kw):
        from datetime import timedelta
        source = AvWxSource(session=session, retry_backoff=0)
        return source.fetch_isigmet_result(date=self.BASE, lookahead=timedelta(hours=4), **kw)

    def test_all_queries_succeed(self):
        pending = _awc_sigmet("LECB", "3", self._at(90), self._at(330))
        result = self._result(self._session([pending]))
        assert result.base_ok
        assert [s.raw_text for s in result.reports] == ["LECB SIGMET 3 VALID"]
        assert result.queried_at == [self._at(30 * k) for k in range(0, 9)]

    def test_failed_base_query_is_not_none_listed(self):
        pending = _awc_sigmet("LECB", "3", self._at(90), self._at(330))
        result = self._result(self._session([pending], fail_at=(0,)))
        assert not result.base_ok
        assert result.reports == [] and result.queried_at == []

    def test_unexpected_base_payload_is_a_failure(self):
        session = make_json_session({"error": "bad request"})
        result = AvWxSource(session=session).fetch_isigmet_result()
        assert not result.base_ok

    def test_empty_base_payload_is_none_listed(self):
        result = AvWxSource(session=make_session("", status_code=204)).fetch_isigmet_result()
        assert result.base_ok and result.reports == []
        assert len(result.queried_at) == 1

    def test_failed_lookahead_step_bounds_the_coverage(self):
        # Steps at +30 ok, +60 fails: the lookahead ends there.
        result = self._result(self._session([], fail_at=(60,)))
        assert result.base_ok
        assert result.queried_at == [self._at(0), self._at(30)]
        # A SIGMET from +150 is beyond what was queried: its absence says nothing.
        assert not result.covers(self._at(150), self._at(390))
        # One valid from -60 to +120 would have been listed by the base query.
        assert result.covers(self._at(-60), self._at(120))

    def test_covers_needs_a_query_well_inside_the_validity(self):
        result = self._result(self._session([]))
        # Queries every 30 min from +0 to +240; margin 30 min each side.
        assert result.covers(self._at(150), self._at(390))       # +180 inside
        assert not result.covers(self._at(230), self._at(470))   # +240 only 10 min in
        assert not result.covers(self._at(-100), self._at(20))   # ends too soon after +0
        assert not result.covers(None, self._at(120))

    def test_fetch_isigmet_still_returns_the_list(self):
        pending = _awc_sigmet("LECB", "3", self._at(90), self._at(330))
        sigmets = self._fetch(self._session([pending]))
        assert [s.raw_text for s in sigmets] == ["LECB SIGMET 3 VALID"]


class TestIsigmetCovers:
    def test_naive_times_are_utc(self):
        from datetime import datetime, timezone
        from euro_aip.briefing.weather.sigmet import isigmet_covers
        q = [datetime(2026, 10, 5, 8, 0, tzinfo=timezone.utc)]
        assert isigmet_covers(q, datetime(2026, 10, 5, 7, 0), datetime(2026, 10, 5, 11, 0))

    def test_unknown_queries_cover_nothing(self):
        from datetime import datetime
        from euro_aip.briefing.weather.sigmet import isigmet_covers
        assert not isigmet_covers(None, datetime(2026, 10, 5, 7), datetime(2026, 10, 5, 11))
        assert not isigmet_covers([], datetime(2026, 10, 5, 7), datetime(2026, 10, 5, 11))


class TestFetchMetars:
    """Test METAR fetching and parsing."""

    def test_single_metar(self):
        raw = "METAR EGLL 211250Z 27010KT 9999 SCT030 BKN045 15/08 Q1020"
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL"])

        assert len(reports) == 1
        assert reports[0].icao == "EGLL"
        assert reports[0].report_type == WeatherType.METAR
        assert reports[0].source == "avwx"

    def test_multiple_metars(self):
        raw = (
            "METAR EGLL 211250Z 27010KT 9999 SCT030 BKN045 15/08 Q1020\n"
            "METAR LFPG 211230Z 24015KT 9999 FEW040 18/09 Q1015\n"
        )
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL", "LFPG"])

        assert len(reports) == 2
        icaos = {r.icao for r in reports}
        assert icaos == {"EGLL", "LFPG"}

    def test_empty_lines_skipped(self):
        raw = "\n\nMETAR EGLL 211250Z 27010KT 9999 SCT030 15/08 Q1020\n\n\n"
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL"])
        assert len(reports) == 1

    def test_204_no_content(self):
        session = make_session("", status_code=204)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["XXXX"])
        assert reports == []

    def test_unparseable_lines_skipped(self):
        raw = (
            "METAR EGLL 211250Z 27010KT 9999 SCT030 15/08 Q1020\n"
            "GARBAGE NOT A METAR\n"
        )
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL"])
        # Should get at least the valid one; garbage may or may not parse
        assert any(r.icao == "EGLL" for r in reports)

    def test_metar_hours_param(self):
        session = make_session("")
        source = AvWxSource(session=session)
        source.fetch_metars(["EGLL"], hours=6)

        call_kwargs = session.get.call_args
        assert call_kwargs[1]["params"]["hours"] == "6"

    def test_source_tag(self):
        raw = "METAR EGLL 211250Z 27010KT 9999 SCT030 15/08 Q1020"
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL"])
        assert reports[0].source == "avwx"


class TestFetchTafs:
    """Test TAF fetching and parsing."""

    def test_single_taf(self):
        raw = "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040"
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_tafs(["EGLL"])

        assert len(reports) == 1
        assert reports[0].icao == "EGLL"
        assert reports[0].report_type == WeatherType.TAF

    def test_multiline_taf(self):
        raw = (
            "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040\n"
            "     TEMPO 2114/2118 4000 TSRA BKN020CB\n"
        )
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_tafs(["EGLL"])
        assert len(reports) == 1
        assert reports[0].icao == "EGLL"

    def test_multiple_tafs(self):
        raw = (
            "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040\n"
            "     TEMPO 2114/2118 4000 TSRA BKN020CB\n"
            "TAF LFPG 211100Z 2112/2218 18008KT 9999 SCT035\n"
        )
        session = make_session(raw)
        source = AvWxSource(session=session)

        reports = source.fetch_tafs(["EGLL", "LFPG"])
        assert len(reports) == 2
        icaos = {r.icao for r in reports}
        assert icaos == {"EGLL", "LFPG"}

    def test_204_no_content(self):
        session = make_session("", status_code=204)
        source = AvWxSource(session=session)

        reports = source.fetch_tafs(["XXXX"])
        assert reports == []


class TestSplitTafBlocks:
    """Test TAF text splitting logic."""

    def test_single_block(self):
        raw = "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040"
        blocks = AvWxSource._split_taf_blocks(raw)
        assert len(blocks) == 1

    def test_two_blocks_by_taf_prefix(self):
        raw = (
            "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040\n"
            "TAF LFPG 211100Z 2112/2218 18008KT 9999 SCT035\n"
        )
        blocks = AvWxSource._split_taf_blocks(raw)
        assert len(blocks) == 2

    def test_multiline_block(self):
        raw = (
            "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040\n"
            "     TEMPO 2114/2118 4000 TSRA BKN020CB\n"
            "     BECMG 2116/2118 27015KT\n"
        )
        blocks = AvWxSource._split_taf_blocks(raw)
        assert len(blocks) == 1
        assert "TEMPO" in blocks[0]
        assert "BECMG" in blocks[0]

    def test_blank_line_separated(self):
        raw = (
            "TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040\n"
            "\n"
            "TAF LFPG 211100Z 2112/2218 18008KT 9999 SCT035\n"
        )
        blocks = AvWxSource._split_taf_blocks(raw)
        assert len(blocks) == 2

    def test_empty_input(self):
        assert AvWxSource._split_taf_blocks("") == []
        assert AvWxSource._split_taf_blocks("   ") == []
        assert AvWxSource._split_taf_blocks(None) == []


class TestBatching:
    """Test ICAO batching for large requests."""

    def test_small_list_single_batch(self):
        session = make_session("")
        source = AvWxSource(session=session)

        source.fetch_metars(["EGLL", "LFPG"])

        # Should be called once
        assert session.get.call_count == 1

    def test_large_list_multiple_batches(self):
        session = make_session("")
        source = AvWxSource(session=session)

        # 500 ICAOs should split into 2 TAF batches (400 + 100)
        icaos = synthetic_icaos(500)
        source.fetch_tafs(icaos)

        assert session.get.call_count == 2

    def test_exact_batch_size(self):
        session = make_session("")
        source = AvWxSource(session=session)

        icaos = synthetic_icaos(400)
        source.fetch_tafs(icaos)

        assert session.get.call_count == 1

    def test_non_icao_ids_filtered(self):
        """Non-ICAO ids (navaids, intersections, lat/lon waypoints) are dropped
        so a single malformed id can't 400 the whole batch."""
        session = make_session("")
        source = AvWxSource(session=session)

        # Mix of valid ICAOs and route waypoints that must be filtered out.
        ids = ["EGTF", "LSGS", "OCK", "5117N00009E", "RINTI", "DJL"]
        batches = list(source._batches(ids, 400))

        assert batches == [["EGTF", "LSGS"]]


class TestMetarReportCap:
    """AWC cuts a METAR answer at 400 reports, whatever the station count (#40)."""

    CAP = 400

    def _session(self, per_station):
        """A fake AWC giving ``per_station`` METARs per id (an int, or a dict by
        id), cut at CAP."""
        def get(url, params=None, timeout=None):
            ids = params["ids"].split(",")
            lines = []
            for icao in ids:
                n = per_station if isinstance(per_station, int) else per_station.get(icao, 1)
                lines += [
                    f"METAR {icao} 21{i // 60 % 24:02d}{i % 60:02d}Z 27010KT 9999 SCT030 15/08 Q1020"
                    for i in range(n)
                ]
            return MockResponse("\n".join(lines[:self.CAP]))

        session = MagicMock()
        session.headers = {}
        session.get.side_effect = get
        return session

    @staticmethod
    def _batch_sizes(session):
        return [len(c.kwargs["params"]["ids"].split(",")) for c in session.get.call_args_list]

    @staticmethod
    def _raws(reports):
        return [r.raw_text for r in reports]

    def test_large_list_returns_every_report(self):
        session = self._session(6)
        icaos = synthetic_icaos(400)
        reports = AvWxSource(session=session).fetch_metars(icaos)

        assert len(reports) == 2400
        assert len(set(self._raws(reports))) == 2400
        assert {r.icao for r in reports} == set(icaos)
        assert self._batch_sizes(session) == [50] * 8

    def test_cut_answer_is_split_without_duplicates(self):
        session = self._session(12)  # twice the expected rate: 600 for 50 stations
        reports = AvWxSource(session=session).fetch_metars(synthetic_icaos(50))

        assert self._batch_sizes(session) == [50, 25, 25]
        assert len(reports) == len(set(self._raws(reports))) == 600

    def test_answer_of_exactly_the_cap_is_split(self):
        session = self._session(8)
        reports = AvWxSource(session=session).fetch_metars(synthetic_icaos(50))

        assert self._batch_sizes(session) == [50, 25, 25]
        assert len(reports) == 400

    def test_single_station_at_the_cap_is_kept_with_a_warning(self, caplog):
        session = self._session({"EGLL": 500})
        with caplog.at_level("WARNING"):
            reports = AvWxSource(session=session).fetch_metars(["EGLL", "LFPG"], hours=200)

        assert sum(r.icao == "EGLL" for r in reports) == self.CAP
        assert sum(r.icao == "LFPG" for r in reports) == 1
        assert "EGLL" in caplog.text and "cap" in caplog.text

    def test_failed_half_loses_only_that_half(self):
        icaos = synthetic_icaos(50)
        session = self._session(12)
        ok = session.get.side_effect

        def get(url, params=None, timeout=None):
            if params["ids"].startswith(icaos[25]):
                raise Timeout("read timed out")
            return ok(url, params=params, timeout=timeout)

        session.get.side_effect = get
        reports = AvWxSource(session=session, retry_backoff=0).fetch_metars(icaos)
        assert {r.icao for r in reports} == set(icaos[:25])

    @pytest.mark.parametrize("hours,size", [
        (0, 300), (0.5, 300), (1, 150), (3, 50), (6, 25), (24, 6), (1000, 1),
    ])
    def test_batch_size_follows_hours(self, hours, size):
        assert AvWxSource(session=self._session(1))._metar_batch_size(hours) == size

    def test_small_request_is_one_call(self):
        session = self._session(6)
        assert len(AvWxSource(session=session).fetch_metars(["EGLL", "LFPG", "EDDF"])) == 18
        assert session.get.call_count == 1

    def test_repeated_code_across_batches_fetched_once(self):
        session = self._session(6)
        icaos = synthetic_icaos(60)
        reports = AvWxSource(session=session).fetch_metars(icaos + [icaos[0].lower()])
        assert len(reports) == 360


class TestFetchWeather:
    """Test combined METAR + TAF fetch."""

    def test_combines_metars_and_tafs(self):
        session = make_session()
        source = AvWxSource(session=session)

        # First call for metars, second for tafs
        session.get.side_effect = [
            MockResponse("METAR EGLL 211250Z 27010KT 9999 SCT030 15/08 Q1020"),
            MockResponse("TAF EGLL 211100Z 2112/2218 24012KT 9999 FEW040"),
        ]

        reports = source.fetch_weather(["EGLL"])

        metars = [r for r in reports if r.report_type in (WeatherType.METAR, WeatherType.SPECI)]
        tafs = [r for r in reports if r.report_type == WeatherType.TAF]
        assert len(metars) == 1
        assert len(tafs) == 1


class TestFetchWeatherResult:
    """fetch_weather_result names the stations whose request failed (#42)."""

    @staticmethod
    def _session(fail, per_station=1):
        """A fake AWC; ``fail(endpoint, ids)`` true makes the request time out."""
        def get(url, params=None, timeout=None):
            endpoint, ids = url.rsplit("/", 1)[1], params["ids"].split(",")
            if fail(endpoint, ids):
                raise Timeout("read timed out")
            if endpoint == "taf":
                return MockResponse("\n".join(
                    f"TAF {i} 211100Z 2112/2218 24012KT 9999 FEW040" for i in ids))
            return MockResponse("\n".join([
                f"METAR {i} 21{n // 60:02d}{n % 60:02d}Z 27010KT 9999 SCT030 15/08 Q1020"
                for i in ids for n in range(per_station)
            ][:400]))

        session = MagicMock()
        session.headers = {}
        session.get.side_effect = get
        return session

    @staticmethod
    def _metar_icaos(fetch):
        return {r.icao for r in fetch.reports if r.report_type == WeatherType.METAR}

    def test_failed_batch_is_named_and_the_others_kept(self):
        icaos = synthetic_icaos(120)  # METAR batches of 50, 50 and 20
        session = self._session(lambda ep, ids: ep == "metar" and icaos[50] in ids)
        fetch = AvWxSource(session=session, retry_backoff=0).fetch_weather_result(icaos)

        assert fetch.metar_failed == icaos[50:100]
        assert fetch.taf_failed == []
        assert self._metar_icaos(fetch) == set(icaos[:50] + icaos[100:])
        assert sum(r.report_type == WeatherType.TAF for r in fetch.reports) == 120

    def test_failed_half_of_a_split_batch_marks_only_that_half(self):
        icaos = synthetic_icaos(50)
        session = self._session(
            lambda ep, ids: ep == "metar" and len(ids) == 25 and icaos[25] in ids,
            per_station=12,  # 600 reports: the first answer is cut
        )
        fetch = AvWxSource(session=session, retry_backoff=0).fetch_weather_result(icaos)

        assert fetch.metar_failed == icaos[25:]
        assert self._metar_icaos(fetch) == set(icaos[:25])

    def test_taf_failure_kept_apart(self):
        session = self._session(lambda ep, ids: ep == "taf")
        fetch = AvWxSource(session=session, retry_backoff=0).fetch_weather_result(["EGLL", "LFPG"])

        assert (fetch.metar_failed, fetch.taf_failed) == ([], ["EGLL", "LFPG"])
        assert self._metar_icaos(fetch) == {"EGLL", "LFPG"}

    def test_client_error_is_a_failure(self):
        fetch = AvWxSource(session=make_session("", status_code=400)).fetch_weather_result(["EGLL"])
        assert (fetch.metar_failed, fetch.taf_failed) == (["EGLL"], ["EGLL"])

    @pytest.mark.parametrize("text,status", [
        ("", 204),
        ("", 200),
        ("METAR EGLL 211250Z 27010KT 9999 SCT030 BKN045 15/08 Q1020", 200),
    ])
    def test_no_reports_is_not_a_failure(self, text, status):
        session = make_session(text, status_code=status)
        fetch = AvWxSource(session=session).fetch_weather_result(["EGLL", "LFPG", "OCK"])
        assert (fetch.metar_failed, fetch.taf_failed) == ([], [])

    def test_list_methods_unchanged_on_failure(self):
        icaos = synthetic_icaos(60)
        source = AvWxSource(session=self._session(lambda ep, ids: icaos[0] in ids), retry_backoff=0)
        assert [r.icao for r in source.fetch_metars(icaos)] == icaos[50:]
        assert source.fetch_tafs(icaos) == []
        assert [r.icao for r in source.fetch_weather(icaos)] == icaos[50:]


class TestErrorHandling:
    """Test graceful error handling."""

    def test_http_error_returns_empty(self):
        session = make_session("", status_code=500)
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL"])
        assert reports == []

    def test_request_exception_returns_empty(self):
        session = make_session()
        session.get.side_effect = Exception("Connection timeout")
        source = AvWxSource(session=session)

        reports = source.fetch_metars(["EGLL"])
        assert reports == []

    def test_icao_cleaning(self):
        session = make_session("")
        source = AvWxSource(session=session)

        source.fetch_metars(["  egll  ", "lfpg"])

        call_kwargs = session.get.call_args
        ids = call_kwargs[1]["params"]["ids"]
        assert ids == "EGLL,LFPG"


class TestRetry:
    """Retry behaviour on transient failures (timeouts, connection errors, 5xx)."""

    VALID_METAR = "METAR EGLL 211250Z 27010KT 9999 SCT030 BKN045 15/08 Q1020"

    def test_retries_then_succeeds(self):
        session = make_session()
        session.get.side_effect = [
            Timeout("read timed out"),
            MockResponse(self.VALID_METAR),
        ]
        source = AvWxSource(session=session, retry_backoff=0)

        reports = source.fetch_metars(["EGLL"])

        assert len(reports) == 1
        assert reports[0].icao == "EGLL"
        assert session.get.call_count == 2  # one failure + one success

    def test_exhausts_retries_returns_empty(self):
        session = make_session()
        session.get.side_effect = Timeout("read timed out")
        source = AvWxSource(session=session, max_retries=2, retry_backoff=0)

        reports = source.fetch_metars(["EGLL"])

        assert reports == []
        assert session.get.call_count == 3  # max_retries + 1

    def test_no_retry_when_disabled(self):
        session = make_session()
        session.get.side_effect = Timeout("read timed out")
        source = AvWxSource(session=session, max_retries=0, retry_backoff=0)

        reports = source.fetch_metars(["EGLL"])

        assert reports == []
        assert session.get.call_count == 1

    def test_5xx_is_retried(self):
        session = make_session()
        session.get.side_effect = [
            MockResponse("", status_code=503),
            MockResponse(self.VALID_METAR),
        ]
        source = AvWxSource(session=session, retry_backoff=0)

        reports = source.fetch_metars(["EGLL"])

        assert len(reports) == 1
        assert session.get.call_count == 2
