# Repository Structure

Last updated: 2026-12-16

## Purpose

This file inventories the source and operational layout of the repository.
Generated directories such as `node_modules`, `dist`, and Python bytecode are
intentionally excluded. All disposable cache data belongs under
`runtimes/cache`.

## Repository Root

```text
AEGIS Geospatial View/
  app/
    client/
      scripts/
      src/
        app/e2e/
      package.json
      proxy.conf.cjs
    shared/
      openapi.json
    scripts/
      generate_openapi.py
      initialize_database.py
    server/
      alembic.ini
      api/
      common/
      configurations/
      contracts/
      domain/
      prompts/
      migrations/
      repositories/
      services/
      app.py
    tests/
      agent_benchmark/
      e2e/
      fixtures/
      unit/
      run_tests.bat
  assets/
    docs/
  scripts/
    benchmarks/
    validation/
  settings/
    .env
    .env.example
  data/
    catalog/
  runtimes/
    cache/
  setup_and_maintenance.ps1
  start_on_windows.bat
  README.md
```

## Backend Areas

Key backend directories under `app/server`:

- `api/`
  FastAPI routes for chat, conversations, realtime, geospatial, and settings.
- `common/`
  Shared constants, logging, time, and common types.
- `configurations/`
  Environment loading, settings composition, and startup config.
- `contracts/`
  Canonical transport, extraction, run-event, normalized-provider, and
  persistence-neutral application models.
- `domain/`
  Structured domain schemas, behavior, policies, and agent decision/runtime
  models. It remains the source of truth for typed agent extraction and
  execution contracts.
- `prompts/`
  Sole source of free-form model instructions and prompt templates. Modules are
  separated by native-agent, capability-route, context, and common
  responsibilities; builders perform composition.
- `repositories/`
  Persistence, serialization, database helpers, and credential encryption material.
- `repositories/runtime_settings.py`
  Typed SQLite ownership and atomic partial updates for application runtime
  settings.
- `repositories/database/`
  Concrete SQLite engine/session setup, repository holder, initializer, and
  Alembic migration runner.
- `migrations/`
  Alembic environment and reviewed schema revisions, including the
  `application_runtime_settings` table.
- `services/`
  Runtime orchestration for agent, agent-run, catalog, chat, geospatial, LLM,
  and settings workflows.
- `services/agent/`
  Native agent loop and orchestrator, typed tool registry and executor,
  routing, policy, and map planning. The loop's modules are listed in
  `geospatial/agent_runtime_v2.md`.
- `services/catalog/loader.py`
  Loader for the country and macro-region reference files.
- `services/agent_runs/`
  Durable conversation-run lifecycle, steering, event publication, WebSocket
  lifecycle/replay services, and bounded realtime metrics.
- `services/llm/`
  Provider invocation, model catalogs, structured-output handling, request
  normalization, protocol translation, and safe provider error classification.
- `app.py`
  Sole composition root. It constructs the SQLite repository, initializes the
  schema, wires explicit repository/service dependencies, and owns lifecycle
  shutdown.

## Shared Contracts

`app/shared/openapi.json` is the checked-in OpenAPI contract exported from the
runtime FastAPI application. Regenerate it from the repository root with:

```powershell
python app/scripts/generate_openapi.py
```

The unit contract test and CI diff check keep the shared file synchronized with
the current backend routes and Pydantic response models.

## Ownership Boundaries

- `prompts/` owns free-form instructions and prompt templates only.
- `domain/` owns structured schemas and domain contracts.
- `services/agent/` owns deterministic orchestration, planning, policy, and
  validation.
- `services/llm/` owns provider invocation and protocol translation.
- Executable native-tool schemas remain in
  `services/agent/tool_definitions.py` and are registered by
  `services/agent/native_tools.py`. They are not duplicated into prompt
  modules.
- No business service defines free-form model instructions inline.

## Frontend Areas

Key frontend directories under `app/client/src/app`:

- `components/`
  Reusable UI building blocks.
- `core/`
  API client, state contracts, constants, and shared services.
- `pages/`
  Route-level page components.

## Catalog Areas

`data/catalog` contains manifest-backed geospatial configuration:

- `index.json`
- `runtime_profiles.json` and `runtime_profiles.d/*.json`
- `providers/*.json`
- `basemaps/*.json`
- `overlays/*.json`
- `tools/*.json`
- `cameras/*.json`
- `transit/*.json`
- `reference/*.json` and `reference/country_shapes.geojson`

## Tests

- Backend/API E2E tests: `app/tests/e2e/*.py`
- Browser smoke tests: `app/client/src/app/e2e/*.spec.ts`
- Unit tests: `app/tests/unit/**/*.py`
- Agent scenario matrices and baselines: `app/tests/agent_benchmark/`
- Test runner: `app/tests/run_tests.bat`
