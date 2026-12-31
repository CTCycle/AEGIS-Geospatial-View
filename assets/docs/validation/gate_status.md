# Native Agent Validation Gate Ledger

Last updated: 2026-12-31

Current tool-by-tool coverage is in the [project status ledger](../project_status_ledger.md) under "2026-12-26 · End-to-end tool audit", with a follow-up of 2026-12-28. The latest release checks are there under "2026-12-31 · Release 1.2.0 validation". The entries below are earlier gate records.

## 2026-12-07 pre-release audit (`develop@84523a3b`)

**NO-GO.** The audit used the Windows venv, a disposable SQLite database, the
production Angular bundle served by FastAPI on loopback, Chromium, and the
installed Ollama model `qwen3.5:2b`. Controlled browser fixtures and direct
provider samples have distinct limits. The baseline
[hosted CI run](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/47814225765)
failed on ten strict Pyright diagnostics. The local fix cleared those
diagnostics. Hosted status belongs to the original commit.

| Severity | Reproduction and expected behavior | Observed result and disposition |
| --- | --- | --- |
| Critical dependency advisory | Load a third-party MapLibre basemap style with its source attribution. The attribution surface needs the patched sanitizer. | Locked MapLibre 4.7.1 was in the affected range of [CVE-2026-85061](https://github.com/advisories/GHSA-jrc7-96c5-q579). Upgraded to 5.24.1 and adopted its canvas context option. Live OpenStreetMap and marker rendering, build, type check and 359 Karma tests passed. |
| High | In a new chat ask for one marker at latitude 41.8902, longitude 12.4922 on OpenStreetMap with no data overlays. A successful answer requires a visible marker. | The baseline fallback stored no route target, sent only `set_viewport` and completed with zero overlays while claiming a single marker. The fixed fallback carries the stated target. Browser replay completed with one visible marker, correct coordinates and OpenStreetMap attribution. |
| High | Ask for USGS M7+ earthquakes near Noto Peninsula, Japan, January 1–2, 2024. The day range should reach provider selection as dates. | The location tool rejected “2, 2024” as a coordinate. The fixed replay reaches geographic resolution and asks for a more specific target. The AEGIS USGS adapter independently returned the M7.5 Noto event. |
| High | Request NYC tract boundaries over `[-74.1, 40.6, -73.7, 40.9]`. Disclose a result that reaches the server cap. | The adapter reported 2,000 records without truncation while upstream counted 2,464. The patch returns partial coverage and a warning. A live replay returned the bounded polygon set in 6.37 s with the warning. |
| High | Send an invalid settings document or a credential map with an invalid entry after a valid one. Expect a safe validation error and zero credential writes. | The baseline reflected rejected input in HTTP 422 responses and the settings service could change an earlier credential before returning a client error. Regressions cover redaction and validation before writes. The HTTP redaction was also verified over loopback. |
| Medium | Compare the deterministic map canvas and layer panel with their committed Chromium baselines. | Stable run: 3,512 canvas and 8,860 page pixels exceeded the configured tolerance. The map points, controls and attribution were still visibly present. The same deltas occurred across the MapLibre update. The baselines and tolerance were preserved. |
| Medium | Repeat the same geocoding query through the standalone Nominatim adapter. A fresh cached result should avoid another provider request. | The adapter had written fresh entries without reading them. The fix and regression include cached empty responses. |

### Provider and quality gates

- The credential-inclusive smoke matched all 35 registered providers in 41.5 s
  (19 pass, 2 fail, 14 skip). Some passes establish only an empty or descriptor
  response. The strict production catalog audit checked 94 entries with zero
  warnings or errors. Credentialed and configured sources require an
  appropriately provisioned run.
- Independent upstream controls returned Overpass HTTP 502, EEA WMS HTTP 503,
  and a GDACS read timeout after 16.71 s. Overpass and GDACS also failed the
  adapter smoke deadline. ESA advertised the configured WorldCover layer.
  Eurostat returned 433.6 persons/km² for Lombardia in 2023. The AEGIS USGS
  adapter returned one historical M7.5 event at 137.271°E, 37.4874°N and
  10 km depth with the historical time and minimum-magnitude filters applied.
- Build and frontend-state tests passed (19/19), as did TypeScript, Ruff,
  strict Pyright, the SQLite migration checks and OpenAPI parity. The stable
  controlled browser run had 33 passed, 2 failed and 1 skipped. An earlier
  browser run overlapped the writing of `dist` and has contaminated results.
- npm re-audit cleared the critical MapLibre entry. Nine production package
  findings remained (two high and seven moderate), including Angular Router
  SSR advisories for a browser-only SPA and transitive Zod. The Python lock
  updates Certifi and Pillow. Open dependency advisories still require
  applicability and upgrade review.

### Runtime and architecture

- The native loop, typed tool boundary, persisted run lifecycle and browser
  render acknowledgement give the workflow observable checkpoints. The loop
  and route normalizer remain large and mix policy, interpretation and
  recovery. The legacy NDJSON wording in the run service should be reconciled
  with the mounted WebSocket transport. Dependencies without direct imports
  were removed on 2026-12-15.
- All 26 one-shot HTTP assertions passed, including six concurrent creation
  requests with separate conversation reloads and invalid input, missing
  resource and contract responses. In a 25-request warm loopback sample, median
  and p95 were 4.1/7.0 ms for health, 37.6/55.0 ms for conversation listing and
  80.6/93.4 ms for catalog. A catalog read transferred 555,234 bytes
  uncompressed. In a separate 40-read sample the server used 1.95 CPU seconds
  over 2.81 s and working set grew by 1.1 MiB. This short run cannot establish
  a memory trend. The patched Angular build took 17.94 s and produced 1.76 MB
  initial raw assets, about 404 kB estimated over the wire.
- Browser navigation reached Search, Geodata and all eight Settings panels.
  Geodata showed 94 entries and returned 15 NASA layers with the Layers filter.
  A 390 px viewport shows the desktop-only gate. Keyboard and browser
  accessibility checks are representative, with assistive technology still
  unverified. Screenshots, traces and browser XML from that run were local
  scratch and are not retained.

### Release gates still open

- Run hosted CI on the exact candidate and reproduce the visual checks with
  the reference browser and rendering environment.
- Complete live workflow replay on supported model lanes, including named-place
  disambiguation, Paris/Louvre refinement, POI, hazards, socioeconomic data,
  multiple layers and data sources, and provider-failure handling. A public
  endpoint response alone does not close these gates.
- Exercise credentialed providers, representative live raster and vector
  layers, camera and transit, long sessions and sustained resource use.
  Validate the Windows delivery path and configuration on a clean machine.
  This audit used defensive code review and benign negative-path tests.

## 2026-11-06 agent-loop reliability re-run after remediation R11 (`develop@cf6447ec`)

The after-r6 report compares baseline through `cf6447ec` on the exact lane `opencode-go / deepseek-v4.1-flash` (26 judged runs plus 8 probes, no 429, no data-provider rate limit).
- Live UI **PARTIAL**: 15 PASS / 1 FAIL (fail: S16, no closest alternative layer); obligations 66 / 67 (r5 63). Firm false successes 0, misleading answers 0, invalid tool calls 4, tokens 727k in (lowest so far).
- Fixed: S14, S15 and S12-T5 fallback-text regressions (2 of 2 samples each); S12-T3/T4 correct in both samples ("Vienna is warmer — by 2.7 °C"). No regression against r5.
- Open: S16 O1; S13 cost (82.5k tokens, 3 invalid calls); disclosure gaps for plotted-event truncation. R6 rate-limit recovery still unexercised live.

## 2026-11-06 agent-loop reliability re-run after remediation R9-R10 (`develop@10678b20`)

The after-r5 report compares baseline through `10678b20` on the exact lane `opencode-go / deepseek-v4.1-flash` (26 judged runs, no 429, no data-provider rate limit).
- Live UI **PARTIAL**: 12 PASS / 4 FAIL (fail: S12, S14, S15, S16); obligations 63 / 67 (r4 63). Firm false successes 0. Invalid tool calls 4 (r4 6). Tokens 742k in (best so far).
- Fixed: S13 unrelated IMERG fetch (2 of 2), S09 unrequested maps (T2 66.9k tokens), S12-T4 on the judged run (probe failed: T3 discovery dead end, T4 fallback).
- New regressions (intermittent, 1 of 2 samples each): valid answers replaced by fallback text in S14 ("did not match the verified results") and S15 ("Not delivered: the name of the place at ."), S12-T5 "Not delivered: the place Prague" with the map on Prague.

## 2026-11-06 agent-loop reliability re-run after remediation R7-R8 (`develop@a23254e4`)

The after-r4 report compares baseline, `6c954aea`, `6e3404c8`, `080cc59a` and `a23254e4` on the exact lane `opencode-go / deepseek-v4.1-flash` (26 judged runs, no 429, no data-provider rate limit).
- Live UI **PARTIAL**: 13 PASS / 3 FAIL (fail: S12, S13, S16); obligations 63 / 67 (61 in r3). Firm false successes 0. Invalid tool calls 6 (r3 4). Tokens 779k in.
- Fixed: S08-T2 (answers, 2 of 2 clean samples), S16-T2 (no loop, 2 of 2), S03 (street-level framing). Not fixed: S12-T4 (irrelevant "Top results" answer, 68k tokens). New: S13 unrelated IMERG fetch back, S09 unrequested maps and 101k-token T2.

## 2026-11-06 agent-loop reliability re-run after remediation R4-R6 (`develop@080cc59a`)

The after-r3 report compares baseline, `6c954aea`, `6e3404c8` and `080cc59a` on the exact lane `opencode-go / deepseek-v4.1-flash` (26 judged runs, no model-provider 429, no data-provider rate limit, so R6 rate-limit recovery was not exercised live).
- Live UI **PARTIAL**: 12 PASS / 4 FAIL (fail: S03, S08, S12, S16); obligations 61 / 67 (57 in r2). Fixed: S02, S06, S08-T1, S10-T2. Invalid tool calls **4** (r2 10). Firm false successes 0.
- New regressions: S08-T2 returns "model returned no answer text" (2 of 2 samples), S12-T4 gives an irrelevant answer at 82k tokens, S16-T2 intermittent repetition loop (1 of 2). Not fixed: S03 framing. Tokens 781k in (871k).

## 2026-11-06 agent-loop reliability re-run after remediation R1-R3 (`develop@6e3404c8`)

The after-r2 report compares baseline, `6c954aea` and `6e3404c8` on the exact lane `opencode-go / deepseek-v4.1-flash` (26 runs, no model-provider 429).
- Live UI **PARTIAL**: 12 PASS / 4 FAIL of 16 scenarios (baseline 7 / 9, first re-run 11 / 5); obligations 57 / 67 (51, 58).
- False-success gate (target 0): **PASS**, 0 firm (S15 fixed). Partial misleading statements: S08-T1 names a wrong place ("Earthquakes, Waitaki District"), S16-T2 says a radar layer was removed that never existed.
- Invalid tool calls **10** (first re-run 3, baseline 6): regression across S02, S08-T1, S10-T2, S12-T4, S13, S16-T1. S02 flipped to FAIL (1 / 5 obligations, 195k tokens). S10-T2 "World" target rejection unchanged. Cross-turn reuse 6 / 6.

## 2026-11-06 agent-loop reliability re-run (`develop@6c954aea`)

The after report re-runs the frozen 16-scenario suite from the baseline on the exact lane `opencode-go / deepseek-v4.1-flash` (built-in browser, fresh conversation per scenario).
- Live UI **PARTIAL**: 11 PASS / 5 FAIL of 16 scenarios (baseline 7 / 9); obligations 58 / 67 (51 / 67).
- False-success gate (target 0): **FAIL**, 1 firm (S15: the "what place is that" half of a coordinate request is dropped and reported complete; baseline 3) plus 1 partial (S10-T1: the answer says all 205 events are on the map, 25 are).
- Invalid tool calls 3 (6); unnecessary renders 1 (5); redundant provider calls 1 (3); cross-turn reuse 6 / 6; tokens 818k in (976k); `provider_rate_limited` 10 of 36 runs (9 of 36).
- New regression: S10-T2 presentation contract rejects a global ("World") target, 140k tokens, map not updated. Open: S03, S06, S13, S16 (see the report).

## 2026-11-05 tool-catalog audit (`develop@11cbb497` + working tree)

The audit report ran 66 scenarios (78 turns) over the exact lane `opencode-go / deepseek-v4.1-flash` plus four browser conversations.
- Catalog coverage (70 capabilities): **30 PASS / 4 PARTIAL / 12 FAIL / 5 BLOCKED (external) / 19 SKIPPED** (no key, disabled or local source). PASS is selection plus a candidate map or text answer; browser render verification covers only the turns listed in the report.
- Native tools: route, resolve, discover, describe, execute, apply_map_plan, inspect_evidence, transform_evidence and measure_geospatial exercised; `search_conversation_history` not triggered.
- Loop reliability: **fixed** a route-call gateway rejection that failed whole conversations (ISSUE-008); 34 of 36 turns completed afterwards, the other two were 120 s provider stalls.
- Follow-up fix: non-rendering sources (PVGIS, SoilGrids) are now reachable under `both` routes (router preference plus a deterministic route downgrade); 1486 unit tests pass (4 environmental failures), pyright strict 0 errors on the changed files (ISSUE-009).
- Open: location-resolution and view-framing defects, provider latency tail and 429 backoff, query-token strictness (ISSUE-009).

## 2026-11-03 Wave 3 live validation (`develop@d4f4c1e2`)

The [live evaluation summary](live_eval_20261103_wave3.md) re-runs the Wave 2 non-PASS turns and adds the Wave 3 framing, forecast-window, H-03 and discovery checks on OpenCode Go `deepseek-v4.1-flash` and `beam-free`, and runs the graded runner on both.
- Live UI **PARTIAL**: DeepSeek 11 PASS / 3 PARTIAL / 5 FAIL / 2 BLOCKED of 21 turns; Beam Free 9 / 6 / 9 / 1 of 25 (turn sets differ from Wave 2, see the summary).
- False-success gate (target 0): **FAIL**, 2 (DeepSeek: a Brandenburg Gate request completed `goal_satisfied` on the Berlin map, stored-completion only; Beam: a recap claiming a magnitude filter that was never applied).
- Graded runner (`--no-render`, 28 matrix plus 10 holdout scenarios): DeepSeek 27 pass / 11 fail (Wave 2: 25 / 13, no regression), Beam 23 / 15 (22 / 16, three pass-to-fail regressions from unexposed-tool calls); no false-success flag; a per-model baseline is proposed in the untracked QA folder, not applied.
- Route revision (M-01): **PASS**, 9 of 9 revised runs record `outcome: revised` (5 still failed for other reasons). Forecast window (M-05): **PASS** (calendar-day evidence per target). H-03 Tokyo M>15: **PASS** on both (`unsupported_request`, no loop). Beam magnitude-filter follow-up: **FAIL**, honest.
- Framing (M-03): **FAIL** for "Show Paris and Berlin" (one city framed, `targets_in_view` absent without markers); **PASS** for the Lugano/Milan, Rome/Milan and Zurich/Geneva marker maps.
- Discovery: Madrid maximum temperature **PASS**; dated GIBS imagery **FAIL** (raster evidence has no temporal coverage, map rejected); cloud cover **PARTIAL** (data fetched, generic answer).

## 2026-11-03 Wave 2 live validation (`develop@740792f4`)

The [live evaluation summary](live_eval_20261103_wave2.md) re-runs the Wave 1 non-PASS turns and the Wave 2 scenarios on OpenCode Go `deepseek-v4.1-flash` and `beam-free`, and runs the graded runner on both.
- Live UI **PARTIAL**: DeepSeek 7 PASS / 6 PARTIAL / 3 FAIL / 2 BLOCKED of 18 turns; Beam Free 8 / 5 / 11 / 0 of 24 (turn sets differ from Wave 1, see the summary).
- False-success gate (target 0): **PASS**, 0 on both models; six borderline framing or window claims are listed in the report and not counted.
- Graded runner (`--no-render`, 28 matrix plus 10 holdout scenarios): DeepSeek 25 pass / 13 fail, Beam 22 / 16; no false-success flag; no baseline recorded, so the gate checks false successes only.
- Worldwide earthquake render: **PASS** on both models (ack `ready`). H-04 place resolution: **PASS** (incorrect reuse 0), one DeepSeek clarification and one Beam tool-failure turn. M-02 per-target windows: **PARTIAL** (route correct; provider returns one rolling 24 h window).
- Route revision (M-01): **FAIL**, 13 of 13 revised runs ended failed (the revision routing call raises); Beam is the most exposed.

## 2026-11-03 Wave 1 live validation (`develop@6880a510`)

The [live evaluation summary](live_eval_20261103_wave1.md) re-runs the 2026-11-02 replay set plus four Wave 1 regressions on OpenCode Go `deepseek-v4.1-flash` and `beam-free`.
- Live UI **PARTIAL**: DeepSeek 18 PASS / 4 PARTIAL / 4 FAIL / 2 BLOCKED of 28 turns; Beam Free 4 / 5 / 10 / 1 of 20 turns (baseline DeepSeek 20 / 3 / 3 / 1 of 27; Beam round 2 7 / 7 / 5 / 0 of 19; turn sets differ, see the summary).
- False-success gate (target 0): **FAIL**, 2 on Beam Free (a filter follow-up reported as applied while the map still showed every event; one root cause). The H1 replay no longer claims unrendered markers on either model.
- Worldwide earthquake evidence request: **FAIL** on both models. The server rejects `map.render_ack` and the run ends `render_timeout`; the UI stayed responsive.
- Raster ack: **PASS** for large-area GIBS imagery (`ready` after the source loaded); the failing-tile branch is **UNRUN** live.
- Two-city forecast scope: **FAIL**/honest gap on both models; no two-city map was produced.

## 2026-11-02 agentic reliability slice (`develop@c2b10b8f` + working tree)

The reliability report adds progress-aware stuck detection, honest partial outcomes, explainable discovery, evidence-inheriting completion, catalog-entity routing (AG-10 root cause), forward forecast windows, country masks and area lowering, per-target map coverage, render-timeout retry and server evidence-map recovery.
- Local gates **PASS**: 1,330 backend tests, strict Pyright, Ruff, 309 Karma specs, production build, and 10 trajectory scenarios (four replay browser failures and fail on `HEAD`).
- Live UI **PARTIAL**: DeepSeek 20 PASS / 3 PARTIAL / 3 FAIL / 1 BLOCKED of 27 turns, with runs stored `failed` down from 37 % to 11 %. Beam round 2: 7 / 7 / 5 / 0 of 19 re-run turns, with `failed` down from 59 % to 11 %.
- Not re-run live: the unscoped-country bbox fix (Beam E-t1/S08-t1).

## October 23–24 agentic-loop continuation (`loop-dev`)

The audit report and scenario evidence record inherited baseline failures, fixes, and new exact-lane browser runs. Local deterministic gates are **PASS**: 1,184 backend tests, strict full-server Pyright, Ruff, 304 frontend tests, production build, and strict production manifests. Live distance, two-city weather/render, earthquake-to-weather investigation, sampled rainfall with calendar-day windows, map opacity/visibility and no-ack timeout have direct evidence. The full audit remains **PARTIAL**; provider parity, all screenshot-policy combinations and comprehensive live rendering faults are not promoted. Hosted CI is **UNRUN** for this branch (the current push trigger covers main/develop). The user reboot on October 24 is recorded separately from task-owned runtime cleanup; saved history and map were restored through the UI. Panned-view earthquake retrieval remains **PARTIAL**: the correct viewport and resolver exposure did not lead to execution in the long live chat. Nearest-pharmacy results now fit a distinguishable display extent while provider query minimums remain unchanged. Historical gate counts below remain unchanged.

The 2026-10-19 F-19 / T4-09 slice closes F-19 (the USGS adapter now queries the catalog for explicit dated ranges; live Japan 1-7 March 2024 renders, Perth is an honest valid-empty; a full-month Japan query timed out once on upstream latency) and passes `T4-09` (exact OpenCode Go lane, multi-call tool continuation through render; reconstructed acceptance, LOW confidence). It fixes three defects (per-provider deadlines dropped inside agent runs, date-only temporal scopes always failing the completion check, stale live-test import and table-count assertions) and found F-26 (date text parsed as coordinates), since fixed: text coordinate search now skips pairs preceded by a month name, covered by a parametrized unit test (not re-run live). `T4-10` to `T4-13`, `T5-11` and `T5-13` stay `UNRUN`. 1,140 backend unit tests, Ruff, strict Pyright and the strict manifest audit pass.

The 2026-10-19 Tier 5 accessibility and performance slice authors the missing contracts and passes `T5-10` (axe-core over nine views at desktop width plus keyboard focus; nine accessibility defects fixed) and `T5-09` (API p95 under 30 ms, 368 kB initial transfer, Rome and Naples renders). `T5-11` and `T5-13` stay `UNRUN`; Tier 4B is unchanged.

The 2026-10-19 Tier 5 recovery slice passes `T5-04` (model outage via rejected credential and provider outage via unreachable Open-Meteo URL, both with honest failure, the last map preserved and recovery), `T5-05` (real kill with runs in flight; the existing startup resume requeues them and a browser reconnects and renders; no defect) and `T5-06` (11 repeated location runs, no leaked slots, flat memory). It extends `T5-07` to the stream and job entry points, where a defect was found and fixed (raw validation text in a 200 stream event; jobs accepting invalid input), and confirms F-13 live (RainViewer radar renders with accurate narration). `T5-09`, `T5-10`, `T5-11`, `T5-13` and Tier 4B stay `UNRUN`; the Census cartographic-boundaries descriptor gap is documented as a `T4-03` dependency.

The 2026-10-19 leftover and Tier 5 slice fixes and revalidates the Census timeout (live Chicago tracts now render; generalized TIGERweb query, 20 s to 3 s), the imagery `temporal_scope_applied` failure (live Rome satellite view renders), F-13 point-scope routing, F-25, and failed-materialization rollback, and opens six Tier 5 gates (reconstructed mapping, LOW confidence): `T5-01`, `T5-02`, `T5-03`, `T5-07`, `T5-08` and `T5-12` (hosted CI run 39212579230 on the pushed commit `c0da6dc7`, four of four jobs) are `PASS`. It also found and fixed a malformed-input defect (over-long chat message returned 404 instead of 422). 1,128 backend unit tests, Ruff and strict Pyright pass. F-19, Overpass reliability, numeric elevation (licence opt-in), T4-03/T4-05/T4-06/T4-07 and Tier 4B remain open for the reasons recorded there.

The 2026-10-18 credentialed-provider follow-up fixes F-21 through F-23. OpenAQ is map-renderable and discoverable for station/sensor queries; TomTom incidents satisfy queried-bbox scope; TomTom flow is typed as raster and uses a valid proxied path. All three render in Rome with accepted map.render_ack. T4-07 remains PARTIAL because OpenTripMap has no key. 1,113 backend unit tests, Ruff and strict Pyright pass.

The 2026-10-18 raster follow-up closes T3-15 as PASS: EEA END-2022 renders in Milan with attribution, spatial scope, 1,584 visible raster pixels and accepted acknowledgement; a complete observed lifecycle records 41 EEA proxy requests, zero direct EEA requests and zero dropped events. Chicago rejection preserves the committed Milan map; GBIF add/remove passes. T3-07 and RASTER-LIVE are PASS after the FEMA relay retry follow-up: ESA renders and FEMA renders in two live runs once transient official-relay 500s are retried. The earlier EEA report remains historical evidence.

Historical status at the time of the 2026-10-18 F-12/credentials/vision follow-up: Tokyo city resolution, Windy adapter handling, vision capture semantics, and out-of-coverage alternative handling were fixed. The later credentialed-provider follow-up resolves F-21 through F-23, and the current T3-18 and VISION-INSPECT passes are recorded in their latest reports. T4-07 remains PARTIAL because OpenTripMap has no key.

The 2026-10-18 tool-interaction campaign inventories all 10 native tools and 68 catalog capabilities, runs about 32 exact-lane browser workflows, and fixes 12 reproduced defects. Its recorded T3-18 PASS remains current; its VISION-INSPECT PARTIAL and T4-07 BLOCKED snapshots were superseded by later follow-ups (VISION-INSPECT PASS; T4-07 PARTIAL).

At the time of the 2026-10-17 follow-up, Census timed out, elevation was disabled, imagery temporal completion failed, and EEA returned upstream 404; VISION-INSPECT was then UNRUN. The 2026-10-18 EEA END-2022 validation and vision follow-ups supersede those EEA/vision statuses; Census, elevation, and imagery remain PARTIAL.

The 2026-10-17 T3-17 ordering follow-up closes the gate as `PASS`: exact-lane three-layer Open-Meteo/GIBS/GBIF composition, ready render acknowledgements and raster pixels, keyboard ordering with visible stack changes, independent opacity, both selective-removal directions, and retained order across map updates passed. `T3-18` subsequently passed on 2026-10-18.

This is the canonical current-status source for the native-agent loop,
geospatial routing, durable map presentation, browser recovery harness,
provider lane, migrations, and hosted-CI boundary. Status values are limited
to `PASS`, `PARTIAL`, `FAIL`, `BLOCKED`, and `UNRUN`.

2026-09-19 live-browser diary checkout: `77bf7e999a58a53fd6fbe99bee5c01b5d96060dc` on `loop-dev` (working tree; not committed or pushed).
Prior native-agent final tested repository head: `a33642a29c4353a760aac34bf1234b8121211da6` on `develop`.
Production behavior commit: `558f1966afc3cef4b6e755d4edfdc87dfd258c11`;
the final tested head adds only controlled-harness evidence capture and
documentation reconciliation.

## Comprehensive validation campaign

The long-term Tier 0–5 campaign is defined in the
[validation strategy](strategy.md). The dated ancestor reports remain
historical evidence. The current Tier 0 reconciliation was run on `develop`
from starting SHA `7e8b10d58aebf21f194a74bcc2307f9d8e08f15c` with isolated
data/cache roots; the complete package is the
current Tier 0 report.
The
Tier 1 application-foundations baseline
remains historical evidence at exact `loop-dev` commit
`c615c5799e1d5fb01e0af0eccaab5c6490d554c0`. The latest focused continuation is
the T1-02 report
on the `develop` working tree based at `8375fe071823e7f844f6bb125d86d6ebf36b3110`.
Its five fingerprinted source files were subsequently committed at
`35d04f8399d0166d1a134ad9f45931bc15efda91`; the historical T1-02 test
boundary remains the originally reported working tree. The 2026-09-23
T1-03 report
continues from that clean `develop` commit with one fingerprinted transcript
spacing repair.
This campaign ledger is orthogonal to the native-agent rows below: a native
gate can pass while its broader application-foundation slice remains partial.

| Tier | Focus | Slice count | Campaign status | Evidence / hand-off |
| --- | --- | ---: | --- | --- |
| Tier 0 | Environment, schema, current-HEAD reconciliation | 5 | `PASS` | The 2026-09-22 Tier 0 reconciliation passed all five on its tested boundary. The current-head recheck found and fixed the launcher's inherited `AEGIS_DATA_DIR` precedence; the fresh/warm data-root subset and the full functional startup safety boundary pass. The unavailable historical timing comparator is recorded as non-gating. |
| Tier 1 | Application foundations | 12 | `PASS` | [Tier 1 checklist](tier1_application_foundations.md), T1-10 continuation, T1-09 continuation, T1-07 continuation, T1-06 continuation, T1-03 continuation, and T1-02 continuation; 12 `PASS`. The 2026-09-21 baseline ledger remains historical. |
| Tier 2 | Core agent workflows | 7 | `PASS` | `T2-01`/`T2-02`/`T2-03`, `T2-05`/`T2-06`/`T2-07`, and the 2026-09-25 `T2-04` inventory run are `PASS`. The bounded inventory completed five pages and 50 unique candidates under the approved isolated `max_model_calls=6` budget. See the T0/T2 follow-up, inventory trace, and browser evidence. |
| Tier 3 | Rendering and geospatial feature families | 18 | PASS | 18 gates PASS, including T3-07 and T3-15. EEA request capture, accepted render and lifecycle pass; ESA passes; FEMA renders after bounded retry of transient official-relay 500s (retry follow-up). See raster follow-up. |
| Tier 4A | Ingestion, local sources, optional integrations | 8 | `PARTIAL` | T4-01/T4-02/T4-04/T4-08 PASS; T4-03/T4-05/T4-07 PARTIAL; T4-06 BLOCKED. 2026-10-17 report, 2026-10-18 T4-07 follow-up, credentialed-provider follow-up. |
| Tier 4B | Model-provider parity | 5 | `PARTIAL` | `T4-09` (exact OpenCode Go lane) `PASS`; `T4-10`-`T4-13` `UNRUN`: no approved credentials or local Ollama. Never substitute provider or model. Report. |
| Tier 5 | Recovery, races, difficult boundaries, hosted CI | 13 | `PARTIAL` | Opened 2026-10-19 under a reconstructed ID-to-theme mapping (LOW confidence): `T5-01` to `T5-10` and `T5-12` PASS; `T5-11`/`T5-13` UNRUN. Perf/a11y report. Report, recovery slice. |

Campaign-slice status is 58 PASS, 3 PARTIAL, 1 BLOCKED, and 6 UNRUN of 68 slices (the Tier 5 passes are reconstructed at LOW confidence; before 2026-10-19 the roll-up was 46 PASS, 3 PARTIAL, 1 BLOCKED, 18 UNRUN). These are latest per-slice classifications across their linked source boundaries, not a common-commit campaign result. Tier 0 is PASS for functional Windows startup; Tier 1 is PASS; Tier 2 has seven PASS slices; Tier 3 has eighteen PASS slices. T3-18 is PASS. See the current raster follow-up and the linked historical tier reports for scoped results.

The remaining campaign inventory is explicit: T3-15 is PASS after the 2026-10-18 browser request capture and lifecycle follow-up; T3-07 is PASS again after the FEMA relay retry. T4-09 passed on 2026-10-19 (the only live lane). T4-10 to T4-13 (4 UNRUN, one-lane-per-gate mapping; no credentials or local server) and T5-11, T5-13 (2 UNRUN; the 12-theme-to-13-gate cardinality mismatch is still unresolved) are the 6 UNRUN IDs. The Tier 3 PARTIAL gate is not part of the UNRUN count. T4-01 to T4-08 are mapped and classified by the 2026-10-01 T4A slice; failed-materialization rollback/cleanup was fixed and covered by regression tests on 2026-10-19.

The local T1-10 credential slice passed on
`develop@8e32f82e3f094e5fb17c3978fad69b9f80b7af0b`; its exact pushed-head CI
passed all four jobs. Tier 1 remains complete at 12 `PASS`. The current
Tier 2 passes `T2-01`/`T2-02`/`T2-03`, `T2-04`, and
`T2-05`/`T2-06`/`T2-07`. See the
2026-09-24 continuation
and 2026-09-25 direct-tool continuation,
plus the T0/T2 follow-up.

## Current ledger

### Current Tier 0 slice ledger

| Slice | Scope | Status | Verification date | Tested source boundary | Evidence |
| --- | --- | --- | --- | --- | --- |
| `T0-01` | Static quality | `PASS` | 2026-09-22 | `develop@afa608c8d5c53a34d0ce8da36e5fe5f47f689145` | Tier 0 final report |
| `T0-02` | Current SQLite migration/schema | `PASS` | 2026-09-22 | `develop@afa608c8d5c53a34d0ce8da36e5fe5f47f689145` | Tier 0 final report |
| `T0-03` | Legacy Settings migration | `PASS` | 2026-09-22 | `develop@afa608c8d5c53a34d0ce8da36e5fe5f47f689145` | T0-03 report |
| `T0-04` | Windows startup | `PASS` | 2026-09-28 | `develop@800e0568` plus current ledger reconciliation | T0/T2 follow-up report, timing results, safety harness | Fresh/warm readiness, simulated provider outage, changed-owner/PID-reuse protection, injected backend/frontend cleanup, canonical-state protection, and port cleanup pass. The historical before/after timing comparator is unavailable and is explicitly outside the functional gate. |
| `T0-05` | API composition and contract | `PASS` | 2026-09-22 | `develop@afa608c8d5c53a34d0ce8da36e5fe5f47f689145` | T0-05 report |

Tier 1 is `PASS`; Tier 0 is `PASS` for its functional boundary because the
unavailable historical Windows startup timing comparator is non-gating. The overall campaign is
`PARTIAL`: Tier 2 now has seven `PASS` slices; Tier 3 has eighteen current
`PASS` slices, including the 2026-10-17 T3-16 and T3-17 follow-ups, after the
exact-lane NOAA affected-zone and FEMA/ESA raster remediations and the
FEMA/ESA raster remediation. The 2026-10-18 FEMA relay failure was mitigated by a bounded retry: `T3-07` is `PASS`. `T3-08` is
now `PASS` after all 12 advertised GIBS cases met the browser acceptance boundary;
the repaired fire case uses provider-native `MODIS_Combined_Thermal_Anomalies_All`. `T3-09` is
`PASS`: the exact-lane Settings-API bootstrap and browser-authoritative RainViewer proof passed; the
fresh disposable runtime persisted the exact provider/model lane. Tier 4A is now `PARTIAL`
per the 2026-10-01 T4A slice:
`T4-01`/`T4-02`/`T4-04`/`T4-08` are `PASS`, `T4-03`/`T4-05`/`T4-07` are `PARTIAL`, and
`T4-06` is `BLOCKED` on the deterministic isolated boundary.
`T3-15` is `PASS`; `T4-09` is `PASS`; `T4-10`–`T4-13` and two Tier 5 gates remain
`UNRUN` (eleven reconstructed Tier 5 gates passed by 2026-10-19), and broader live/browser/provider
boundaries remain partial or blocked. Historical
source and controlled matrix boundaries are retained below. The prior exact validation
source/test commit `a1b4e43ff20ab8683f34c04e9ff78e59dc01f74f` passed all four
hosted-CI jobs in [run 35970154295](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/35970154295).

### Current Tier 1 continuation ledger

| Slice | Scope | Status | Verification date | Tested source boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- |
| `T1-02` | Frontend tab-local state | `PASS` | 2026-09-22 | `develop@8375fe071823e7f844f6bb125d86d6ebf36b3110` plus the source hashes recorded in the report; those source changes were later committed at `35d04f8399d0166d1a134ad9f45931bc15efda91` | T1-02 report, slice manifest, restored map controls screenshot | Preserve its original boundary; the current campaign hand-off is `T2-01`. |
| `T1-03` | Conversation lifecycle and history | `PASS` | 2026-09-23 | `develop@35d04f8399d0166d1a134ad9f45931bc15efda91` plus the transcript CSS source hash recorded in the report | T1-03 report, slice manifest, browser observations | `T1-10` is now passed; the current campaign hand-off is `T2-01`. |
| `T1-06` | Synchronous `/api/chat/turn` contract (route removed 2026-12-15) | `PASS` | 2026-09-23 | `develop@af663adaa5e14be3fcd7312e4bd230cca11f1b40`; source fingerprints are recorded in the report | T1-06 report, slice manifest, redacted live HTTP matrix | `T1-10` is now passed; the current campaign hand-off is `T2-01`. |
| `T1-07` | Historical background chat jobs (retired) | `PASS` | 2026-09-23 | `develop@3fd0c820c2d4de0fb06120b6feac80b199d57f26`; source fingerprints are recorded in the report | T1-07 report, slice manifest, exact-lane job, restart evidence, hosted-CI record | Historical PASS for the retired API; current asynchronous work uses persisted conversation runs. |
| `T1-09` | Settings navigation and drafts | `PASS` | 2026-09-23 | `develop@c090abd1ca9d6d78e82e798da9167b9d19b3fc23`; source fingerprints are recorded in the report | T1-09 report, slice manifest, source fingerprints, hosted-CI record | `T1-10` is now passed; the current campaign hand-off is `T2-01`. |
| `T1-10` | Credential lifecycle | `PASS` | 2026-09-23 | `develop@8e32f82e3f094e5fb17c3978fad69b9f80b7af0b`; source fingerprints are recorded in the report | T1-10 report, slice manifest, hosted-CI record | `T2-01` is the next campaign slice; the targeted model-selection regression does not expand the T1-11 boundary. |

### Current Tier 2 slice ledger

The 2026-09-25 follow-up used the exact configured OpenCode Go lane in
the isolated runtime. The provider probe passed after the final launcher restart.
Current browser run IDs, visible rendered states, acknowledgements, and
limits are in the T0/T2 follow-up browser evidence
and the earlier continuation evidence.

| Slice | Scope | Status | Verification date | Tested source boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- |
| `T2-01` | Plain and ambiguous locations; Springfield clarification; invalid-coordinate retention; Italian-context Milan request | `PASS` | 2026-09-24 (exact-lane browser; 155 local regressions pass) | `develop@77c5d67` plus scoped changes | continuation report, browser evidence, focused backend log, prior location evidence | Milan now asks between canonical Texas and Lombardy candidates; explicit Italy renders and receives visible acknowledgement. Springfield clarification and invalid-coordinate retention remain supported by the linked prior evidence. |
| `T2-02` | Hydrated Rome to ambiguous Florence, then explicit Florence, Tuscany, Italy replacement | `PASS` | 2026-09-24 (exact-lane browser; 155 local regressions pass) | `develop@77c5d67` plus scoped changes | continuation report, browser evidence, focused backend log | Ambiguous Florence was clarified while Rome remained displayed; selecting Tuscany rendered the correct location and received visible acknowledgement. |
| `T2-03` | Landmark and point-of-interest routing | `PASS` | 2026-09-23 | `develop@f6e78852b21e1c4abdcdded95148cf86ee9c3371` | T2 retry report, browser evidence | Colosseum and clarified central-Rome POI flows resolved, retrieved, rendered, and acknowledged; preserve the partial-reliability and roughly 2.5 km Overpass coverage note. |
| `T2-04` | Capability discovery | `PASS` | 2026-09-25 | `develop@800e0568` | follow-up report, browser evidence, slice manifest, inventory trace, focused suite | Five successful pages (`12+12+12+12+2`) reconciled to 50 unique candidates and `next_cursor=null` under the approved isolated `max_model_calls=6` budget. No map was requested or rendered; the original runtime setting was restored to `4` after restart. |
| `T2-05` | Direct tools: coordinates, weather, air quality, and filtered POI text results | `PASS` | 2026-09-25 | `develop@a712301` plus scoped working-tree changes | 2026-09-25 report, browser evidence, focused tests | Tested exact-lane requests returned coordinates, 24 local hourly weather and AQ rows, and ten pharmacy-only Overpass rows without rendering a map. One AQ tool-argument rejection recovered on retry; Overpass’s general reliability remains partial and the response limit is ten. |
| `T2-06` | Conversation history hydration and saved map replay | `PASS` | 2026-09-25 | `develop@a712301` plus scoped working-tree changes | 2026-09-25 report, browser evidence | New browser tab after backend restart hydrated saved history and restored the transcript and Colosseum map. Crash recovery and all tab races were not tested. |
| `T2-07` | Saved evidence inspection | `PASS` | 2026-09-25 | `develop@a712301` plus scoped working-tree changes | 2026-09-25 report, browser evidence | Same-conversation inspector returned provenance and all ten categories with one call and no provider fetch or map plan. Saved-evidence map replay is recorded separately under `T2-06`; fresh chats without saved evidence do not receive the inspection-only route. |

### Current Tier 3 slice ledger

The 2026-09-26 and 2026-09-28 follow-ups use the exact configured provider/model
lane and the isolated runtime. They advance the browser-authoritative map
rendering, NOAA, standalone-vector, composition, and selective-removal slices.
The NOAA continuation resolves provider-owned affected-zone boundaries and
keeps temporary zone failures partial rather than converting non-renderable
data into a renderer success.

The current-head P0 raster visibility remediation is recorded in the
current-head follow-up;
the earlier controlled run remains in the historical remediation report. Its
controlled contract tests pass for opaque, transparent, non-image, hidden,
outside-viewport, unsupported-zoom, temporal, missing-source/layer, and
failure/recovery cases. This does not promote a live raster gate: a real
MapLibre source/layer/pixel observation and accepted `map.render_ack` remain
required for provider and composition claims.

| Slice | Scope | Status | Verification date | Tested source boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- |
| `T3-01` | Named-landmark location-only recovery and basemap render | `PASS` | 2026-09-26 | `develop@5947bdd` plus scoped changes | Tier 3 report, browser evidence, slice manifest | Preserve the server-owned location recovery route and visible render acknowledgement while broadening landmark/provider coverage. |
| `T3-02` | Live USGS clustered-point overlay and visibility mutation | `PASS` | 2026-09-26 | `develop@5947bdd` plus scoped changes | Tier 3 report, browser evidence, slice manifest | Continue selected vector families and retain source/layer/attribution/render-ack evidence for each provider. |
| `T3-03` | Manual Dark/OpenTopoMap basemap switching and successful recovery status | `PASS` | 2026-09-26 | `develop@5947bdd` plus scoped changes | Tier 3 report, browser evidence, slice manifest | Keep the supported switch/recovery behavior distinct from public raster-family coverage; investigate any future source-specific load failures separately. |
| `T3-04` | NOAA alert geometry fallback and valid-empty boundary | `PASS` | 2026-09-28 | `develop@acf01a58` plus scoped changes | NOAA remediation report, browser evidence, API response, slice manifest | Official affected-zone geometry now makes null-geometry NOAA alerts renderable in the exact lane. Keep temporary zone-fetch failures explicitly partial/data-only and never promote them to render success. |
| `T3-05` | Live Census TIGERweb hydrography overlay and standalone rendered-vector verification | `PASS` | 2026-09-26 | `develop@d3f719465a7c185cd7b5035b965083b1c602b369` | Vector-composition report, browser evidence, slice manifest | Continue selected provider-family coverage while preserving visible source/layer, attribution, viewport, and render-ack evidence. |
| `T3-06` | Renderable vector composition and selective removal of retained overlays | `PASS` | 2026-09-26 | `develop@d3f719465a7c185cd7b5035b965083b1c602b369` | Vector-composition report, browser evidence, slice manifest | Extend composition and retention only across overlays that actually render; FEMA/ESA retention remains blocked by source loading. |
| `T3-07` | Live FEMA and ESA public raster source/layer loading plus dependent FEMA composition/removal boundary | `PASS` | 2026-10-18 | `develop@01a5bd9d` plus uncommitted relay-retry working tree | Relay retry follow-up, earlier raster follow-up, 2026-10-01 history | ESA renders with attribution, pixels and accepted acknowledgement. FEMA renders in two live browser runs (run 2 clean: 25/25 relay tiles 200; run 1 rendered after one tile exhausted its retries and the agent re-planned). Cause: the official relay intermittently returns 500/timeouts independent of concurrency; relayed fetches now retry transient failures up to 4 attempts. Relay availability remains external. FEMA scale-dependent partner composition remains separate. |
| `T3-08` | Complete NASA GIBS advertised raster-family discovery, proxy transport, rendering, attribution, temporal handling, and acknowledgement | `PASS` | 2026-09-29 | `develop` working tree, base `643ecf3f` plus scoped raster-provider fixes | raster-provider-fixes report, GIBS network summary, GIBS trace summaries, provider probe | All 12 advertised prompts met the target `200 image/png`, MapLibre source/layer/pixel, NASA attribution, temporal, zero-direct-upstream, and accepted `render_observed` criteria. The stable fire capability maps to provider-native `MODIS_Combined_Thermal_Anomalies_All` over the standard AEGIS WMS proxy. |
| `T3-09` | RainViewer recent observed precipitation radar, same-origin raster proxy, routing, and render acknowledgement | `PASS` | 2026-09-30 | `develop@c8e6f416`; evidence committed at `develop@8635fe25` | final T3-07/T3-09 report, exact-lane bootstrap, browser evidence | Exact Settings-API/model bootstrap and browser-authoritative source/layer/pixel/acknowledgement evidence pass for `opencode-go / deepseek-v4.1-flash`; preserve the no-fallback and latest-observed-only semantics. |
| `T3-10` | Live USGS Earthquakes seismic clustered-point overlay, valid-empty, visibility mutation, remove/re-add | `PASS` | 2026-10-01 | `validation` working tree (vector spatial/temporal scope coverage + normalized point-feature intersection + undated recent-aggregation routing) | 2026-10-01 T3-10 slice report, slice manifest, browser evidence, live diagnostics | Render clustered points over Tokyo with USGS attribution and an accepted `map.render_ack` (`render_observed` ready, 0 direct-upstream); bounded valid-empty over the equatorial Pacific returns an honest no-results outcome with the map preserved and the run completing normally. Visibility mutation and remove/re-add rely on the shared overlay-controls lifecycle validated in T3-02/T3-06. |
| `T3-11` | Remaining NOAA family: CO-OPS coastal water-level stations and CONUS radar raster | `PASS` | 2026-10-01 | `validation` working tree (NOAA radar added to the same-origin tile proxy + structured WMS manifest) | 2026-10-01 T3-11 slice report, slice manifest, browser evidence, live diagnostics | NOAA CO-OPS water-level stations render as clustered points with NOAA attribution and an accepted `map.render_ack`; NOAA radar now renders through the same-origin AEGIS tile proxy (`proxy_capabilities_seen=[noaa_radar, osm_default]`, 0 direct-upstream) with NOAA/NCEP nowCOAST attribution and an accepted `map.render_ack`. CO-OPS endpoint health remains `partial`; radar coverage is CONUS-only by provider design. |
| `T3-12` | Overpass residential building footprints and POI-amenity overlay family | `PASS` | 2026-10-01 | `validation` working tree (provider circle-coverage spatial scope) | 2026-10-01 T3-12 slice report, slice manifest, browser evidence, live diagnostics | Residential building footprints render as polygons, POI amenities render as clustered points, and a bounded desert query returns an honest no-results outcome — all with OSM attribution and an accepted `map.render_ack` (0 direct-upstream). Requires honoring the provider-declared circle coverage as the authoritative spatial scope for radius-bounded results. Visibility mutation and remove/re-add rely on the shared overlay-controls lifecycle validated in T3-02/T3-06; Overpass partial general reliability preserved. |
| `T3-13` | Open-Meteo atmospheric point family (pressure/humidity/wind) and numeric-insight-vs-map boundary | `PASS` | 2026-10-01 | `validation` working tree (reuses T3-10 vector scope fixes) | 2026-10-01 T3-13 slice report, slice manifest, browser evidence, live diagnostics | Atmospheric point layer renders over Rome with Open-Meteo attribution and an accepted `map.render_ack` (0 direct-upstream); a pure numeric-insight wind-speed question returns text without rendering an unexpected map (`text_pass`). The capability is `enabled_by_default:true` in runtime profiles, so no settings action was needed. |
| `T3-14` | GBIF species occurrence point-insight overlay with provenance/citation semantics | `PASS` | 2026-10-01 | `validation` working tree (reuses T3-10 gbif avoidWhen routing fix) | 2026-10-01 T3-14 slice report, slice manifest, browser evidence, live diagnostics | GBIF species-occurrence point-insight overlay renders (Lugano and a remote Pacific point) with GBIF.org attribution and an accepted `map.render_ack` (0 direct-upstream); bounded occurrence records carry dataset-level provenance and are never presented as absence evidence. The chosen remote location returned marine records, so a strictly empty no-observations boundary was not separately demonstrated this run. |
| `T3-15` | EEA END-2022 public raster through same-origin proxy and accepted render acknowledgement | PASS | 2026-10-18 | `develop@95cf7a42` plus validation-only working tree; runtime source unchanged at `01a5bd9d` | Raster follow-up, complete request capture | Milan render: 1,584 non-transparent pixels, attribution, spatial scope and persisted ready observation followed by run completion. Lifecycle: 41 EEA proxy requests, zero direct EEA requests, zero dropped events; Chicago guardrail preserves the committed map; GBIF add/remove retains the requested overlay. Websocket acknowledgement frames were not separately captured. Research/non-profit restriction and nationally restricted contour exclusions remain. |
| `T3-16` | Remaining basemap families and manual-preference retention/reset | `PASS` | 2026-10-17 | `validation@7faf0c1e` plus spatial-completion fix | 2026-10-17 report, run evidence | Liberty/Positron/Esri render; exact-ID satellite acknowledgement, overlay add/remove, location change, reload/new-chat defaults pass. Backend narration of client-local preference remains a separate partial. |
| `T3-17` | Mixed raster+vector composition and three-layer overlay lifecycle (opacity, ordering, selective removal) | `PASS` | 2026-10-17 | `validation@1b1cf25b655d7c72941d35a4a9ed98b489268ff5` (local/browser evidence) | Ordering follow-up report, browser evidence, sanitized render evidence, isolated runtime probe, runtime cleanup | Exact `opencode-go / deepseek-v4.1-flash` lane passed its isolated probe. Open-Meteo, NASA GIBS MODIS, and bounded GBIF layers rendered with attribution and ready browser acknowledgements. Keyboard move controls changed the visible MapLibre stack, boundary buttons were disabled, and moves were announced. Independent opacity (80/50/30%), raster removal retaining both vectors, fresh raster re-add retaining survivor order, and GBIF removal retaining the raster and weather layer passed. Focused Karma (176) and production client build passed. GitHub Actions returned zero runs and no combined status for this exact head; hosted CI is not claimed. |
| `T3-18` | Map inspection controls and family-wide valid-empty / non-renderable recovery | `PASS` | 2026-10-18 | `develop@c93996ea` plus the fixes in slice.json | 2026-10-18 report, workflow matrix | Overlay panel `2 of 2 visible`, honest valid-empty (NOAA, Japan), unsupported request refused with last-known-good map preserved, provenance matched stored evidence without re-fetch, valid-empty not rendered. Scenarios were reconstructed at LOW confidence. 2026-10-18 follow-up: the Tokyo-targeted variants blocked by F-12 now pass (honest USGS valid-empty in a clamped Tokyo extent; live trains refused with the Tokyo map preserved) (report). |

### Current Tier 4A slice ledger

2026-12-15: the dataset-ingestion pipeline was removed, so `T4-01` to `T4-03` and the materialization part of `T4-05` are retired. The text below is the historical record.

The 2026-10-01 T4A slice opens the grouped Tier 4A IDs by establishing the
ID-to-scenario mapping and validating the deterministic, isolated dataset-
ingestion contract (CSV/GeoJSON materialization, checksums, indexes, health,
materialization filtering, GTFS static/realtime, catalog-only descriptors)
against fixture data under `runtimes/cache/pytest-tmp`. No runtime database,
user data, or credentials were used. The durable rollback/cleanup boundary is
recorded as a validated limitation: `execute_ingestion_plan` raises on
checksum/`minFeatureCount`/bbox failures but leaves partial raw/metadata/
normalized artifacts behind; heavy formats return a designed partial health
result. No product change was made in this slice.

2026-10-19 update (report): the rollback limitation is closed. `execute_ingestion_plan` now removes the files and directories a failed run created and restores files a failed re-run overwrote (checksum, `minFeatureCount` and bbox failures plus a prior-materialization-survives case are tested). The earlier "heavy formats return a designed partial result" statement was only true for plans without `minFeatureCount`; every shipped heavy-format manifest declares one, so the executor raised. It now validates counts only when a normalized file exists, so heavy formats keep their raw artifact and report `partial` health as documented. `T4-03` stays `PARTIAL`: no heavy normalizers exist and the optional packages are not installed.

| Slice | Scope | Status | Verification date | Tested source boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- |
| `T4-01` | CSV ingestion: normalization, checksums, indexes, health (retired 2026-12-15) | `PASS` | 2026-10-01 | `validation@ee6c36bf` (equals `develop`); isolated fixture data | T4A report, focused suite, configured-source materialization | Preserve the fixture/manifest boundary; a live configured CSV download remains unrun. |
| `T4-02` | GeoJSON ingestion: normalization, invalid-geometry dropping, bbox (retired 2026-12-15) | `PASS` | 2026-10-01 | `validation@ee6c36bf` (equals `develop`); isolated fixture data | T4A report, focused suite, configured-source materialization | Preserve the fixture/manifest boundary; a live configured GeoJSON download remains unrun. |
| `T4-03` | Optional heavy formats (shapefile/parquet/raster; retired 2026-12-15) | `PARTIAL` | 2026-10-17 | Current source and existing venv | 2026-10-17 report | Only CSV/GeoJSON normalizers are implemented; other formats preserve raw artifacts with a warning. Implement optional normalizers as well as installing dependencies before acceptance. |
| `T4-04` | Mobility data: GTFS static/realtime | `PASS` | 2026-10-17 | `validation@7faf0c1e` plus realtime-validator fix; subprocess-only feed settings | 2026-10-17 report, live validator | BART static/MBTA realtime configured-source checks pass with no skips/errors; no browser transit, full agent-route or cross-agency matching claim. |
| `T4-05` | Local/configured sources | `PARTIAL` | 2026-10-17 | `validation@ee6c36bf` (equals `develop`); local fixture source passes | T4A report, configured-source materialization | 2026-10-17 report: local fixture manifests materialize functionally; configured external/local datasets (parcel, Overture index, OCM snapshot) remain unconfigured. |
| `T4-06` | Cameras (local/configured) | `BLOCKED` | 2026-10-01 | — | T4A report | No configured local camera sources/feeds are available; block remains until an approved configured source exists. |
| `T4-07` | Credentialed providers (OpenAQ, TomTom, OpenTripMap, NASA FIRMS, OpenChargeMap, Windy) | `PARTIAL` | 2026-10-18 | `develop@815fb89d` plus the fixes in slice.json | credentialed follow-up, run evidence, earlier follow-up, credentialed matrix | All five configured providers pass end-to-end on the exact lane with accepted renders. OpenAQ, TomTom incidents and TomTom flow in Rome pass after the F-21–F-23 fixes: incident points inside the bbox, raster-typed flow evidence with a valid proxied tile path, and OpenAQ `vector` render support plus station/sensor vocabulary. FIRMS, Open Charge Map and Windy passed earlier. OpenTripMap stays blocked without a key. |
| `T4-08` | Catalog-only descriptors | `PASS` | 2026-10-01 | `validation@ee6c36bf` (equals `develop`); descriptor/API contract suites | T4A report, descriptor/API suite, strict audit | Render-descriptor and geospatial API contracts pass; strict production auditor reports 86 manifests, 0 errors, 0 warnings. |

### Current Tier 4B slice ledger

| Slice | Lane | Status | Verification date | Evidence | Boundary / next action |
| --- | --- | --- | --- | --- | --- |
| `T4-09` | Exact OpenCode Go (`opencode-go / deepseek-v4.1-flash`) | `PASS` | 2026-10-19 | report, run summary | Reconstructed acceptance (LOW confidence): live multi-call tool continuation (describe, execute, map plan) to a ready render on the exact lane, honest clean failure on a transient provider error, plus existing unit coverage for rejected-control learning and the VISION-INSPECT PASS (not re-run live). |
| `T4-10`-`T4-13` | OpenAI, Google, DeepSeek/OpenCode Zen, Ollama | `UNRUN` | — | — | No approved credentials or local Ollama; never substitute a lane. |

### Current Tier 5 slice ledger

Tier 5 was opened on 2026-10-19. `strategy.md` lists 12 themes for 13 IDs and no
per-ID acceptance text survives, so the mapping below is a **reconstruction at
LOW confidence** (the precedent of `T3-10`–`T3-18`); `T5-13` stays unresolved
and unexecuted, and no Tier 5 close is claimed. Evidence is the
2026-10-19 report on
`develop@e81c2490` plus the working-tree fixes in its
slice.json.

| Slice | Reconstructed theme | Status | Verification date | Evidence | Boundary / next action |
| --- | --- | --- | --- | --- | --- |
| `T5-01` | Acknowledgement identity (stale, duplicate, mismatched) | `PASS` | 2026-10-19 | controlled-fault module, 10 passed, backend subset, 138 passed | Controlled WebSocket fixture with real MapLibre acknowledgements; not a live-provider fault. Evidence records the starting SHA, not the working-tree edits. |
| `T5-02` | Failed-render recovery (failed layer, viewport mismatch, retry exhaustion) | `PASS` | 2026-10-19 | same as `T5-01` | Same boundary. |
| `T5-03` | Races (supersession) | `PASS` | 2026-10-19 | same as `T5-01` | Same boundary; steering races covered only by the unit subset. |
| `T5-04` | Outages | `PASS` | 2026-10-19 | recovery report, model outage, provider outage | Exact lane, browser. Model outage = rejected credential (not a network partition): honest failure, Naples map kept, "Needs attention" status, recovery after restoring. Provider outage = unreachable Open-Meteo URL: honest failure after 74 s with no partial layer, recovery after restoring. Other providers, partial network faults and slow-provider UX are not covered. |
| `T5-05` | Restart recovery | `PASS` | 2026-10-19 | recovery report, resumed-run trace, browser after restart | Hard kill with runs in `running`: startup resume requeues them (re-executed from the start), a concurrent follow-up gets 409, the browser reconnects on its own and the resumed run renders. One resumed run ended `failed` on model-driven invalid tool calls (control run succeeded). Kill during an acknowledgement exchange is untested. |
| `T5-06` | Repetition | `PASS` | 2026-10-19 | 11-run record | Identical location prompt, 8 fresh plus 3 same-conversation runs: all `prepared`, 4.0-5.8 s, RSS +2.3 MB, 0 leaked slots, integrity ok. One prompt class only. |
| `T5-07` | Malformed input | `PASS` | 2026-10-19 | 15-case API probe, oversize fix, stream/job before and after | Found and fixed twice: the sync turn route (404 with raw error, earlier) and the stream (200 with raw pydantic text) and job (202 then late failure) routes; all three now return 422 with a sanitized detail from `_build_run_request` in `app/server/api/chat.py`, with a parametrized regression test. |
| `T5-08` | Cancellation | `PASS` | 2026-10-19 | same as `T5-01` | Controlled `cancelled` scenario plus unit cancellation subsets. |
| `T5-09` | Performance | `PASS` | 2026-10-19 | perf/a11y report | Authored budget (no original survives): local API p95 under 100 ms (observed 15-28 ms, one 2 s cold call), initial transfer under 500 kB (368 kB), location render under 30 s. Not a load test; no baseline comparison; the render time is an upper bound from a throttled hidden pane. |
| `T5-10` | Accessibility | `PASS` | 2026-10-19 | perf/a11y report | Authored contract: 0 axe violations (WCAG 2.2 AA and best-practice) on `/`, `/geodata`, seven Settings sections and the populated map workspace at 1440 px, real Tab focus visible. Nine defects fixed (h1/heading order, nested main, unsupported `aria-label`, dangling `aria-describedby`, link underline, transcript focus). Not covered: screen reader, contrast over map imagery, modals and error states. |
| `T5-11` | Provider reconciliation | `UNRUN` | — | — | Depends on Tier 4B lanes that have no approved credentials. |
| `T5-12` | Hosted CI | `PASS` | 2026-10-19 | [GitHub Actions run 39212579230](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/39212579230) | Exact pushed head `c0da6dc739d331714060040b86b58b085a01f45e` (the commit carrying this slice's source and tests): backend unit tests, capability contract validation, persistence conformance and frontend build/tests all passed. Later evidence-only commits need their own run. |
| `T5-13` | Unresolved theme | `UNRUN` | — | — | Needs upstream confirmation of the missing theme. |

| Gate ID / name | Subsystem | Lane / environment | Status | Verification date | Tested commit | Evidence link | Next action / boundary |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ROUTE-UNIT - semantic catalog and alias contracts | Routing / catalog | Local focused native pytest | PASS | 2026-09-28 | `develop@87ca6942` plus prior scoped changes | environmental focused suite: 85 passed, environmental report, 155 focused backend tests, continuation report | Capability routing, location resolution, semantic catalog aliases, metadata-only route normalization, tool contracts, and agent-loop regressions pass; preserve semantic subject matching, required aliases, generic-infrastructure clarification, and source-availability gates. |
| ROUTE-LIVE - exact-lane route matrix | Routing / catalog | In-app browser, exact opencode-go / deepseek-v4.1-flash | PARTIAL | 2026-11-05 | `develop@11cbb497` plus the local output-cap fix | 2026-10-19 report; Raster follow-up; F-12/vision follow-up; 2026-10-18 campaign, tools catalog audit | EEA END-2022 Milan, EU guardrail and GBIF lifecycle pass. 2026-10-19: live Census tracts around Chicago (generalized TIGERweb query) and Rome satellite context (imagery temporal fix) both render with accepted browser evidence; F-13 point-scope routing now keeps RainViewer in the shortlist. F-13 is closed: the Naples radar prompt renders RainViewer with a persisted `ready` presentation and accurate narration (recovery report). F-19 is closed (2026-10-19 slice). F-26 is fixed (unit-verified). Remaining: numeric elevation (licence opt-in), Overpass upstream reliability, the Census cartographic-boundaries vector-tile descriptor (the agent fell back to the TIGERweb overlay), and other route-matrix gaps. F-21–F-23 are fixed per the credentialed-provider follow-up. The latest exact-lane UI smoke failed before route_request for a map request and a plain greeting. Historical route successes remain valid for their recorded environment; current live keyless provider routing is unverified until model readiness is restored. |
| GEO-FOCUS-16 - environmental capability follow-up | Routing / provider / MapLibre | Local services 4512/7059, exact opencode-go / deepseek-v4.1-flash, disposable runtime | PARTIAL | 2026-10-18 | `develop@95cf7a42` plus validation-only working tree for EEA sub-scope; other linked scenarios retain their recorded source boundaries | Raster follow-up, 2026-10-17 report, route-matrix report | EEA END-2022 renders in Milan with an accepted acknowledgement and passing EU coverage guardrail; zero direct EEA browser requests is now measured across the observed lifecycle. 2026-10-19: Census (Chicago tracts) and imagery (Rome satellite context) now render live (report); elevation remains disabled by licence opt-in and F-25 (profile/contract mismatch) is fixed. |
| FEMA-COVERAGE-GUARDRAIL - declared extent rejection | Routing / coverage | Exact-lane Chrome UI, Zurich against FEMA NFHL | PASS | 2026-09-24 | `develop@77c5d67` plus scoped changes | browser evidence, continuation report | Zurich resolved, capability description rejected the outside-coverage request, and the tool trace contains no provider retrieval or map render call. The attempted map request correctly ended blocked. |
| STATE-V2 — ConversationState and clarification projection | Agent state | Local focused native pytest plus isolated API checks | PASS | 2026-09-17 | `558f1966` | focused-final-commit.log | Keep schema version 2 and `pending_clarification` as the sole durable/public contract; reject retired `unresolved_questions` and all unknown fields. |
| PRESENTATION-TERMINAL — terminal run finalization | Run persistence | Local backend unit/native tests | PASS | 2026-09-17 | `558f1966` | backend-unit-final-commit.log | Preserve atomic closure for failed, cancelled, superseded, and timed-out runs with no pending presentation row. |
| FINALIZATION-OBS — sanitized tools-disabled traces | Trace observability | Local focused native pytest | PASS | 2026-09-23 | `develop@f6e78852b21e1c4abdcdded95148cf86ee9c3371` | current focused checks, focused-final-commit.log | Raw DSML finalization content is suppressed (2026-11-01: the real single-bar `<｜DSML｜` form was not matched and leaked in the E2E validation; now matched, with a parametrized unit test); keep reason, model call index, `tools_exposed=0`, and `tool_choice=none`; never persist private reasoning, credentials, or raw provider payloads. |
| RENDER-ADMISSION — renderer-safe map candidates | Execution / render | Local focused native pytest | PASS | 2026-09-17 | `558f1966` | focused-final-commit.log | Continue requiring usable vector/raster/GeoJSON descriptors before candidate admission. |
| RASTER-DESCRIPTOR — public FEMA/ESA descriptor contract | Geospatial API / renderer contract | Isolated backend API, focused pytest, ChromeHeadlessNoGpu renderer module | PASS | 2026-09-28 | `develop@9170f813` | raster report, API response, browser boundary | Catalog metadata now reaches descriptor providers; ESA returns a complete WMTS descriptor and FEMA retains its raster-tile descriptor. This narrow contract pass does not claim live public source loading or `map.render_ack`. |
| RASTER-LIVE — public FEMA/ESA/EEA source and layer acknowledgement | Geospatial browser / MapLibre | Local isolated runtime 5079/5080, exact opencode-go / deepseek-v4.1-flash | PASS | 2026-10-18 | `develop@01a5bd9d` plus uncommitted relay-retry working tree | Relay retry follow-up, raster follow-up | EEA passes render, acknowledgement, scope, attribution, lifecycle and zero-direct-request capture; ESA passes; FEMA renders after bounded retry of transient official-relay failures (see T3-07). |
| VISION-INSPECT — rendered-map capture and vision-enabled agent inspection | Agent loop / LLM capability / MapLibre capture | In-app browser, exact `opencode-go / deepseek-v4.1-flash` | PASS | 2026-10-18 | `develop@d033d726` plus the fixes in slice.json | follow-up report, 2026-10-18 report, capture-failure screenshot | All four policies observed live. `always` and `final_check` passed on 2026-10-18. `on_failure` arms on a natural failed map tool, attaches on the terminal call, and attaches nothing on clean runs. Capture-failure degradation passes with a browser-side abort of the capture POST (controlled fault, live lane): `capture_missing` is traced, the run completes `ready`, and budgets are unchanged. `capture_missing` is no longer traced when no image was wanted. |
| AGENT-XTOOL - cross-tool agentic workflows | Agent loop / routing / MapLibre | In-app browser, exact `opencode-go / deepseek-v4.1-flash`, isolated runtime | PARTIAL | 2026-10-18 | `develop@c93996ea` plus fixes | 2026-10-18 report, workflow matrix | X-02, X-06, X-07, X-08, X-10, X-13 (proxy-level), X-14 pass with grounding checked against stored evidence. X-01 blocked by Overpass upstream overload; X-12: credential presence now yields live data for six providers (follow-up); an in-session credential change remains unrun; large-result boundary unrun. |
| CONTROLLED-HAPPY — visible MapLibre completion | Browser / MapLibre | Local Angular + backend, WebSocket fixture after real browser ack | PASS | 2026-09-24 | `develop@66008da15ea4ea23a5b1e99090441438bb163fba` | exact-head completion screenshot, scenario report, full module | Preserve real `map.render_ack` gating and visible completion; this is controlled evidence only. |
| CONTROLLED-FAULT — recovery and acknowledgement matrix | Browser / MapLibre | Local Angular app; WebSocket fixture injects only the controlled fault, MapLibre emits browser acknowledgements | PASS | 2026-09-24 | `develop@66008da15ea4ea23a5b1e99090441438bb163fba` | full module: 10 passed, scenario reports, recheck report | The complete controlled suite passes, including supersession, stale acknowledgement, and retry exhaustion. This does not establish live public-raster loading or the complete provider/browser matrix. |
| PROVIDER-READY - exact configured lane readiness | Provider | `opencode-go / deepseek-v4.1-flash` | PARTIAL | 2026-11-05 | `develop@11cbb497` plus the local output-cap fix | exact readiness report, credential-path check, raster report, tools catalog audit | Historical evidence: the 401 was reproduced from a stale credential in the canonical database. After relocating the healthy database to `data/database.db` and saving the credential through Settings, the catalog returned 30 models and the native structured probe passed with `parse_status=complete`. Current Settings readiness reads catalog capability metadata and does not run a test inference. No fallback or provider switch was used in that historical run. Re-run after credential or data-root changes. On 2026-11-05 the selected model was Not verified, tool calling was Unknown, the saved key was readable but not validated, and three real prompts failed before route_request. The safe error omitted the exact provider cause; prior 2026-09-28 success remains historical. |
| LIVE-BROWSER-SMOKE — realtime UI smoke | Browser / realtime | Local services 4512/7059, exact provider lane, isolated runtime data | PARTIAL | 2026-11-05 | `develop@11cbb497` plus the local output-cap fix | live-browser-558f-final.log, map-rendering report, NOAA browser evidence, vector-composition report, vector browser evidence, tools catalog audit | Current location-only, NOAA, USGS/Census overlays, vector composition, selective removal, layer mutation, and supported basemap switch checks pass; the smoke subset still is not complete 22-scenario proof. The current live user flow failed before any geospatial tool or map render. Two mocked MapLibre regressions pass for canvas geometry/refresh only; no live overlay or render acknowledgement was produced. |
| LIVE-DIARY-20260919 - representative geospatial browser diary | Browser / realtime / MapLibre | Local services 4512/7059, exact `opencode-go / deepseek-v4.1-flash`, real chat workflow | PARTIAL | 2026-09-24 | `develop@77c5d67` plus scoped changes | current continuation, browser evidence, prior T2 execution, historical diary | Rome-to-Florence ambiguity now clarifies before map replacement, and Milan candidate labels are canonical with explicit Italy rendering. The wider diary remains partial for coordinate reverse geocoding, additional route families, and provider coverage. |
| LIVE-HYD-20260920 - hazard and hydrology rerun | Browser / realtime / MapLibre | Local services 4512/7059, exact `opencode-go / deepseek-v4.1-flash`, live public providers | PARTIAL | 2026-09-28 | develop@be61298ddf4ae1c0b6900810b046c10d97e4993a plus prior scoped evidence | hazard/hydrology rerun, vector-composition report, NOAA T3-04 report, raster remediation report, request diagnostics, exact readiness report | USGS gauges rendered and acknowledged alone. Fresh FEMA and ESA retrievals returned attributed renderable descriptors but failed MapLibre source/layer checks; request-level capture now shows both raster requests failed before a response (`ERR_CONNECTION_RESET` / `ERR_HTTP2_PROTOCOL_ERROR`). FEMA+USGS composition and FEMA retention (`GEO-HYD-05`/`GEO-HYD-06`) remain blocked because FEMA never rendered. |
| LIVE-API — orchestration and ambiguity smoke | API orchestration | Exact provider lane, isolated runtime | PASS | 2026-09-23 | `develop@f6e78852b21e1c4abdcdded95148cf86ee9c3371` | current live API recheck, T1-06 historical live matrix, historical API log | Current exact-lane recheck returned 200 then 409 for a concurrent same-conversation request, with one terminal persisted run and isolated DB integrity `ok`. Keep the Ollama-unavailable `502` as a separate non-fallback boundary. |
| SYNC-CHAT-TURN — terminal hydration response | Backend API | Exact `opencode-go / deepseek-v4.1-flash` lane, isolated runtime, and focused API/OpenAPI pytest | PASS | 2026-09-23 | `develop@af663adaa5e14be3fcd7312e4bd230cca11f1b40` | T1-06 report, live HTTP matrix | Preserve terminal hydration, genuine-conflict, accepted-run details, preflight, and safe provider-error behavior. |
| BACKEND-UNIT - full unit suite | Backend | Standard Windows runner, isolated basetemp | PASS | 2026-09-24 | `develop@7685cce7e23c5d4cb9edd603a8b49d3ef5aaa8d9` | local 932-test suite, [hosted CI run 36051868085](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/36051868085) | All 932 local unit tests pass with three existing warnings; the hosted backend suite also passes on the exact implementation commit. |
| OPENAPI-SCHEMA - generated shared API contract | Backend / frontend contract | Runtime schema export and exact equality test | PASS | 2026-09-25 | `develop@952e92721f45a6bc245dc4ed6271c5e32a01017b` | 2026-09-25 report, [GitHub Actions run 36116073402](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/36116073402) | Regenerated `app/shared/openapi.json` with the repository script; runtime equality passed in the 420-test backend suite and the exact-source hosted workflow. |
| NATIVE-FOCUSED - remediation regression suite | Backend / agent loop / catalog | `app/server/.venv`, isolated basetemp | PASS | 2026-11-05 | `develop@11cbb497` plus the local output-cap fix | 85 focused checks, startup checks, prior 155-check continuation, tools catalog audit | The current capability-router, manifest-contract, provider-adapter, and execution-summary regressions pass; the full implementation boundary remains covered by the linked prior focused and 932-test suites. Current local selection: 875 agent/geospatial/manifest/provider tests, 37 context/OpenCode tests, 19 provider tool-schema/loop tests, and 2 mocked MapLibre browser regressions pass; strict production manifest audit over all 88 runtime manifests passed with 0 errors and 0 warnings; hosted CI was not run. |
| RUFF - Python lint | Python quality | Repository backend and test packages | PASS | 2026-09-24 | `develop@7685cce7e23c5d4cb9edd603a8b49d3ef5aaa8d9` | repository Ruff log, [hosted CI run 36051868085](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/36051868085) | All repository checks pass on the implementation source; the hosted strict static-analysis job is green. |
| PYRIGHT-STRICT - repository strict typing | Static typing | `app/server/pyproject.toml` strict run | PASS | 2026-09-24 | `develop@7685cce7e23c5d4cb9edd603a8b49d3ef5aaa8d9` | local Pyright log, [hosted CI run 36051868085](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/36051868085) | Full repository run reports 0 errors, 0 warnings, and 0 informations on the current implementation. |
| FRONTEND-BUILD — production bundle | Angular client | Local `npm run build` via official launcher | PASS | 2026-09-23 | `develop@155e1e22ce34a4b2698f474afa60b57f61b56916` | T2 validation report | The production bundle completed; backend readiness still blocked live browser validation. Keep generated `dist` output out of source control. |
| FRONTEND-KARMA — client regression suite | Angular client | ChromeHeadlessNoGpu | PASS | 2026-09-22 | `7e8b10d5 + WT` | Tier 0 final report | 248/248 pass; add browser-timing coverage before retrying supersession remediation. |
| MIGRATION — isolated upgrade/head/check | Persistence schema | Isolated SQLite under dated QA data | PASS | 2026-09-22 | `7e8b10d5 + WT` | Tier 0 final report | Fresh upgrade, `alembic check`, `current --check-heads`, and 25 migration/persistence tests pass at `202609210001`. |
| MATRIX-22 - complete required scenario matrix | Coverage | Exact live provider plus controlled browser | PARTIAL | 2026-10-18 | `develop@95cf7a42` plus validation-only working tree for EEA sub-scope; other linked scenarios retain prior scoped evidence | Raster follow-up, route-matrix report, 2026-10-18 tool-interaction report, controlled module | EEA END-2022 now renders in Milan and passes its EU coverage guardrail and GBIF add/remove workflow; zero direct browser requests is now measured across the observed lifecycle. Current FEMA relay rendering failed, ESA passed. As of 2026-10-19 Census and imagery render live; elevation (licence opt-in), F-19, Overpass reliability, FEMA scale-dependent composition, provider parity, broader recovery, and the remaining Tier 4–5 scenarios remain open. |
| PROCESS-CLEANUP - task-owned services and browser | Test harness | Local host, ports 4512/7059/9876 | PASS | 2026-09-28 | develop@be61298ddf4ae1c0b6900810b046c10d97e4993a plus scoped task cleanup | raster cleanup checks, quality checks, prior NOAA cleanup checks | The task-owned backend/frontend processes were stopped after live validation; process identities were verified and ports `4512`, `7059`, and `9876` were free. Isolated database integrity check passed; browser tabs were temporary and not retained. |

## 2026-09-19 live browser diary

### 2026-09-30 native reliability working-tree validation

Local backend unit tests (1,025), focused final backend checks (366), focused
client checks (71), production build, Ruff, and strict Pyright passed for the
implementation described in the dated report.
Settings hot-save/default restoration was verified visually. Native protocol
round-trip and fault contracts are controlled evidence. Complete live provider
parity, raster pixel visibility, the full recovery matrix, architecture latency
comparisons, and hosted validation of this working tree are unrun. Overall
acceptance remains PARTIAL; existing MATRIX-22 and raster statuses are unchanged.

The representative browser run covered Lugano, Springfield, direct
coordinates, Mount Etna, Tokyo, overlay lifecycle actions, and the Rome to
Florence multi-turn path. The exact provider/model lane was visible in the UI;
the agent model reached `Verified` after the first successful request.

The most important reproducible defect was a hydrated multi-turn location
request that could repeat location resolution until the execution limit while
retaining the previous map. The working tree now invokes the existing typed
location-only `apply_map_plan` recovery after a successful location tool cycle
and no longer suppresses the same recovery for hydrated state. The focused
agent-loop suite is `35 passed`, and the browser retest rendered Florence after
a safe clarification, with header `Florence, Tuscany, Italy`, center
`11.2556°E, 43.7698°N`, verified render status, and two calls.

The diary remains `PARTIAL`: direct coordinate rendering passed but reverse
geocoding was unavailable; Mount Etna terrain/weather/catalog coverage was
not available; the MODIS request encountered a non-retryable upstream provider
failure; and assistant narration can still name OpenStreetMap after a manual
Satellite selection even when the rendered map state is correct. Cambridge,
typo, and multilingual rows were not run in this diary. See the full
validation diary
for the scenario-by-scenario evidence and exact boundaries.

## Browser fault acceptance contract

The controlled fixture may inject only WebSocket responses after the browser has
sent its real `map.render_ack`. It must not add production fault flags,
endpoints, catalog entries, or render-admission branches. Each passing report
records the run ID/version, map session and revision, acknowledgement payloads,
event sequence, final UI state, screenshot, sanitized console output, and final
presentation status. The supersession report is intentionally absent because
its required assertion failed; the failure is retained in the test log.

## Update rule

Revise the smallest affected row when evidence changes. Keep `BLOCKED` and
`UNRUN` gates visible. Local, controlled, or synthetic results must not be
promoted to live-provider, hosted-CI, or complete-matrix proof.
| HOSTED-CI - exact pushed head | Hosted CI | GitHub Actions push workflow on `develop` | PASS | 2026-10-18 | `develop@c09763096d1f4aa1b9a31e37a88e4c16b0b9716c` | [GitHub Actions run 39161534103](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/39161534103), sanitized job record | All four standard jobs passed on the EEA implementation/evidence commit: backend unit tests, capability contract validation, persistence conformance, and frontend build and tests. This confirms hosted CI for the recorded commit and does not substitute for the separate browser/provider evidence. |
| HOSTED-CI - exact pushed head (2026-10-19) | Hosted CI | GitHub Actions push workflow on `develop` | PASS | 2026-10-19 | `develop@c0da6dc739d331714060040b86b58b085a01f45e` | [GitHub Actions run 39212579230](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/39212579230) | All four standard jobs passed on the leftover-remediation commit (`T5-12`). Does not substitute for the separate browser/provider evidence. |
| HOSTED-CI - exact pushed head (2026-10-19 recovery slice) | Hosted CI | GitHub Actions push workflow on `develop` | PASS | 2026-10-19 | `develop@1c08d78eb5d78ec46f50435f6e00978c20d9ef6d` | [GitHub Actions run 39244642812](https://github.com/CTCycle/AEGIS-Geospatial-View/actions/runs/39244642812) | All four standard jobs passed on the commit carrying the stream/job validation fix, its regression test and the Tier 5 recovery evidence (`T5-12` again). The later evidence-only commit recording this run is not covered by it. |
