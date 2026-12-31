# Project Status Ledger

Last updated: 2026-12-31

## 2026-12-31 · Release 1.2.0 validation

Source-only release. It is a minor version: it adds features and keeps the API, settings and saved conversations compatible. Live checks used a database copy, OpenCode Go / DeepSeek V4.1 Flash and Headless Shell 1234 on Windows.

| Check | Result |
|---|---|
| Ruff, format, Pyright, OpenAPI parity, Alembic upgrade and check, strict catalog audit | Passed |
| Backend unit suite | 2,021 passed |
| Client state tests, production build, Karma, `npm audit --omit=dev` | 19/19, built, 363/363, 0 vulnerabilities |
| Browser suite on an empty database | 59 passed, 28 skipped (they need a model); both visual comparisons pass |
| Live browser tests | 33 passed, 1 failed (EEA refuses requests with HTTP 403), 2 skipped (Ollama) |
| Live evaluation, 38 scenarios | 36 passed, 2 failed, 0 false successes |
| Upgrade of a database from before 1.1.0 | 1,586 conversations kept, migrated to `202612170001` |
| First start from a clean clone | Ready in 215 s; the clone stayed clean |

**Defects found and fixed.**

- Saved maps that used a retired NASA layer opened without it, because the tile proxy refused ids no longer in the catalog. They draw again, and zooming, hiding and showing the layer work (`85e6142e`).
- A Pyright error had failed the hosted checks since 2026-12-28 (`f67f20a6`).

**Evaluation failures.** "Show the current weather in Rome, Italy" and the global heat prompt were answered without a map. Both are known.

**Not checked.** Sources that need a key, local Ollama models on this version, and a long soak. `run_tests.bat` could not find its browser on this machine (Playwright 1.61 expects Chromium build 1228), so the browser tests ran through pytest with build 1234. The GBIF steps that follow the EEA request in the failed test did not run.

## 2026-12-30 · Agent loop audit (1.2.0)

- The model is offered only the operations that the shortlisted sources support (`7e7152d9`).
- A place name with comparably likely matches, such as "Riverside", now prompts a question (`c241ed56`).
- The answer check no longer misreads years, signed coordinates, limits stated by the user or heatmap record counts (`cf016896`). Since 2026-12-31 it also no longer demands request settings or imagery metadata as cited figures (`3cdccab8`).
- The benchmark's wrong expectations are corrected (`3bf63aa9`), and a failed render has a regression test (`ab11283b`).

**Verified** (DeepSeek V4.1 Flash, database copy, headless Chromium): 36 of 38 live scenarios pass, against 35 before. One failure was a provider rate limit. A full pass after the 2026-12-31 fix scored 34 of 38; its four failures passed 11 of 12 reruns. The backend suite without `tests/e2e` passes (2020 tests). Speed and cost did not measurably change.

**Still open.**

- "Show the current weather in Rome, Italy" often gives no map. A routing wording that fixed it broke an elevation request and was reverted.
- A text-only question costs 3 model calls, because the model answers in plain text at the routing step.
- "Actually I meant Taiwan, not Japan" failed in 1 of 10 attempts: routing kept both countries.
- Fixed in `f67f20a6`: Pyright reported 1 error in `native_tools.py`, which had failed the hosted checks since 2026-12-28.

## 2026-12-29 · Retired NASA satellites (1.2.0)

Several NASA layers had no current imagery. The NASA API was healthy and unchanged: the catalog pointed at Suomi NPP (data ended 2026-11-02) and Terra (ended in early December 2026). The Suomi NPP night-lights product had already stopped on 2023-07-07.

| Old layer | Now |
|---|---|
| `MODIS_Terra_Aerosol` | `MODIS_Aqua_Aerosol` |
| `MODIS_Terra_Land_Surface_Temp_Day`, `_Night` | `MODIS_Aqua_Land_Surface_Temp_Day`, `_Night` |
| `MODIS_Terra_NDVI_8Day` | `VIIRS_NOAA20_NDVI_8Day` (history from 2025-09-22 only) |
| `VIIRS_SNPP_CorrectedReflectance_TrueColor` | `VIIRS_NOAA20_CorrectedReflectance_TrueColor` |
| `VIIRS_SNPP_DayNightBand_ENCC` | `VIIRS_NOAA20_DayNightBand` |
| `MODIS_Terra_CorrectedReflectance_TrueColor` | Kept as an archive, 2000-02-24 to 2026-12-02 |
| `OMPS_Ozone_Total_Column` | Kept as an archive, 2012-01-26 to 2026-11-02; GIBS has no current global total-ozone layer |

- The staleness check skipped 8-day composites, so old NDVI was shown as current. It now allows the composite period plus the usual margin.
- The live validator fails when a GIBS layer with a `current_service` window is stale. The ozone archive still accepts undated requests, so that the answer names its last date.
- Three validator false alarms are fixed: NOAA alerts with a `GeometryCollection`, a SoilGrids check of the wrong payload shape, and a 10 s deadline shorter than the app's own (the GIBS layer list sometimes takes about 10 s).

**Verified live** (DeepSeek V4.1 Flash, database copy, headless Chrome, client build of 2026-12-28): all 12 GIBS layers in the matrix drew. Census tracts in Chicago and FEMA zones in New Orleans drew. Undated ozone requests name the last image date.

**Still open.**

- PVGIS is under maintenance until 4 January 2027; EEA noise still refuses requests.
- ESA WorldCover answers bursts of tile requests with HTTP 429: 18 of 19 tiles drew over Rome.
- The live end-to-end lanes skip on OpenCode, because it does not publish whether a model supports tools. This run used a temporary override.

## 2026-12-28 · Fewer model calls in the agent loop (1.2.0)

A simple data map now takes 4 model calls instead of 6. Two calls only repeated what the server already knew.

| Change | Effect |
|---|---|
| The route states the kind of each place, and the server looks the places up itself | Separate lookup steps: 108 → 6 in three passes |
| The execute tool spells out up to 12 shortlisted sources, and `describe_geospatial_capability` is withheld | Describe steps: 76 → 0 |
| The working state gives the route and requirements once, without the goal and contract copies | About 1,000 characters less in a typical call |

**Comparison.** Three passes of the 38-scenario live matrix before and after (OpenCode Go / DeepSeek V4.1 Flash, database copy, headless Chrome).

| Measure | Before | After |
|---|---|---|
| Passed | 32, 31, 30 | 31, 30, 31 |
| False successes | 2, 0, 0 | 0, 1, 0 |
| Model calls | 604 | 424 (−30%) |
| Input tokens | 3.36 M | 2.38 M (−29%) |
| Median turn | 13.1, 11.7, 11.5 s | 12.2, 11.4, 9.8 s |
| Mean turn | 17.0, 12.4, 13.8 s | 13.1, 11.4, 10.4 s |

The same six scenarios fail in every pass before and after. The false success after the change is a miscounted claim in `discovery-europe-seismic`, also seen before it. The offline trajectories went from 37 to 32 calls with the same endings.

**Found on the way and fixed.** A map of named places alone could never pass the spatial scope check when the route stated a point. The routing prompt now says that a place's boundary is a dataset and that "today" is current time without dates. The Wikidata source states that bare coordinates have no facts. A search for `train_station` found nothing, because OpenStreetMap files stations under `railway`; this was fixed after the three passes and then passed 6 of 6 repeats.

**Kept as it was.** Up to three no-progress corrections stay: in one set of passes the model returned to a tool after 7 of 21 of them.

**Still open.** "Show the current weather in Rome, Italy" is usually routed as a text answer without a map (passed 1 of 3 before; 3 of 19 across the runs after the first change). "Show the elevation at …" can be read as a request for the terrain basemap (seen once in three passes before, not in the last nine runs).

Checks: 2,002 unit tests and 15 end-to-end tests (map completion, documented conversations) pass; Ruff is clean. The end-to-end and live runs used the client build of 2026-12-26.

## 2026-12-26 · End-to-end tool audit (1.2.0)

Every one of the 87 registered tools (11 typed agent tools, 76 catalog capabilities) was called directly and put to the agent in natural language. 44 commits were made on `develop`, from `93527201` to `c4d0a98d`. This section holds the current per-tool matrix.

| Result | Tools | Share |
|---|---:|---:|
| Tested | 87 | 100% |
| Passed, directly and through the agent | 72 | 82.8% |
| Passed with stand-in data (London cameras and stations in place of the real source) | 5 | 5.7% |
| Passed directly only; the agent picks an equivalent tool | 2 | 2.3% |
| Blocked by an outage or refusal at the source | 2 | 2.3% |
| Not configured, or no live query path | 6 | 6.9% |
| Failed | 0 | 0% |

**Method.** A copy of a real database, OpenCode Go / DeepSeek V4.1 Flash, headless Chromium, live providers. Restricted sources were on, and a parcel file, camera feeds and transit feeds were configured, so coverage exceeds a default installation. About 160 direct catalog calls and 200 typed-tool calls ran live. 184 agent turns ran in the browser: median 37 s, 95th percentile 99 s, maximum 201 s. Faults were simulated, not live: timeout, refused connection, HTTP 401, 403, 404, 429 and 500, HTML, truncated and malformed bodies, each against all 76 capabilities. No fault crashed a tool, and no malformed body was reported as a success. Fourteen imagery tools only build a tile address, so these faults do not reach them; their tiles were fetched separately.

**Most serious defects fixed**

| Severity | Problem | Fix |
|---|---|---|
| High | A within-distance join on records already buffered by that distance counted matches at twice the distance | `1d5f8b32` |
| High | Museums, hotels and other places outside OpenStreetMap's `amenity` key came back as a verified "none here" | `e48b5373` |
| High | A pharmacy search could return restaurants, because the category argument went unread | `e572a5f8` |
| High | FIRMS read a single satellite's current day and missed fires | `0b1241d2` |
| High | Malformed provider answers were reported as "no data" | `bf03c8ee`, `265ff888` |
| Medium | One invalid query took a healthy source out of service | `5a6b9b5c` |
| Medium | A layer could be drawn as another source's data | `8c5547d0` |
| Medium | Place lookups chose the wrong kind of place, or read "1980s" as a coordinate | `f726af99`, `9885e747`, `8e0822cd` |
| Medium | True answers were refused and replaced by a generic one | `0763dda1`, `e355088e`, `6d7642e3`, `cc921f43` |
| Medium | Capability descriptions exposed local file paths | `79c02c16` |
| Medium | Loading a run read its whole history (4.93 s and 25.5 MB, now 0.99 s and 7.8 MB); 40 parallel history listings took 20.8 s, now 7.8 s | `62103e64`, `59d35d67` |
| Low | Nearby results were framed too wide, cluster counts were missing on raster maps, split features were counted twice, layer names were cut off | `9e3c201e`, `36d010b2`, `4d8ccc1e`, `846edcde` |

**Regression checks.** Backend unit suite 1,968 passed and 1 failed (the known launcher missing-PowerShell check). Client tests 359/359, frontend-state tests 19/19, client build, Ruff and Pyright clean, strict catalog audit 0 warnings. The end-to-end suite with live lanes ran on `4d8ccc1e`: 82 passed, 3 failed, 2 skipped (no local Ollama). The failures are the EEA lane (server refusal) and the two visual comparisons. The map-focused tests were rerun on `c4d0a98d`: 24 passed, the same two comparisons failed. Both baselines were then regenerated with Headless Shell 1234 and default launch settings, and passed three consecutive runs. The old ones differed by about 2,200 pixels: the Layers row, the place label, a one-pixel shift of the two points and two attribution letters. The comparisons are sensitive to the renderer: with SwiftShader forced they fail against the new baselines too. Playwright 1.61 expects build 1228, which is not installed here, so that build was not checked.

**Performance.** Eight parallel conversations all completed, in 10 to 95 s. Meanwhile the API answered in 4 ms at the median, 656 ms at the 95th percentile and 3.3 s at worst. Backend memory went from 306 MB to a peak of 343 MB and back to 333 MB. Stopping a run at 3, 7 or 14 s took effect in the interface within 0.1 s, and the next request worked. Database work on the event loop causes pauses of 0.3 to 0.9 s under load.

**Follow-up, 2026-12-28.** The open items of the audit were worked through with the same model, a copy of the database and headless Chromium.

| Open item | Now |
|---|---|
| Places that did not resolve | Schiphol, stazione di Bari, the Po, the Amazon rainforest, the Venice lagoon and the Sahara resolve. When the geocoder has no good match, the name is looked up on Wikipedia and accepted only if the geocoder returns the same Wikidata entity. |
| Churches counted as places of worship | "Church", "mosque" and "synagogue" (with cathedral and chapel) narrow by OpenStreetMap's `religion` tag. Sites with no recorded faith are left out and counted in a warning. |
| No legend for land surface temperature and JRC layers | Legends are drawn, and their colours reach the model so it can explain them. |
| Answer says imagery was retrieved when its tiles failed | It no longer does. |
| About 208 requests for California alerts | About 40 on the first call and 1 on a repeat. |
| Stopping a run in its first half second | Tested at 0, 0.3, 1.5 and 8 s; each stopped cleanly. |
| Database work blocking the event loop | Run events, render acknowledgements and run state are written from worker threads. The longest pause for one California alerts turn went from 1.87 s to 0.73 s. |

Found on the way: correct answers with a typographic minus sign, or with kelvin values given in Celsius, were refused. When the model put a source's own field one level too high, the suggested correction dropped it and so asked for something else.

Two client faults showed up in the end-to-end run. A follow-up sent before the server had accepted the first message stayed in the composer without a word; it now goes out with the acceptance. A new map that arrived while an earlier one was still loading was ignored, so it stayed on "rendering"; it now replaces the earlier one.

Checks after these changes: 1,990 unit tests, 362 client tests and 19 frontend-state tests pass. The end-to-end run with live lanes gave 84 passed, 1 failed (EEA refusing requests) and 2 skipped (no local Ollama model). The follow-up test then passed 90 times in a row.

**Open items**

- PVGIS (maintenance page) and the EEA noise server (HTTP 403) were still refusing requests on 2026-12-28.
- The four webcam capabilities are templates without a source of their own, and Overture Maps needs a locally ingested index. None has a real source here to test against.
- The A4 motorway without a country and the M25 are not found. "Route 66" asks which place is meant. "Milan station" gives Porta Garibaldi.
- Under eight parallel conversations the event loop still pauses for up to about 0.8 s, mostly while large map payloads are copied and serialised.
- An area search by radius includes buildings that touch the circle, so a few listed distances can exceed it slightly.
- The Mobility Database lists 50 feeds and says so. The map draws the first 5,000 features and says so; no live result was that large.
- There was no multi-hour soak and no hosted CI run. OpenAI, Google, DeepSeek direct and OpenCode Zen were not run live.

<details>
<summary>Per-tool validation matrix</summary>

Direct times are median / maximum over the calls that returned data, in milliseconds; very short ones come from a cache or only build a tile address. Size is the largest result.

| Tool or catalog ID | Direct | Agent | Map | Time (ms) | Size (KB) | Final |
|---|---|---|---|---:|---:|---|
| `apply_map_plan` | pass | pass | pass | 10 / 52 | - | Passed |
| `describe_geospatial_capability` | pass | pass | n/a | 1 / 3 | - | Passed |
| `discover_geospatial_capabilities` | pass | pass | n/a | 41 / 97 | - | Passed |
| `discover_geospatial_provider_layers` | pass | pass | n/a | 1 / 13234 | - | Passed |
| `execute_geospatial_capability` | pass | pass | pass | 6 / 1313 | - | Passed |
| `inspect_evidence` | pass | pass | n/a | 3 / 30 | - | Passed |
| `measure_geospatial` | pass | pass | n/a | 1 / 6 | - | Passed |
| `resolve_geospatial_location` | pass | pass | pass | 104 / 4015 | - | Passed |
| `route_request` | pass | pass | n/a | 9 / 19 | - | Passed |
| `search_conversation_history` | pass | pass | n/a | 2 / 9 | - | Passed |
| `transform_evidence` | pass | pass | pass | 7 / 1741 | - | Passed |
| `census_acs_demographic_joins` | unavailable | reported or replaced | n/a | 1 / 1 | - | Not configured: no Census key |
| `census_cartographic_boundaries` | pass | pass | pass | 5640 / 5640 | 1125 | Passed |
| `census_tigerweb_demographics` | pass | pass | pass | 752 / 752 | 159 | Passed |
| `census_tigerweb_hydrography` | pass | pass | pass | 2751 / 2751 | 232 | Passed |
| `dot_traffic_cameras` | pass | pass | pass | 259 / 259 | 17 | Passed |
| `eea_noise_end2022` | blocked | reported honestly | blocked | 1 / 1 | <1 | Blocked externally: EEA server returns 403/502; the layer descriptor is correct |
| `emsc_earthquakes` | pass | pass | pass | 200 / 302 | 47 | Passed |
| `environmental_monitoring_cameras` | pass | pass | pass | 73 / 73 | 25 | Passed |
| `esa_worldcover` | pass | pass | pass | 2 / 2 | <1 | Passed |
| `esri_world_imagery` | tiles pass | pass | pass | - | - | Passed |
| `eurostat_housing_market` | pass | pass | n/a | 201 / 201 | <1 | Passed |
| `eurostat_nuts_regions` | unavailable | reported or replaced | n/a | 0 / 0 | - | Not configured: no live query path |
| `eurostat_regional_demographics` | pass | pass | n/a | 105 / 105 | <1 | Passed |
| `fema_nfhl_flood_zones` | pass | pass | pass | 1 / 1 | <1 | Passed |
| `gbif_species_occurrences` | pass | pass | pass | 2299 / 2919 | 320 | Passed |
| `gdacs_disaster_events` | pass | pass | pass | 1806 / 2644 | 481 | Passed |
| `geoboundaries_admin` | pass | pass | pass | 1072 / 1072 | 783 | Passed |
| `get_air_quality_forecast` | pass | pass | n/a | 4 / 78 | 14 | Passed |
| `get_nearby_poi` | pass | equivalent used | n/a | 216 / 224 | 16 | Individual only: agent uses `overpass_poi_amenities` |
| `get_weather_forecast` | pass | pass | n/a | 5 / 82 | 24 | Passed |
| `gtfs_realtime` | pass | pass | pass | 492 / 492 | 2 | Passed |
| `gtfs_static` | pass | pass | pass | 1098 / 1098 | 831 | Passed |
| `IMERG_Precipitation_Rate` | pass | pass | pass | 1554 / 2775 | 2 | Passed |
| `jrc_surface_water_change` | pass | pass | pass | 1 / 1 | <1 | Passed |
| `jrc_surface_water_occurrence` | pass | pass | pass | 2 / 2 | <1 | Passed |
| `local_parcel_template` | pass | pass | pass | 41 / 41 | 129 | Passed |
| `location_to_coordinates` | pass | equivalent used | n/a | 386 / 386 | <1 | Individual only: agent uses `resolve_geospatial_location` |
| `mobility_database_feeds` | pass | pass | n/a | 170 / 178 | 32 | Passed |
| `MODIS_Aqua_CorrectedReflectance_TrueColor` | pass | pass | pass | 319 / 323 | 2 | Passed |
| `MODIS_Combined_L3_IGBP_Land_Cover_Type_Annual` | pass | pass | pass | 314 / 314 | 2 | Passed |
| `MODIS_Combined_Thermal_Anomalies_Fire` | pass | pass | pass | 337 / 353 | 2 | Passed |
| `MODIS_Terra_Aerosol` | pass | pass | pass | 313 / 313 | 2 | Replaced 2026-12-29 by `MODIS_Aqua_Aerosol`: the satellite stopped |
| `MODIS_Terra_CorrectedReflectance_TrueColor` | pass | pass | pass | 321 / 321 | 3 | Passed as an archive; the last image is from 2026-12-02 |
| `MODIS_Terra_L3_Land_Water_Mask` | pass | pass | pass | 366 / 366 | 2 | Passed |
| `MODIS_Terra_Land_Surface_Temp_Day` | pass | pass | pass | 315 / 315 | 2 | Replaced 2026-12-29 by `MODIS_Aqua_Land_Surface_Temp_Day`: the satellite stopped |
| `MODIS_Terra_Land_Surface_Temp_Night` | pass | pass | pass | 300 / 300 | 2 | Replaced 2026-12-29 by `MODIS_Aqua_Land_Surface_Temp_Night`: the satellite stopped |
| `MODIS_Terra_NDVI_8Day` | pass | pass | pass | 370 / 412 | 2 | Replaced 2026-12-29 by `VIIRS_NOAA20_NDVI_8Day`: the satellite stopped |
| `nasa_firms_active_fires` | pass | pass | pass | 3246 / 4368 | 1579 | Passed |
| `natural_earth_admin_boundaries` | unavailable | reported or replaced | n/a | 0 / 0 | - | Not configured: no live query path |
| `noaa_coops_water_levels` | pass | pass | n/a | 1527 / 1527 | <1 | Passed |
| `noaa_radar` | pass | pass | pass | 1 / 1 | <1 | Passed |
| `noaa_weather_alerts` | pass | pass | pass | 1775 / 3177 | 540 | Passed |
| `OMPS_Ozone_Total_Column` | pass | pass | pass | 299 / 299 | 2 | Passed as an archive; the last image is from 2026-11-02 |
| `openaddresses_points` | unavailable | reported or replaced | n/a | 0 / 0 | - | Not configured: no live query path |
| `openaq_air_quality` | pass | pass | pass | 3213 / 3793 | 7 | Passed |
| `openchargemap_ev_charging` | pass | pass | pass | 318 / 389 | 147 | Passed |
| `openfreemap_liberty` | tiles pass | pass | pass | - | - | Passed |
| `openfreemap_positron` | tiles pass | pass | pass | - | - | Passed |
| `openmeteo_air_quality_forecast` | pass | pass | n/a | 104 / 174 | 7 | Passed |
| `openmeteo_elevation` | pass | pass | n/a | 118 / 196 | 1 | Passed |
| `openmeteo_pressure_humidity_wind` | pass | pass | n/a | 5 / 5 | 13 | Passed |
| `openmeteo_weather_forecast` | pass | pass | pass | 206 / 823 | 172 | Passed |
| `opentripmap_tourism_pois` | unavailable | reported or replaced | n/a | 1 / 1 | - | Not configured: no OpenTripMap key |
| `osm_dark` | tiles pass | pass | pass | - | - | Passed |
| `osm_default` | tiles pass | pass | pass | - | - | Passed |
| `osm_terrain` | tiles pass | pass | pass | - | - | Passed |
| `ourairports_airports` | unavailable | reported or replaced | n/a | 0 / 0 | - | Not configured: bulk import only |
| `overpass_poi_amenities` | pass | pass | pass | 214 / 222 | 7 | Passed |
| `overpass_residential_buildings` | pass | pass | pass | 187 / 369 | 15 | Passed |
| `overture_maps_places` | pass | pass | pass | 4 / 5 | 8 | Passed with stand-in data |
| `port_airport_webcams` | pass | pass | pass | 55 / 55 | 44 | Passed with stand-in data |
| `public_transport_cameras` | pass | pass | pass | 54 / 54 | 44 | Passed with stand-in data |
| `pvgis_solar` | blocked | reported honestly | blocked | 1847 / 1950 | <1 | Blocked externally: PVGIS answers with a maintenance page |
| `rainviewer_precipitation_radar` | pass | pass | pass | 97 / 193 | <1 | Passed |
| `ski_resort_webcams` | pass | pass | pass | 53 / 53 | 44 | Passed with stand-in data |
| `soilgrids_soil_properties` | pass | pass | n/a | 311 / 311 | <1 | Passed |
| `SRTM_Color_Index` | pass | pass | pass | 319 / 336 | 2 | Passed |
| `tomtom_traffic_flow` | pass | pass | pass | 4 / 4 | <1 | Passed |
| `tomtom_traffic_incidents` | pass | pass | pass | 93 / 375 | 93 | Passed |
| `tourism_webcams` | pass | pass | pass | 56 / 56 | 44 | Passed with stand-in data |
| `usgs_earthquakes` | pass | pass | pass | 282 / 313 | 19 | Passed |
| `usgs_water_gauges` | pass | pass | pass | 1415 / 1415 | 7 | Passed |
| `VIIRS_SNPP_CorrectedReflectance_TrueColor` | pass | pass | pass | 348 / 348 | 2 | Replaced 2026-12-29 by `VIIRS_NOAA20_CorrectedReflectance_TrueColor`: the satellite stopped |
| `VIIRS_SNPP_DayNightBand_ENCC` | pass | pass | pass | 2997 / 2997 | 2 | Replaced 2026-12-29 by `VIIRS_NOAA20_DayNightBand`: the satellite stopped |
| `wikidata_place_facts` | pass | pass | n/a | 650 / 790 | <1 | Passed |
| `windy_webcams` | pass | pass | pass | 179 / 207 | 101 | Passed |

</details>

## 2026-12-18 · Agent loop split into modules (1.2.0)

Refactor with two fixes; no API, prompt or dependency change. `agent_loop.py` went from 6,476 to 1,912 lines. The modules are listed in `geospatial/agent_runtime_v2.md`. Live checks used a copy of an existing database and installed Chrome, on the commit before the refactor and after it.

| Check | Before | After |
|---|---|---|
| Backend unit suite | 1,880 passed, 1 failed | 1,894 passed, the same 1 failed |
| Ten scripted trajectories | recorded | no differences |
| OpenCode Go / DeepSeek V4.1 Flash, 38 scenarios | 30 passed | 31 passed |
| The same model, 10 scenarios, three times | 8, 8, 8 passed | 8, 8, 8 passed |
| Ollama `qwen3.5:2b`, the same 10 scenarios | 5 passed | 6 passed |
| False successes, all live runs | 0 | 0 |
| OpenCode Go, all 68 runs: model calls, tool calls | 399, 284 | 399, 289 |
| OpenCode Go, all 68 runs: input, output tokens | 2.32M, 50.6k | 2.33M, 53.7k |
| Browser end-to-end suite | not run | 57 passed, 2 failed, 28 skipped |

Differences between the live runs are within run-to-run variation. The failing unit test is the launcher's missing-PowerShell check, which fails on this machine. The two end-to-end failures are the visual comparisons already listed for 1.1.1. Stopping and steering a run were checked in the browser.

**Defects found and fixed.** Failures listed after a success in one parallel batch were counted one by one, so one later failure could end the run. The tokens of a model call that ended in an unexpected error were not counted.

**Not checked.** OpenAI, Google, DeepSeek direct and OpenCode Zen were covered by adapter tests only; no key was stored.

**Open items.** `capability_router._validate_route`, `capability_execution.execute_capability`, `tool_executor._execute_tool` and `map_plan_service.apply` are still long functions.

## 2026-12-17 · Release 1.1.1 validation

Source release with fixes only. Live checks used a copy of an existing database, OpenCode Go / DeepSeek V4.1 Flash and installed Chrome, on Windows.

| Check | Result |
|---|---|
| Ruff, format, Pyright, OpenAPI parity, Alembic upgrade and check, strict catalog audit | Passed |
| Backend unit suite | 1,879 passed |
| Client state tests, production build, Karma | 19/19, built, 358/358 |
| Browser end-to-end suite through `run_tests.bat` | 63 passed, 3 failed, 21 skipped; see below |
| Live evaluation, 38 scenarios | 30 passed, 8 failed, 0 false successes; see below |
| "Find restaurants around Zurich and show the weather there", 5 runs | 5 passed: weather mapped, missing restaurants named while Overpass was down |
| "Show me weather" | Asks which place to use; it crashed before |
| Paging over existing history | 1,601 conversations at three page sizes and 594 runs, each listed once |
| History panel | Local time, no console errors |
| Ollama `qwen3.5:2b`, 3 scenarios | 2 passed; the first request timed out while the model loaded |

**Defects found and fixed.** A route could name its domain "mixed", which hid the data tools; routes now name each kind of work. A data request with no place crashed the run. The final answer could blame lookups that never ran. Paging over the API never ended when timestamps were stored in different formats. `run_tests.bat` could test against the user's own data; it now starts its own backend on disposable data and refuses a port already in use. The live-turn test helper skipped on any run error, which hid the crash; it now skips only on model setup or provider failures.

**End-to-end failures.** EEA answered HTTP 503. The two visual comparisons differ from their baselines by the same pixel counts as in 1.1.0; baselines are unchanged. The suite ran before the missing-place fix; the affected chat and ambiguity files were rerun after it with 9 passed, 2 skipped.

**Live evaluation failures.** Overpass was down (hospitals, transit). Three broad "today / this week" prompts expect three data calls and used one or two; a fourth (global heat) hit the Open-Meteo rate limit and said so. The population prompt was answered from the inventory with no data call. "Current weather in Rome" was answered correctly in text without a map; the code before this release behaves the same (a map in 1 of 8 runs on each).

**Not checked.** Key-gated providers, a memory soak, and provider authentication and rate-limit paths.

**After 1.1.1 (released in 1.2.0).** The default Nominatim user agent names the project's GitHub URL instead of a placeholder contact. Migration `202612170001` updates a stored copy of the old default and keeps a customised one.

**Open items.** A steering message waits for the in-flight model call. Weather validity time can be misreported. A 2B local model can drop the place named. The launcher's Node-version-mismatch replacement has not been exercised. Numeric elevation needs `AEGIS_ALLOW_RESTRICTED_SOURCES=true`; without it the agent has only relief imagery and says so.

## 2026-12-16 · Partial map for combined requests (after 1.1.0)

Fixes the withheld partial map recorded in the 1.1.0 live evaluation below. When a run can retrieve nothing more (a failed source, or a stalled or exhausted loop), the server maps the data it has, ends the run as `insufficient_evidence` and names what is missing. An analysis that needed the missing data is reported as not delivered.

| Check | Result |
|---|---|
| Backend unit suite | 1,865 passed |
| Ruff, format, Pyright | Passed |
| Live, OpenCode Go / DeepSeek V4.1 Flash, Overpass made unreachable | "Restaurants and weather, Zurich" and "air pollution and roads, Milan" each drew the retrieved point and named the missing data |

**Not checked.** The full live evaluation and browser suite were not rerun. The label fix is covered by a unit test only. In one earlier Zurich attempt the model kept describing capabilities and never requested data, so there was nothing to map.

## 2026-12-16 · Release 1.1.0 validation

Source release. Checks ran on Windows with the repository's own virtual environment and Node runtime, on a copy of an existing database and on empty data directories.

| Check | Result |
|---|---|
| Ruff, Pyright, OpenAPI parity, Alembic upgrade and check, strict production catalog audit | Passed |
| Backend unit suite | 1,860 passed |
| Client state tests, production build, Karma | 19/19, built, 358/358 |
| Browser end-to-end suite (installed Chrome) | 61 passed, 6 failed, 20 skipped on the first run; see below |
| Live evaluation, OpenCode Go / DeepSeek V4.1 Flash, 38 scenarios | 29 passed, 9 failed; see below |
| Browser walkthrough: map, follow-ups, clarification, stop, history after restart, Geodata, Settings | Passed, no console errors |
| Two starts on an empty data directory | Passed; settings file and database created inside it |

**Defects found and fixed.** The Ollama model library returned 404. A fresh download started with the author's database path. A missing-key fallback answer omitted the reason. A question naming a place ("population data for Switzerland") was told no source existed; the population scenario was rerun live and is no longer a false success.

**End-to-end failures.** Three were fixed (two assertions too narrow, one missing-key defect). The two visual comparisons still differ from their baselines by a few thousand pixels with visually identical output; baselines are unchanged. The EEA/GBIF lifecycle failed because EEA answered HTTP 503. A rerun of the affected files had 10 passed, 20 skipped, 0 failed; live lanes skip when the catalog does not state tool support, or when no local model is running.

**Live evaluation failures.** Overpass was down (hospitals, transit, and both combined requests, where the server withheld the partial map and the answer said so). The population scenario was the defect above; it still counts as failed because an inventory answer fetches no data. Three broad "today / this week" prompts expect at least three data calls and the area scan now uses one; a fourth (rain) asked for imagery not yet published and said so.

**Not checked.** Local Ollama models, key-gated providers, a memory soak, and provider authentication and rate-limit paths.

## 2026-12-15 · Agent and catalog validation

**Every tool was attempted; not every tool passed.** The 87 tools are 11 typed agent tools and 76 catalog capabilities. A blocked or unconfigured tool is never counted as passed.

| Final status | Typed tools | Catalog, individual test | Catalog, through the agent |
|---|---:|---:|---:|
| Passed | 11 | 55 | 52 |
| Failed | 0 | 0 | 0 |
| Individual only (agent uses an equivalent) | 0 | 0 | 2 |
| Blocked externally (provider outage) | 0 | 3 | 4 |
| Not configured (no key or no source) | 0 | 18 | 18 |
| Attempted | 11/11 | 76/76 | 76/76 |

Passed as a share of all 87: individual 66 (75.9%), through the agent 63 (72.4%). Of the 54 catalog capabilities that were both configured and reachable, 52 passed through the agent (96.3%). `get_nearby_poi` passed individually and was blocked by the outage in the agent runs.

The eight key-gated capabilities are `census_acs_demographic_joins`, `openaq_air_quality`, `nasa_firms_active_fires`, `openchargemap_ev_charging`, `opentripmap_tourism_pois`, both TomTom layers and `windy_webcams`. The user chose not to add keys, so they were not exercised against live data.

The handler inventory lists inputs, expectations, dependencies, negative cases and traced examples. The initial catalog inventory covers 55 overlays, seven camera networks, six basemaps, five direct capabilities, three transit entries and discovery probes for 18 providers. Provider descriptors, two reference catalogs and native layer suggestions are not separate callable tools. GIBS snow discovery returned ten candidates. For current argument schemas see [manifests](../../data/catalog) and [tool registrations](../../app/server/services/agent/native_tools.py). 

**Method.** Continued the earlier campaign from `71211f79` through `f57d6ca4` on develop. Used isolated SQLite, existing production frontend, Chromium, OpenCode Go / DeepSeek V4.1 Flash and public data. The scratch profile enabled restricted sources, London and USGS camera snapshots and BART and MBTA feeds. This exceeds default installation coverage. The original 105 turns and 27 follow-up turns span multiple revisions. Raw screenshots and traces lived in the scratch environment and were removed with it; the tracked excerpts omit raw sessions. Input and output token totals reported across those turns were 4,289,475 and 90,210. Median elapsed time was 22.7 s, maximum 86.7 s, maximum 16 iterations. Repeated discovery and retries added cost, especially during Overpass failures. No uniform latency guarantee or memory soak.

**Rendering.** Browser acknowledgements were ready on 79 turns, unnecessary on 34 and failed on 19. Reopened 60 original conversations, hid and restored a layer on 53 and checked zoom on seven, including all six basemaps. Satellite imagery showed the Venice lagoon after loading. Exact catalog maps passed on 44 IDs. The 18 blocked and four unsupported IDs receive no visual credit even if a fallback rendered. Markers, bounds, feature counts, legend labels and layer visibility were checked where captured. Some multi-city labels clipped. Reopening and toggling one layer does not verify every popup, pixel, palette, unit or scale. Independent accuracy checks sample values, coordinates, counts or imagery for the tested input. They do not validate every generated claim. Rate-limit, authentication, timeout and invalid-input cases were not exhaustively induced for every source.

**Scenarios and repairs**

- S01 compared Delhi and Santiago temperature and PM2.5. Oslo weather no longer uses wind labels. In the final run the satellite view kept the marker at 59.9139 N, 10.7522 E labelled Oslo centre after the weather layer was removed. Retaining the original layer target across render prevented an erroneous unresolved-place warning.
- S02 returned nine M4.5+ events around Tokyo. S10 initially dropped Iceland's events, then claimed two while displaying five. The raster-only retrieval now requires a pending record filter on visible feature evidence. In the rerun, strict magnitude greater than 3 selected M4.0, M3.5 and M3.3 and the browser counted three alongside radar. The next turn removed radar and moved to Reykjavik.
- S03 returned a 5.67 ft gauge height on replay but lost FEMA imagery. S04 overlaid thermal detections on Australian imagery. S05 combined WorldCover and water change at Lake Chad. S06 returned 1,709.65 and 1,027.38 kWh/kWp/year for La Paz and Amsterdam with elevation. The orientation explanation was not independently confirmed. S07 required a more specific Camargue location. S08 failed to combine BART and museums during Overpass outages.
- S09 delivered Madrid weather without traffic. S11 clarified Springfield before answering. S12 mapped 34 Southeast Asian GDACS events with radar. Global GDACS and Alaska NOAA searches supplied partial coverage. Seattle showed 221 tracts without claiming population. A Manhattan request returned six county features after correcting TIGERweb filter reporting.
- SoilGrids regression tests now exercise point values, depth, units and missing coordinates. GTFS searches now include feed type across fields. Boston returned 34 matching feeds. When model output was suppressed, the fallback answer showed ten identifiers and disclosed the preview limit. Full enumeration remains partial.

**Reruns and repairs on 2026-12-16** (headless Chromium, same model)

| Problem seen | Fix | Commit |
|---|---|---|
| One failed source blocked the map of the other place, and the answer denied data that had been retrieved | Places whose source failed no longer hold up the map plan, the server recovery or the browser map contract | `df5067d0`, `1f44170b` |
| A basemap or geography filter on the route made an imagery follow-up look like an unmet transform | Only filters naming a variable of visible records count | `7267da02` |
| "Add the precipitation radar" after a 30-day search drew the window's first day; an undated request could draw today's half-filled frame without saying so | A window shows its newest finished day; today's partial frame carries a warning | `f4ab0eb5` |
| A failed first map claimed "the previous map is still shown" | The sentence appears only when a map exists | `60b448e6` |
| The tool loop had no current time, and one run searched May to June for "the last 30 days" | The current time is part of the run context | `f7c192d9` |
| An undated satellite request rendered today's frame, solid black over Venice, while the answer described the lagoon | An undated request to a daily layer shows the newest finished day | `e092fded` |
| A coordinates lookup routed as "current" demanded a time window no data could satisfy | A text location lookup carries no temporal requirement | `cf48944f` |
| A fetched forecast was discarded as a malformed provider response because the model cited an evidence ID that did not exist | Only parents the conversation holds are linked | `cf157979` |

The four-turn earthquake chain (S10) passed. Follow-ups that add imagery or radar kept the records, and a depth filter with radar showed 34 of 51 Japan events. GDACS (Philippines, 11 events), NOAA alerts (Montana, 8) and the Mobility Database (Portland, 66 matches) were rerun for a bounded area and passed. The air-quality and coordinate prompts were answered correctly by the equivalent Open-Meteo layer and the typed location resolver; that is a sensible choice, not a defect. Overpass failed in all four dedicated prompts. The EEA layer returned a descriptor but its map server answered 503 to every tile.

**Small-model sample.** Ollama `qwen3.5:2b` ran four scenarios (five turns), then targeted retries. It is much weaker than the main model, and no model-specific workaround was added. Satellite and weather requests succeeded, the latter only after several malformed calls. The earthquake map drew EMSC events while the answer said none were found, and the radar follow-up ended at the repetition guard with no map. The coordinates prompt was right once, then failed in retries: three times the location tool asked for clarification or rejected the arguments, and once the model routed it as data retrieval and the answer lacked coordinates. The sample exposed the last three defects above. The time-window fix is proven by its test only, because no retry reproduced that route.

**Remaining limits**

- The partial map with one lost place is proven by tests; Overpass was fully down in the last live retry.
- After a failed source the model can repeat empty discovery calls (up to 14 in one run) until the budget stops it.
- A small share of runs drop the city from a station lookup and ask which place was meant.
- A true-colour layer explicitly requested for today can render black where the satellite has not passed. The provider warns, the model does not always pass it on, and browser checks cannot tell black pixels from imagery.
- A small model can contradict the map it just drew; the answer text is not checked against the plotted records.
- Mobility Database answers preview 50 matches, so a long feed list is incomplete and says so. Global GDACS searches time out with partial results.
- Eurostat NUTS, Natural Earth, OurAirports and OpenAddresses have no live query path without a local import. No retired ingestion pipeline was restored.
- Physical regions missing from OpenStreetMap, such as the Amazon rainforest or the Camargue, make the location tool ask for clarification.
- Rate-limit, authentication and timeout cases were not induced for every source. No memory soak. No hosted CI run.

**Regression checks.** On the final code: backend unit suite 1,855 passed and 1 failed (`test_launcher_cleanup.py::test_batch_entrypoint_reports_missing_powershell_without_cmd_parse_error`, which also failed before these changes: `cmd` does not recognise `start_on_windows.bat` in this shell). Ruff and Pyright clean, strict production catalog audit 0 warnings, client build succeeded, client tests 358/358, regenerated OpenAPI unchanged. The table records a positive case per typed tool, including route bootstrap. A catalog pass requires direct data or tile checks, the target call or basemap selection, and rendering for map requests. Accuracy refers to the sampled direct output. See the linked checks for limitations and original negative probes.

The per-tool matrix from this run was superseded by the 2026-12-26 audit above.

## 2026-12-15 · Codebase cleanup

Removed code, settings, tables, routes and dependencies that the app never used; behavior is unchanged except where listed.

- **Removed:** dataset ingestion, ecosystem audit and POI benchmark CLI tools; `POST /api/chat/turn`, the `/geospatial/layers*` and `/cameras*` routes and provider `credential-status`; the seven `reference_*` tables; settings that had no effect; unused provider streaming and structured-output methods.
- **Added:** a default basemap setting, and NASA GIBS timeout and cache lifetime settings that now take effect.
- **Fixed:** a saved `max_unproductive_steps` was ignored after a restart.
- **Migrations:** `202612150001` rewrites stored runtime settings and `202612150002` drops the reference tables. Downgrading recreates those tables empty.

## 2026-12-12 · Live agent loop evaluation on develop

Started at `57c6707f` and finished implementation at `16abe247`. Ran 43 live Chromium turns covering 20 distinct prompts on OpenCode Go / DeepSeek V4.1 Flash. Used the existing production bundle, disposable SQLite settings and the browser driver in `scripts/benchmarks/live_model_eval.py`. Local turn measurements include prompts, answers, per-call input counts, provider timings and failures. Start a fresh chat for each prompt except the deepest-event and repeat-for-Lugano follow-ups. Use the same provider and a frame-producing browser. Live data, provider availability and model choices vary.

| Matched runs | Seconds | Iterations | Model calls | Tool calls | Input tokens | Output tokens |
|---|---:|---:|---:|---:|---:|---:|
| PM2.5, PV yield, Italian quakes and deepest follow-up, baseline rows 0, 8, 1, 2 | 87.95 | 17 | 25 | 21 | 179,693 | 4,329 |
| Same requests, last replays 38, 37, 39, 40 | 71.65 | 15 | 22 | 20 | 146,291 | 3,712 |
| Lausanne buffer, first probe 33 | 47.94 | 11 | 13 | 8 | 117,193 | 1,953 |
| Lausanne buffer, final replay 42 | 15.75 | 3 | 5 | 3 | 26,422 | 660 |

Seconds measure persisted creation through completion, including render acknowledgement. Model calls and tokens use context-usage events across render resumes. The four matched turns improved overall but air quality alone rose from 23.08 to 24.24 seconds with an annotation retry. The wider 11-turn comparison rose from 185.17 to 200.13 seconds including a GDACS timeout. It uses rows 0–3, 6–9, 12, 15–16 against 17–20, 22–28. No claim of uniform speedup. The multi-provider turn grew from 3,478 to 18,116 input tokens per call. No iteration limits or benchmark tolerances changed.

- The native route, typed tool execution, evidence store, progress guard and browser handshake remain in place. The model now sees shorter map instructions, sortable fields for flat records and timed current observations. The deepest-event follow-up reused evidence, improved from two inspections to one and returned 236.5 km without another fetch. One final Italian extent mislabeled latitude as east. “This week” used a rolling week.
- Open-Meteo default PM2.5 started at midnight and explicit current synthesis could select the next forecast hour. Corrected both paths. Lugano and Milan agreed at 09:00 CET with 1.7 and 11.0 µg/m³. Vienna and Prague also rendered. Swiss weather covered three cities. Current fallback text now excludes bounding-box and preview metadata.
- PVGIS now uses the reported annual total and exposes the actual flat tilt and 14% loss assumptions. Matching point metadata satisfies a resolved site within bounds. Milan and Turin returned 1,123.92 and 1,097.92 kWh/kWp/year without the false spatial warning. Missing PV output and unavailable RainViewer frames now follow provider error handling. A combined SRTM, weather and PV comparison lacked grid data, and terrain estimates were not independently confirmed.
- A Lausanne buffer first covered the viewport and reported 520.289 km². After the fix, a locally attributed 5 km circle measures 78.508 km² and 31.413 km around the resolved point. Shapely verified the corrected 129-coordinate polygon and longitude-first centroid near 6.6327, 46.5218. Boundary buffers require polygon evidence.
- Empty searches now avoid unrelated substitutes and duplicate calls per place. Swiss hazards returned 22 EMSC events despite GDACS timing out. The first run had an empty alert result and two EMSC calls. Alert absence cannot establish flood risk. The explicit USGS-only M9+ replay returned zero with no EMSC call. Global top-three retrieval ran against USGS. The Italian map showed 69 events.
- Three Ticino markers, a 21.6 km distance, Springfield clarification, invalid coordinates and refusal to predict earthquakes behaved appropriately. Overpass blocked hospitals and rail. The hospital follow-up kept 15 km but repeated a limitation warning. EV charging lacked credentials or snapshot. Of 43 presentations, 19 reached ready, 18 needed no map and six reported failure, including two unsupported predictions. Five of 49 provider executions failed, including two timeouts. Render readiness alone missed the original geometry error.
- Final backend suite passed 1,861 tests with three warnings. Changed backend source passed Ruff and strict Pyright. Client tests passed 359 specs. Controlled Chromium passed 14 checks plus a repeated ready case, including map faults, viewport and visual baselines. Marker visibility, opacity and popup content were exercised. Chrome 159 differed cosmetically from both visual baselines matched by Headless Shell 1234. Live lines, every legend and scale, alternate models and the full catalog remain unverified. This evaluation does not clear the previous release gate.

**Remaining-limits follow-up (2026-12-12, `d25c2a1f`–`7d8eb903`).** Each limitation above had an in-app cause, now fixed:
- Overpass fails over from `overpass-api.de` to the kumi.systems and private.coffee mirrors (`fallback_urls`) within the provider timeout, and raises only after every instance fails. A rejected query is not retried on a mirror.
- EV-charging requests now shortlist the keyless Overpass `charging_station` category when Open Charge Map has no key.
- A model-written "Not completed:" paragraph is replaced by the verified note instead of being repeated.
- Provider failures name the source ("The Overpass POI Amenities source is temporarily unavailable after 3 attempts") without the internal `failure class` suffix.
- Marker labels and count claims no longer treat the digits in "PM2.5"/"NO2" or clock times as values or counts. "A graduated PM2.5 layer" had replaced a correct answer with the template summary.
- Result feature-bbox bounds count as known latitudes and longitudes, and a range such as "37.25–46.94°E" applies its hemisphere to both values. The check rejects latitudes labelled east.
- A ranking of the named places themselves ("Compare Milan and Turin…") is complete once every place has its own single value. It no longer ends with "no result locations were derived". The same source may now run once per place.
- Capability failures reported as internal errors now log their cause.

Results:
- **Tests:** 1,866 backend tests pass; the two known environment failures remain (cache root, launcher). Ruff and strict Pyright are clean. `app/shared/openapi.json` was regenerated for `fallback_urls`.
- **Live DeepSeek V4.1 Flash, headless Chromium**: input tokens on the matched turns are unchanged or lower. PM2.5 used 52,455 → 51,848 tokens and Rome solar 88,931 → 58,596. EV now spends more (23,869 → 44,825) because it actually queries Overpass. Wall time varied with provider latency: PM2.5 24.2 → 30.4 s, Italy quakes 18.0 → 24.3 s, buffer 15.8 → 16.4 s, Bellinzona hospitals 50.1 → 38.7 s. The PM2.5 answer keeps its measurement times, with no annotation retry.
- **Overpass:** `overpass-api.de` hung, and both mirrors answered HTTP 200 with an HTML `runtime error … osm3s_osm_base` page. Hospitals, rail and EV therefore still failed, now with one clean limitation note each.
- **Keyless catalog validator:** 19 passed, 2 failed (Overpass on all instances, GDACS timeout) and 14 skipped.
- **Ollama `qwen3.5:2b`:** PM2.5 failed after repeated invalid tool calls. "This week" became a 24-hour window. The Lausanne request buffered the Vaud ADM1 polygon (5,492 km²) and was accepted as "around the centre".

Follow-up `a7713781`: `transform_evidence` refuses to buffer a polygon that contains a resolved place and is more than four times its extent, such as Vaud for Lausanne. It asks for `location_ref` instead; the place's own boundary and areas elsewhere are still buffered. Live replay: DeepSeek still drew the 78.5 km² point buffer (14 s, 3 tools). Two `qwen3.5:2b` runs took other wrong paths (a US-only census source, then no matching capability) and ended without claiming a buffer, so the new refusal was covered by its unit test rather than live.

Open:
- The fallback evidence summary prints `pm2_5` as "pm2 5".
- Small local models remain unreliable.
- GDACS and Overpass availability, and the Open Charge Map key, are external.

**Pre-release audit (2026-12-07, baseline `develop@84523a3b`) — NO-GO.**
The audit reproduced a false claim that a coordinate marker had rendered and a calendar range misread as coordinates. The marker replay now renders one correctly positioned point and the date replay reaches location resolution. Additional fixes redact rejected HTTP inputs, prevalidate credential updates, make Census truncation visible, reuse fresh Nominatim responses, restore strict Pyright, and update vulnerable dependencies. Provider smoke passed 19 of 35 cases, failed 2 and skipped 14. Hosted CI failed on the baseline, and two browser visual comparisons on the audit host still differ from the committed baselines. Live release gates and evidence are recorded in the [validation gate ledger](validation/gate_status.md#2026-12-07-pre-release-audit-develop84523a3b).

**Agentic workflow review (2026-12-06, `develop`):** Known models budget context on their real window instead of a 64k application ceiling (30,720 usable input tokens for every model), and the context assembler and provider boundary now agree. The terminal synthesis call now actually receives the completion summary; answers cut off at the output limit are rewritten or disclosed; deadline, timeout and context-limit stops keep retrieved findings; every budget stop records its termination reason. An empty result for a place tries one same-kind substitute source (USGS empty → EMSC), and fallback results carry the fallback's attribution. Geometry: `area`/`buffer` can be scoped to one input (`ref`), `buffer` can buffer a resolved place (`location_ref`), and routes carry ordered `geometry_operations` checked against the evidence lineage. Tool contracts: sort is largest-first in both evidence tools; correction payloads send the untruncated schema and name allowed fields; `inspect_evidence` pages are capped at the 20 records an observation carries; `apply_map_plan` no longer takes the server-owned collection revision; `spatial_filter.center` is a `{lon, lat}` point; `grid_aggregate` needs `value_field` for non-count ordering; `attribute_filter` gains `gt`/`lt`. Live validation (DeepSeek V4.1 flash; Ollama `qwen3.5:2b` not installed; Overpass down) fixed six further defects: the answer check counted a map cluster as one feature and rejected figures from provider notes; `spatial_analysis` routes shortlisted no data source; a ranking over a capped USGS query used the newest 2000 events (now `orderby=magnitude` via the manifest's `rank_orderings`); ignored filters were silent (sources now report `applied_filters`, and results name the rest); earthquake records lacked `depth_km`; geoBoundaries' snapshot host was refused; buffers of points kept `clustered-points` and drew nothing; map recovery on geometry routes re-added raw inputs. "Italian regions clipped to 25 km quake buffers" now completes live with a rendered map, and "strongest quake this week" names the true maximum. Follow-ups the same day: a city target queries a source that declares no `point` scope (USGS, EMSC, GDACS, FIRMS) as its area, while point sources such as Open-Meteo keep the point; a route filter the source reports as not applied keeps `requested_transform_applied` pending, and `transform_evidence` stays exposed until it is applied. Open: "this week" is not turned into a time window when the route has no temporal scope (the EMSC substitute then defaults to 24 h while the answer says 7 days); "which of those was the deepest?" (fixed: `df312fdf`, `ea3518f0` and `e15d5b45` make a ranking of shown results an evidence inspection; `954abd2a` refuses `inspect_evidence` sorts on absent fields, which had named the newest quake as the deepest; `8e29a265` and `bfe27676` store the window a completed data task queried, through the checkpoint, instead of an unbounded "this month"; 7 of 7 live attempts pass after the last two rounds); "this month" is read as either the last 30 days or the calendar month depending on the model; the router can invent a `top_k` cap; a final answer classified as protocol markup falls back to the templated summary. Unit suite: 1837 passed; two environment-specific failures (cache root, launcher) are unchanged; 359 client specs pass.

**Browser audit remediation (2026-11-12, `validation`):** Search preserves the prompt and links to setup when the agent model or cloud credential is missing. Configuration failures show actionable feedback in chat. The desktop viewport gate clears when the browser widens, and inactive map controls explain their prerequisites. Geodata leaves unresolved URL templates unlinked. Runtime history validation is inline, and Ollama refresh reports degraded and unavailable discovery. The production build, 357 Angular tests, 23 mocked Playwright checks including both refreshed visual baselines, and 33 backend run-lifecycle tests passed. A browser retest used disposable SQLite data. A successful live location-to-map run and provider-backed cancellation remain unverified in this environment.

**Agentic-loop audit remediation, first semantic correctness changes (2026-11-12, `validation`):** cross-turn evidence compatibility now requires identical goal filters. Geometry routes can name their final operation, which becomes a completion obligation verified against the operations recorded by `transform_evidence`. Map candidates must include the visible derived result when the transform produced features. The focused agent, geometry, render-completion and prompt suites passed all 764 tests. Ruff and Pyright passed for the changed backend source. Direct buffers around resolved places, compound operation sequence validation, provider fallback and live browser validation remain open.

**Analysis-first expansion, steps 0–4 (2026-11-11; live agent and browser runs pass for GDACS, geoBoundaries + spatial_join, and JRC):** capability contracts declare `result_kind` and `numeric_query` (`numeric`, `legend_sampled`, `render_only`). When values are needed, discovery ranks imagery-only sources below numeric ones. `transform_evidence` gains bounded `area`, `buffer`, `spatial_join` and `overlay` operations (`services/geospatial/geometry_ops.py`); derived evidence records `geometry_ops` and `footprint_basis`, and overlays refuse point footprints. A GDACS disaster-event adapter (`gdacs_disaster_events`, disabled by default, health `partial`) normalizes reported event points with alert level and severity. Its live retrieval and licence were confirmed later the same day (see the validation-debt row). Step 3 (geoBoundaries admin polygons, `geoboundaries_admin`) followed, with live retrieval validated. Step 4 added the JRC Global Surface Water overlays; GEBCO is blocked by its WMS (see the validation-debt row). The keyless live validator (2026-11-11) passes `gdacs`, `geoboundaries` and `jrc`; its two failures were upstream timeouts in GBIF and Overpass. Real-app validation the same day fixed three defects it exposed: an extra unresolvable place lookup ended runs whose route targets had resolved; value-encoded polygons were drawn as vertex circles (and a fill layer received circle-opacity); and a static period product (JRC change) failed the temporal gate. Render checks in a hidden in-app browser pane or a headless page that produces no frames report 0 drawn features; validate renders in a visible or frame-producing browser. Live `area`, `buffer` and `overlay` runs (2026-11-11, headless Chromium, DeepSeek) now pass with `presentation_status` ready: geoBoundaries ADM2 area (Sicilia 25,727 km², known about 25,800); EMSC earthquakes buffered 20 km (69 polygons drawn); geoBoundaries regions clipped to 25 km earthquake buffers (7 parts, areas below the full regions). They exposed four defects, now fixed: the route had no way to ask for a derived geometry, so runs ended once provider data arrived and `transform_evidence` was not offered (new `derived_geometry` route flag exposes the tool and requires it); a model-invented route operation such as `buffer_and_clip` filtered discovery to nothing (it is now normalized like analysis routes); a buffered record typed Feature kept its fields at top level, so value encoding failed and the client received no properties; and a flat choropleth domain (all-zero counts) was painted red (now the low colour, with a one-entry legend). Known limits: a buffer is applied to each retrieved record, not to a resolved place, so "a buffer around Rome" needs the model to buffer evidence; wording such as "clip" is still model-dependent, and one empty USGS result ended a run without trying EMSC. Resume next with the remaining plan phases (GHSL, HydroSHEDS, EFFIS, STAC, routing).

**1.0.0 release check (2026-11-10, live on the configured agent model):** the app starts from the dev servers and runs real requests in headless Chromium. Verified: a two-overlay Italy map (MODIS Terra LST plus ESA WorldCover; the first render hit a provider HTTP 502 and the retry loaded both layers); a ranked European rainfall answer with source, window and coverage caveats; an ambiguous "infrastructure in Rome" request answered with clickable clarification options, and the EV-charging choice ending honestly with no map because Open Charge Map needs a key. This closes the clarification-popover live gap; the popover's unit and browser checks (2026-11-10) otherwise stand. Release gates: Ruff clean; strict Pyright 0 errors (after typing fixes in `prompts/agent.py`, `agent_loop.py` and `map_plan_service.py`); backend 1682 passed with 2 environment failures (`test_all_tooling_resolves_disposable_state_under_canonical_cache_root`, `test_batch_entrypoint_reports_missing_powershell_without_cmd_parse_error`); frontend 342 passed with 1 failure (geospatial browser smoke layer reorder); Angular production build clean. Validation run folders were consolidated into this ledger and removed from the repository; screenshots are in `assets/figures/`.

**Evidence reuse across turns (2026-11-09, live on deepseek-v4.1-flash):** a follow-up map built from evidence retrieved earlier in the conversation is no longer refused by the render check. Evidence for another place, with no known place, or judged invalid still fails. In one of three live replays the model reused earlier evidence and the render reached `ready`; in the other two it fetched again. Unit tests show only the 4 known environment failures, Ruff is clean, and the trajectory baseline is unchanged. See report.

**Harness refinement (2026-11-09, live replay on two models):** on the final code DeepSeek passes the map turns including a rendered three-layer request. Beam Free passes Turin, fire and listing, and fails "select 3" when it picks a point layer with nothing in view; its full 12-turn replay last ran before the final two fixes, with labels and Milano still unresolved. The intermittent MapLibre `destroy`/`getLayer` page errors came from double removal of a committed candidate and are fixed with a spec. The earlier partial status follows for detail.

**Harness refinement (2026-11-09, unit-verified, live replay partial):** report. Omitted disclosures no longer discard answers unless data is undelivered; unsupported map-state operations are answered in text; discovery routes with a map can execute; blank active-fire tiles pass and other blank rasters stop after one attempt; `target_area_km2` carries a requested view size; single-frame rasters warn when a period was requested. Live on DeepSeek: Milano, July rain and canvas explanation pass. The labels, fire and three-layer turns are unproven, and Beam Free has not run, because renders failed or timed out with the browser pane hidden (including a MapLibre `getLayer` error still to check).

**E2E remediation validation (2026-11-08, live on deepseek-v4.1-flash):** text-only coordinate lookups, a clarified Springfield then Rome marking, run cancellation (toolbar "Cancelled", transcript notice restored after reload), an image attachment and long-chip/wide-table layouts all pass; a false "Not delivered" line on Lisbon coordinates was fixed in `_reconcile_declared_obligations`. The Ollama check-connection message now shows the backend sentence once, and the "Local server" row shows "Connection failed" after a failed check. Unit results: frontend 323 of 323, tsc and build clean, backend 1646 passed with 4 environment failures in untouched files. Open: native file picker and the missing transcript thumbnail unverified, the Rome run not traced to the `mark_locations` path, Ollama success/refresh/pull unverified, markers all leaving the view label only the first place, cancelled notices only for the latest 8 runs, a lookup route with empty `target_refs` has no location obligation, narrow-viewport gate clipping at 768/375. See report.

**Architectural audit remediation (2026-11-08, unit-verified, not re-run live):** route targets are classified once as location, layer, capability or evidence, shared by tool exposure and completion; an unverified time-zone-difference sentence is dropped from answers; multi-area location maps frame each area's extent; model calls record `input_sections`, and earlier-turn series and describe results are smaller. A target-less `identification` obligation is now met by evidence (S08-T2 false rejection). Live suite r9 over two sessions (report): 15 of 16 scenarios pass, obligations 66 of 67, 0 firm false successes in 31 judged turns, S09-T2 52.7k tokens (was 66.7k); France and Italy are framed fully. Fail: S12-T4 (`transform_evidence` loses a nested projected field, so a correct answer ends with a false "Not completed"; 97.5k tokens; `field_projection` now accepts the summary path, unit-tested, and two full S12 re-runs then passed, T4 at 57.0k and 37.0k, though neither sent a projection; stitched across sessions that is 16/16 scenarios and 67/67 obligations, not one clean run). Open: one uninterrupted 16-scenario run, repeats of intermittent cases, server-forced 1013, the cost of a never-acknowledged render. See notes.

**Post-R12 audit remediation (2026-11-07, unit-verified, not yet re-run live):** countries are framed on their main landmasses (Portugal without the Azores; data bbox unchanged); a held-back text answer is reused once derivation closes the contract (S12-T4 expected −1 call, about −13k tokens), with at most one targeted correction when the held evidence suffices; model calls carry `call_phase` token accounting; the S16-T2 map-state answer names the framed place, and the post-render layer-edit false rejection is fixed; the durable ledger records `blocked` (with reason) and `superseded` work and projects earlier unfinished tasks before routing. Follow-up: model retries honour the provider's Retry-After (capped at 20 s and by the run budget); the client's ack-timeout and invalid-message closes used browser-forbidden codes 1013/1002 and threw instead of reconnecting (now 4013/4002); there is a cap trajectory test. Live: injected model 429s recover, and a mid-run socket close reconnects and replays every user-visible event with no gap. Partial live suite r8 (report): 7 judged turns pass (S02–S07, S12-T2), 0 false successes in 18 runs; 7 turns blocked by real provider 429s and 3 by a backgrounded browser pane. Rate-limited model calls now back off over up to 6 attempts (2–16 s waits, about 46 s, within the run budget); 4 consecutive injected 429s recover live. Open: complete suite re-run with the browser pane visible, server-forced 1013, the cost of a render that never acknowledges, S09-T2 context size. See notes.

**S12-T4 follow-up comparison (2026-11-06, unit-verified, not yet re-run live):** root cause taken from the recorded run `run_89f61a56` in `data/database.db`. The model's answer was thrown away by a false claim check (`claims 'one point per city' but only 0 verified`: the regex counted "per city" and a text turn on a basemap-only map was given `feature_count=0`), and the fallback then printed the alphabetically first fields. Fixed: a rate per place is not a count, an earlier map's emptiness is unknown on a text turn, transforms over several refs tag records with `source_place` and keep shared units, a comparison's figures and `cite_groups` come per source from those records (so they also work with no execution in the run), `temperature_2m` now names "current temperature", and `transform_evidence` accepts the nested path summaries show (`observations.temperature_2m`).

The [2026-11-03 Wave 3 live validation](validation/live_eval_20261103_wave3.md) re-ran every Wave 2 non-PASS turn plus the Wave 3 framing, forecast-window, H-03 and discovery checks on the live UI against `develop@d4f4c1e2`, and the graded runner (38 scenarios per model).
- **Counts:** DeepSeek 11 PASS / 3 PARTIAL / 5 FAIL / 2 BLOCKED of 21 turns; Beam Free 9 / 6 / 9 / 1 of 25. Turn sets differ from Wave 2, so the counts are indicative. Runner: DeepSeek 27 of 38 scenarios pass (Wave 2: 25), Beam 23 of 38 (22), no false-success flag; DeepSeek has no regression, Beam has three (unexposed-tool calls counted as invalid calls).
- **Wave 3 effect:** route revision no longer crashes (9 of 9 revised); the forecast window is calendar-day aligned per target; H-03 ends honestly (`unsupported_request`, no loop) on both models; Madrid maximum temperature, B2, R2 tomorrow and Beam C1 now PASS.
- **False successes:** 2 (DeepSeek Brandenburg Gate completion with the Berlin map, stored-completion only; Beam recap claiming an unapplied magnitude filter). The zero target is missed.
- **Phase 2 (2026-11-04, uncommitted):** multi-place location-only maps frame the union of all places, dated GIBS rasters carry verified temporal coverage, and an unpublished GIBS date ends honestly with the latest available date. See P2 report.
- **Phase 3 (2026-11-04, uncommitted):** requested weather variables reach the provider and ranking on a missing field fails explicitly; country rankings exclude neighbouring-country points; imagery never satisfies a requested maximum/minimum; air-quality discovery, the Saint-Etienne ambiguity, discovery-question fallbacks and two-place answers fixed. See P3 report.
- **Phase 4 (2026-11-04, uncommitted):** a route revision can no longer drop `required_data_retrieved`; model-provider transport outages are named as such; Nominatim retries fast transient failures and Open-Meteo grid batches retry once on 5xx with the cause disclosed on a partial grid; a dated raster with no imagery stops in one step with the latest date; a raster `fit_evidence` falls back to the target location; the live grader counts a disclosed `partial` result as executed. See P4 report.
- **Still open:** Beam unexposed-tool calls and invented evidence refs, generic "Results gathered so far" answers, Beam B4 render failure, ourairports and Overpass availability.

The [2026-11-03 Wave 2 live validation](validation/live_eval_20261103_wave2.md) ran the Wave 1 non-PASS turns and the Wave 2 scenarios on the live UI against `develop@740792f4`, plus the graded runner (38 scenarios per model).
- **Counts:** DeepSeek 7 PASS / 6 PARTIAL / 3 FAIL / 2 BLOCKED of 18 turns; Beam Free 8 / 5 / 11 / 0 of 24. Re-run sets differ from Wave 1, so the counts are indicative only. Runner: DeepSeek 25 of 38 scenarios pass, Beam 22 of 38, no false-success flag.
- **Wave 2 effect:** false successes 0 (Beam's magnitude filter now fails honestly); worldwide earthquake maps reach ack `ready` on both models; "Show the Colosseum" after Paris resolves to Rome and incorrect geographic reuse is 0; per-target route windows are correct, but the forecast tool only returns a rolling 24 h window.
- **New open issue:** every run that recorded a route revision (13 of 13) failed, 12 with `provider_api`, because the revision routing call raises (suspect `_revise_route` in `agent_loop.py`). Beam is hit on its filter, discovery and airport requests.
- **Still open:** marker framing and "map shows both" claims, Beam model behaviour, "no capability" wording gaps, ourairports and Overpass availability.

The [2026-11-03 Wave 1 live validation](validation/live_eval_20261103_wave1.md) ran the 2026-11-02 replay set and four Wave 1 regressions on the live UI against `develop@6880a510`.
- **Counts:** DeepSeek 18 PASS / 4 PARTIAL / 4 FAIL / 2 BLOCKED of 28 turns; Beam Free 4 / 5 / 10 / 1 of 20. The turn sets differ from the 2026-11-02 baseline, so the counts are indicative only.
- **Wave 1 effect:** the H1 replay passes on both models with no unrendered-marker claim, and large-area raster acks are `ready` only after the source loads.
- **False successes:** 2, both Beam (a magnitude filter follow-up routed as a restyle, completed despite a failed transform, then summarized as applied). The zero target is missed.
- **New or confirmed open issues:** worldwide earthquake maps never render because the server rejects `map.render_ack` (`render_timeout`, both models); the two-city forecast never reaches a map; multi-point framing puts markers at viewport edges; Beam model-call exhaustion and invalid tool calls; routing gaps for forecast maximum-temperature and "NASA GIBS" wording.
- **Not verified live:** the failing-tile raster branch.

The 2026-11-02 agentic reliability slice improves the native loop's decisions and recovery without new orchestration layers. Each change below has a regression test that fails on `HEAD`.
- **Stuck detection:** a progress ledger over places, evidence, capabilities, obligations and map state. A step that adds nothing new is unproductive; three trigger a corrective notice and five end the run with gathered evidence (`max_unproductive_steps`).
- **Recovery:** correction and failure counters run per model step, not per parallel call. Unambiguous model mistakes (nested `location_ref`, server-owned time or bbox fields, `view=records`) are normalized. One identical retry is allowed after `render_timeout`. When only the map is missing, the server maps the run's evidence once.
- **Honest outcomes:** `insufficient_evidence` with an answer is stored as a partial answer with unmet obligations in plain language (F9). Fallbacks name the actual findings (F10/F17). Empty discovery explains which constraint or credential excluded sources.
- **Task contract:** derived and inspected evidence inherits parent capability and scope, so follow-ups complete from earlier turns. Evidence from another place never counts. Comparison maps need a layer per target, with a viewport covering all of them. Measurement obligations always expose `measure_geospatial`.
- **AG-10:** confirmed as a routing-normalizer defect ("airports", "schools" rewritten to location-only maps) and fixed with one catalog-entity predicate shared by routing and goal compile. A mid-run route revision was not needed and is deferred.
- **Time and space:** routing receives the current UTC time, forecasts bind forward windows (including Open-Meteo grids), country grids are masked, every catalog country resolves, and unscoped countries are queried as areas.
- **Render (F8):** the frontend acknowledges a verified candidate when MapLibre `idle` never fires, and reports real per-check state on timeout.
- **Results:** 1,330 backend tests, Pyright, Ruff, 309 Karma specs and the build pass. Live: DeepSeek 20 / 3 / 3 / 1 of 27; Beam 7 / 7 / 5 / 0 of 19 re-run turns. Runs stored `failed` fell from 37 % to 11 % (DeepSeek) and from 59 % to 11 % (Beam).
- **Open:** narration not checked against render state (DeepSeek H1 first attempt), multi-point viewport padding, the cloud-cover capability gap, Beam invented tool names, Overpass capacity, and the unscoped-country fix not re-run live.

The 2026-11-01 E2E model validation ran 23 real-UI scenarios on OpenCode Go `deepseek-v4.1-flash` (13 pass / 4 partial / 6 fail) and `beam-free` (12 / 1 / 10), analysed 156 historical runs, and recorded 19 findings (F1–F19). Fixes 1–5 of its remediation plan are applied:
- **F2:** DeepSeek tool-call markup in final text is now detected in its real `<｜DSML｜` single-bar form (the old check only matched doubled bars), so it is no longer shown as the answer.
- **F1:** Nominatim ranking adds provider importance, so "Turin" and "Madrid" pick Italy and Spain without a needless clarification instead of same-name hamlets in Iowa.
- **F3:** `location_ref_matches` accepts a differently qualified reference ("Springfield, Illinois" vs "springfield, illinois, united states") when the leading place name matches. Before, the map tool was never exposed after such a resolution. A parent such as "Illinois" or "France" still does not match.
- **F4:** a viewport change on the active map that names a new place ("zoom to Potsdam") now exposes the resolver. Fitting the map to a named but unresolved place returns a resolve-first correction instead of the user-facing "A validated location is required".
- **F5:** viewport-scoped discovery lowers `viewport` to `bbox`, so "earthquakes in the visible area" finds the earthquake layers.

A real-UI re-run confirmed F1–F4 on both models and F5 on DeepSeek. Beam Free S08 still failed, which exposed four more gaps, now fixed:
- **G1:** an untyped place query that finds no city match now retries as a region, then a landmark, so "Italy" or "United Kingdom" without `expected_location_type` resolves. Genuine ambiguities still ask.
- **G2:** `tool_not_exposed` and `unknown_tool` errors list the tools available now, so a model that calls a finished or invented tool can recover.
- **G3:** a simple-profile run that hits a correctable tool error (malformed, schema or semantic validation, unknown or unexposed tool) moves up to the configured complex budget instead of stopping at the 4-call simple cap.
- **G4:** a layer edit with no map ("Hide the earthquake layer") is no longer searched as a place; it gets "There is no map yet, so there is no layer to change".

A second real-UI re-run confirmed G1, G2 and G4 on both models, and G3 lifting simple runs to 10 model calls. Beam Free S08 now passes intermittently (1 of 2 attempts). Two follow-ups from it are fixed:
- **G5:** `unknown_layer` errors name the layers on the map. Beam Free had guessed an `instance_id` and repeated it.
- **G6:** a call to a tool hidden because it already succeeded says so. Beam Free re-called a finished execute instead of `apply_map_plan`.

G5 and G6 are covered by unit tests only. Beam Free render verdicts for S21, S07 turn 2 and S08 turn 3 are unverified because the window was hidden during the run (rendering throttled, as in H1). One DeepSeek S08 turn-3 run reported `render_validation_failed` with a ~12 km viewport while the screen showed Italy (1 in 4, open, part of F8).

Results: 1,296 backend unit tests, Ruff and strict Pyright pass. Open: F6–F19 in the report, including the 30 s render watchdog `render_timeout` (hidden page and one visible raster run), multi-target abort, previous-place parent contamination, honest answers stored as `failed`, Beam Free empty finalizations and the Overpass timeout.

The 2026-10-31 second agent-loop remediation wave adds a performance gate and applies AG-05, AG-04, AG-08, AG-13 and the remaining AG-03 and AG-09 items.
- **AG-11:** `app/tests/agent_benchmark/trajectories.py` replays six scripted trajectories through the real loop. `test_trajectory_gate.py` fails if a termination reason changes, model calls rise, or estimated input tokens grow more than 5% over `trajectory_baseline.v1.json`. `scripts/benchmarks/agent_loop_trajectories.py` reports per-call numbers and refreshes the baseline.
- **Comparison fix:** the harness found that `uncovered_route_targets` matched executed `location_ref` values against stored keys case-sensitively, so "Paris and Berlin" comparisons ran into `no_progress`. Keys are now normalized: the scripted comparison drops from 6 to 4 model calls and completes.
- **AG-05:** each tool observation is model-visible once. Results still in the protocol window are left out of the canonical context, and a hydrated run's working-state message no longer repeats tool or render observations. Estimated input tokens fall 7–13% on multi-step scenarios, with identical calls and outcomes.
- **AG-04:** `CapabilityRouter.fast_route` skips the routing model call for a single place or coordinate display. Anything compound, relational, referential, data-bearing, naming catalog vocabulary or carrying an image still goes to the model. Simple display scenarios fall from 2 to 1 model call (about 43% fewer input tokens). Ambiguous places still clarify. `route_source` is recorded in the run state and execution trace.
- **AG-08:** conversation locks are reference-counted and dropped when idle. `GeospatialCache` (2,048 entries) and the Open-Meteo cache (512 entries) are bounded and sweep expired entries on write.
- **AG-13:** the generic provider limiter reserves slots atomically. Both limiters release a cancelled caller's slot.
- **AG-03:** Open-Meteo uses the shared pooled `httpx.AsyncClient`, so in-flight requests are cancelled with their task.
- **AG-09:** the remaining silent catch sites in the orchestrator, capability execution and map-plan service now log through `log_unexpected_failure`.
- **AG-12, measured:** one synchronous evidence write takes 188 ms at 1 MiB, 742 ms at 4 MiB and 2.2 s at 15.5 MiB, inside async capability execution. Offloading is justified but not yet implemented.
- **AG-10:** reproduced and fixed on 2026-11-02 (see the reliability slice above).
- **Live smoke (opencode-go `beam-free`):** fast routing held, with Colosseum using 2 model calls (was 3), Springfield clarifying, and Paris/Berlin completing. It also exposed a resolver default: when a model omits `expected_location_type`, the handler assumed `city`, so "Colosseum" mapped to Queensland. Untyped names now also try `landmark` and use it when it is a different and clearly more confident place. Rome and the Springfield clarification are unchanged.

Results: 1,277 backend unit tests, Ruff and strict Pyright pass; OpenAPI is unchanged. Not revalidated: a full app smoke after the resolver fix, which was checked at the handler level against the live geocoder, live 429s and the 1013 reconnection journey.

The 2026-10-31 agent-loop re-audit remediation applies AG-06, AG-07, AG-09 and AG-03. **AG-06:** Open-Meteo grid samples now stay aligned with their requested points. A batch that returns the wrong number of locations is reported missing, so samples never shift onto other points. Every coarse and refined point counts as either valid or missing. Any missing point, including a failed or short refinement, makes the result `partial`. Malformed timestamps invalidate only their own sample. A grid with no usable sample fails as provider-unavailable instead of `valid_empty`. **AG-07:** an overflowing run-event subscriber always receives the eviction sentinel. Its queue holds only wake-ups for durable-log reads, so it is emptied first. The socket then closes with 1013 and the client resumes from its last sequence. **AG-09:** agent loop, finalization, raw model-call faults, tool execution, result normalization, context-event persistence and orchestrator failures log stage, run/tool/call context, exception type and a secret-redacted traceback. Public errors are unchanged. **AG-03:** grid batches run with a bound of 3, and each still reserves an atomic per-key rate slot. HTTP 429 maps to `ProviderRateLimitError` with `Retry-After` and cancels pending batches. A connection-reusing HTTP client was not added because no measurement justifies it. The six earlier strict-Pyright errors are fixed: two were a possibly unbound `result` in route correction, three were untyped keyword iteration in `basemap_intent`, and one was an `object` passed to `int()` in the access-log filter. Strict Pyright, Ruff and the full backend unit suite pass. No live Open-Meteo, model or browser run was repeated.

A post-remediation review follow-up closes five gaps in the AG-03, AG-06 and AG-09 work above.
- **AG-03, rate limits:** a refinement-stage HTTP 429 now propagates as `ProviderRateLimitError`, carrying `retry_after_seconds`, instead of becoming missing samples. `Retry-After` accepts both delta-seconds and HTTP dates through the shared `parse_retry_after`.
- **AG-03, cancellation:** cancellation is bounded best-effort. The per-key rate wait now runs on the event loop, so a cancelled batch never sends its request. Batch tasks are awaited after cancellation. A request already inside `urlopen` still runs to completion in its worker thread: at most `grid_batch_concurrency` (3) requests, each bounded by `timeout_s`.
- **AG-06:** non-list measurement series, and timestamps that mix timezone-aware and naive values, now count as missing samples instead of raising.
- **AG-09:** `log_unexpected_failure` redacts, single-lines and truncates context values. Unexpected agent-loop exceptions now report the new `internal_error` failure category instead of `provider_error`. The Angular parser also accepts `render_recovery_exhausted`; the server already emitted it, but the client rejected it as a contract error.

Results: 1,242 backend unit tests, Ruff, strict Pyright, 305 Angular specs and the production build pass. Not revalidated: live 429s, the browser recovery journey for close code 1013, and end-to-end latency. AG-04, AG-05, AG-08, AG-10, AG-11 and AG-12 remain open.

The 2026-10-31 agent-loop optimization slice adds a reproducible database benchmark (`scripts/benchmarks/agent_loop_db.py`) and applies plan items AG-01 and AG-02. Run-state, trace and checkpoint checks now read one control row instead of a full snapshot plus a 256-event task-state scan: 3.7 → 0.3 ms per check. Each turn reads history once as a text-only projection with a count-derived turn index: at 10,000 messages that is 4.6 s → 85 ms and about 389 → 7.5 MiB peak allocation. 1,229 backend tests pass and Ruff is clean. Strict Pyright reports 6 errors, all in files this slice does not touch. The measurements are synthetic SQLite only; no live model, provider or browser run was repeated.

The 2026-10-31 intent and basemap/viewport battery drives `opencode-go / beam-free` live through chat, clarification and map cases. It fixes reasoning-only empty replies (one resample, reserved answer call), routes missing `location_mode`/`task_mode`, a basemap inventory that paged the whole catalog, model questions treated as stalls, and the no-map basemap clarification loop. It also adds server-computed `zoom_in`/`zoom_out`/`pan` viewport actions with a centre anchor, plus unsupported-style disclosure. 1,227 backend tests pass; Ruff and strict Pyright are clean on the changed files. Other model lanes were not re-run.

The October 23–24 agentic-loop audit continues Opus's F1–F14 work on `loop-dev`. It adds deterministic measurement and keyless Wikidata facts, per-target completion, bounded terminal synthesis, client viewport awareness, render watchdogs, and map-state corrections found in real browser journeys. Follow-up fixes preserve target bindings through checkpoint compaction, admit located cross-source result layers, apply canonical opacity, distinguish today from a rolling day, and keep map mutations renderable. Local gates pass: 1,184 backend tests, strict Pyright, Ruff, 304 Karma tests, production build, and strict production manifest audit. Exact `opencode-go / deepseek-v4.1-flash` browser/provider evidence is recorded per scenario; overall status stays **PARTIAL**, with other model lanes, full vision/render-fault matrices and hosted CI unverified. Panned-view earthquake retrieval remains **PARTIAL**: the correct viewport and resolver exposure did not lead to execution in the long live chat. Nearest-pharmacy results now fit a distinguishable display extent while provider query minimums remain unchanged. Existing campaign roll-ups are unchanged.

The 2026-10-22 full validation pass on `develop@1a864a99` plus the working tree: Ruff, strict Pyright, 1,164 backend tests, Angular build and 303/303 Karma pass; single-origin serving, the real WebSocket and real-browser journeys pass. Playwright E2E is 59 pass / 2 fail / 26 skip; the two failures and the skips need an agent model that is not configured here (BLOCKED). The pass found and fixed an intermittent blank-map defect (zero-size canvas after a premature resize), a duplicate credential PATCH, and the Ollama URL save on a model-less database; stale E2E tests were updated. Campaign counts are unchanged.

The 2026-10-19 Tier 5 accessibility and performance slice authors the missing `T5-09`/`T5-10` contracts and passes both: axe-core found nine accessibility defects across nine views (headings, nested `main`, unsupported `aria-label`, dangling `aria-describedby`, link underline, transcript focus), all fixed and re-audited to zero violations; API p95 is under 30 ms and initial transfer is 368 kB. Screen-reader and over-map contrast review remain manual gaps. `T5-11`/`T5-13` stay `UNRUN`.

The 2026-10-19 Tier 5 recovery slice passes `T5-04` (rejected-credential model outage and unreachable-provider outage with honest failure, map preserved and recovery), `T5-05` (real kill with runs in flight; startup resume, 409 while resumed, browser reconnect and render; no defect) and `T5-06` (11 repeated location runs, no leaked slots). It fixed validation errors in the then-mounted stream and job adapters; those adapters have since been retired and are not current API contracts. The slice also confirms the F-13 radar live. The campaign roll-up is 55 PASS, 3 PARTIAL, 1 BLOCKED, 9 UNRUN. `T5-09`/`T5-10` (no authored contract), `T5-11`/Tier 4B (no approved lanes) and `T5-13` stay UNRUN.

The 2026-10-19 leftover and Tier 5 slice revalidates and fixes the Census timeout (live Chicago tracts render; the generalized TIGERweb query dropped from 20 s to 3 s), the imagery `temporal_scope_applied` failure (live Rome satellite view renders), F-13 point-scope routing, F-25 and failed-materialization rollback, and fixes an over-long chat message returning 404 instead of 422. It opens Tier 5 under a reconstructed mapping (LOW confidence): `T5-01`, `T5-02`, `T5-03`, `T5-07`, `T5-08` and `T5-12` (hosted CI run 39212579230 on `c0da6dc7`, four of four jobs) pass; the campaign roll-up is 52 PASS, 3 PARTIAL, 1 BLOCKED, 12 UNRUN. Backend unit tests (1,128), Ruff, strict Pyright and the strict manifest audit pass. F-19, Overpass reliability and numeric elevation (licence opt-in) remain open.

The 2026-10-18 credentialed-provider follow-up fixes F-21 (TomTom incident points outside the queried bbox broke spatial completion), F-22 (TomTom flow untyped as raster and invalid proxy path), and F-23 (OpenAQ metadata-only contract and missing station/sensor vocabulary). All three now render in Rome on the exact lane with accepted map.render_ack; every configured credentialed provider passes end-to-end except OpenTripMap, which has no key. T4-07 remains PARTIAL. The full backend unit suite (1,113 tests), Ruff, and strict Pyright pass.

The 2026-10-18 raster follow-up closes T3-15 as PASS: EEA END-2022 renders in Milan with 1,584 non-transparent pixels, attribution, scope and accepted acknowledgement; the complete lifecycle records zero direct EEA browser requests, 41 EEA proxy requests and zero dropped events. Chicago rejection preserves the committed map; EEA-plus-GBIF add/remove passes. The FEMA relay retry follow-up then restores T3-07 and RASTER-LIVE to PASS: relayed tile fetches retry transient official-relay failures, and two live browser runs render FEMA (one clean, one after a single exhausted tile and agent re-plan).

Historical status at the time of the 2026-10-18 F-12/credentials/vision follow-up: Tokyo city resolution, Windy adapter defects, capture traces, and out-of-coverage alternatives were fixed. VISION-INSPECT and T3-18 pass in subsequent follow-ups. Its F-21 through F-23 agent-level failures were fixed by the later credentialed-provider follow-up above; OpenTripMap still lacks a key.

The 2026-10-18 tool-interaction campaign inventories every native tool and catalog capability, runs about 32 exact-lane browser workflows, and fixes 12 reproduced defects. Its T3-18 PASS remains current. The campaign's VISION-INSPECT PARTIAL snapshot was superseded by the later PASS; its T4-07 BLOCKED snapshot was superseded by the later PARTIAL result.

At publication time, the 2026-10-17 follow-up passed T3-16 and T4-04. Census timed out, elevation was disabled, imagery temporal completion failed, EEA returned upstream 404, and VISION-INSPECT was UNRUN then. The later EEA and vision reports supersede those two statuses; Census, elevation, and imagery remain open.

The 2026-10-17 T3-17 follow-up closes the gate as `PASS` on `validation@1b1cf25b655d7c72941d35a4a9ed98b489268ff5`: the exact `opencode-go / deepseek-v4.1-flash` lane rendered Open-Meteo, NASA GIBS MODIS, and GBIF together; keyboard ordering changed the rendered stack; independent opacity changes, both selective-removal directions, and retained order across map updates passed. The isolated lane probe and sanitized render acknowledgements are linked in the report; no credential value was persisted in evidence. GitHub reported no Actions run or combined status for that exact head, which remains separate from the local/browser PASS.

This is the canonical high-level catalog of the current operational state of
AEGIS Geospatial View. The 2026-09-23 T1-03 continuation began from clean
`develop` at `35d04f8399d0166d1a134ad9f45931bc15efda91`, matching
`origin/develop`. The T1-02 test remains scoped to its original
`8375fe071823e7f844f6bb125d86d6ebf36b3110` base plus the working-tree source
hashes recorded in its report; those exact source changes were subsequently
committed at `35d04f8`. The T1-03 report records its own tested source delta.
The T0-01 report remains scoped to `loop-dev` at
`5bb8d416da80e33a7e85b02538f605ee22aee0a5`, an ancestor of `develop`.
Detailed reports explain how a status was established, while this ledger
records the current conclusion.

The 2026-09-24 exact-head validation recheck also began from clean `develop` at
`66008da15ea4ea23a5b1e99090441438bb163fba`, matching `origin/develop`. It
revalidated focused routing and controlled map-render acknowledgement gates;
the exact provider/model browser lane remained unavailable in the isolated
runtime. See the exact-head recheck report.

The 2026-09-25 follow-up used the user-configured exact `opencode-go / deepseek-v4.1-flash` lane in a disposable isolated runtime. `T2-04` passes the complete 50-candidate discovery inventory after the approved temporary six-call budget was restored to four. `T0-04` is now `PASS`: its functional startup safety boundary is complete, and the unavailable historical timing comparator is explicitly non-gating. See the follow-up report and browser evidence.

The 2026-09-26 Tier 3 follow-ups fixed named-landmark location-only recovery,
manual basemap warning cleanup, and temporal completion for current updates
that retain static overlays. They passed the current Colosseum, USGS gauge,
Census hydrography, vector-composition, selective-removal, layer-visibility,
Dark, and OpenTopoMap browser slices. The 2026-09-28 NOAA continuation now
resolves official affected-zone boundaries for null-geometry alerts and passes
the exact-lane browser render/acknowledgement boundary. The fresh exact-lane
raster continuation on `develop@be61298` revalidated attributed FEMA and ESA
retrievals plus their real MapLibre source/layer failures; the matching
acknowledgements failed and no raster pixels were obtained. A follow-up
request-level Playwright capture now shows FEMA requests failing with
`ERR_CONNECTION_RESET` and ESA requests failing with
`ERR_HTTP2_PROTOCOL_ERROR`, with no response events or HTTP statuses. This
established a browser/network transport boundary but not a repository-owned
URL or renderer defect. USGS rendered by itself, but FEMA
composition/retention remained blocked. The 2026-09-29 implementation follow-up
routes FEMA, ESA WorldCover, and GIBS browser raster descriptors through the
manifest-backed AEGIS tile proxy, with local transport contracts and quality
checks passing. The 2026-10-01 T3-07 follow-up resolves the FEMA transport
blocker: `hazards.fema.gov` is US-egress-restricted (TLS reset from non-US
networks), and FEMA now reaches it through FEMA's official ArcGIS Online relay
with the required `Origin`/`Referer` headers. FEMA and ESA public raster
overlays now load through the same-origin AEGIS tile proxy and render with
accepted `map.render_ack`; the FEMA overlay is presented at a visible zoom and
raster results satisfy the `spatial_scope_applied` requirement. The 2026-09-29 exact-lane live preflight had reported an empty provider/model
and failed before any raster request, so no browser pixels or acknowledgement
claim was added then. The 2026-10-01 route-matrix continuation runs the
`ISSUE-006`/`ROUTE-LIVE` rows and the EEA render retry: Acropolis, Open-Meteo
aliases, generic-infrastructure clarification, and the weather-forecast row
(all at an adequate runtime budget) pass; census demographics, numeric
elevation, and imagery extent remain `PARTIAL`; at that 2026-10-01 check EEA was routed through the
same-origin AEGIS tile proxy but its render stayed blocked by the retired
`noise.discomap.eea.europa.eu` 2019 WMS. See the
route-matrix report.
`T3-17` is `PASS`. Subsequent 2026-10-18 follow-ups replace the retired EEA service and pass T3-18; T3-15 is PASS after complete browser request capture and lifecycle revalidation. The FEMA recheck briefly downgraded T3-07 and RASTER-LIVE to PARTIAL (official-relay 500s); a bounded relay retry then restored both to PASS. See retry follow-up and earlier raster evidence.
See the NOAA remediation report,
map rendering report,
and vector-composition report.

**Current project posture: `PARTIAL`.** The native runtime and core browser
interaction paths have meaningful local and manual proof. The complete live
geospatial matrix, several public-provider routes, live raster rendering,
and some optional integrations remain incomplete or unvalidated. Exact-head hosted CI passed for the T1-09 implementation and the raster evidence
commit `51f94d2bc82e8510df1b70730b3b722ca272b64e` (four of four jobs). The
subsequent ledger-only reconciliation records that exact workflow target; each
later implementation or evidence push still requires its own hosted result.

## Purpose and document roles

The 2026-09-30 native reliability implementation remains **PARTIAL** overall.
Google multi-step native continuation, task-aware evidence checks, deterministic
catalog pagination, private protocol projection, and hot execution settings with
checkpoint snapshots pass local regression checks. The full backend suite passed
1,025 tests; the final focused suite passed 366, and the focused client suite
passed 71. The Settings save/default restoration flow was inspected in the
in-app browser. Required raster visibility is fail-closed when unknown. The
current-head P0 raster contract passes controlled opaque/transparent,
transport, zoom, temporal, and recovery cases, while a real browser
pixel-proof producer, accepted `map.render_ack`, and complete recovery matrix
remain open. No fresh live model parity or A–E performance comparison was run.
This does not promote MATRIX-22 or existing provider/raster gates. See the
implementation report and the
Tier 3 current-head follow-up.

Use this ledger for the current answer to “what works, what is incomplete, and
what should happen next?”. It is intentionally compact and is not a debugging
diary or a replacement for detailed validation reports.

- [`project_index.md`](project_index.md) is the documentation entry point and
  defines the ontology and reading order.
- [`validation/gate_status.md`](validation/gate_status.md) remains the detailed
  validation-gate matrix for native-loop, browser, provider, migration, and
  hosted-CI evidence. Its gate taxonomy is intentionally narrower than this
  ledger's component taxonomy.
- [`validation/strategy.md`](validation/strategy.md) is the durable digest of
  the ordered Tier 0–5 validation campaign and evidence rules.
- [`validation/tier1_application_foundations.md`](validation/tier1_application_foundations.md)
  defines the first application-foundations tier and its continuation boundary.
- [`geospatial/native_harness_bootstrap.md`](geospatial/native_harness_bootstrap.md)
  records the native-agent implementation plan and local proof boundaries.
- Scenario-level evidence and remediation narratives from the validation runs
  are consolidated into this ledger and the documents above; the raw run
  folders were removed at the 1.0.0 release.
- Architecture, runtime, provider, UI, and testing documents describe the
  intended contracts. They do not override a newer status or evidence entry in
  this ledger.

## Maintenance rules for future agents

1. Inspect this ledger before substantial implementation or validation work.
2. Use it to identify known defects and previously validated behavior.
3. Update affected entries after implementation changes.
4. Update validation evidence after meaningful tests or browser runs.
5. Never mark a component `VALIDATED` without supporting evidence.
6. Downgrade a status when a regression is discovered.
7. Close or archive an issue only after remediation and successful
   revalidation.
8. Do not create duplicate issue entries for the same underlying defect.
9. Link detailed reports instead of copying large reports into this ledger.
10. Keep the ledger synchronized with the actual repository and runtime state.

For map claims, rendered browser state is authoritative: a provider response,
HTTP success, descriptor, or visible canvas alone is not proof of a rendered
map. A meaningful map validation needs the expected location and viewport,
visible tiles and attribution, required source/layer state, and a matching
`map.render_ack` where the workflow requires it.

## Status taxonomy

Statuses describe component state, not issue severity. Use exactly one status
per component entry.

| Status | Meaning | Evidence boundary |
| --- | --- | --- |
| `VALIDATED` | Implemented and confirmed through meaningful testing. | The stated scope has current unit, integration, E2E, or manual evidence. |
| `WORKING` | Believed to work from implementation or limited testing, but not fully validated. | Do not treat this as release or complete-matrix proof. |
| `PARTIAL` | Implemented but incomplete, degraded, or valid for only part of the expected behavior. | The limitation is stated concretely in the row or an issue. |
| `BROKEN` | Known not to work correctly for the stated scope. | A concrete failure and evidence reference are required. |
| `BLOCKED` | Cannot currently be validated or completed because of an external dependency, missing credential, unavailable service, hardware constraint, or similar blocker. | Name the blocker; do not convert it into a defect without evidence. |
| `UNVALIDATED` | Implementation exists, but available evidence is insufficient to claim that it works. | This is validation debt, not an automatic failure. |
| `NOT_IMPLEMENTED` | The expected capability is currently absent. | Link the scope document or runtime declaration that establishes the boundary. |
| `DEPRECATED` | Intentionally retained only for compatibility or scheduled for removal. | Link the replacement or removal plan. |

## Implemented, observed, and formally validated

These distinctions prevent code existence from being mistaken for proof.

- **Implemented:** source, manifests, contracts, or architecture describe the
  capability. This supports `WORKING` or `UNVALIDATED`, not `VALIDATED` by
  itself.
- **Observed working:** a limited manual run, focused test, or provider probe
  showed the behavior. This may support `WORKING` or `PARTIAL` when the scope is
  narrower than the product claim.
- **Formally validated:** meaningful automated or browser evidence covers the
  stated behavior and its important failure boundary. This supports
  `VALIDATED` only for that stated scope.

## Current component ledger

### Runtime, backend, and agent

| Component | Status | Scope | Evidence | Known Issues | Blocker | Last Validated | Validation Level | Related Docs | Next Action |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `runtime.startup.windows-local` | `VALIDATED` | Windows launcher port-consent guard, warm dependency/build reuse, concurrent backend/frontend startup, isolated no-op database startup, and fail-closed cleanup. | The exact-head follow-up records four successful official-launcher starts in the isolated runtime; the simulated provider-outage startup test, changed-owner/PID-reuse protection, injected backend/frontend readiness-failure cleanup, canonical-state protection, and final port cleanup all pass. Angular `ng serve` still compiles at launch. | No safe same-machine historical before/after timing comparator exists, so no performance delta is claimed; this unavailable comparator is not a product or validation defect. | — | 2026-09-28 | E2E + automated | follow-up report, timing results, safety harness, [startup](runtime/startup.md) | Preserve the functional startup safety boundary; do not reopen timing without a meaningful paired baseline. |
| `catalog.manifests-and-auditor` | `VALIDATED` | Runtime catalog loading and strict production manifest audit. | The 2026-11-05 strict production manifest audit passed all 88 runtime manifests with 0 errors and 0 warnings. The Geospatial Catalog UI loaded 88 executable entries (93 catalog JSON documents including 5 reference catalogs), and the 875-test agent/geospatial selection passed manifest/runtime contract checks. See the current audit report. | The strict audit validates declared production contracts; it does not establish current upstream availability or a live model-driven map render. | — | 2026-11-05 | strict production audit + UI + automated tests | environmental follow-up, quality checks, [manifest contract](geospatial/manifests/manifest_contract.md), [ingestion validation](geospatial/ingestion/validation.md), tools catalog audit | Re-run the strict production auditor after manifest or runtime-profile changes; track live provider and render evidence separately. |
| `backend.agent.native-loop` | `VALIDATED` | Native route, typed request obligations with pre-tool intent verification, a server-owned presentation contract and structured completion summary that ground the final answer, a durable conversation task ledger with evidence-reuse and map no-op gates, typed tool exposure, observation/recovery cycle, bounded context, and terminal completion contracts. | The 2026-09-25 regression passed 115 focused tests and the full 420-test backend CI selection locally; strict Pyright reports 0 errors/warnings/informations. The selected exact lane completed coordinate, direct forecast, saved-evidence inspection, and map-handoff scenarios. Exact-source hosted CI run `36116073402` passed all four jobs after fixing strict typing and regenerating the shared OpenAPI enum. The 2026-11-05 selection also passed 875 agent/geospatial tests, 19 provider tool-loop/schema tests, 37 context/OpenCode tests, and 2 mocked MapLibre browser regressions; the focused output-cap regression passed. On 2026-11-05 intent verification (WS1) added server-derived `RequestObligation`s on `AgentGoal`, a deterministic pre-tool consistency check that uses the single route revision, and rejection of revisions that drop a prior obligation; 656 agent/LLM unit tests and strict Pyright (0 errors) passed. Live re-run of the frozen 16-scenario suite on 2026-11-06 at `develop@6c954aea` (exact lane opencode-go / deepseek-v4.1-flash, built-in browser): 11/16 scenarios pass (baseline 7/16), 58/67 obligations (baseline 51/67), firm false successes 1 (baseline 3; target 0 not met), invalid tool calls 3 (baseline 6), unnecessary renders 1 (baseline 5), cross-turn reuse 6/6, tokens -16%, 10/36 runs `provider_rate_limited`; see after.md. Remediation R1 (2026-11-06, unit-level only, no live re-run): S15 adds an `identification` obligation (declared, or derived for a coordinate target of a text-answering route) met only by a Nominatim reverse geocode, whose place name the final answer must state or disclose as undelivered; S16-T1 coverage rejections use the shortlist's `coverage_matches` rule and answer with a user-facing explanation that offers the next shortlisted same-phenomenon source; S16-T2 turns a layer-only map-state route with no map into a new map of the resolved place the message names again. **Live re-run of R1-R3 on 2026-11-06 at `develop@6e3404c8`** (exact lane, 26 runs, no model 429): 12/16 scenarios pass, 57/67 obligations, firm false successes 0 (target met); S15 and S13 fixed live, S16 now shows Tokyo with a readable explanation, S03 no longer clarifies; but invalid tool calls rose to 10 (first re-run 3), S02 regressed to a fail (1/5, 195k tokens), S08-T1 resolves "Earthquakes" as a place and S10-T2 still fails on the "World" target; see after-r2.md. Remediation R5 (unit-level only, no live re-run) fixes the four presentation defects: a global-extent target (bbox spanning the globe) is never out of view, a target whose own extent is tiny or whose type is an attraction/monument is framed as a fine place (S03), map-plan actions on a superseded layer follow its replacement (S10-T2), and an answer claiming a layer was removed or hidden is rejected unless the committed map-state diff shows it (S16-T2). Remediation R6 (unit-level only, no live re-run): a per-place value request for a city or fine place binds a point query even when the route carries an analysis (S02), a provider rate limit or timeout is retried once per capability and target and then fails that target's data obligation, which is disclosed, with only same-variable same-kind sources accepted as substitutes (no unrelated raster), `transform_evidence` field errors list the available fields compactly, and feature evidence summaries carry `record_fields` (S12-T4). | Live provider and full-browser scenario coverage remain separate; one live AQ run recovered from a model-generated semantic argument rejection. In the current live session the selected OpenCode Go model failed before route_request on two map prompts and a plain greeting; no current live tool or full-map claim is made. Live re-run (2026-11-06) fixed S02, S07, S08, S11 and removed the S13 contradictory claim, but left open: S15 firm false success (the place-name question is not captured as an obligation; R1 fix awaiting live re-run), S10-T2 presentation-contract failure on a global ("World") target with 140k tokens and a map left on the 30-day layer, S10-T1 answer claiming all 205 events are on a 25-record map, S13 unrelated provider call (14 calls), S16 radar rejection returned raw and "just show Tokyo" answered with a clarification (R1 fix awaiting live re-run), S03/S06 over-eager place clarification. Provider 429s hit 28% of runs. | - | 2026-11-06 | automated + mocked browser + live UI (exact lane, reliability suite) | after-r2.md, live re-run after.md, 2026-09-25 report, browser evidence, [native harness](geospatial/native_harness_bootstrap.md), [gate ledger](validation/gate_status.md), 2026-09-24 focused report, tools catalog audit | Re-run live tool and render checks when provider/model readiness is verified; retain the current focused harness regression suite after agent/tool changes. Live re-run at `080cc59a` (after-r3.md): 12/16 PASS, obligations 61/67, invalid tool calls 4, S02/S06/S08-T1/S10-T2 fixed; open: S08-T2 empty answer accepted as success, S12-T4 irrelevant answer, S16-T2 intermittent repetition loop, S03 framing. Remediation R7 (2026-11-06, unit-level only, no live re-run): an empty terminal answer gets one bounded correction turn and otherwise falls back to the obligation figures (ranked record from `inspect_evidence` statistics included), never a generic success; an unfinished analysis no longer falls back to a "Top results" record preview; an analysis answer must cite each compared target's figure or their difference; single-object results expose nested numeric fields by dotted path (`current.temperature_2m`) in `record_fields` and to `transform_evidence`. Remediation R8 (2026-11-06, unit-level only, no live re-run): S16-T2's loop was a route target carried from the removed layer ("weather radar") that no resolution can satisfy, so the new-map rewrite now keeps the places the message names (and model targets it actually mentions); S03's landmark had a bbox below the minimum usable extent, which left the viewport box-less and city-scale, so fine places are now framed at street level by construction and the fine-view limit tightened from 0.15 to 0.06 degrees. Live re-run at `a23254e4` (after-r4.md): 13/16 PASS, obligations 63/67, invalid tool calls 6; S08-T2, S16-T2 and S03 fixed; open: S12-T4 irrelevant comparison answer, S13 unrelated fetch, S16 no alternative layer, S09 unrequested maps. R10: the shortlist's subject test now accepts compound terms ("wildfire" names "fire"), so prose-only matches such as IMERG are pruned for wildfire requests, and the route prompt reserves map presentation for map requests (S09 unrequested maps and the T2 map-render calls); not yet re-run live. Live re-run at `10678b20` (after-r5.md): 12/16 PASS, obligations 63/67, invalid tool calls 4; S13 IMERG fetch and S09 unrequested maps fixed, S12-T4 fixed in 1 of 2 samples; new intermittent regression: valid answers replaced by fallback text (S14, S15, S12-T5). R11 (2026-11-06, replay-verified, not yet re-run live): `test_final_answer_replay.py` runs the real gate, summary and fallbacks on 63 cases from recorded run checkpoints, with human verdicts (extractor). Proven causes fixed: an answer-mode route's declared obligations no longer count (S14); a target-less identification obligation is judged by the run's reverse geocode (S15); a location obligation on a contract with no location requirement is met once the place is known (S12-T5); labels cannot render an empty place; resolved coordinates, values from earlier turns' evidence and offers to map no longer count as false claims. Runs up to r5 did not persist the raw text of a replaced answer, so such cases use another recorded sample or a reconstruction from the violation; the internal `answer_replaced` trace now keeps it as `rejected_answer` for later replays. Live re-run at `cf6447ec` (after-r6.md): 15/16 PASS, obligations 66/67, no misleading answers, invalid tool calls 4; S14, S15, S12-T5 fallback regressions fixed (2 of 2 samples); open: S16 closest-alternative layer, S13 cost. R12 (2026-11-06, unit/trajectory-verified, not yet re-run live; notes): the deterministic map answer names each evidence layer with its record count and any cut, and cuts are detected for every evidence layer (the "~25 of 91" was MapLibre clustering, not a backend cap); a coverage rejection hands over to a covering same-kind source (declared `fallback_ids`, shortlist, then catalog substitutes) in the same run (`noaa_radar` declares RainViewer, S16); an analysis route whose shortlisted sources all returned raster imagery settles the analysis as disclosed `unsupported` and exposes `apply_map_plan` (S13); Open-Meteo local observation times carry their UTC offset (S06 `insufficient_evidence` after four no-progress corrections); a text stop with no exposed tool able to close the pending requirement ends at once, and a repeated identical correction is not sent. Trajectory gate 159,848 vs 165,920 baseline. Live re-run of R12 (after-r7.md): 15/16 PASS, obligations 66/67, invalid tool calls 1, tokens 699.5k (−4%); S13 (29.5k, imagery mapped), S06 (`goal_satisfied`, 23.5k) and S16-T1 (RainViewer substituted) fixed; S16-T2 failed on a layer label kept as a place target. Post-suite fixes (layer-label targets, evidence-gated per-target layer rule, record coordinates accepted by the final-answer check, structural substitution disclosure) pass S08/S16 probes; no full-suite re-run yet. |
| `backend.run-lifecycle-and-persistence` | `VALIDATED` | SQLite migrations, revisioned conversation state, durable run events, terminal finalization, and last-known-good presentation preservation. | Migration and terminal-presentation gates are passing in the detailed validation ledger. | No current defect is evidenced in the tested local scope. | — | 2026-09-17 | integration | [persistence](architecture/persistence.md), [native harness](geospatial/native_harness_bootstrap.md), [gate ledger](validation/gate_status.md) | Re-run isolated Alembic and run-lifecycle tests after schema or persistence changes. |
| `backend.database-configuration-and-switching` | `VALIDATED` | Independent database-only config file, SQLite connection testing, idle-only runtime switching, rollback, and settings isolation across database files. | 35 distinct focused tests pass across configuration, settings persistence, runtime switching, and isolated app startup. The live UI tested invalid and empty targets, switched between two SQLite files with distinct Application settings, switched back, and verified the selection and setting after a real server restart. | SQLite is the only implemented backend. An active database whose state cannot be checked is kept active until access is restored; browser client state reloads after a successful switch. Runtime settings use built-in defaults for a new database and have no JSON fallback. | — | 2026-10-20 | live browser + integration + automated | validation report, [persistence](architecture/persistence.md), [configuration](runtime/configuration.md), [Settings](user/settings_and_access.md) | Re-run the live switch flow after changes to connection config, runtime composition, migration gates, or busy-state checks. |
| `backend.api.sync-chat-turn` | `VALIDATED` | Synchronous chat-turn response boundary and orchestration behavior. | The T1-06 report records the exact-lane live `200/202/409/404/503` matrix, 14 focused API/OpenAPI tests, and 397 corrected backend CI tests. | No current T1-06 defect is evidenced; completed-event hydration now removes run-only state and restores omitted nullable context usage before response validation. | — | 2026-09-23 | integration | T1-06 report, [backend API](architecture/backend_api.md), [gate status](validation/gate_status.md) | Preserve status distinctions and safe error detail when the chat route or run lifecycle changes. |
| `model.opencode-go.deepseek-v4.1-flash` | PARTIAL | Historical exact configured provider/model lane readiness and visible selection without silent fallback. | The 2026-09-28 investigation reproduced the 401 from a stale credential stored in the canonical database, moved the healthy database to `data/database.db`, saved the supplied credential through `PATCH /api/chat/settings`, loaded 30 live OpenCode Go models, and recorded a successful native structured probe (`parse_status=complete`). A 2026-11-05 live in-app check of two map prompts and a plain greeting failed before route_request. Settings showed tool calling Unknown, tool support source unknown, Agent model Not verified, and the saved key readable but not validated. | This is historical runtime evidence. Current Settings readiness uses catalog capability metadata and no longer runs inference probes. No fallback or provider switch was used in the 2026-09-28 run. The safe UI error does not disclose whether the cause is credential validity, provider protocol, or model response; the 2026-09-28 success remains historical. | Current selected provider/model lane is not verified; no fallback was attempted. | 2026-11-05 | live UI | exact readiness report, credential-path check, [gate ledger](validation/gate_status.md), tools catalog audit | Verify the saved provider credential and use a model with explicit tool support before treating this exact lane as ready. |
| `model.opencode-go.catalog-transports` | `VALIDATED` | OpenCode Go catalog models resolve to supported endpoint families (Chat Completions, Responses, Anthropic Messages); Settings readiness uses explicit per-model tool-support metadata; Google-protocol models stay disabled. | The 2026-10-19 live sweep covered 36 non-Google Go models and established supported endpoint mappings. Its historical chat runs returned `route_request` calls for many models; `beam-free` returned a call whose arguments failed strict `CapabilityRoute` validation. A pre-change Settings card showed `beam-free` as detected from `provider_protocol_registry`; source review found that fallback reflected protocol support when the model did not declare capability metadata. The fallback is removed: explicit model metadata is used when available, otherwise readiness stays `Not verified`. | A route-argument schema failure is not evidence that a model lacks tool calling. A post-change catalog GET still came from an older backend process and cannot establish whether OpenCode declares tool support for `beam-free`; no post-change inference was run. | — | 2026-10-19 | catalog + historical live provider + mocked | metadata and prior result, historical sweep, [gate ledger](validation/gate_status.md) | Keep Settings metadata-only; review capability values when OpenCode updates its model catalog or transport registry. |
| `model.provider-parity.openai-ollama` | `BLOCKED` | Provider-specific continuation and structured-output proof outside the exercised OpenCode Go lane. | Native implementation documents say OpenAI Responses and Ollama remain unrun; the live boundary retains Ollama-unavailable behavior rather than falling back. | No current parity claim is allowed. | Required provider credentials/services were not available for the recorded validation boundary. | — | None | [native harness](geospatial/native_harness_bootstrap.md), [configuration](runtime/configuration.md), [gate ledger](validation/gate_status.md) | Run provider-specific continuation probes when each service and approved credential is available. |
| `agent.capability-routing.live-language` | `PARTIAL` | Natural-language routing and capability discovery for keyless geospatial requests. | Exact-lane evidence includes Colosseum recovery, USGS/NOAA routes, PVGIS numeric metadata, RainViewer, Acropolis, Open-Meteo aliases, generic-infrastructure clarification, adequate-budget weather routing, and T3-10 through T3-14 browser renders. The 2026-10-18 EEA END-2022 follow-up passes Milan routing, proxy rendering, spatial scope, accepted acknowledgement, EU guardrail, and GBIF add/remove. The 2026-11-05 live smoke failed before route_request for both a San Francisco map request and a plain greeting; keyless data providers were therefore not called and no live map or render acknowledgement was produced. | 2026-10-19: Census tracts (Chicago) and Rome satellite imagery now render live, and F-13 point-scope routing keeps RainViewer in the shortlist. Still open: F-13 model narration wording and browser acknowledgement for the radar prompt; F-19 explicit USGS time ranges; numeric elevation is disabled by licence opt-in (`AEGIS_ALLOW_RESTRICTED_SOURCES`) and its SRTM alternative times out; Overpass upstream reliability; the Census cartographic-boundaries vector-tile descriptor (the agent fell back to the TIGERweb overlay); other route-matrix cases remain incomplete. On 2026-11-06 the exact lane was live again (36 runs, 10 rate-limited and retried): the keyless Open-Meteo, USGS, resolver and basemap routes ran in the browser (S01-S12, S14, S15; 11/16 scenarios pass, 58/67 obligations; see after.md); still failing live: S03 landmark clarification, S06 place clarification masking tool choice, S13 raster-only wildfire source (unrelated IMERG fetch), S15 place-name question dropped, S16 radar coverage rejection returned raw. Remediation R3 (2026-11-06, unit-level only, no live re-run): a clearly dominant unqualified place candidate (Wellington) and a landmark rivalled only by a same-named road (Brandenburg Gate) no longer clarify while Springfield still does; the shortlist drops capabilities matching only through descriptive prose; `transform_evidence` on a raster fails fast and, for a request for values, ends the run with a user-facing imagery-only answer. Remediation R4 (2026-11-06, unit-level only, no live re-run): a place query or route target that equals a data subject or capability term ("Earthquakes") is rejected as a place (`names_data_subject`; the router falls back to World), and the dominance rule accepts a first candidate whose geocoder importance is at least 1.25x the runner-up's (recorded Nominatim data: Wellington NZ 0.67 vs Texas 0.511; Springfield 0.613 vs 0.611 still asks). Provider/model readiness: verified on 2026-11-06 (`Agent model: Verified` in the UI) but 28% of runs hit `provider_rate_limited`. Live re-run at `6e3404c8` (no model 429): S15 coordinate identification, S13 raster-only honesty and the S03 Brandenburg Gate resolution now pass live; Wellington (S06) still clarifies, S02 collapsed (Open-Meteo area query plus a data-source rate limit, then a MODIS fallback) and S03 framing is city-wide; see after-r2.md. | Rate-limit backoff and the failures listed above must be addressed before this row can move beyond PARTIAL. | 2026-11-06 | live UI + automated tests | agent-loop reliability re-run, 2026-10-19 report, EEA follow-up, route-matrix report, T3-10 to T3-14 reports, T3-16 follow-up, tools catalog audit | After model/tool readiness is verified, run a bounded keyless USGS request through retrieval, map preparation, and browser render acknowledgement. |
| `agent.capability-discovery.inventory` | `VALIDATED` | Bounded runtime catalog pagination, result semantics, and discovery-only completion without map rendering. | The exact-lane browser run completed five successful pages (`12+12+12+12+2`) for 50 candidates, 50 unique IDs, and final `next_cursor=null`; the map session remained empty and six model calls stayed within the approved isolated `max_model_calls=6` budget. The setting was restored to `4` after restart. | This proves the bounded inventory slice only; it does not validate every provider, route family, renderer, credentialed source, or raster layer. | — | 2026-09-25 | E2E + automated | follow-up report, browser evidence, run trace, focused suite | Re-run after catalog pagination, runtime-budget, or discovery-route changes; keep provider and map-render boundaries separate. |
| `agent.location-resolution.core` | `VALIDATED` | Direct locations, clarification, invalid-coordinate bounds, safe recovery, and repeated location changes. | Exact-lane browser evidence passes Florence clarification while retaining Rome, canonical Milan/Texas ambiguity labels, and explicit Milan, Italy rendering. Prior Zurich bounds rejection and Springfield clarification remain linked evidence. | Other language and geography combinations remain part of the broader partial route matrix. | — | 2026-09-24 | E2E | current browser evidence, prior core report, [agentic search](geospatial/agentic_search.md) | Preserve clarification-before-replacement and canonical locality/region/country labels; broaden only through the exact-lane matrix. |
| `agent.location-resolution.landmarks` | `VALIDATED` | Landmark-centric location resolution and nearby-amenity routing. | Current T2-03 browser runs resolved the Colosseum and clarified central Rome to the correct Italy location, discovered `overpass_poi_amenities`, rendered the layer, and received browser acknowledgement. | Overpass reports partial reliability and roughly 2.5 km coverage; the broad keyless capability matrix remains `PARTIAL`. | — | 2026-09-23 | E2E | T2 retry report, browser evidence, [agentic search](geospatial/agentic_search.md) | Expand to the remaining landmark and POI catalog routes without promoting provider-reported counts to independent ground truth. |
| `agent.intent-driven-discovery` | `WORKING` | Route `location_mode` (none/target/search_area) and typed `analysis` (rank/hotspot/threshold); macro-region catalog with member countries bound without geocoding; Natural Earth land/region masks; 300-point batched Open-Meteo grid with local refinement; EMSC earthquakes preferred in the Euro-Mediterranean area via `preferred_bbox`; region-filtered seismic events; reverse-geocoded place labels for leading results; `transform_evidence` sort/filter/statistics/`grid_aggregate`; graduated/heatmap `value_encoding`; city-scale single-point fit; visual-clue image upload for vision models. | 2026-10-20 follow-up exact-lane browser runs: Europe rain samples 359 member-country land points (60 refined, 404 excluded) with labelled top results; World heat spacing 8.57° (refined 2.86°); European seismic uses EMSC (702 week events vs 3 from USGS) and excludes 358 out-of-region events; Paris weather fits at city scale; an attached street-sign image is read and resolved to Avenue Gustave Eiffel. 1191 unit and 293 frontend specs pass. Fresh audit at `a4aa3c99`: the live Europe weather+seismic flow completed both capability descriptions and the Paris flow resolved its location, then both hit `provider_unavailable` HTTP 503 before data retrieval or render. The exact-lane provider failure is not evidence of a branch regression; see the branch audit and sanitized trace. | Open-Meteo values are model estimates and sampling can miss extremes between samples; catalogs are incomplete below their completeness magnitude; simplified 1:50m masks approximate small islands; attached images are in memory only (lost on restart); the non-vision attach path is covered by specs, not live. | Overpass upstream (502 during earlier validation); exact-lane model API returned HTTP 503 during the branch audit | 2026-10-20 | E2E + automated | [Agentic search](geospatial/agentic_search.md), report, follow-up, branch audit | Retry multi-source completion when the configured provider is healthy; exercise another model lane and validate the non-vision attachment path live. |
| `agent.map-render-ack-recovery` | `PARTIAL` | Candidate map preparation, browser acknowledgement, failed-render recovery, supersession, and last-known-good preservation. | EEA END-2022 renders in Milan with 1,584 non-transparent pixels, spatial scope, attribution and accepted acknowledgement. Complete browser capture records zero direct EEA requests. Chicago rejection preserves the identical committed map; EEA-plus-GBIF add/remove passes. ESA renders in Rome. | FEMA browser source loading fails at the official relay even after backend restart; matched single-tile probes succeed through both paths. FEMA partner composition and broader live failed-render recovery/supersession remain separate. | Current FEMA relay HTTP 500 during browser loading. | 2026-10-18 | E2E + controlled | Raster follow-up, T3-07 history, controlled module | Recheck FEMA browser rendering when the relay is stable; retain distinct controlled and live recovery boundaries. |

| `agent.vision-inspection.capture-and-attach` | `VALIDATED` | When the selected model advertises vision, capture the rendered MapLibre canvas and attach it to the next agent model step under a deterministic `vision_policy` (`disabled`/`always`/`on_failure`/`final_check`); never send images to non-vision models; degrade cleanly on capture failure. | Live on `opencode-go / deepseek-v4.1-flash`: `always` and `final_check` (2026-10-18 campaign); `on_failure` attaches after a natural failed map tool and attaches nothing on clean runs; a browser-aborted capture POST degrades to `capture_missing` with the run completing `ready` (follow-up). `capture_missing` is now traced only when an image was wanted. | Capture failure was induced in the browser (controlled fault on a live lane). | — | 2026-10-18 | live browser + unit | follow-up report, 2026-10-18 report, [gate ledger](validation/gate_status.md) (VISION-INSPECT) | Re-run after capture, policy or model-capability changes. |

### Geospatial data, maps, and integrations

| Component | Status | Scope | Evidence | Known Issues | Blocker | Last Validated | Validation Level | Related Docs | Next Action |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `providers.normalized-adapters` | `PARTIAL` | Provider registry, normalized feature/raster/metadata responses, attribution, stale/empty/error semantics, and selected live adapters. | Overpass pharmacy, Open-Meteo, Census hydrography, USGS gauges, PVGIS metadata, NOAA, and configured GTFS have scoped evidence. EEA END-2022 retrieval now renders through the same-origin proxy in Milan with attribution and an accepted map acknowledgement; see the current Raster follow-up. | The EEA direct-browser request count is measured as zero in the complete observed lifecycle. Census/USGS/catalog coverage remains incomplete; Overpass advertises partial general reliability. F-21 to F-23 are fixed and configured credentialed providers pass except OpenTripMap, which lacks a key. | — | 2026-10-18 | E2E + automated | Raster follow-up, route-matrix report, environmental follow-up, [provider framework](geospatial/providers/provider_framework.md), credentialed follow-up | Continue the broader provider smoke matrix with EEA browser request capture now complete, preserving distinct upstream, routing, credential, and renderer outcomes. |
| `maps.basemap-switching` | `VALIDATED` | Supported basemap rendering, switching, manual preference preservation, and return to a stable map. | Core browser report verified supported basemap switches and Dark-basemap persistence across ten location changes. The 2026-09-26 live run additionally rendered Dark Basemap and OpenTopoMap Terrain over the current USGS map and confirmed a successful manual recovery clears the prior warning. 2026-10-17: T3-16 passes Liberty/Positron/Esri rendering, exact-ID satellite acknowledgement, manual preference through overlay add/remove and location change, and default reset on reload/new chat. Follow-up. 2026-10-31 (`beam-free`): satellite/dark switches, style kept across a new place, zoom in/out/pan and centre-anchored zoom verified live; unsupported styles are disclosed; a basemap request with no map asks for a place and applies the style on the answer. Battery. | Reload/new-chat reset to the documented catalog default by design; this does not prove every public raster source. | — | 2026-10-31 | E2E + automated | 2026-10-31 battery, Tier 3 report, browser evidence, [frontend architecture](architecture/frontend_architecture.md), [state preservation](ui/state_preservation.md) | Re-run the switch/persistence flow after renderer or session-state changes and keep source-specific failures separate. |
| `maps.vector-overlays` | `VALIDATED` | Demonstrated GeoJSON/point/line/polygon overlay rendering and visible attribution for selected public paths. | The 2026-09-26 exact-lane run retrieved 48 USGS gauges, rendered the clustered point layer with USGS attribution, exercised hide/show visibility (`1/1` → `0/1` → `1/1`), rendered 13 Census hydrography features, composed both public vector layers (`2/2`, 13 + 2 rendered), and selectively removed USGS while retaining Census. The 2026-09-28 exact-lane NOAA request rendered the affected-zone `GeometryCollection` with NOAA attribution. The 2026-10-01 T3-10 slice renders USGS earthquakes clustered points with USGS attribution and an accepted `map.render_ack`, and proves the bounded valid-empty boundary returns an honest no-results outcome (this required surgical vector spatial/temporal scope coverage and normalized point-feature intersection). The 2026-10-01 T3-12 slice renders Overpass residential building footprints as polygons and POI amenities as clustered points with OSM attribution and an accepted `map.render_ack`, plus an honest bounded valid-empty outcome. The 2026-10-01 T3-13 slice renders the Open-Meteo atmospheric point layer over Rome with Open-Meteo attribution and an accepted `map.render_ack`. The 2026-10-01 T3-14 slice renders the GBIF species-occurrence point-insight overlay with GBIF.org attribution and an accepted `map.render_ack`. The 2026-10-01 T3-11 slice renders NOAA CO-OPS water-level stations with NOAA attribution and an accepted `map.render_ack`. Historical NOAA valid-empty behavior remains an additional selected path. | This is a demonstrated subset, not proof of the complete catalog; other vector families and NOAA valid-empty behavior remain unrun. | — | 2026-10-01 | E2E | T3-11 slice report, T3-11 browser evidence, T3-14 slice report, T3-14 browser evidence, T3-13 slice report, T3-13 browser evidence, T3-12 slice report, T3-12 browser evidence, T3-10 slice report, T3-10 browser evidence, map-rendering report, NOAA remediation report, vector-composition report, vector browser evidence, [frontend architecture](architecture/frontend_architecture.md), [geospatial validation](geospatial/ingestion/validation.md) | Expand the matrix while keeping visible source/layer and acknowledgement evidence for every map claim. |
| `maps.raster-overlays` | `PARTIAL` | Raster, WMS, and WMTS descriptor execution through the real MapLibre renderer. | EEA END-2022 passes proxy rendering, source/layer/pixels, attribution, scope, accepted acknowledgement, complete zero-direct-request capture, Chicago rejection and GBIF lifecycle. ESA WorldCover passes. | FEMA official relay returns HTTP 500 during browser loading, mapped to AEGIS HTTP 502 and a failed render; two matched single-tile comparisons succeed through both transports with identical PNG bytes. No matching probe demonstrates a local transport divergence. FEMA composition remains constrained by NFHL layer 28 scale dependency. | Current FEMA browser relay failure. | 2026-10-18 | E2E + automated | Raster follow-up, transport comparison, T3-07 history | Retry FEMA browser rendering after relay availability improves; keep single-tile retrieval and scale-dependent composition distinct. |
| `maps.state-preservation` | `PARTIAL` | Overlay removal, visible-state narration, basemap preference, composition, and retaining an existing overlay during changes. | Existing Census/USGS composition and selective removal remain supported by prior evidence. Historical FEMA standalone rendering passed; the current browser recheck fails at its relay; FEMA+partner composition remains limited because NFHL layer 28 is scale-dependent (needs zoom >= 14) and tested partners (ESA WMS, USGS gauges, GIBS, Census) do not render or overlap at that zoom. 2026-10-17: Positron survives atmospheric-overlay add/remove and Rome-to-Milan changes; reload/new chat resets to OSM. Backend narration can still name OSM while the client displays Positron. Follow-up. | The FEMA composition/retention boundary is documented as limited by layer-28 scale-dependency, not by a renderer defect. Client-local manual basemap and backend narration can disagree. | A partner that renders/overlaps at the FEMA-required zoom is needed before GEO-HYD-05/GEO-HYD-06 can complete. | 2026-10-17 | E2E | 2026-10-01 T3-07 report, vector-composition report, [state preservation](ui/state_preservation.md) | Continue composition/removal across rendered overlays; retry FEMA composition only with a partner that renders at the FEMA-required zoom. |
| `providers.credentialed-and-local-source-access` | `PARTIAL` | Credentialed providers and configured local feeds or snapshots such as OpenAQ, TomTom, OpenTripMap, Windy, Google Maps, ArcGIS, NASA FIRMS, GTFS, Overture, Open Charge Map, and local cameras. | 2026-10-18 (credentialed follow-up): F-21–F-23 fixed. OpenAQ, TomTom incidents and TomTom flow render in Rome on the exact lane with accepted `map.render_ack`, so every configured credentialed provider (TomTom incidents and flow, OpenAQ, FIRMS, Open Charge Map, Windy) passes end-to-end. TomTom flow tiles are served only through the same-origin proxy. 2026-10-17: public configured GTFS passes in the isolated validation subprocess. | None for configured credentialed providers. F-25 (`openmeteo_elevation` profile `supports_map: true` against a `metadata_only` contract) is fixed 2026-10-19 with an auditor cross-check; the capability stays disabled by default. | OpenTripMap, Google Maps, Overture, local cameras and other local snapshots remain unconfigured. An in-session credential add, rotate or remove (X-12) is not exercised. | 2026-10-18 | live browser + direct API | credentialed follow-up, earlier follow-up, [access overview](geospatial/providers/access_overview.md), [provider sources](geospatial/providers/public_and_optional_sources.md) | Configure remaining sources only when approved; elevation map rendering is not in scope (metadata-only, licence opt-in). |
| `geospatial.dataset-ingestion` | `NOT_IMPLEMENTED` | Retired 2026-12-15: the materialization runner and ingestion pipeline were removed. `dataset-ingestion` manifests stay in the catalog as source descriptions. Historical scope: dataset-ingestion manifests, CSV/GeoJSON materialization, checksums, source health, and optional heavy-format handling. | The 2026-10-01 T4A slice establishes the ID-to-scenario mapping and passes the deterministic isolated contract: `T4-01` CSV, `T4-02` GeoJSON, and `T4-08` catalog-only descriptors are `PASS` (24 focused + 81 descriptor/API tests, 86-manifest strict audit, 6 fixture manifests materialized with functional health). The rollback/cleanup probe confirms `execute_ingestion_plan` raises on checksum/`minFeatureCount`/bbox failures but leaves partial raw/metadata/normalized artifacts behind; heavy formats return a designed partial health result. 2026-10-17: T4-04 passes real configured BART static/MBTA realtime checks. Heavy normalizers are currently unimplemented beyond raw preservation; installing the extra alone does not close T4-03. 2026-10-19: failed-materialization rollback is fixed and tested (a failed run leaves no artifacts and restores a previous materialization), and heavy formats now keep the raw artifact with `partial` health instead of raising on `minFeatureCount`. Approved configured datasets remain open. Follow-up. | Heavy GIS formats, configured external datasets, camera feeds, credentialed providers, live downloads, browser rendering, and the durable rollback/cleanup contract remain unvalidated or open. | — | 2026-10-17 | automated | T4A slice report, focused suite, configured-source materialization, rollback/cleanup probe, [dataset ingestion](geospatial/ingestion/dataset_ingestion.md), [ingestion validation](geospatial/ingestion/validation.md) | Implement optional heavy-format normalization, then validate approved configured datasets. |

### UI, quality, delivery, and coverage

| Component | Status | Scope | Evidence | Known Issues | Blocker | Last Validated | Validation Level | Related Docs | Next Action |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ui.chat-map-workspace` | `VALIDATED` | Startup-to-chat flow, clarification, map controls, transcript hygiene, recovery, and repeated core location use. | Current exact-lane evidence shows Rome transcript/map, Florence clarification before replacement with visible acknowledgement, and canonical Milan choices followed by an attributed, acknowledged Italy map. DSML protocol-looking finalizer content remains suppressed. | Broad route families, source/raster behavior, and complete provider/browser coverage remain separate partial gates. | — | 2026-09-24 | E2E | [frontend architecture](architecture/frontend_architecture.md), core report, current T2 report, browser evidence | Keep location clarification, visible `map.render_ack`, attribution, and transcript hygiene in the browser smoke. |
| `ui.settings-provider-access` | `VALIDATED` | Settings sections for model selection, model-provider credentials, local runtime, geospatial access, and persisted application runtime configuration. | 2026-10-21 at `develop@65205f2c`: all eight Settings destinations inspected in the in-app Browser; application autosave/reload/restart notice, Agent Runtime autosave without restart, database draft isolation and failed-switch preservation, and fake-key save/clear were observed. Build passes; Angular 41/41; settings browser E2E 15/16 with the failed-credential case reproducibly failing; backend runtime/database/`.env` tests 20/20. 2026-10-22: both defects fixed (failed credential drafts are no longer resent on blur; Ollama URL saves without an agent model) and the settings browser E2E passes 16/16 against the running app; see the 2026-10-22 report. Clean-process `.env` loading passed and its file hash remained unchanged. See the refreshed autosave report and prior T1-10 report. | Credential-save UI results are separate from live provider authentication/connectivity, which remains outside this gate and is tracked separately as blocked provider access/parity. Application, Map & Search, and Data Sources settings persist immediately but require a server restart for startup-composed services to apply them. | None. | 2026-10-22 | in-app UI + E2E + unit + clean-process | [frontend architecture](architecture/frontend_architecture.md), [access overview](geospatial/providers/access_overview.md), [user settings](user/settings_and_access.md), runtime validation, refreshed autosave report, T1-09 report, T1-10 report | Re-run the focused Settings E2E after Settings changes; keep provider authentication and Tier roll-ups separate. |
| `validation.application-foundations-tier1` | `VALIDATED` | Tier 1 route, state, conversation, realtime, run, API, jobs, Settings, credential, model, and context foundations. | T1-10 passed on `develop@8e32f82e3f094e5fb17c3978fad69b9f80b7af0b`; Tier 1 remains 12 `PASS`. At this 2026-10-01 evidence point, the campaign roll-up was 41 `PASS` / 3 `PARTIAL` / 2 `BLOCKED` / 22 `UNRUN` after the T4A dataset-ingestion slice (which opened `T4-01`–`T4-08`), the 2026-10-01 T3-07 raster remediation, and the 2026-10-01 T3-10..T3-14 keyless campaign (USGS earthquakes, NOAA CO-OPS/radar, Overpass, Open-Meteo atmospheric, GBIF). | Broader downstream live/browser/provider coverage remains open; the public FEMA source-load/composition boundary and other provider families remain separately classified. | - | 2026-10-01 | integration/E2E | [validation strategy](validation/strategy.md), final 2026-09-30 T3-07/T3-09 report, 2026-10-01 T4A slice, [Tier 1 checklist](validation/tier1_application_foundations.md) | Complete the remaining partial and unrun slices while keeping browser, provider, and exact-head CI boundaries distinct. |
| `quality.pyright-strict` | `VALIDATED` | Strict repository-wide Python typing gate. | The current Tier 0 sweep reports 0 errors, 0 warnings, and 0 informations under `app/server/pyproject.toml`; Python source compilation also passed for 410 files. 2026-10-17: Full strict Pyright passes with 0 errors, warnings, or informations. Follow-up. | — | — | 2026-10-17 | integration | Tier 0 final report, [testing and quality](coding/testing_and_quality.md), [gate ledger](validation/gate_status.md) | Rerun the full strict project configuration after typing or project-configuration changes. |
| `quality.ruff-and-frontend-regressions` | `VALIDATED` | Repository-wide Ruff, Angular production build, frontend state helper, and Karma regression suite. | The current-head remediation passes full Ruff, Pyright, 1,034 backend unit tests, the Angular production build, and 264/264 Karma tests; the strict manifest auditor reports 86 manifests with 0 errors and 0 warnings. | Existing frontend sanitizer/deprecation diagnostics remain non-failing warnings. | — | 2026-09-30 | integration | current-head follow-up, Tier 0 final report, [testing and quality](coding/testing_and_quality.md), [gate ledger](validation/gate_status.md) | Rerun the relevant frontend suite when frontend or shared contract files change. |
| `validation.environment-startup-tier0` | `VALIDATED` | Tier 0 environment, current SQLite/Alembic schema, legacy Settings migration, Windows startup, and API composition slices. | The exact-head follow-up passes fresh/warm official-launcher readiness, simulated provider-outage startup, changed-owner/PID-reuse protection, injected backend/frontend readiness-failure cleanup, canonical-state protection, and final port cleanup. The unavailable historical timing comparator is recorded as non-gating rather than a partial product result. | Downstream validation remains partial or unrun; no Tier 0 defect is evidenced. | — | 2026-09-28 | integration | follow-up report, 2026-09-28 raster report, timing results, safety harness, [gate ledger](validation/gate_status.md) | Preserve the functional startup safety boundary and continue the remaining downstream slices. |
| `testing.complete-live-matrix` | `PARTIAL` | Complete live provider, browser, raster, composition, and coverage scenario matrix. | Current EEA render, scope, attribution, accepted acknowledgement, EU rejection, GBIF lifecycle and zero-direct-request capture pass; T3-15 is PASS. ESA passes. 2026-10-19: Census tracts and Rome satellite imagery render live. F-13 radar renders live with accurate narration. Campaign inventory: 55 PASS, 3 PARTIAL, 1 BLOCKED, 9 UNRUN of 68 (nine Tier 5 passes use a reconstructed LOW-confidence mapping); these retain their individual source boundaries. | FEMA renders only after retrying transient official-relay 500s and its partner composition is scale constrained; numeric elevation (licence opt-in), F-19, Overpass reliability, provider parity, multilingual cases and the remaining Tier 4/5 rows remain open. | GEO-FOCUS-16, MATRIX-22 and ROUTE-LIVE PARTIAL. | 2026-10-19 | E2E + automated | 2026-10-19 report, Raster follow-up, [gate status](validation/gate_status.md), route-matrix report | Continue F-19, T4-03/T4-05/T4-06/T4-07, provider parity and the remaining Tier 5 gates independently. |
| `deployment.cross-platform` | `NOT_IMPLEMENTED` | First-class Docker deployment, Linux/macOS launcher, and standalone production distribution artifact. | Runtime modes explicitly list these capabilities as not implemented. | This is a product-scope boundary, not a failed local Windows workflow. | — | — | None | [runtime modes](runtime/modes.md), [deployment](runtime/deployment.md) | Implement only if cross-platform or standalone deployment becomes an approved scope. |

## Issues

This section retains current problems and resolved findings. Lifecycle status
and severity are independent of component status; an `UNVALIDATED` component is
not automatically an issue, and a `PARTIAL` component can have a low-severity
limitation.

### ISSUE-001 — Landmark and nearby-POI routing can use the wrong geography

- **Status:** RESOLVED (2026-09-23).
- **Affected component:** `agent.location-resolution.landmarks`; also
  `agent.capability-routing.live-language`.
- **Severity:** `HIGH`.
- **Description and impact:** The earlier Tehran/Iran candidate for an explicit
  Rome/Italy request and rejected POI executions prevented a safe landmark/nearby
  amenity claim.
- **Resolution:** Explicit country qualifiers are checked against the selected
  geocoder candidate's country and ISO code. POI map searches normalize their
  route to include both `MAP_RENDERING` and `DATA_RETRIEVAL`, even if the
  classifier omits secondary domains.
- **Evidence:** Current unit regressions reject Tehran/Iran for `central Rome,
  Italy`; exact-lane browser runs resolved the Colosseum and clarified central
  Rome to Italy, executed `overpass_poi_amenities`, rendered the layer, and
  received acknowledgement. See the T2 retry report
  and browser evidence.
- **Remaining limitation:** Overpass reports partial reliability and an
  approximately 2.5 km result extent. Broader keyless route coverage remains
  tracked under `ISSUE-006` and `ROUTE-LIVE`.
- **Remediation status:** Resolved and revalidated on `develop` 2026-09-23.
- **Related documentation:** [agentic search](geospatial/agentic_search.md),
  focused report,
  T2 retry report.

### ISSUE-002 — Public raster sources fail at the MapLibre load boundary

- **Affected component:** `maps.raster-overlays`, `maps.state-preservation`,
  and `agent.map-render-ack-recovery`.
- **Severity:** `MEDIUM` (FEMA browser load reopened 2026-10-18, mitigated by relay retry; relay availability remains external).
- **Description and impact:** The 2026-10-01 FEMA/ESA source-load pass is historical. The 2026-10-18 raster follow-up passes EEA and ESA; FEMA failed in two browser runs with official-relay HTTP 500; a bounded relay retry then rendered it in two live runs (see the retry follow-up). Matched single-tile probes succeed through both AEGIS and the official relay, so no local transport divergence is established. The historical blocker was FEMA's US-egress restriction:
  `hazards.fema.gov` resets the TLS handshake for all non-US networks (and
  intermittently for some US ASNs), which is why the REST/WMS, pooled-client,
  fresh-httpx, and native-curl matrix failed before status or an image
  response. FEMA is now reached through FEMA's official ArcGIS Online relay
  (the same relay FEMA's own NFHL Viewer uses). FEMA + USGS composition and
  retaining FEMA after partner removal remain limited by NFHL layer 28's
  scale-dependency (needs zoom ≥ 14; tested partners do not render/overlap at
  that zoom), which is an upstream data property, not a renderer defect.
- **Evidence:** 2026-10-01 T3-07 report,
  2026-10-01 browser evidence,
  2026-10-01 raster diagnostics,
  2026-09-20 focused report,
  hazard/hydrology rerun,
  descriptor boundary report,
  and sanitized backend diagnostics.
- **Repository defects found and fixed:** the follow-up repaired lost upstream
  raster diagnostics, nested native raster descriptor fields, provider-layer
  tool exposure, point-to-bbox discovery scope, GIBS layer paging/fallback,
  GIBS matrix-set zoom ceilings, and harness capability correlation. The
  2026-10-01 remediation additionally routes FEMA through FEMA's official
  ArcGIS Online relay with the required `Origin`/`Referer` headers, declares
  raster `spatial_scope_satisfied` coverage, and presents scale-dependent NFHL
  layer 28 at a visible zoom. Focused regressions and strict Pyright pass.
- **External/provider boundary:** the final FEMA target uses explicit layer
  `28`; FEMA relay availability is intermittent in the current environment. ESA
  uses the corrected Terrascope WMS route. RainViewer is a separate
  backend-owned recent-radar path and must not be used to infer FEMA health.
- **Blocker:** FEMA browser source loading fails at its official relay; ESA
  standalone rendering and acknowledgement pass. A single-viewport
  FEMA+partner composition remains limited by NFHL layer 28's scale-dependency
  (tested partners ESA WMS, USGS gauges, GIBS, and Census do not render or
  overlap at the required zoom 14+).
- **Remediation status:** The 2026-10-01 transport implementation remains in place; the 2026-10-18 FEMA browser relay failure is mitigated by a bounded relay retry; T3-07 and RASTER-LIVE are PASS again, with relay availability an external dependency. EEA T3-15 is PASS, including complete zero-direct-request capture. FEMA composition remains limited by layer-28 scale dependency.
- **Required revalidation:** Retry FEMA browser rendering with request-level relay diagnostics; successful single-tile probes do not close that boundary. ESA passes its current standalone source/layer/pixel/acknowledgement checks. The exact-lane RainViewer
  bootstrap and browser acknowledgement are already recorded separately.
- **Related documentation:** [provider framework](geospatial/providers/provider_framework.md),
  [gate ledger](validation/gate_status.md).

### ISSUE-005 — Controlled supersession acknowledgement ordering (resolved 2026-09-24)

- **Affected component:** `agent.map-render-ack-recovery`.
- **Severity:** `MEDIUM`.
- **Description and impact:** The previously reported supersession failure
  was not reproduced in the complete current controlled browser module. The
  superseded acknowledgement scenario and all other controlled cases pass.
- **Evidence:** The 2026-09-24 full controlled module
  and the `CONTROLLED-FAULT` row in the [validation gate ledger](validation/gate_status.md).
- **Suspected cause:** No broader cause for the historical failure was
  confirmed.
- **Blocker:** None.
- **Remediation status:** Resolved 2026-09-24; the complete controlled module
  passed 10/10, including supersession, stale, mismatched, and retry-exhausted
  acknowledgements.
- **Required revalidation:** Keep the complete controlled module in the gate
  after changes to acknowledgement ordering or map recovery.
- **Related documentation:** [native harness](geospatial/native_harness_bootstrap.md),
  [gate ledger](validation/gate_status.md).

### ISSUE-006 — Several keyless capabilities remain unreachable or unreliable

- **Affected component:** agent.capability-routing.live-language and
  providers.normalized-adapters.
- **Severity:** MEDIUM.
- **Description and impact:** The 2026-09-28 follow-up closes PVGIS routing and normalized-result handling. EEA END-2022 now uses the official Noise_exposure_2025 service through the same-origin proxy and passed the 2026-10-18 exact-lane Milan render, spatial scope, attribution, acknowledgement, EU coverage rejection, and GBIF add/remove workflow; zero direct browser requests is now measured across the observed lifecycle. RainViewer, Acropolis, Open-Meteo aliases, generic-infrastructure clarification, and adequately budgeted weather routing have scoped passes. The 2026-10-19 follow-up fixes the Census timeout (generalized TIGERweb query; live Chicago tracts render) and the imagery temporal-scope failure (live Rome satellite context renders), and keeps point-framed requests routable to bbox rasters (F-13 routing). Numeric elevation is disabled by licence opt-in (`AEGIS_ALLOW_RESTRICTED_SOURCES`) and its SRTM alternative times out; F-19 (explicit USGS dated ranges) is closed by the 2026-10-19 slice; a full-month query can still time out on USGS catalog latency; F-26 (date text such as "7, 2024" parsed as coordinates for unresolved place names) is fixed and unit-verified, not re-run live. The complete user-language capability claim remains open.
- **Suspected cause:** Causes vary by capability and are not collapsed into a single unverified root cause. Census was never disabled (`RuntimeRegistry.is_enabled` reads runtime profiles, not `agenticUse.defaultEnabled`) and its failure was an oversized unbounded TIGERweb query; elevation is closed by the restricted-source opt-in; the earlier weather-budget exhaustion pointed to runtime execution-budget configuration.
- **Remediation status:** Partially remediated. PVGIS, RainViewer, Acropolis, Open-Meteo aliases, generic-infrastructure clarification, and the adequately budgeted weather row have scoped passes. EEA passes render and lifecycle validation, including zero direct browser requests in a complete observed session. F-21 through F-23 are fixed and configured credentialed providers pass except OpenTripMap, which lacks a key. Elevation (licence opt-in), F-13 narration, Overpass reliability, and broader routing coverage remain open; Census and imagery pass live as of 2026-10-19.
- **Required revalidation:** For every affected capability, verify discovery, exact location, execution, provider result semantics, and browser rendering where a map is requested.
- **Related documentation:** [agentic search](geospatial/agentic_search.md), [provider framework](geospatial/providers/provider_framework.md), EEA validation, route matrix.

### ISSUE-007 — Follow-up annotations re-showed the place instead of marking it

- **Affected component:** agent.capability-routing.live-language and the map plan boundary.
- **Severity:** HIGH.
- **Description and impact:** In a 2026-11-05 DeepSeek session (Ottawa, OSM, zoomed twice), "mark 5 places you deem interesting" and its retry answered "The map now shows Ottawa…": no markers were drawn and the user's zoom was reset to the city frame. In the same session, "biggest airport" failed on OurAirports (`provider_unsupported`, ingestion-only source exposed for live execution) and "places to visit" found no credential-free source.
- **Suspected cause:** No map action could mark places (only `fit_location` framing), the router had no annotation operation, completion accepted a re-fit of the shown place, OurAirports was shortlisted for live execution, and Overpass had no airport/tourism categories and dropped non-amenity results.
- **Remediation status:** Remediated in code on 2026-11-05: `mark_locations` route operation and map action, a server-built `place-markers` layer with labels, view preservation, the `locations_marked` obligation with plan validation and server recovery, `ingestion_only` availability for OurAirports, and Overpass airport/attraction categories. Unit, routing, catalog and map-preview specs pass. The 2026-11-05 live replay on DeepSeek v4.1 Flash marks all five places on the first try with the basemap and view kept, and routes the airport request to Overpass; Overpass execution was BLOCKED by an upstream HTTP 502 outage.
- **Required revalidation:** Re-run the airport turn once Overpass is reachable, and replay the marking turn on a second model provider.
- **Related documentation:** [agentic search](geospatial/agentic_search.md), [manifest contract](geospatial/manifests/manifest_contract.md).

### ISSUE-008 — OpenCode gateway rejects the route call's forced `tool_choice` (fixed 2026-11-05)

- **Affected component:** `model.opencode-go.deepseek-v4.1-flash` and `backend.agent.native-loop`.
- **Severity:** CRITICAL.
- **Description and impact:** The gateway pins each conversation (`x-opencode-session`) to an upstream backend. On one backend a forced `tool_choice` combined with disabled thinking returns `400 ... not yet supported by atlas`. The loop sent that shape on its first call (`route_request`), so affected conversations failed every turn before any tool ran (6 of 8 fresh conversations in the audit; the share drifts over time). This is the cause of the earlier "failed before route_request" observation in the component row above.
- **Remediation status:** Fixed in code: OpenCode providers omit `tool_choice` when `required` with a single tool (`_effective_tool_choice`). Live after fix: 34 of 36 turns completed; the gateway probe shows 0 failures in 96 calls for the new shape. Retrying was tried and reverted (the backend is sticky per session).
- **Required revalidation:** Re-run `scripts/validation/opencode_gateway_probe.py` after OpenCode gateway or model-catalog changes; keep `test_lone_required_tool_omits_tool_choice_on_opencode`.
- **Related documentation:** audit report.

### ISSUE-009 — Non-rendering capabilities unreachable under `both` routes (fixed 2026-11-05); provider stalls and query strictness (open)

- **Affected component:** `agent.capability-routing.live-language`, `agent.capability-discovery.inventory`.
- **Severity:** HIGH.
- **Description and impact:** `requires_render` was true for `presentation` `both`, so PVGIS and SoilGrids could not be found for information questions; the assistant then said no source exists (soil question answered with an unrelated ozone layer). Still open: model calls stall up to the 120 s deadline without a retry (2 of 36 post-fix turns), HTTP 429 retries are exhausted within seconds, multi-word model queries with an extra token match nothing (F-11), and Overpass and the keyless Census API fail externally. Eurostat housing/demographics are intentionally `provider_discovery`-only.
- **Remediation status:** Fixed for `both` routes: the router prefers a clearly better text-capable source (`text_only_capability_preferred`) and the loop drops an emptied `both` route to `text` (`text_only_capability_available`, `_downgrade_unrenderable_route`). Live: 6 of 10 Seville solar runs return PVGIS data (was 0 of 3), soil uses SoilGrids, `both` map prompts still prepare maps. Remaining misses are 429s, one tool error and one query-wording miss.
- **Required revalidation:** Replay the PVGIS and soil prompts in `scenarios_f03_fix_*.json`; keep the `both_route` tests.
- **Related documentation:** audit report, ISSUE-006.

### ISSUE-010 — Memory footprint: payload-heavy reads and map GL memory (partly fixed 2026-11-09)

- **Affected component:** `backend.persistence`, `backend.agent.run-events`, `ui.map-preview`.
- **Severity:** MEDIUM.
- **Description and impact:** Queries decoded large JSON columns the caller did not need (conversation snapshot, evidence summaries, terminal-response lookup), and the Overpass cache was unbounded. Fixed 2026-11-09: snapshot and evidence summaries now allocate 0.13 and 0.4 MiB where a synthetic production-shaped database measured 83.1 and 10.3 MiB; the terminal lookup halved (28.0 to 14.0 MiB); the Overpass cache is capped at 64 entries; `/geodata` and `/settings` are lazy-loaded (initial JS 1.68 to 1.49 MB). Still open: map `preserveDrawingBuffer` and retained previous maps, decoded size of multi-MB run events, unpruned checkpoint events (687 MB), the 16 MiB evidence decode ceiling.
- **Remediation status:** Fixes unit-tested (1651 backend pass with two failures that also fail on the baseline; 324 frontend pass). No live-provider or full-server idle/peak measurement was taken.
- **Required revalidation:** Re-run `scripts/benchmarks/memory_benchmark.py` after changes to snapshot, evidence or event reads; sample the uvicorn process under real agent turns before changing the map or checkpoint behavior.
- **Related documentation:** memory audit report.

## Resolved / historical findings

Resolved findings are retained only for provenance. They are not active issues
and must not be used to downgrade the current component status unless a
regression is observed.

| Finding | Previous failure | Current resolution evidence | Revalidate when |
| --- | --- | --- | --- |
| `HIST-001` `agent.route.bootstrap.plain-location` | Plain `Show me Springfield` could fail before place resolution. | Bounded server-owned fallback and a clean browser retest produced Springfield clarification and the correct Massachusetts map. | Agent routing or location bootstrap changes. |
| `HIST-002` `ui.basemap.preference` | A manually selected Dark basemap could be replaced by the default on the next location request. | Session-level manual preference and the ten-location browser retest preserved Dark. | Map-session or frontend state changes. |
| `HIST-003` `location.numeric-bounds` | Explicit out-of-range numeric coordinates could fall through to current context. | Typed bounds error and immediate Geneva recovery were observed; the existing map remained intact. | Location parsing or recovery changes. |
| `HIST-004` `maps.committed-state-narration` | Completion narration could trust a model claim instead of the committed visible overlay set. | FEMA/USGS removal retest reported the actual committed overlay state, not an unverified FEMA claim. | Finalization, map-state, or assistant narration changes. |
| `HIST-005` `providers.fema.arcgis-endpoint` | FEMA descriptor retrieval used an obsolete or unusable endpoint. | The current catalog/adapter pins ArcGIS NFHL layer `28` and constructs the bounded export descriptor; the 2026-09-30 transport matrix still fails before an upstream image response, so browser source loading remains active `ISSUE-002`. | FEMA adapter, raster descriptor, or MapLibre source changes. |
| `HIST-006` `agent.data-bearing-map-policy` | Data-bearing map routes could be rejected by the map-only policy boundary. | WorldCover and Overpass route/policy fixes passed focused regression coverage and reached their correct provider/render boundaries. | Capability domains, policy, or route compilation changes. |
| `HIST-007` `quality.pyright-strict` | The repository strict gate reported 46 diagnostics and `PYRIGHT-STRICT` was `FAIL`. | T0-01 explicitly narrowed the invalid-coordinate branch, the full `app/server/pyproject.toml` run reports 0 errors, and the related regression file passes 9 tests. See the T0-01 static-quality report. | Python typing, project configuration, or source changes. |
| `HIST-008` `ui.settings-provider-access.credential-lifecycle` | Controlled unreadable-credential and API-failure states were unverified; the exploratory model-card check used a stale selected-model context and did not wait for completion. | The T1-10 report records passing masked save/clear, blank/invalid draft, unreadable-key, failed-update, and selected-model browser checks plus 38 backend and 33 Angular tests. A missing success-path UI refresh was repaired. | Settings credential display/save/clear behavior, selected-model response parsing, or model-selection UI changes. |
| `HIST-009` `backend.agent.native-loop.tool-boundary` | Excluded capabilities could be re-executed; truncated tool batches left call IDs unanswered or mis-paired; cancellation left sibling tool handlers running; model filters overrode route filters; embedded observations were not marked untrusted. | The 2026-10-18 runtime audit records in-memory reproductions, fixes, failing-before/passing-after regressions, 1,091 backend unit tests, Ruff, and strict Pyright passing. Unit/synthetic only; no live-provider or browser gate is promoted. | Agent loop, policy engine, tool binding, or native prompt changes. |
| `ISSUE-003` (closed 2026-09-23) `backend.api.sync-chat-turn` | Historical live timing evidence recorded 409 while a chat turn was running; a valid completed event also failed strict response hydration. | The T1-06 report records live `200/202/409/404/503`, a genuine active-run conflict, 404 preflight with no run, safe 503 detail, and the terminal-hydration regression repair. | `/api/chat/turn`, run lifecycle, or terminal-event serialization changes. |

## Validation debt

Validation debt is a priority list for future testing, not a defect list. An
entry may remain `UNVALIDATED` or `BLOCKED` without implying that the feature is
broken.

| Component | Current confidence | Missing validation | Priority | Next validation action |
| --- | --- | --- | --- | --- |
| `providers.gdacs-disaster-events` | `WORKING` | Live retrieval (439 events worldwide over 7 days) and a live agent run on 2026-11-11: "current GDACS alerts in Southeast Asia" executed `gdacs_disaster_events`, mapped 24 alerts with attribution and the reported-point caveat, and reached `render_observed: ready`. Enabled by default. | `LOW` | Re-run with a flood-footprint follow-up once event polygons are fetched. |
| `providers.geoboundaries-admin` | `WORKING` | Live agent runs on 2026-11-11 ("earthquakes in each Italian region in the last 30 days") fetched ADM2 (20 regions), joined USGS or EMSC events with `spatial_join`, and rendered a shaded choropleth with `render_observed: ready` (EMSC counts matched an independent check: Valle d'Aosta 33, Friuli Venezia Giulia 25, Abruzzo 19). Enabled by default. | `LOW` | Watch map-session size: 20 polygons make a ~5 MB `map_prepared` event (see ISSUE-010). |
| `providers.jrc-surface-water` | `WORKING` | Live agent run on 2026-11-11 ("surface water around Lake Chad since the 1980s") chose `jrc_surface_water_change`, rendered through the tile proxy (37k non-transparent pixels) with `render_observed: ready`, and disclosed that the record starts in 1984 and is imagery only. The provider declares a `period_composite` covering 1984–2024. Enabled by default. | `LOW` | — |
| `providers.gebco-bathymetry` | `BLOCKED` | Not added. On 2026-11-11 every GetMap to `wms.gebco.net/mapserv` (both layer generations, WMS 1.1.1/1.3.0, PNG/JPEG) either failed inside MapServer (`msSaveImageGDAL(): General error`) or leaked a literal `Content-Type` header into the image body, which browsers cannot decode. | `LOW` | Re-probe the WMS; add the manifest only when GetMap returns a clean image, without a proxy workaround. |
| `agent.evidence-geometry-ops` | `PARTIAL` | `spatial_join` (count, within and within_distance) ran live inside the agent loop and fed a rendered choropleth; `area`, `buffer` and `overlay` ran live on 2026-11-11. Ordered buffer → clip completion over geoBoundaries and EMSC rendered live on 2026-12-06; input-scoped area/buffer and buffers around resolved places are unit-validated (Overpass was down). | `MEDIUM` | Run a live buffer/overlay workflow (for example schools within 2 km of flood zones). |
| `agent.capability-routing.live-language` | `PARTIAL` | Numeric elevation is disabled by licence opt-in and its SRTM alternative times out; F-19 explicit USGS time ranges; F-13 narration wording and radar browser acknowledgement; Overpass reliability; remaining route aliases and semantics and other live catalog families stay open. Census and imagery now pass live (2026-10-19). | `HIGH` | Decide on the elevation opt-in, then execute the remaining rows using the exact configured lane and browser-authoritative source/render evidence. |
| `agent.capability-discovery.inventory` | `VALIDATED` | No current gap in the bounded 50-candidate discovery-only slice. | — | Re-run after catalog pagination, runtime-budget, or discovery-route changes; keep provider and map-render boundaries separate. |
| `agent.intent-driven-discovery` | `MEDIUM` | Single exact lane only; no completed multi-source analysis or non-weather/seismic dataset coverage; image upload validated on one vision lane only. The 2026-10-20 branch audit reached Open-Meteo and EMSC capability descriptions, but HTTP 503 from the selected model provider blocked retrieval and rendering. | `MEDIUM` | When the configured provider is healthy, complete a multi-source request through retrieval and render; then test another model lane and the non-vision attachment path. |
| `testing.complete-live-matrix` | `PARTIAL` | FEMA scale-dependent composition, F-19, Overpass reliability, and remaining provider, coverage, multilingual and recovery rows; Tier 5 `T5-11`/`13` and Tier 4B are UNRUN. | `HIGH` | Supply approved Tier 4B lanes and resolve the T5-13 theme, then continue the separate route/Tier 4 gaps with exact-lane browser evidence. See 2026-10-19 report and recovery slice, perf/a11y slice. |
| `model.provider-parity.openai-ollama` | `BLOCKED` | Provider-specific continuation and structured-output evidence. | `HIGH` | Supply the approved service/credential boundary and run each lane independently; never silently substitute. |
| `providers.credentialed-and-local-source-access` | `PARTIAL` | OpenTripMap and local snapshots/feeds are unconfigured; F-25 (`openmeteo_elevation` map/contract mismatch). | `LOW` | Configure remaining sources only when approved. |

## Update boundary

When evidence changes, update the smallest affected component row, issue, or
validation-debt entry. Keep active defects out of the resolved section, keep
validation debt separate from defects, and link to the detailed report that
establishes the conclusion. The invariant is:

> `project_status_ledger.md` represents the canonical current operational
> state; detailed architecture and validation documents explain the contracts
> and evidence used to establish that state.
| `ci.hosted-exact-head` | `VALIDATED` | Hosted CI result for an exact pushed branch head. | GitHub Actions push run 39161534103 completed successfully with all four standard jobs green for implementation/evidence commit `develop@c09763096d1f4aa1b9a31e37a88e4c16b0b9716c`. The run is paired with this exact pushed SHA. | Hosted CI is tied to the recorded evidence SHA and does not substitute for live-provider/render evidence. | — | 2026-10-18 | hosted CI | [gate status](validation/gate_status.md), EEA validation report, sanitized hosted workflow result, [GitHub Actions run 39161534103](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/39161534103) | Recheck hosted CI on the exact SHA after the next implementation or evidence push; keep the source SHA and workflow conclusion paired. |
| `ci.hosted-exact-head.2026-10-19` | `VALIDATED` | Hosted CI result for the 2026-10-19 leftover-remediation commit. | GitHub Actions push run 39212579230 passed all four standard jobs for `develop@c0da6dc739d331714060040b86b58b085a01f45e`. | Tied to that SHA; the evidence-only ledger commit that follows needs its own run. | — | 2026-10-19 | hosted CI | [gate status](validation/gate_status.md), 2026-10-19 report, [GitHub Actions run 39212579230](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/39212579230) | Recheck hosted CI after the next implementation push. |
