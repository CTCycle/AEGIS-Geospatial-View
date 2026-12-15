# Dataset Sources

Last updated: 2026-12-15

## Scope

`dataset-ingestion` manifests describe sources that publish bulk downloads instead of a live query API. The app does not download or normalize them: prepare a dataset outside the app, then point the matching configuration at the result where one exists.

A manifest may still declare `download`, `storage`, `normalization`, `indexing` and `validation` blocks. They document the source; no runtime code reads them.

## Current Dataset Manifests

- Natural Earth admin boundaries
- U.S. Census cartographic boundaries
- Census ACS demographic joins
- Eurostat NUTS regions
- Overture Maps places
- OpenAddresses points
- local parcel template
- OurAirports airport CSV
- GTFS static feed snapshots

Two of them have a live path: GTFS static feeds are fetched from the configured
feed URL, and Overture Places is the preferred bulk POI path when
`AEGIS_OVERTURE_PLACES_INDEX` points to a prepared GeoJSON index. Interactive
requests can optionally augment it with bounded Overpass results; normalization
and deduplication happen before the map/session contract is built.
