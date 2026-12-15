# Development

## Setup

Install Node.js 24 or later, npm and [uv](https://docs.astral.sh/uv/) 0.13.10 or later (uv fetches the pinned Python), then install each package from the repository root:

```bash
npm ci
npm --prefix frontend ci
npm --prefix desktop ci
```

The root, frontend and desktop packages have separate npm lockfiles; the Python backend is locked by `backend/python/uv.lock`.

Start the backend and frontend in separate terminals:

```bash
npm run dev:backend
npm run dev:frontend
```

`dev:backend` runs the Python backend on `InventoryData/`. The default addresses are `http://127.0.0.1:8000` and `http://localhost:5173`. Check backend readiness at `/health`. The Vite server proxies `/api` to the backend on `INVENTORY_PORT` (default 8000), so the browser needs no CORS access.

For Electron, use `npm run dev:desktop` instead. It builds the shared application and starts its own backend on a free loopback port. Stop any other backend using the same storage first. See [desktop setup](desktop.md) and [storage configuration](storage.md) for runtime differences.

## Project structure

| Path                           | Contents                                                                  |
| ------------------------------ | ------------------------------------------------------------------------- |
| `frontend/src/`                | React pages, components, hooks, API clients, types and DE/EN translations |
| `frontend/test/`               | Vitest and Testing Library tests                                          |
| `backend/python/`              | Python backend (FastAPI): domain rules, SQLite adapter, routes and tests  |
| `backend/test/fixtures/`       | Reference data of 1.1.0 (database, archives, contract checks)             |
| `backend/drizzle/`             | Database migrations and their metadata                                    |
| `desktop/src/`                 | Electron lifecycle, backend controller and window behavior                |
| `desktop/scripts/`, `scripts/` | Runtime preparation, builds, checks and version generation                |
| `desktop/test/`                | Unit tests and Electron smoke tests                                       |
| `assets/icons/`                | Shared SVG artwork and derived desktop icons                              |
| `docs/`                        | User guides, runtime setup and developer references                       |

Generated code, installed modules, application data, `build/`, `dist/` and `.local/` are excluded from Git.

## Quality checks

From the repository root:

```bash
npm run check
```

This runs type checking, linting, tests, builds and `prettier --check .` across the project. Individual stages are available as `npm run typecheck`, `npm run lint`, `npm test`, `npm run build` and `npm run format:check`. Package-specific scripts can be run with `npm --prefix frontend` or `npm --prefix desktop`.

Frontend tests use Vitest and Testing Library, desktop unit tests use `node:test`, and the Python backend uses `unittest` (see the [Python backend README](../backend/python/README.md)). The Python Local integration tests of the frontend (`frontend/test/local-backend.integration.test.ts`) run when `INVENTORY_LOCAL_PYTHON` names an interpreter with the Local extra, for example `backend/python/.venv/bin/python`. Tests use synthetic data and temporary storage. HTTP integration tests need local socket access. On Windows, tests that create real file symlinks require a terminal with the appropriate symlink privilege, such as an elevated PowerShell; an ordinary VS Code terminal may fail during fixture creation with `EPERM`. Keep these security checks enabled. Normal application use does not require elevated rights for these test fixtures. Do not point tests or experimental migrations at a real installation.

## Dependency audit

Pull requests audit the root, frontend and desktop npm lockfiles and the locked Python dependencies before
installing dependencies for the quality checks. Critical reports in any tree
and high or critical reports in npm's production trees fail the workflow.
Review the full reports as well. npm classifies Electron as a development
dependency, although its binary ships in desktop packages. Check Electron,
the frozen Python backend and its SQLite in the actual artifact.

The remaining `minimatch` reports come from Electron packaging, where patterns
come from build configuration, including a macOS-only transitive dependency.
The inspected packaging paths do not call `minimatch.escape()` with user input.
The remaining `tar` reports affect build tooling that processes build
artifacts, including checksum-pinned tool archives. Use the project's default
sources for build tooling and keep application backup and archive input on the
existing ZIP paths. No affected version of these dependencies is in the
packaged backend. Reassess the reports as the upstream dependency ranges change.

## Desktop smoke tests

To exercise the real Electron runtime with temporary data:

```bash
npm --prefix desktop run prepare:runtime
npm --prefix desktop run smoke
```

The smoke test covers startup, shutdown, restart, files, backups and window behavior. It runs headlessly and does not verify compositor-specific details such as Wayland taskbar icons.

To test a local build:

```bash
npm --prefix desktop run smoke:package -- path/to/application
```

The packaged smoke test uses the built application's frontend and frozen Python backend with isolated temporary data. `npm --prefix desktop run smoke:frozen -- path/to/package-directory` additionally checks the frozen command line, process control, table editing and exchange with the 1.1.0 test data, and `node scripts/smoke-docker.mjs` does the same for the Docker image.

Pass two application paths to check data preservation when replacing one build with another. These tests use temporary data and remove it afterward.

## Maintenance references

- [Python backend](../backend/python/README.md)
- [API behavior and revision checks](backend-api.md)
- [Inventory archive format](inventory-archive.md)
- [Backup format and restore recovery](application-backup.md)
- [Application versioning](app-versioning.md)
- [Icon source and regeneration](../assets/icons/README.md)

Keep user-facing changes translated in German and English. Update the relevant guide when behavior changes and the OpenAPI source when the API changes. Markdown prose uses one source line per paragraph.
