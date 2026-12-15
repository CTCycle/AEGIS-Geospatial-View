from __future__ import annotations

from pydantic import BaseModel


###############################################################################
class CountryEntry(BaseModel):
    iso2: str
    name: str
    iso3: str | None = None


###############################################################################
class CountryAliasEntry(BaseModel):
    alias: str
    iso2: str


###############################################################################
class CountryCatalog(BaseModel):
    countries: tuple[CountryEntry, ...]
    aliases: tuple[CountryAliasEntry, ...]


###############################################################################
class MacroRegionEntry(BaseModel):
    id: str
    name: str
    aliases: tuple[str, ...]
    bbox: tuple[float, float, float, float]
    kind: str
    # ISO alpha-2 members; empty means all land inside the bbox.
    countries: tuple[str, ...] = ()
