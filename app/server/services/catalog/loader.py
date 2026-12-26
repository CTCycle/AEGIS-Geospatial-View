from __future__ import annotations

from server.common.typing import is_json_array, is_json_object

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from server.common.paths import DATA_PATH
from server.domain.catalog import (
    CountryAliasEntry,
    CountryCatalog,
    CountryEntry,
    MacroRegionEntry,
)


###############################################################################
def get_catalog_root() -> Path:
    return DATA_PATH / "catalog"


###############################################################################
def load_countries(catalog_root: Path | None = None) -> CountryCatalog:
    payload = _load_json_file(
        (catalog_root or get_catalog_root()) / "reference" / "countries.json"
    )
    countries = _parse_countries(payload)
    return CountryCatalog(
        countries=tuple(countries),
        aliases=tuple(_parse_country_aliases(payload, countries)),
    )


###############################################################################
def _load_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Reference catalog file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not is_json_object(payload):
        raise ValueError(f"Reference catalog file must contain an object: {path}")
    return payload


###############################################################################
def _normalize_alias_key(value: str) -> str:
    return value.strip().casefold()


###############################################################################
def _require_string(value: Any, *, field_name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string.")
    return normalized


###############################################################################
def _require_iso2(value: Any, *, field_name: str) -> str:
    normalized = _require_string(value, field_name=field_name).upper()
    if len(normalized) != 2:
        raise ValueError(f"{field_name} must be a two-letter ISO2 code.")
    return normalized


###############################################################################
def _parse_countries(payload: dict[str, Any]) -> list[CountryEntry]:
    entries = payload.get("countries")
    if not is_json_array(entries):
        raise ValueError("countries.json must contain a countries list.")
    seen_iso2: set[str] = set()
    seen_iso3: set[str] = set()
    countries: list[CountryEntry] = []
    for item in entries:
        if not is_json_object(item):
            raise ValueError("Country entries must be objects.")
        iso2 = _require_iso2(item.get("iso2"), field_name="country.iso2")
        name = _require_string(item.get("name"), field_name="country.name")
        if iso2 in seen_iso2:
            raise ValueError(f"Duplicate country ISO2 code: {iso2}")
        seen_iso2.add(iso2)
        iso3 = None
        if item.get("iso3") is not None:
            iso3 = _require_string(item.get("iso3"), field_name="country.iso3").upper()
            if len(iso3) != 3 or not iso3.isalpha() or iso3 in seen_iso3:
                raise ValueError(f"Invalid or duplicate country ISO3 code: {iso3}")
            seen_iso3.add(iso3)
        countries.append(CountryEntry(iso2=iso2, name=name, iso3=iso3))
    return countries


###############################################################################
def _parse_country_aliases(
    payload: dict[str, Any],
    countries: list[CountryEntry],
) -> list[CountryAliasEntry]:
    entries = payload.get("aliases")
    if not is_json_array(entries):
        raise ValueError("countries.json must contain an aliases list.")
    valid_iso2 = {entry.iso2 for entry in countries}
    seen_aliases: set[str] = set()
    aliases: list[CountryAliasEntry] = []
    for item in entries:
        if not is_json_object(item):
            raise ValueError("Country alias entries must be objects.")
        alias = _require_string(item.get("alias"), field_name="alias.alias")
        alias_key = _normalize_alias_key(alias)
        if not alias_key:
            raise ValueError("Country aliases must not normalize to an empty key.")
        if alias_key in seen_aliases:
            raise ValueError(f"Duplicate country alias key: {alias}")
        iso2 = _require_iso2(item.get("iso2"), field_name="alias.iso2")
        if iso2 not in valid_iso2:
            raise ValueError(f"Country alias references unknown ISO2 code: {iso2}")
        seen_aliases.add(alias_key)
        aliases.append(CountryAliasEntry(alias=alias, iso2=iso2))
    return aliases


###############################################################################
def _parse_string_list(value: Any, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return tuple()
    if not is_json_array(value):
        raise ValueError(f"{field_name} must be a list.")
    normalized: list[str] = []
    for item in value:
        entry = _require_string(item, field_name=field_name)
        normalized.append(entry)
    return tuple(normalized)


###############################################################################
@lru_cache(maxsize=8)
def load_macro_regions(
    catalog_root: Path | None = None,
) -> tuple[MacroRegionEntry, ...]:
    payload = _load_json_file(
        (catalog_root or get_catalog_root()) / "reference" / "macro_regions.json"
    )
    entries = payload.get("macro_regions")
    if not is_json_array(entries):
        raise ValueError("macro_regions.json must contain a macro_regions list.")
    seen: set[str] = set()
    regions: list[MacroRegionEntry] = []
    ids: set[str] = set()
    for item in entries:
        if not is_json_object(item):
            raise ValueError("Macro-region entries must be objects.")
        name = _require_string(item.get("name"), field_name="macro_region.name")
        region_id = _require_string(item.get("id"), field_name="macro_region.id")
        if region_id in ids:
            raise ValueError(f"Duplicate macro-region id: {region_id}")
        ids.add(region_id)
        raw_aliases = item.get("aliases", [])
        if not is_json_array(raw_aliases):
            raise ValueError("Macro-region aliases must be a list.")
        aliases = tuple(
            _require_string(alias, field_name="macro_region.alias")
            for alias in raw_aliases
        )
        for alias in (name, *aliases):
            key = _normalize_alias_key(alias)
            if key in seen:
                raise ValueError(f"Duplicate macro-region alias: {alias}")
            seen.add(key)
        region = MacroRegionEntry.model_validate(
            {
                "id": region_id,
                "name": name,
                "aliases": aliases,
                "bbox": item.get("bbox"),
                "kind": _require_string(
                    item.get("kind"), field_name="macro_region.kind"
                ),
                "countries": _parse_string_list(
                    item.get("countries", []), field_name="macro_region.countries"
                ),
            }
        )
        w, south, e, north = region.bbox
        if not (-180 <= w < e <= 180 and -85 <= south < north <= 85):
            raise ValueError(f"Invalid macro-region bbox: {name}")
        regions.append(region)
    return tuple(regions)


###############################################################################
@lru_cache(maxsize=1)
def _country_iso3_index() -> dict[str, str]:
    catalog = load_countries()
    by_iso2 = {entry.iso2: entry.iso3 for entry in catalog.countries if entry.iso3}
    index: dict[str, str] = {}
    for entry in catalog.countries:
        if entry.iso3:
            for key in (entry.iso2, entry.iso3, entry.name):
                index[_normalize_alias_key(key)] = entry.iso3
    for alias in catalog.aliases:
        if alias.iso2 in by_iso2:
            index.setdefault(_normalize_alias_key(alias.alias), by_iso2[alias.iso2])
    return index


###############################################################################
@lru_cache(maxsize=1)
def _country_names() -> dict[str, str]:
    return {entry.iso2: entry.name for entry in load_countries().countries}


###############################################################################
def country_name(iso2: str) -> str | None:
    """The catalog's name for an ISO alpha-2 code."""

    return _country_names().get(iso2.strip().upper())


###############################################################################
def country_iso3(text: str) -> str | None:
    """ISO alpha-3 code for an ISO2/ISO3 code, country name or alias."""

    return _country_iso3_index().get(_normalize_alias_key(text))


###############################################################################
def find_macro_region_entry(text: str) -> MacroRegionEntry | None:
    key = text.strip().casefold()
    for region in load_macro_regions():
        if key in {alias.casefold() for alias in (region.name, *region.aliases)}:
            return region
    return None
