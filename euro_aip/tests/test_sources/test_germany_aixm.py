import json

import pytest

from euro_aip.models import Airport, EuroAipModel
from euro_aip.models.aip_entry import AIPEntry
from euro_aip.parsers.aixm_germany import GermanAirport
from euro_aip.sources.germany_aixm import GermanyAIXMSource
from euro_aip.storage import DatabaseStorage


def metadata(date='2026-12-24', names=GermanyAIXMSource.DATASETS):
    def leaf(name):
        stem = f'{name.replace(" ", "_")}_{date}_{date}_snapshot'
        return {'type': 'leaf', 'name': name, 'releases': [
            {'type': 'Excel', 'filename': f'{stem}.xlsx'}, {'type': 'AIXM 5.1', 'filename': f'{stem}.xml'}]}
    group = [{'type': 'group', 'name': 'AIP data set', 'items': [leaf(n) for n in names]}]
    return {'Amdts': [
        {'Amdt': 0, 'Metadata': {'datasets': [{'type': 'leaf', 'name': names[0], 'releases': [
            {'type': 'AIXM 5.1', 'filename': 'changes_only_revision.xml'}]}]}},
        {'Amdt': 9999, 'Metadata': {'datasets': group}}]}


@pytest.fixture
def source(test_cache_dir, monkeypatch):
    source = GermanyAIXMSource(str(test_cache_dir), '2026-12-24')
    source.requested = []

    def download(url):
        source.requested.append(url)
        if url.endswith('/rest/'):
            return json.dumps(metadata()).encode()
        return b'<m:AIXMBasicMessage xmlns:m="m"/>'
    monkeypatch.setattr(source, '_download', download)
    return source


def airport(icao, **values):
    rv = GermanAirport(icao=icao, name='TEST FIELD', type='AD', latitude_deg=50.0, longitude_deg=9.0)
    for field_id, value in values.items():
        rv.add(int(field_id[1:]), value)
    return rv


def test_uses_the_snapshot_not_the_revision():
    files = GermanyAIXMSource._find_files(metadata())
    assert files['ED AirportHeliport'] == 'ED_AirportHeliport_2026-12-24_2026-12-24_snapshot.xml'


def test_missing_data_set_is_an_error():
    with pytest.raises(ValueError, match='ED Service'):
        GermanyAIXMSource._find_files(metadata(names=GermanyAIXMSource.DATASETS[:2]))


def test_data_sets_are_cached_but_the_edition_is_checked(source, test_cache_dir):
    source.get_airports()
    assert len(source.requested) == 4
    again = GermanyAIXMSource(str(test_cache_dir))
    again._download = source._download
    again.get_airports()
    assert source.requested[4:] == ['https://aip.dfs.de/datasets/rest/']


def test_error_page_is_not_cached(source, monkeypatch):
    monkeypatch.setattr(source, '_download', lambda url: b'<html>maintenance</html>')
    with pytest.raises(ValueError):
        source._get_dataset('x.xml')
    assert not (source.cache_path / 'x.xml').exists()


def test_new_airport_gets_basic_data(source):
    source._airports = {'EDXX': airport('EDXX', _302='O/R')}
    model = EuroAipModel()
    source.update_model(model, ['EDXX', 'LFPG'])
    assert [a.ident for a in model.airports] == ['EDXX']
    created = model.airports['EDXX']
    assert (created.name, created.latitude_deg, created.iso_country) == ('Test Field', 50.0, 'DE')
    assert created.sources == {'germany_aixm'}


def test_replaces_rows_labelled_by_another_source(source, tmp_path):
    """The label of a field differs per source; the old value must not stay next to the new one."""
    def entry(field, value, field_id, section):
        return AIPEntry(ident='EDXX', section=section, field=field, value=value, std_field_id=field_id,
                        std_field=field, mapping_score=1.0)
    storage = DatabaseStorage(str(tmp_path / 'airports.db'))
    model = EuroAipModel()
    old = Airport(ident='EDXX')
    old.add_aip_entries([entry('Fuel/oil\ntypes', 'AVGAS', 402, 'handling'),
                         entry('Fuel/oil types', 'AVGAS', 402, 'passenger'),
                         entry('Hotels', 'In the vicinity', 501, 'passenger')])
    model.add_airport(old)
    storage.save_model(model)

    source._airports = {'EDXX': airport('EDXX', _402='AVGAS 100 LL')}
    model = storage.load_model()
    source.update_model(model)
    storage.save_model(model)

    rows = {(e.std_field_id, e.value) for e in storage.load_model().airports['EDXX'].aip_entries}
    assert rows == {(402, 'AVGAS 100 LL'), (501, 'In the vicinity')}     # AIXM has no hotels: kept
    changes = storage.get_changes_for_airport('EDXX')['aip_entries']
    assert [(c['old_value'], c['new_value']) for c in changes] == [('AVGAS', 'AVGAS 100 LL')] * 2


def test_airports_are_not_added_to_a_model_that_has_german_ones(source):
    source._airports = {'EDXX': airport('EDXX', _302='O/R'), 'EDYY': airport('EDYY', _302='PPR')}
    model = EuroAipModel()
    model.add_airport(Airport(ident='EDYY'))
    source.update_model(model)
    assert [a.ident for a in model.airports] == ['EDYY']
    assert model.airports['EDYY'].aip_entries[0].value == 'PPR'
