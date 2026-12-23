# Run with Docker

You need Docker with the Compose plugin, or Docker Desktop using Linux containers. The image is built locally from this repository.

## Start and stop

From the repository root:

```bash
docker compose up --build -d
docker compose ps
```

Open `http://localhost:8000`. The app is accessible only from the Docker host by default. To use another port, set `INVENTORY_HOST_PORT` in the environment or in a `.env` file next to `compose.yaml`, for example `INVENTORY_HOST_PORT=8080`. The same value tells the backend which host port the browser uses; changing only the port mapping makes the backend reject the browser's requests. Without Compose, publish the port on loopback only (`-p 127.0.0.1:8080:8000`) and pass `-e INVENTORY_PUBLIC_PORT=8080`.

To stop and start the app:

```bash
docker compose stop
docker compose start
```

The container has up to five minutes to shut down cleanly. Let large uploads, backups or storage moves finish before stopping it. The health status in `docker compose ps` uses `/health`, with ten minutes of start period; API documentation is available at `/docs`.

## Your data

Compose stores settings, inventories, attachments, backups and logs in the `inventory-manager-data` volume, mounted at `/app/InventoryData`:

```text
config/    # Settings
data/      # Database and attachments
backups/   # Backup archives
logs/      # Application logs
temp/      # Temporary files
```

Rebuilding or removing the container preserves this volume. **`docker compose down -v` deletes it and its contents.** Keep the same Compose project name and volume mapping when updating.

The first start creates an empty installation. Existing data in the repository and local `.env` files are not included in the image. The image runs the Python backend on Debian 13.

Storage paths entered in Settings refer to the container. Keep them below `/app/InventoryData`, or mount additional persistent directories before choosing other locations. Files outside these mounts are lost when the container is replaced.

Automatic backups are disabled by default and use UTC in the container. To use another timezone, add this under `services.app` in `compose.yaml` and recreate the container:

```yaml
environment:
  TZ: Europe/Berlin
```

## Use a host directory

For a new installation, create a directory with write permissions for the container user (`10001:10001`):

```bash
sudo install -d -o 10001 -g 10001 -m 0755 .local/docker/InventoryData
```

Replace the app's volume entry in `compose.yaml` with:

```yaml
volumes:
  - ./.local/docker/InventoryData:/app/InventoryData
```

For an existing installation, stop the app and copy its storage contents to the new directory first, preserving ownership and permissions. Include any custom data and backup locations, and keep the original files until you have checked the result. Changing the mount alone does not move your data.

## Update and back up

Before updating, create and download a backup in Settings. It contains the database and attachments. Settings are separate: for a complete copy, stop the app and also save `config/` and any custom data or backup directories. Logs are optional; temporary files and runtime locks are not backup content. See [application backups](application-backup.md).

After obtaining the desired source version, run:

```bash
docker compose up --build -d
```

Check the container's health and your saved data afterward. Startup applies database migrations automatically. An older image does not undo them; restoring a backup currently requires a matching database schema and migration history.

### First start of this version on a 1.1.0 volume

The first start with an existing 1.1.0 volume backs up `config/` and the data folder to `upgrade-backups/python-<UTC time>-<id>/` inside the volume before it changes anything, checks the copy and only then marks the volume (`config/.python-local-runtime`). The service answers `/health` only after that; the health check allows ten minutes. It needs the size of your data plus 10 % (at least 64 MiB) as free space in the volume and stops with a message in `docker compose logs app` if there is less. Backup archives and logs are not copied.

To go back to 1.1.0, stop the app, replace the contents of `config/` and the data folder in the volume with the same-named folders from that copy, check out the 1.1.0 sources and run `docker compose up --build -d`. What the new version wrote after its first start is not part of the copy and is lost. See [storage](storage.md#first-start-after-an-upgrade-from-110) for the details.

## Synchronize with other devices

This installation can connect to a [sync server](sync-server.md) like any other device; see [Synchronization](usage.md#synchronization). By default it keeps the credential from pairing only in memory and has to be paired again after every restart of the container. To keep it in the volume, add this under `services.app.environment` in `compose.yaml` before pairing and recreate the container:

```yaml
INVENTORY_DEVICE_CREDENTIAL_FILE: /app/InventoryData/config/device-credential.json
```

The file is readable only by the container user but not encrypted. Whoever can read the volume or a copy of `config/` can use the connection of this device until the device is revoked on the server.

If the server's certificate comes from your own certificate authority, also mount its certificate into the container and set `INVENTORY_SERVER_CA_FILE` to its path there.

## Logs

For startup errors and container output:

```bash
docker compose logs app
```

For the application log:

```bash
docker compose exec app tail -n 100 /app/InventoryData/logs/inventory-manager.log
```
