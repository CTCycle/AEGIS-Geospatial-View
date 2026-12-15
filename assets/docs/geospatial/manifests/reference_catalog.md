# Reference Catalog

Last updated: 2026-12-15

## Purpose

`data/catalog/reference` stores static reference data that should not live in Python constants.

## Current Files

- `countries.json` (ISO2, ISO3 from GeoNames countryInfo, name, aliases)
- `macro_regions.json` (named multi-country regions)
- `country_shapes.geojson` (simplified Natural Earth shapes for region and land masks)

## Loading

The files are read directly by the services that need them, through
`services/catalog/loader.py` and the region mask service. Nothing is copied
into the database.

## GIBS Notes

- GIBS layer defaults live in the schema-v2 overlay manifests.
- Runtime GIBS layer capabilities are resolved live from NASA endpoints rather than synchronized into a local relational table.
