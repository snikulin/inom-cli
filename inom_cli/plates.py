"""Normalization and parsing of ordinary Russian registration plates.

Only the common passenger-car form (one letter, three digits, two letters,
then a two- or three-digit region) maps unambiguously to the API's four
fields. Other registration formats are left to the caller to handle.
"""

import re

_LATIN_TO_CYRILLIC = str.maketrans("ABEKMHOPCTYX", "АВЕКМНОРСТУХ")
_PLATE = re.compile(
    r"(?P<seriaFirst>[АВЕКМНОРСТУХ])"
    r"(?P<transport_number>[0-9]{3})"
    r"(?P<seriaSecond>[АВЕКМНОРСТУХ]{2})"
    r"(?P<region>[0-9]{2,3})"
)


def normalize_plate(value: str) -> str:
    """Uppercase a plate, transliterate lookalike Latin letters, and remove spacing.

    Hyphens and whitespace are commonly used as visual separators; all other
    characters are preserved so that parsing cannot silently accept bad input.
    """
    return re.sub(r"[\s-]+", "", value.upper().translate(_LATIN_TO_CYRILLIC))


def normalize_other_plate(value: str) -> str:
    """Remove separators without changing the alphabet of a foreign plate."""
    return re.sub(r"[\s-]+", "", value.strip().upper())


def parse_plate(value: str) -> dict[str, str] | None:
    """Return API fields for a standard Russian car plate, or None otherwise.

    Region and number remain strings to preserve leading zeroes. Motorcycle,
    taxi, diplomatic, foreign, malformed and non-string values return None.
    """
    if not isinstance(value, str):
        return None
    match = _PLATE.fullmatch(normalize_plate(value))
    return match.groupdict() if match else None
