"""
Source for the German AIP, from the AIXM 5.1 data sets of DFS.

DFS publishes its AIP online as page images only, and its terms of use forbid
automated access to them. The AIXM data sets are the exception: they are open,
with a documented REST API. See designs/AIP_WEB_SOURCES.md.
"""

import json
import logging
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests

from .base import SourceInterface
from .cached import CachedSource
from ..parsers.aixm_germany import GermanAirport, GermanyAIXMParser

logger = logging.getLogger(__name__)


class GermanyAIXMSource(CachedSource, SourceInterface):
    """
    German airports with an ICAO code, from the DFS AIXM snapshot.

    Only the edition in force is available, so an AIRAC date other than the
    published one is logged and the published edition is used.

    Licence: the airport and ground service sets are CC BY-NC 4.0 (the data comes
    from the airport operators), the others CC BY 4.0. Credit DFS, and don't use
    them commercially.
    """

    BASE_URL = 'https://aip.dfs.de/datasets/rest'
    SNAPSHOT = 9999
    SOURCE_NAME = 'germany_aixm'
    DATASETS = ('ED AirportHeliport', 'ED AirportGroundService', 'ED Service')

    def __init__(self, cache_dir: str, airac_date: Optional[str] = None):
        """
        Args:
            cache_dir: Base directory for caching
            airac_date: Expected AIRAC date (YYYY-MM-DD), only used for a check
        """
        super().__init__(cache_dir)
        if airac_date:
            datetime.strptime(airac_date, '%Y-%m-%d')
        self.airac_date = airac_date
        self._airports: Optional[Dict[str, GermanAirport]] = None

    def supported_icao_prefixes(self) -> List[str]:
        return ['ED', 'ET']

    # --- Download ---

    def _download(self, url: str) -> bytes:
        logger.info(f'Downloading {url}')
        response = requests.get(url, timeout=120)
        response.raise_for_status()
        return response.content

    def _get_metadata(self) -> Dict[str, Any]:
        """
        List of the published files. Always fetched, as it tells which edition is
        in force, unless the source must not refresh.
        """
        cache_file = self._get_cache_file('metadata', 'json')
        if not (self._never_refresh and cache_file.exists()):
            content = self._download(f'{self.BASE_URL}/')
            json.loads(content)     # don't cache an error page
            cache_file.write_bytes(content)
        return json.loads(cache_file.read_bytes())

    @classmethod
    def _find_files(cls, metadata: Dict[str, Any]) -> Dict[str, str]:
        """File name of the AIXM snapshot of each data set we use."""
        files: Dict[str, str] = {}

        def walk(items: List[Dict[str, Any]]) -> None:
            for item in items:
                walk(item.get('items', []))
                if item.get('name') in cls.DATASETS:
                    for release in item.get('releases', []):
                        if release.get('type', '').startswith('AIXM'):
                            files[item['name']] = release['filename']

        for amendment in metadata.get('Amdts', []):
            if amendment.get('Amdt') == cls.SNAPSHOT:
                walk(amendment.get('Metadata', {}).get('datasets', []))
        missing = [name for name in cls.DATASETS if name not in files]
        if missing:
            raise ValueError(f'DFS metadata has no AIXM snapshot for: {", ".join(missing)}')
        return files

    def _get_dataset(self, filename: str) -> bytes:
        """A data set. The name has the edition's date, so a cached file stays valid."""
        if '/' in filename or '\\' in filename:
            raise ValueError(f'Unexpected DFS file name: {filename}')
        cache_file = self.cache_path / filename
        if cache_file.exists() and not self._force_refresh:
            return cache_file.read_bytes()
        content = self._download(f'{self.BASE_URL}/{self.SNAPSHOT}/{filename}')
        if b'AIXMBasicMessage' not in content[:2000]:
            raise ValueError(f'{filename} is not an AIXM file')
        partial = cache_file.with_name(cache_file.name + '.part')
        partial.write_bytes(content)
        partial.replace(cache_file)
        return content

    # --- Airports ---

    def get_airports(self) -> Dict[str, GermanAirport]:
        """
        Airports by ICAO code, without heliports and landing sites.

        Raises:
            requests.RequestException, ValueError: If DFS can't be reached or has
                changed its format
        """
        if self._airports is None:
            files = self._find_files(self._get_metadata())
            if self.airac_date and not any(self.airac_date in name for name in files.values()):
                logger.warning(f'DFS serves {sorted(files.values())}, not the requested AIRAC {self.airac_date}')
            airports = GermanyAIXMParser().parse(*(self._get_dataset(files[n]) for n in self.DATASETS))
            self._airports = {icao: a for icao, a in airports.items() if a.type == 'AD'}
            logger.info(f'Found {len(self._airports)} German airports in AIXM')
        return self._airports

    def find_available_airports(self) -> List[str]:
        return sorted(self.get_airports())

    def fetch_airport_aip(self, icao: str) -> Optional[Dict[str, Any]]:
        airport = self.get_airports().get(icao)
        if airport is None:
            return None
        return {
            'icao': icao,
            'authority': GermanyAIXMParser.AUTHORITY,
            'parsed_data': airport.to_parsed_data(),
        }

    def update_model(self, model: 'EuroAipModel', airports: Optional[List[str]] = None) -> None:
        from ..models import Airport
        from ..utils.field_standardization_service import FieldStandardizationService

        field_service = FieldStandardizationService()
        available = self.get_airports()
        airports = self.filter_airports(airports)
        if airports is None:
            airports = sorted(available)

        # OurAirports lists some gliding sites under a code of its own ("DE-0003"), which
        # DatabaseStorage doesn't load. Adding their ICAO code would store them twice, and
        # without runways. So only fill a model that has no German airport yet.
        add_missing = not any(self.filter_airports([a.ident]) for a in model.airports)
        for icao in airports:
            data = available.get(icao)
            if data is None:
                continue
            if icao not in model.airports:
                if not add_missing:
                    logger.info(f'{icao} skipped: not in the model')
                    continue
                model.add_airport(Airport(
                    ident=icao, type='small_airport', name=data.name.title() if data.name else None,
                    latitude_deg=data.latitude_deg, longitude_deg=data.longitude_deg,
                    elevation_ft=data.elevation_ft, iata_code=data.iata_code,
                    municipality=data.municipality.title() if data.municipality else None,
                    iso_country='DE', continent='EU'))
            airport = model.airports[icao]

            entries = field_service.create_aip_entries_from_parsed_data(icao, data.to_parsed_data())
            for entry in entries:
                # Entries are matched by section and raw label, and other sources label the
                # same field differently ("Fuel/oil types"), sometimes twice for one
                # airport or in the wrong section. Update each of them, or an outdated
                # value would stay next to the new one.
                same_field = [e for e in airport.aip_entries if e.std_field_id == entry.std_field_id]
                airport.add_aip_entries(
                    [replace(entry, section=e.section, field=e.field) for e in same_field] or [entry])
            airport.add_source(self.SOURCE_NAME)
