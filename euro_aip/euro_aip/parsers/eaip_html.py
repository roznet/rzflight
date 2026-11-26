"""
Shared helpers for eAIP HTML documents (Eurocontrol MakeAIP format and France SIA).

eAIP pages published around an AIRAC date show amendments inline: removed text is
kept in the page inside ``<del>`` elements (or any element with an
``AmdtDeleted*`` class, e.g. ``AmdtDeletedAIRAC``) and new text is wrapped in
``<ins>`` / ``AmdtInserted*``. Browsers render the deleted text struck through,
but ``get_text()`` returns it, so parsers would store old and new values
concatenated. ``parse_eaip_html`` returns a soup with deleted content removed.
"""

from typing import Union

from bs4 import BeautifulSoup

DELETED_CLASS_PREFIX = 'AmdtDeleted'


def _is_deleted(tag) -> bool:
    if tag.name == 'del':
        return True
    classes = tag.get('class') or []
    return any(c.startswith(DELETED_CLASS_PREFIX) for c in classes)


def strip_deleted_amendments(soup: BeautifulSoup) -> BeautifulSoup:
    """Remove deleted amendment content (``<del>`` / ``AmdtDeleted*``) in place."""
    for tag in soup.find_all(_is_deleted):
        # A parent may already have been removed, taking this tag with it
        if tag.decomposed:
            continue
        tag.decompose()
    return soup


def parse_eaip_html(html_data: Union[bytes, str]) -> BeautifulSoup:
    """Parse an eAIP HTML page, keeping only the text in force (deletions removed)."""
    if isinstance(html_data, bytes):
        html_data = html_data.decode('utf-8', errors='ignore')
    return strip_deleted_amendments(BeautifulSoup(html_data, 'html.parser'))
