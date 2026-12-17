# Changelog

All notable changes to AEGIS Geospatial View. Versions follow
[Semantic Versioning](https://semver.org/). Releases are source-only.

## Unreleased

### Bug fixes

- Place searches identify AEGIS to Nominatim with the project's GitHub URL
  instead of a placeholder contact. Existing installations are updated on the
  next start; a customised user agent is kept.

## 1.1.1 - 2026-12-17

### Bug fixes

- When one of two requested datasets cannot be retrieved, the other is now shown
  on the map and the answer names what is missing.
- The list of undelivered items no longer names the place as a missing item.
- A request for several kinds of data, such as restaurants and the current
  weather in one city, is always given the data tools it needs. Requests now
  name each kind of work instead of using a single "mixed" label.
- A data request that names no place, such as "Show me weather", asks which
  place to use instead of failing.
- Times in the History panel are shown in local time.
- Paging through conversations or runs over the API lists each one once.

## 1.1.0 - 2026-12-16

### New features

- GDACS disaster events, geoBoundaries administrative areas, JRC Global Surface
  Water (occurrence and change) and MODIS Terra and Aqua true-colour layers.
- Geometry operations on retrieved data: area, buffer, spatial join and overlay.
- Clicking a map feature opens its details with readable labels, units and a
  source link.
- Search and category filter in the Geodata catalog.
- Default basemap setting.
- Model activity shows as a temporary status row in the chat transcript.

### Improvements

- Answers use and disclose partial results when one source fails, and keep the
  data already retrieved.
- Results stay within the requested area and time window. Ignored filters,
  unapplied dates, capped results and today's unfinished imagery are reported.
- Elevation, soil, species, solar and Eurostat requests return values instead of
  source descriptions.
- Overpass requests fail over to public mirrors.
- The launcher repairs backend and frontend dependencies independently and
  accepts `-Launch -RebuildFrontend`.
- The dark basemap shows light labels.

### Bug fixes

- Zooming into a map cluster works.
- Asking what data exists for a named place, such as population figures for a
  country, now lists the sources that cover it.
- When the only matching source needs a key or is turned off, the answer now
  names it and says why.
- Follow-ups and map corrections keep the layers already shown, and a reopened
  map survives one failed layer.
- Fixes to place matching, record ranking and selection, history search,
  antimeridian framing and GTFS, TIGERweb, NOAA and GBIF retrieval.
- The Ollama model library lists models again; its old address stopped responding.
- A fresh download no longer starts with a database path from the machine that
  built the release. `data/database-settings.json` is created on first start.

### Security

- Updated MapLibre GL JS, Angular, Pillow, TLS certificates, `cryptography`,
  `urllib3`, `pyasn1`, `mako` and `filelock` past published advisories.

### Removed

None of these were used by the web app or the launcher. Scripts that call them
directly will stop working.

- `POST /api/chat/turn`; chat runs over the realtime WebSocket.
- `/api/geospatial/layers*`, `/api/geospatial/cameras*` and the provider
  `credential-status` route.
- The dataset ingestion, ecosystem audit and POI benchmark command-line tools.
  Layers that need a local import (Eurostat NUTS, Natural Earth, OurAirports,
  OpenAddresses) have no live query path.
- Settings that had no effect, and the seven `reference_*` database tables.

### Upgrading from 1.0.0

Start the application as before. The launcher installs the updated dependencies
and the database is migrated on first start; conversations, settings and stored
keys are kept. A temporary backup is removed after a successful migration, so
copy the database file first if you may want to return to 1.0.0.

## 1.0.0 - 2026-11-10

First release.
