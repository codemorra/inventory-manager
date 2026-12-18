# Storage and configuration

## Default locations

| Runtime               | Application root                                                                  |
| --------------------- | --------------------------------------------------------------------------------- |
| Repository runs       | `InventoryData/` in the repository                                                |
| Windows desktop build | `%LOCALAPPDATA%\InventoryManager\`                                                |
| Linux desktop build   | `$XDG_DATA_HOME/inventory-manager/`, normally `~/.local/share/inventory-manager/` |
| Docker Compose        | `/app/InventoryData` in the persistent volume                                     |

The default layout below that root is:

```text
config/settings.json          # Preferences, storage locations and backup policy
config/window-state.json      # Desktop window position and size
config/device-credential.bin  # Desktop only: server device credential, encrypted by the operating system
config/device-credential.json # Desktop only, without a system keychain: the same, owner-only but unencrypted
data/inventory.db             # Inventories, items, templates and table views
data/attachments/             # Managed file copies
backups/                      # Data backup archives
logs/                         # Application and desktop logs
temp/                         # Temporary working files in repository and Docker runs
```

Desktop builds use an application-specific directory in the operating system's temporary storage instead of `<root>/temp/`. Completed or cancelled work is cleaned up; abandoned files are reconciled on a later startup.

The backend writes rotating logs to `logs/inventory-manager.log`; Electron also writes `logs/desktop.log`. Custom data and backup locations do not move settings or logs.

## Change storage locations

Use **Settings > Storage locations** to choose absolute data and backup paths. The data folder contains `inventory.db` and `attachments/`. Destinations must be absent or empty, with no overlap between application storage directories. **Use default** fills the corresponding input; confirming the change starts the move.

The application waits for active work, copies and verifies the files, then switches locations. Interrupted moves are recovered on startup. Keep enough free disk space for the copies and let the operation finish before closing the app.

In Docker, paths refer to the container. Choose locations inside persistent mounts; see [Docker storage](docker.md#your-data).

Directly editing the stored paths only selects directories at the next start; it does not move existing files. Use the interface to move an installation. Do not edit internal relocation or restore journals.

Only one backend or manual migration can use an application root at a time. Close a development backend before starting Electron with the same storage. The runtime lock in `config/.runtime-lock.sqlite` is released by the operating system when the process exits; deleting the file is not a recovery step.

## Back up an installation

Data backups from **Settings > Backups** contain SQLite and managed attachments, including templates and saved table views. They do not contain settings, window state, logs or automatic-backup history. See the [user guide](usage.md#backups-and-restore) for normal backup and restore steps and the [backup specification](application-backup.md) for validation and compatibility.

### First start after an upgrade from 1.1.0

The Python backend uses the same files and database format as 1.1.0 and upgrades a data folder in place. Before it changes anything, the first start on a folder that 1.1.0 last wrote copies `config/` (without the runtime lock and Electron's `desktop/` folder), the data folder and the database to `upgrade-backups/python-<UTC time>-<id>/` below the application folder, checks the copy against a manifest of SHA-256 hashes and only then marks the folder with `config/.python-local-runtime`. Backup archives, logs and temporary files are not copied. The copy needs the size of your data plus 10 % (at least 64 MiB) as free space in the application folder; otherwise the start stops with a message and nothing is changed. The copy is never deleted automatically, and a start that was interrupted before the marker was written may leave a second copy.

To go back to 1.1.0: close the application, then replace the contents of `config/` (keep `config/desktop/` and `config/.runtime-lock.sqlite*`) and the whole data folder with the same-named folders from the copy (`manifest.json` lists the original paths, including a separately configured database in `database/`), and start 1.1.0. Everything Python wrote after the first start (settings, inventories, attachments, backups) is not part of the copy and is lost on the way back; export what you need first. Do not go back after changing storage locations in a newer version.

For a complete installation copy, close the application and copy `config/`, the selected data folder and any backup folders you want to keep. Exclude `config/.runtime-lock.sqlite` and its SQLite journal files. Logs are optional; temporary files are not backup content. Include a separately configured database path if one is used.

Keep these copies together with a record of the application version. A raw installation copy retains configured paths, so check them before using it on another machine. Do not copy an active SQLite database as an ordinary file while the app is writing to it.

## Environment variables

The Python backend and the Electron launcher read process environment variables only. Docker uses the environment defined in [compose.yaml](../compose.yaml) and [Dockerfile](../Dockerfile).

| Variable                 | Purpose / default                                                                |
| ------------------------ | -------------------------------------------------------------------------------- |
| `INVENTORY_DATA_DIR`     | Absolute application root; defaults depend on the runtime above                  |
| `INVENTORY_DB_PATH`      | Absolute SQLite path; normally `<data folder>/inventory.db`                      |
| `INVENTORY_HOST`         | Backend bind address: `127.0.0.1`, or `0.0.0.0` inside the container             |
| `INVENTORY_PUBLIC_PORT`  | Container only: host port the container publishes; browser host and origin       |
| `INVENTORY_PORT`         | Backend port; `8000` for standalone runs                                         |
| `INVENTORY_LOG_LEVEL`    | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`; default `INFO`                |
| `INVENTORY_FRONTEND_DIR` | Optional absolute path to built frontend files; enables combined browser serving |
| `VITE_API_BASE_URL`      | Frontend build setting; `npm run dev` uses `/api` through the Vite proxy         |

Storage paths support `~/`. An explicit `INVENTORY_DB_PATH` overrides the settings-based database location and disables data relocation, while backup relocation remains available. Electron chooses a free loopback port; desktop preparation and Docker builds use `/api` for frontend requests.

Frontend configuration belongs in `frontend/.env`, based on [its example](../frontend/.env.example). Changing a frontend build setting requires rebuilding.

## Storage API and recovery

`GET /storage-locations` returns the shared settings revision, active/default paths, `dataMovable`, `pending`, `cleanupPending` and `moveFailed`. `PUT` accepts `expected_revision`, `dataDirectory` and `backupsDirectory`; `DELETE` with `expected_revision` cancels an unexecuted recovery plan. Responses use `Cache-Control: no-store`. Stale revisions return 409 `application_settings_conflict`; existing plans, pending cleanup or an explicit data override return 409 `storage_location_conflict`; invalid, occupied or overlapping destinations return 422 `storage_location_invalid`.

Startup resolves settings and restore recovery before opening the application database or relocating storage. Missing settings create a version-1 document; invalid existing settings stop startup without resetting them. Stored locations are optional `storage.dataDirectory` and `storage.backupsDirectory` entries in `config/settings.json`. Preferences and location changes share its revision.

Live relocation drains requests, streams, service work and file cleanup before closing SQLite. Import/export sessions and confirmation receipts survive the switch. Private staging copies are hashed and SQLite is checked before publication; symbolic links and special files in moved directories are rejected. Originals are retained until the new settings are activated atomically.

A persisted journal recovers interrupted moves. Failures restore the original locations; incomplete post-activation cleanup is retried while the new locations stay active. If storage cannot safely reopen, requests fail with 503 rather than initializing an empty database. The lifetime lock remains held while SQLite is closed for relocation or restoration.
