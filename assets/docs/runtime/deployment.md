# Deployment

Last updated: 2026-12-31

## Backend persistence

AEGIS is a local SQLite application. With the supplied `settings/.env` the
database file is `<repo>/data/database.db`; without that setting it is
`<repo>/data/runtime/database.db`. Move it by setting `AEGIS_DATA_DIR` to a directory that the application can read and write.

An empty database file is initialized at the current Alembic head and seeded on
first startup. Existing files at a known earlier revision are upgraded; unknown
revisions are rejected and require an explicit rebuild. A populated file without an Alembic
revision is rejected; startup never stamps, deletes, or silently replaces
existing data. The migration workflow takes a temporary backup and restores it
if migration or first-start seeding fails.

Back up the SQLite file before upgrading the application. If a legacy or
corrupt file cannot be opened, preserve it for investigation and create a new
data directory only after the original has been safely copied.

## Interoperability

- in the launcher and any production-style run, the backend serves the built
  frontend (`app/client/dist/browser`) and `/api` from one origin, so no
  proxy or second server is involved; unknown `/api/*` paths return 404 and
  other unknown paths fall back to `index.html`;
- the Angular dev server and `app/client/proxy.conf.cjs` are for development
  only;
- the Windows launcher supervises the single backend process using the
  portable runtimes under `runtimes/` and stops it on Ctrl+C.

## Operational constraints

- SQLite permits one writer at a time; AEGIS uses WAL, a busy timeout, short
  transactions, and per-operation sessions for normal local concurrency;
- active run execution occurs in the backend process; run state and event
  history are persisted in SQLite;
- cancellation is cooperative;
- the supported deployment is a trusted local workstation with a loopback
  listener and a same-origin browser. HTTP routes do not implement a general
  multi-user authentication layer. The realtime WebSocket checks the origin
  and negotiates the application subprotocol;
- external data sources influence runtime reliability based on network and
  credential state;
- a load-balanced deployment is outside the supported single-process runtime
  model.

## Distribution notes

Current scripts optimize for local execution rather than a standalone server
bundle. Use `setup_and_maintenance.ps1` for the supported Windows workflow or the
manual commands in `assets/docs/runtime/startup.md`. There is no first-class
container or hosted deployment manifest in this checkout.
