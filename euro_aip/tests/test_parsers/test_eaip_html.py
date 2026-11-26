#!/usr/bin/env python3
"""Deleted amendment text (<del> / AmdtDeleted*) must not leak into parsed eAIP values."""

from pathlib import Path

from euro_aip.parsers import AIPParserFactory
from euro_aip.parsers.eaip_html import parse_eaip_html


def load_asset_bytes(name: str) -> bytes:
    return (Path(__file__).parent.parent / 'assets' / 'html' / name).read_bytes()


def test_parse_eaip_html_strips_deleted_content():
    html = (
        '<table><tr><td>'
        '<del class="AmdtDeletedAIRAC">PPR PN 48 HR from AD operator</del>'
        '<ins class="AmdtInsertedAIRAC">PPR 48 HR from AD administrator</ins>'
        ' <span class="AmdtDeletedAIRAC">old span</span>'
        '<p class="Address-part AmdtDeletedAIRAC">old <del>nested</del> para</p>'
        '</td></tr>'
        '<tr class="AmdtDeletedAIRAC"><td>deleted row</td></tr></table>'
    )
    text = parse_eaip_html(html).get_text(' ', strip=True)
    assert text == 'PPR 48 HR from AD administrator'


def _value(rows, section, field):
    matches = [r['value'] for r in rows if r['section'] == section and r['field'] == field]
    assert matches, f'{section}.{field} not found'
    return matches[0]


def test_lfc_parser_ignores_deleted_amendments():
    rows = AIPParserFactory.get_parser('LFC', 'html').parse(
        load_asset_bytes('FR-AD-2.LFMV-fr-FR-amdt.html'), 'LFMV')
    fuel = _value(rows, 'operational', 'Fueling')
    # AIRAC 2026-11-26 replaced "SAT : 0630-1730." with SUM/WIN hours
    assert 'SAT : SUM 0530-1630, WIN 0630-1730.' in fuel
    assert 'SAT : 0630-1730.' not in fuel
    assert fuel.count('MON-FRI') == 1


def test_enc_parser_ignores_deleted_amendments():
    rows = AIPParserFactory.get_parser('ENC', 'html').parse(
        load_asset_bytes('EN-AD-2.ENOL-en-GB-amdt.html'), 'ENOL')
    for field in ['Customs and immigration', 'ATS', 'Fuelling']:
        value = _value(rows, 'operational', field)
        assert 'REF AIS Portal' not in value, f'{field}: deleted text kept: {value}'
