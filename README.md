# Inventory Manager

Inventory Manager is a local application for organizing personal inventories. Create lists with your own fields, manage items and attachments, and reuse inventory structures as templates.

Run it in a desktop window on Linux or Windows, or in your browser with Docker. Data stays in your local storage unless you connect it to a sync server of your own.

![Cable inventory with typed field values and grouped inventories in the sidebar](docs/screenshots/inventory.png)

## Features

- **Custom inventories:** Define the fields you need for each list, such as an item's name, quantity, purchase date or storage location. Choose from text, numbers, dates, times, durations, selections, checkboxes, links, files and automatic IDs.
- **Organization and templates:** Arrange inventories in groups and reuse their field structures as templates for new lists.
- **Search and editing:** Find items using text search and field-specific filters, sort by columns, and edit individual items or several table cells together. Add new rows directly in the table editor and arrange rows by drag and drop or keyboard.
- **Table layouts:** Choose visible columns, adjust their widths, and wrap long text. Each inventory keeps its own view settings.
- **Attachments and exchange:** Keep copies of documents and photos with your items, and click supported images to preview them in a modal. Exchange complete inventories with attachments as ZIP archives, or import and export CSV and Markdown tables with field mapping and validation on import.
- **Backups and storage:** Create and restore data backups, schedule daily or weekly backups, and choose where data and backup files are stored.
- **Synchronization:** Optionally keep several devices in step through a sync server that you run yourself. Every device keeps working offline, and conflicting changes are kept for you to decide.
- **Appearance and language:** Switch between German and English, light and dark themes, and several accent colors.

## How it works

Create an inventory through **New > New inventory** in the sidebar. Each inventory has its own fields: a cable collection might use connector type, length, quantity and a photo, while a tool inventory might use model, purchase date and storage location. Open **Inventory settings** beside the title to add and arrange these fields, mark required values and define selection options.

Add entries with **New item**. Use a row's edit action to change an item, or the table's pencil action to edit several cells, add rows and save the changes together. In the table editor, clear column sorting to move rows by dragging their handles or using the Up and Down arrow keys. Column headings also let you sort while editing; rows stay in place when cell values change. Search and filters narrow the list, and **View** lets you adjust which information the table shows outside editing mode.

Drag inventories into sidebar groups to organize larger collections. If several lists need the same fields, save an inventory's structure as a template and select it when creating the next list. Templates provide a starting point; each inventory can then be edited independently.

Attach files to keep managed copies with an item. Click a PNG, JPEG, GIF or WebP filename to open a preview, and use **Save as…** in its context menu to download the original. Export an inventory from its sidebar context menu as ZIP, CSV or Markdown. ZIP includes attached files and field types; table exports omit both and include all saved items regardless of active filters or view settings.

Choose **New > Import inventory** to select a ZIP archive, CSV file or Markdown table and review it before creating an independent inventory. For table imports, choose field names and types, skip unwanted columns and resolve validation errors before confirming. Use **Settings > Backups** to back up or restore data across all inventories.

See the [user guide](docs/usage.md) for field types, table controls, templates, backup instructions and synchronization.

## Technology

The frontend uses React and TypeScript, with Vite for development and builds and Tailwind CSS for styling. The backend is written in Python with FastAPI and SQLite. Electron provides the desktop window and starts the backend as a separate Python process.

Desktop runtime and local builds have been tested on Linux and Windows x64; the Docker runtime has been tested on Linux x64.

## Getting started

Clone the repository:

```bash
git clone https://github.com/codemorra/inventory-manager.git
cd inventory-manager
```

Choose a desktop build or use Docker. The project distributes source code and build scripts; finished applications and Docker images are built locally.

### Desktop builds

Install Node.js 24 or later, npm and [uv](https://docs.astral.sh/uv/) 0.13.10 or later, then build on the target operating system:

```bash
npm run build:desktop
```

This creates a self-contained Linux AppImage or portable Windows EXE in `dist/onefile/`. For an application directory instead:

```bash
npm run build:desktop:dir
```

The directory is created in `dist/onedir/inventory-manager/`; keep all its files together. It generally starts faster because the runtime files are already unpacked. The Windows single-file EXE extracts them at startup; a Linux AppImage normally mounts its contents and can extract them when needed.

Both formats include their runtime and need no separate Node.js or Python installation to run. Builds require internet access and replace the project's installed dependencies using `npm ci`.

See [desktop setup](docs/desktop.md) for prerequisites, output paths and platform notes.

### Docker

With Docker and the Compose plugin installed:

```bash
docker compose up --build -d
```

Open `http://localhost:8000`. Settings, data, attachments, backups and logs persist in a Docker volume. See [Docker setup](docs/docker.md) for the port, storage, timezone configuration and host-directory mounts.

### Sync server

To keep several devices in step, run the optional sync server with Docker Compose or as a systemd service on a Linux machine. See the [sync server guide](docs/sync-server.md) for the setup and the [user guide](docs/usage.md#synchronization) for connecting devices.

## Data and backups

Repository runs store data in `InventoryData/`. Desktop builds use `%LOCALAPPDATA%\InventoryManager\` on Windows and `$XDG_DATA_HOME/inventory-manager/` on Linux, normally `~/.local/share/inventory-manager/`. Docker uses its persistent volume.

Data and backup folders can be moved in **Settings > Storage locations**. Settings and logs stay at the application root. Files attached to items are independent copies; changing the original file does not update the attachment.

Create or restore data backups in **Settings > Backups**. Automatic backups are optional and run only while the application is running. Backups contain the database and managed attachments; application settings and logs are separate. See [storage and configuration](docs/storage.md) for paths and complete installation copies.

## Updates

Use **Settings > About > Check for updates** to check GitHub releases. Updates are installed manually.

Before updating, create and download a data backup, then close the application. Update the source checkout to the desired version. For desktop builds, repeat the build command and replace the old file or application directory. For development checkouts, reinstall dependencies as described under [Development](#development) and start again. For Docker, run `docker compose up --build -d` again.

Saved data remains in its selected location. Startup applies database migrations; using an older application does not reverse them. Backup restoration requires a matching database schema and migration history.

## Development

With Node.js 24 or later, npm and [uv](https://docs.astral.sh/uv/) 0.13.10 or later installed (uv fetches the pinned Python), install the dependencies from the repository root:

```bash
npm ci
npm --prefix frontend ci
npm --prefix desktop ci
```

Start the backend in one terminal:

```bash
npm run dev:backend
```

Start the frontend in another:

```bash
npm run dev:frontend
```

The Python backend defaults to `http://127.0.0.1:8000` and stores data in `InventoryData/`; the frontend normally uses `http://localhost:5173` and proxies `/api` to the backend. API documentation is served at `/docs`, `/redoc` and `/openapi.json` on the backend.

To run the desktop app during development instead:

```bash
npm run dev:desktop
```

This builds the application and opens Electron with its own backend on a free loopback port. Stop any development backend using the same data directory first.

Pull requests to `main` and `dev` automatically run type checking, linting, tests, builds and formatting checks through GitHub Actions. Run the same checks locally from the repository root before pushing:

```bash
npm run check
```

If formatting fails, run `npx prettier --write <file>` for each reported file, then repeat `npm run check`.

See the [development guide](docs/development.md) for project structure, individual checks and desktop smoke tests, and the [Python backend README](backend/python/README.md) for the backend, its checks and API maintenance.

This project was developed with the assistance of generative AI tools. Suggestions were reviewed, modified and tested as part of development.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.

Third-party tools, libraries and runtimes are subject to their own licenses. Their license terms and notices also apply when redistributing locally built applications or images.
