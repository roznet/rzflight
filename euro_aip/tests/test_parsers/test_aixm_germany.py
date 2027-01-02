"""German AIXM data sets (DFS) -> AD 2 fields. Hand-written samples of the DFS structure."""

import pytest

from euro_aip.parsers.aixm_germany import GermanyAIXMParser

HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<message:AIXMBasicMessage xmlns:aixm="http://www.aixm.aero/schema/5.1.1"'
    ' xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:xlink="http://www.w3.org/1999/xlink"'
    ' xmlns:message="http://www.aixm.aero/schema/5.1.1/message">'
)


def message(*features) -> bytes:
    members = ''.join(f'<message:hasMember>{f}</message:hasMember>' for f in features)
    return f'{HEADER}{members}</message:AIXMBasicMessage>'.encode()


def feature(kind, body, uuid='other'):
    return (f'<aixm:{kind}><gml:identifier>{uuid}</gml:identifier><aixm:timeSlice>'
            f'<aixm:{kind}TimeSlice>{body}</aixm:{kind}TimeSlice></aixm:timeSlice></aixm:{kind}>')


def note(text, purpose='REMARK', prop=None):
    prop = f'<aixm:propertyName>{prop}</aixm:propertyName>' if prop else ''
    return (f'<aixm:annotation><aixm:Note>{prop}<aixm:purpose>{purpose}</aixm:purpose><aixm:translatedNote>'
            f'<aixm:LinguisticNote><aixm:note>{text}</aixm:note></aixm:LinguisticNote>'
            f'</aixm:translatedNote></aixm:Note></aixm:annotation>')


def sheet(day='ANY', start='08:00', end='18:00', dst='NO', dates=('01-01', '31-12'), extra=''):
    times = ''.join(f'<aixm:{n}>{v}</aixm:{n}>' for n, v in (('startTime', start), ('endTime', end)) if v)
    return (f'<aixm:timeInterval><aixm:Timesheet><aixm:timeReference>UTC</aixm:timeReference>'
            f'<aixm:startDate>{dates[0]}</aixm:startDate><aixm:endDate>{dates[1]}</aixm:endDate>'
            f'<aixm:day>{day}</aixm:day>{times}<aixm:daylightSavingAdjust>{dst}</aixm:daylightSavingAdjust>'
            f'{extra}</aixm:Timesheet></aixm:timeInterval>')


def sunset(interpretation=None, offset='30'):
    rv = f'<aixm:endEvent>SS</aixm:endEvent><aixm:endTimeRelativeEvent>{offset}</aixm:endTimeRelativeEvent>'
    if interpretation:
        rv += f'<aixm:endEventInterpretation>{interpretation}</aixm:endEventInterpretation>'
    return rv


def status(*sheets):
    return ('<aixm:availability><aixm:ServiceOperationalStatus>' + ''.join(sheets)
            + '</aixm:ServiceOperationalStatus></aixm:availability>')


def airport_feature(body='', icao='EDXX', uuid='ap'):
    icao = f'<aixm:locationIndicatorICAO>{icao}</aixm:locationIndicatorICAO>' if icao else ''
    return feature('AirportHeliport', f'{icao}<aixm:name>TEST</aixm:name><aixm:type>AD</aixm:type>{body}', uuid)


AT_AIRPORT = '<aixm:airportHeliport xlink:href="urn:uuid:ap"/>'


def values(airport='', ground=(), services=()):
    airports = GermanyAIXMParser().parse(message(airport_feature(airport)), message(*ground), message(*services))
    return {r['std_field_id']: r['value'] for r in airports['EDXX'].to_parsed_data()}


def customs(body):
    return values(ground=[feature('PassengerService', f'{body}{AT_AIRPORT}<aixm:type>CUST</aixm:type>')]).get(302)


class TestHours:
    def test_h24(self):
        assert customs(status(sheet(start='00:00', end='24:00'))) == 'H24'

    def test_summer_time_and_day_groups(self):
        text = customs(status(
            sheet('SUN', '08:00', '18:00', 'YES'), sheet('WORK_DAY', '05:00', '21:00', 'YES'),
            sheet('SAT', '08:00', '18:00', 'YES'), sheet('HOL', '08:00', '18:00', 'YES')))
        assert text == 'Mon – Fri 0500 (0400) – 2100 (2000)\nSat, Sun, HOL 0800 (0700) – 1800 (1700)'

    def test_seasons(self):
        text = customs(status(
            sheet(start='07:00', end='17:00', dates=('EDLST', 'SDLST')),
            sheet(start='06:00', end='16:00', dates=('SDLST', 'EDLST'))))
        assert text == 'WIN:\n0700 – 1700\nSUM:\n0600 – 1600'

    def test_same_hours_in_two_seasons_are_both_kept(self):
        """EDGS: March and October have the same hours."""
        text = customs(status(
            sheet(start='07:00', end='19:00', dates=('01-10', '31-10')),
            sheet(start='07:00', end='19:00', dates=('01-03', '31-03'))))
        assert text == '1 OCT – 31 OCT:\n0700 – 1900\n1 MAR – 31 MAR:\n0700 – 1900'

    def test_interleaved_seasons_are_grouped(self):
        """EDHK lists the days of a season apart from each other."""
        may, april = ('01-05', '31-08'), ('01-04', '30-04')
        text = customs(status(
            sheet('WORK_DAY', '07:00', '16:00', dates=may), sheet('ANY', '07:00', '16:00', dates=april),
            sheet('SAT', '07:00', '17:00', dates=may)))
        assert text == '1 MAY – 31 AUG:\nMon – Fri 0700 – 1600\nSat 0700 – 1700\n1 APR – 30 APR:\n0700 – 1600'

    @pytest.mark.parametrize('interpretation, expected', [
        ('EARLIEST', '0800 – SS+030 MAX 1800'),
        ('LATEST', '0800 – 1800 MAX SS+030'),      # published like this in the AIP, never later than sunset
        (None, '0800 – 1800 MAX SS+030'),
    ])
    def test_end_limited_by_sunset(self, interpretation, expected):
        assert customs(status(sheet(extra=sunset(interpretation)))) == expected

    def test_sunset_only(self):
        assert customs(status(sheet(end=None, extra=sunset(offset='0')))) == '0800 – SS'

    def test_zero_to_zero_is_a_placeholder_not_h24(self):
        """DFS carries "PPR" on a 00:00-00:00 sheet. It must not read as open all day."""
        assert customs(status(sheet(start='00:00', end='00:00', extra=note('PPR')))) == 'PPR'
        assert customs(status(sheet(start='00:00', end='00:00'))) is None

    def test_sheet_note_stays_with_its_hours(self):
        text = customs(status(sheet('SAT', extra=note('(PPR)')), sheet('SUN')))
        assert text == 'Sat 0800 – 1800, (PPR)\nSun 0800 – 1800'


class TestServices:
    def test_notes_without_filler(self):
        text = customs(note('No specific working hour', 'WARNING') + note('O/R 2 HR, as AD operator', 'WARNING'))
        assert text == 'O/R 2 HR, as AD operator'

    def test_contact(self):
        text = customs(
            note('O/R', 'WARNING')
            + '<aixm:groundCommunication><aixm:ContactInformation>' + note('HZA Kiel', prop='name')
            + '<aixm:phoneFax><aixm:TelephoneContact><aixm:voice>+49 431 1</aixm:voice></aixm:TelephoneContact>'
              '</aixm:phoneFax></aixm:ContactInformation></aixm:groundCommunication>')
        assert text == 'O/R\nTel.: +49 431 1 (HZA Kiel)'

    def test_handling_hours_and_facility_are_separate_fields(self):
        got = values(ground=[feature('AircraftGroundService', (
            status(sheet()) + note('Other times: PPR', 'WARNING') + note('Forklift', 'DESCRIPTION')
            + AT_AIRPORT + '<aixm:type>HAND</aixm:type>'))])
        assert got[309] == '0800 – 1800\nOther times: PPR'
        assert got[401] == 'Forklift'

    def test_fuel(self):
        def fuel(category, notes=''):
            return f'<aixm:fuelSupply><aixm:Fuel><aixm:category>{category}</aixm:category>{notes}</aixm:Fuel></aixm:fuelSupply>'
        got = values(ground=[feature('AirportSuppliesService', (
            fuel('A1', note('Fuel truck', 'DESCRIPTION')) + fuel('AVGAS_LL') + fuel('OTHER', note('Super Plus'))
            + '<aixm:oilSupply><aixm:Oil><aixm:category>PISTON</aixm:category>' + note('W 80', 'DESCRIPTION')
            + '</aixm:Oil></aixm:oilSupply>' + AT_AIRPORT))])
        assert got[402] == 'AVGAS 100 LL, Jet A1, Super Plus/ W 80'
        assert got[403] == 'Jet A1: Fuel truck'

    def test_ats_hours_ignore_the_radio_services(self):
        def service(kind, *sheets):
            return feature('AirTrafficControlService', status(*sheets)
                           + '<aixm:clientAirport xlink:href="urn:uuid:ap"/>' + f'<aixm:type>{kind}</aixm:type>')
        got = values(services=[service('APP', sheet(start='00:00', end='24:00')), service('OTHER:ATS', sheet())])
        assert got[307] == '0800 – 1800'


class TestAirport:
    def test_location(self):
        got = values(
            '<aixm:fieldElevation uom="FT">1367</aixm:fieldElevation>'
            '<aixm:referenceTemperature uom="C">26</aixm:referenceTemperature>'
            '<aixm:ARP><aixm:ElevatedPoint><gml:pos>47.671316389 9.511485833</gml:pos></aixm:ElevatedPoint></aixm:ARP>'
            + note('ARP site at AD: 858.5 m W THR 24, Direction and distance from (city): 2.0 NM NE Town', prop='ARP'))
        assert got[201] == 'N 47 40 16.74\nE 009 30 41.35\n858.5 m W THR 24'
        assert got[202] == '2.0 NM NE Town'
        assert got[203] == '1367 ft / 26°C'

    @pytest.mark.parametrize('rules, expected', [
        (['VFR'], 'VFR'), (['VFR', 'OTHER:NVFR'], 'VFR'), (['VFR', 'IFR'], 'IFR/VFR'), (['ALL'], 'IFR/VFR')])
    def test_traffic(self, rules, expected):
        flights = ''.join(f'<aixm:flight><aixm:FlightCharacteristic><aixm:rule>{r}</aixm:rule>'
                          f'</aixm:FlightCharacteristic></aixm:flight>' for r in rules)
        got = values('<aixm:availability><aixm:AirportHeliportAvailability>' + note('GLD PPR &amp;gt;2 t', prop='usage')
                     + flights + '</aixm:AirportHeliportAvailability></aixm:availability>')
        assert got[207] == expected
        assert got[208] == 'GLD PPR >2 t'

    def test_sites_without_icao_code_are_left_out(self):
        assert GermanyAIXMParser().parse(message(airport_feature(icao=None)), message(), message()) == {}
