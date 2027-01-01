"""City labels shared by local quote selection and public evidence identity."""

from __future__ import annotations

import re


def pricing_region(value: str | None) -> str | None:
    """Require a city label. A street, a region or a list is not a local quote."""
    labels = [part.strip() for part in " ".join((value or "").casefold().split()).split(",")]
    countries = {"рф", "россия", "российская федерация", "russia", "ru"}
    places = [part for part in labels if part not in countries]
    territory = {"красноярский край", "krasnoyarsk krai"}
    cities = [part for part in places if part not in territory]
    if len(cities) != 1:
        return None
    city = re.sub(r"^(?:г\. *|г |город )", "", cities[0])
    if city in {"красноярск", "krasnoyarsk"}:
        return "krasnoyarsk"
    if len(places) == 1 and re.fullmatch(r"спб|санкт[ _‐‑–-]?петербург|(?:saint|st\.?)[ _‐‑–-]?petersburg", city):
        return "saint_petersburg"
    return None


def city_identity(label: str) -> str:
    """Unify known spellings without guessing how an unknown place should be spelled."""
    return pricing_region(label) or label.strip().casefold()
