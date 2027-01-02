"""
Parser for the DFS (Germany) AIXM 5.1 data sets.

Turns three of the data sets published on https://aip.dfs.de/datasets/
(AirportHeliport, AirportGroundService and Service) into the same AD 2 fields
the eAIP HTML parsers return, so everything downstream (field standardization,
customs interpretation, notification rules) sees the usual AIP text.

AIXM holds opening hours as structured timesheets. They are written back in the
notation of the German AIP: UTC, with the summer time value in parentheses, e.g.
``Mon – Fri 0500 (0400) – 2100 (2000)``.
"""

import html
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

XLINK_HREF = '{http://www.w3.org/1999/xlink}href'

MONTHS = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC']
DAYS = ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN', 'HOL']
WEEK = DAYS[:7]

FUEL_NAMES = {
    'AVGAS_LL': 'AVGAS 100 LL',
    'AVGAS': 'AVGAS',
    'A1': 'Jet A1',
    'MOGAS': 'MOGAS',
    'F34': 'F-34',
    'JP4': 'JP-4',
    'OCT80_87': 'AVGAS 80/87',
}

# Filler DFS adds to every service without a timesheet. It says nothing.
NO_HOURS_NOTE = 'no specific working hour'

# Standard field ids (utils/aip_fields.csv) -> (section, field name)
FIELDS = {
    201: ('admin', 'ARP coordinates and site at AD'),
    202: ('admin', 'Direction and distance from city'),
    203: ('admin', 'Elevation / Reference temperature / Mean Low Temperature'),
    205: ('admin', 'Magnetic Variation / Annual Change'),
    206: ('admin', 'AD Administration'),
    207: ('admin', 'Type of Traffic permitted (IFR/VFR)'),
    208: ('admin', 'Remarks'),
    301: ('operational', 'AD Administration'),
    302: ('operational', 'Customs and immigration'),
    303: ('operational', 'Health and sanitation'),
    304: ('operational', 'AIS Briefing Office'),
    306: ('operational', 'MET Briefing Office'),
    307: ('operational', 'ATS'),
    308: ('operational', 'Fuelling'),
    309: ('operational', 'Handling'),
    310: ('operational', 'Security'),
    311: ('operational', 'De-icing'),
    401: ('handling', 'Cargo handling facilities'),
    402: ('handling', 'Fuel and oil types'),
    403: ('handling', 'Fuelling facilities/capacity'),
    404: ('handling', 'De-icing facilities'),
    405: ('handling', 'Hangar space for visiting aircraft'),
    406: ('handling', 'Repair facilities for visiting aircraft'),
    407: ('handling', 'Remarks'),
}


@dataclass
class GermanAirport:
    """One airport of the AirportHeliport data set, with its AD 2 field values."""
    icao: str
    name: Optional[str] = None
    type: Optional[str] = None          # AIXM type: AD, HP (heliport), LS (landing site)
    latitude_deg: Optional[float] = None
    longitude_deg: Optional[float] = None
    elevation_ft: Optional[float] = None
    municipality: Optional[str] = None
    iata_code: Optional[str] = None
    values: Dict[int, List[str]] = field(default_factory=dict)

    def add(self, field_id: int, *lines: str) -> None:
        """
        Add a block of text to a field, unless the field already has that block.

        Pass all lines of a service in one call: a repeated line can be meant, as
        the same hours may apply in two seasons.
        """
        block = '\n'.join(line.strip() for line in lines if line.strip())
        current = self.values.setdefault(field_id, [])
        if block and block not in current:
            current.append(block)

    def to_parsed_data(self) -> List[Dict[str, object]]:
        """Fields in the format of the AIP parsers (see FieldStandardizationService)."""
        rv = []
        for field_id in sorted(self.values):
            value = '\n'.join(self.values[field_id]).strip()
            if value:
                section, name = FIELDS[field_id]
                rv.append({
                    'ident': self.icao, 'section': section, 'field': name,
                    'value': value, 'std_field_id': field_id,
                })
        return rv


# --- XML helpers -------------------------------------------------------------

def _local(element: ET.Element) -> str:
    return element.tag.rsplit('}', 1)[-1]


def _children(element: ET.Element, name: str) -> List[ET.Element]:
    return [c for c in element if _local(c) == name]


def _descendants(element: ET.Element, name: str) -> Iterable[ET.Element]:
    return (d for d in element.iter() if _local(d) == name)


def _text(element: ET.Element, name: str) -> Optional[str]:
    """Text of a direct child, None if missing or nil."""
    for child in _children(element, name):
        if child.text and child.text.strip():
            return child.text.strip()
    return None


def _clean(text: str) -> str:
    """Strip the XML indentation DFS leaves inside notes; keep their line breaks."""
    lines = (re.sub(r'[ \t\xa0]+', ' ', line).strip() for line in html.unescape(text).splitlines())
    return '\n'.join(line for line in lines if line)


def _float(text: Optional[str]) -> Optional[float]:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _notes(element: ET.Element) -> List[Tuple[Optional[str], Optional[str], str]]:
    """(purpose, property name, text) of the notes directly on this element."""
    rv = []
    for annotation in _children(element, 'annotation'):
        for note in _children(annotation, 'Note'):
            for text in _descendants(note, 'note'):
                value = _clean(text.text or '')
                if value and value.lower() != NO_HOURS_NOTE:
                    rv.append((_text(note, 'purpose'), _text(note, 'propertyName'), value))
    return rv


def _merge_notes(notes: Iterable[str]) -> List[str]:
    """Drop notes contained in another one, and glue fragments ("; limited")."""
    rv: List[str] = []
    for note in notes:
        if note.startswith((';', ',')) and rv:
            rv[-1] += note
        elif note not in rv:
            rv.append(note)
    return [n for n in rv if not any(n != other and n in other for other in rv)]


# --- Opening hours -------------------------------------------------------------

def _clock(value: str, summer_time: bool) -> str:
    """'05:00' -> '0500', or '0500 (0400)' when the local hours are fixed."""
    hours, minutes = (int(p) for p in value.split(':')[:2])
    text = f'{hours:02d}{minutes:02d}'
    if summer_time:
        text += f' ({(hours - 1) % 24:02d}{minutes:02d})'
    return text


def _time_point(sheet: ET.Element, prefix: str, summer_time: bool) -> Optional[str]:
    """Start or end of a timesheet: a clock time, a solar event, or a mix."""
    clock = _text(sheet, f'{prefix}Time')
    clock = _clock(clock, summer_time) if clock else None
    event = _text(sheet, f'{prefix}Event')
    if not event:
        return clock
    offset = int(_float(_text(sheet, f'{prefix}TimeRelativeEvent')) or 0)
    if offset:
        event += f'{"+" if offset > 0 else "-"}{abs(offset):03d}'
    if not clock:
        return event
    interpretation = _text(sheet, f'{prefix}EventInterpretation')
    if prefix == 'end':
        # Both mean the earlier of the two. DFS uses LATEST for "1800 MAX SS+030"
        # (EDAY, EDBM), against the AIXM definition: taken literally, it would keep
        # the airport open after sunset.
        return f'{event} MAX {clock}' if interpretation == 'EARLIEST' else f'{clock} MAX {event}'
    which = {'LATEST': ', whichever is later', 'EARLIEST': ', whichever is earlier'}
    return f'{event} or {clock}{which.get(interpretation, "")}'


def _season(sheet: ET.Element) -> str:
    start, end = _text(sheet, 'startDate'), _text(sheet, 'endDate')
    if not start or not end or (start, end) == ('01-01', '31-12'):
        return ''
    if (start, end) == ('SDLST', 'EDLST'):
        return 'SUM'
    if (start, end) == ('EDLST', 'SDLST'):
        return 'WIN'

    def date(value: str) -> str:
        m = re.fullmatch(r'(\d{2})-(\d{2})', value)
        return f'{int(m.group(1))} {MONTHS[int(m.group(2)) - 1]}' if m else value
    return f'{date(start)} – {date(end)}'


def _sheet_days(sheet: ET.Element) -> List[str]:
    """Days a sheet applies to; empty for every day."""
    day, until = _text(sheet, 'day') or 'ANY', _text(sheet, 'dayTil')
    if day == 'ANY':
        return []
    if day == 'WORK_DAY':
        return WEEK[:5]
    if until and until != day and day in WEEK and until in WEEK:
        start, end = WEEK.index(day), WEEK.index(until)
        return WEEK[start:end + 1] if start <= end else WEEK[start:] + WEEK[:end + 1]
    return [day]


def _first_day(days: List[str]) -> int:
    return min((DAYS.index(d) for d in days if d in DAYS), default=-1 if not days else len(DAYS))


def _format_days(days: Iterable[str]) -> str:
    """['MON','TUE','WED','HOL'] -> 'Mon – Wed, HOL'."""
    known = sorted({d for d in days if d in DAYS}, key=DAYS.index)
    groups: List[List[str]] = []
    for day in known:
        if groups and day != 'HOL' and DAYS.index(day) == DAYS.index(groups[-1][-1]) + 1:
            groups[-1].append(day)
        else:
            groups.append([day])

    def name(day: str) -> str:
        return day if day == 'HOL' else day.capitalize()
    parts = []
    for group in groups:
        if len(group) > 2:
            parts.append(f'{name(group[0])} – {name(group[-1])}')
        else:
            parts.extend(name(d) for d in group)
    parts.extend(d for d in dict.fromkeys(days) if d not in DAYS)
    return ', '.join(parts)


def format_timesheets(sheets: List[ET.Element], notes: List[str]) -> List[str]:
    """
    Write AIXM timesheets as AIP text, one line per set of days.

    Sheets from 00:00 to 00:00 are placeholders: DFS uses them to carry a note
    ("PPR", "O/T PPR"). They are NOT round-the-clock hours, which are 00:00 to
    24:00, so only their note is written.

    Args:
        sheets: Timesheet elements
        notes: Notes written next to the hours. A sheet's note is left out when
            one of them already says it.
    """
    # season -> text -> days
    seasons: Dict[str, Dict[str, List[str]]] = {}
    for sheet in sheets:
        start, end = _text(sheet, 'startTime'), _text(sheet, 'endTime')
        events = _text(sheet, 'startEvent') or _text(sheet, 'endEvent')
        summer_time = _text(sheet, 'daylightSavingAdjust') == 'YES'
        season, days = _season(sheet), _sheet_days(sheet)

        if not events and start == '00:00' and end == '00:00':
            text = ''
        elif not events and start == '00:00' and end == '24:00':
            text = 'H24'
        else:
            text = ' – '.join(p for p in (
                _time_point(sheet, 'start', summer_time),
                _time_point(sheet, 'end', summer_time)) if p)
        if text and _text(sheet, 'excluded') == 'YES':
            text = f'EXC {text}'

        sheet_notes = [n for n in _merge_notes(n for _, _, n in _notes(sheet))
                       if not any(n in other for other in notes)]
        text = ', '.join([text] * bool(text) + sheet_notes)
        if text:
            # An empty list means every day
            lines = seasons.setdefault(season, {})
            current = lines.setdefault(text, days[:])
            if current and days:
                current.extend(days)
            else:
                lines[text] = []

    rv: List[str] = []
    for season in sorted(seasons, key=bool):    # hours of the whole year first
        if season:
            rv.append(f'{season}:')
        lines = seasons[season]
        for text in sorted(lines, key=lambda t: _first_day(lines[t])):
            rv.append(f'{_format_days(lines[text])} {text}'.strip())
    return rv


def _hours(element: ET.Element, notes: Iterable[str]) -> List[str]:
    """Hours of an availability, followed by the notes that qualify them."""
    notes = list(notes)
    sheets = []
    for availability in _children(element, 'availability'):
        for status in availability:
            sheets.extend(_descendants(status, 'Timesheet'))
            notes.extend(text for _, name, text in _notes(status) if name in (None, 'timeInterval'))
    notes = _merge_notes(notes)
    return format_timesheets(sheets, notes) + notes


# --- Contacts ------------------------------------------------------------------

def _contacts(element: ET.Element, tag: str) -> List[str]:
    rv = []
    for holder in _children(element, tag):
        for contact in _children(holder, 'ContactInformation'):
            name = _text(contact, 'name')
            names = [name] if name else []
            names += [text for _, prop, text in _notes(contact) if prop == 'name']
            suffix = ''
            if names and tag == 'groundCommunication':
                suffix = f' {", ".join(names)}' if names[0].startswith('(') else f' ({", ".join(names)})'
            lines = names if tag != 'groundCommunication' else []
            for address in _descendants(contact, 'PostalAddress'):
                parts = [_text(address, n) for n in ('deliveryPoint', 'postalCode', 'city')]
                lines += [_clean(p) for p in parts if p]
            details = []
            for phone in _descendants(contact, 'TelephoneContact'):
                notes = _notes(phone)
                for prop, label in (('voice', 'Tel.:'), ('facsimile', 'Fax:')):
                    numbers = [_text(phone, prop)] + [t for _, p, t in notes if p == prop]
                    details += [f'{label} {n}' for n in numbers if n]
            for online in _descendants(contact, 'OnlineContact'):
                mail, link = _text(online, 'eMail'), _text(online, 'linkage')
                if mail:
                    details.append(f'e-mail: {mail}')
                if link:
                    details.append(f'{"AFTN" if _text(online, "network") == "AFTN" else "Internet"}: {link}')
            if details:
                rv += lines + [d + suffix for d in details]
            else:
                rv += lines or names
    return rv


# --- Parser --------------------------------------------------------------------

class GermanyAIXMParser:
    """Parses the DFS AIXM data sets into airports with AD 2 field values."""

    AUTHORITY = 'EDC'

    def parse(self, airports_xml: bytes, ground_services_xml: bytes,
              services_xml: bytes) -> Dict[str, GermanAirport]:
        """
        Parse the three data sets of one edition.

        Args:
            airports_xml: AirportHeliport data set
            ground_services_xml: AirportGroundService data set
            services_xml: Service data set

        Returns:
            Airports by ICAO code. Sites without an ICAO code are left out.
        """
        by_uuid: Dict[str, GermanAirport] = {}
        for feature, time_slice in self._features(airports_xml):
            if _local(feature) != 'AirportHeliport':
                continue
            airport = self._parse_airport(time_slice)
            uuid = _text(feature, 'identifier')
            if airport and uuid:
                by_uuid[uuid] = airport

        for feature, time_slice in self._features(ground_services_xml):
            for airport in self._airports_of(time_slice, 'airportHeliport', by_uuid):
                self._parse_ground_service(airport, _local(feature), time_slice)

        for feature, time_slice in self._features(services_xml):
            for airport in self._airports_of(time_slice, 'clientAirport', by_uuid):
                self._parse_service(airport, time_slice)

        return {a.icao: a for a in by_uuid.values()}

    @staticmethod
    def _features(xml: bytes) -> Iterable[Tuple[ET.Element, ET.Element]]:
        """(feature, time slice) pairs. The snapshot files have one slice per feature."""
        for member in _children(ET.fromstring(xml), 'hasMember'):
            for feature in member:
                for holder in _children(feature, 'timeSlice'):
                    for time_slice in holder:
                        yield feature, time_slice

    @staticmethod
    def _airports_of(time_slice: ET.Element, tag: str,
                     by_uuid: Dict[str, GermanAirport]) -> List[GermanAirport]:
        uuids = (c.get(XLINK_HREF, '').replace('urn:uuid:', '') for c in _children(time_slice, tag))
        return [by_uuid[u] for u in uuids if u in by_uuid]

    def _parse_airport(self, ts: ET.Element) -> Optional[GermanAirport]:
        icao = _text(ts, 'locationIndicatorICAO')
        if not icao:
            return None
        airport = GermanAirport(
            icao=icao, name=_text(ts, 'name'), type=_text(ts, 'type'),
            elevation_ft=_float(_text(ts, 'fieldElevation')), iata_code=_text(ts, 'designatorIATA'))

        for city in _descendants(ts, 'City'):
            airport.municipality = _text(city, 'name')
            break
        for point in _descendants(ts, 'ElevatedPoint'):
            pos = (_text(point, 'pos') or '').split()
            if len(pos) == 2:
                airport.latitude_deg, airport.longitude_deg = float(pos[0]), float(pos[1])
            break

        self._parse_location(airport, ts)
        self._parse_availability(airport, ts)
        airport.add(206, *_contacts(ts, 'contact'))
        return airport

    @staticmethod
    def _parse_location(airport: GermanAirport, ts: ET.Element) -> None:
        if airport.latitude_deg is not None and airport.longitude_deg is not None:
            airport.add(201, _dms(airport.latitude_deg, 'NS', 2))
            airport.add(201, _dms(airport.longitude_deg, 'EW', 3))
        for _, name, text in _notes(ts):
            # "ARP site at AD: <site>, Direction and distance from (city): <text>"
            m = re.match(r'ARP site at AD:\s*(.*?),\s*Direction and distance from \(city\):\s*(.*)', text, re.S)
            if name == 'ARP' and m:
                for field_id, value in zip((201, 202), m.groups()):
                    if value.strip().lower() != 'no data':
                        airport.add(field_id, value)

        if airport.elevation_ft is not None:
            temperatures = [_text(ts, n) for n in ('referenceTemperature', 'lowestTemperature')]
            airport.add(203, ' / '.join(
                [f'{airport.elevation_ft:.0f} ft'] + [f'{t}°C' for t in temperatures if t]))

        variation = _float(_text(ts, 'magneticVariation'))
        if variation is not None:
            text = f'{abs(variation):g}° {"W" if variation < 0 else "E"}'
            year = _text(ts, 'dateMagneticVariation')
            change = _float(_text(ts, 'magneticVariationChange'))
            airport.add(205, text + (f' ({year})' if year else '')
                        + (f' / {change:g}°' if change is not None else ''))

    @staticmethod
    def _parse_availability(airport: GermanAirport, ts: ET.Element) -> None:
        rules = set()
        for availability in _descendants(ts, 'AirportHeliportAvailability'):
            for flight in _descendants(availability, 'FlightCharacteristic'):
                rules.add(_text(flight, 'rule'))
            for _, name, text in _notes(availability):
                # Aircraft admitted, and restrictions such as PPR for gliders
                if name == 'usage':
                    airport.add(208, text)
        if rules & {'IFR', 'ALL'}:
            airport.add(207, 'IFR/VFR')
        elif rules & {'VFR', 'OTHER:NVFR'}:
            airport.add(207, 'VFR')
        airport.add(301, *_hours(ts, []))

    @staticmethod
    def _parse_ground_service(airport: GermanAirport, kind: str, ts: ET.Element) -> None:
        notes = _notes(ts)
        everything = [text for _, _, text in notes]
        # WARNING notes qualify the hours (AD 2.3), the others describe the facility (AD 2.4)
        conditions = [text for purpose, _, text in notes if purpose == 'WARNING']
        facility = [text for purpose, _, text in notes if purpose != 'WARNING']
        contacts = _contacts(ts, 'groundCommunication')
        service = _text(ts, 'type') or _text(ts, 'name')

        def add(field_id: int, lines: Iterable[str]) -> None:
            airport.add(field_id, *lines)

        if kind == 'PassengerService':
            field_id = {'CUST': 302, 'SAN': 303, 'SECUR': 310}.get(service)
            if field_id:
                add(field_id, _hours(ts, everything) + contacts)
        elif kind == 'AircraftGroundService':
            if service in ('HANGAR', 'REPAIR'):
                add(405 if service == 'HANGAR' else 406, _hours(ts, everything) + contacts)
            elif service in ('HAND', 'DEICE'):
                hours_id, facility_id = (309, 401) if service == 'HAND' else (311, 404)
                add(hours_id, _hours(ts, conditions))
                facility = [re.sub(r'^Cargo-handling facilities\s+', '', t) for t in facility]
                facility = [t[:1].upper() + t[1:] for t in facility]
                add(facility_id, _merge_notes(facility) + contacts)
        elif kind == 'AirportSuppliesService':
            if service == 'FUELING':
                add(308, _hours(ts, everything) + contacts)
            elif service == 'HANDLING SERVICES AND FACILITIES':
                add(407, _merge_notes(everything) + contacts)
            else:
                GermanyAIXMParser._parse_supplies(airport, ts)

    @staticmethod
    def _parse_supplies(airport: GermanAirport, ts: ET.Element) -> None:
        fuels, others, oils = [], [], []
        for supply in _children(ts, 'fuelSupply'):
            for fuel in supply:
                name = FUEL_NAMES.get(_text(fuel, 'category') or '')
                notes = _notes(fuel)
                facilities = _merge_notes(text for purpose, _, text in notes if purpose == 'DESCRIPTION')
                remarks = ', '.join(_merge_notes(text for purpose, _, text in notes if purpose != 'DESCRIPTION'))
                if name:
                    fuels.append((name, f'{name} ({remarks})' if remarks else name))
                elif remarks:       # a fuel AIXM has no code for, named in the remark
                    name = remarks
                    others.append(remarks)
                for facility in facilities:
                    airport.add(403, f'{name}: {facility}' if name else facility)
        for supply in _children(ts, 'oilSupply'):
            for oil in supply:
                oils.extend(text for _, _, text in _notes(oil))
        order = list(FUEL_NAMES.values())
        fuels = [text for _, text in sorted(fuels, key=lambda f: order.index(f[0]))]
        fuels, oils = list(dict.fromkeys(fuels + others)), _merge_notes(oils)
        if fuels or oils:
            parts = [', '.join(fuels)] * bool(fuels) + [', '.join(oils)] * bool(oils)
            airport.add(402, '/ '.join(parts))
        for tag in ('oxygenSupply', 'nitrogenSupply'):
            for supply in _children(ts, tag):
                for item in supply:
                    for _, _, text in _notes(item):
                        airport.add(407, text)

    @staticmethod
    def _parse_service(airport: GermanAirport, ts: ET.Element) -> None:
        field_id = {'BRIEFING': 304, 'OTHER:MET': 306, 'OTHER:ATS': 307}.get(_text(ts, 'type'))
        if field_id:
            airport.add(field_id, *_hours(ts, [text for _, _, text in _notes(ts)]))


def _dms(value: float, hemispheres: str, width: int) -> str:
    """47.671316 -> 'N 47 40 16.74'."""
    hundredths = round(abs(value) * 3600 * 100)
    degrees, rest = divmod(hundredths, 360000)
    minutes, seconds = divmod(rest, 6000)
    letter = hemispheres[0] if value >= 0 else hemispheres[1]
    return f'{letter} {degrees:0{width}d} {minutes:02d} {seconds / 100:05.2f}'
