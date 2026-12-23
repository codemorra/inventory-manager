# Sync server

The sync server keeps the inventories of several devices in step, for example a desktop computer and a laptop. It is optional: the application works without it, and paired devices keep working while the server is unreachable. This guide is for the person who runs the server. For pairing and daily use in the application, see [Synchronization](usage.md#synchronization) in the user guide.

The server has no web interface. You manage it on its command line, and devices sign in with a credential they receive when they are paired.

## Before you start

- **A Linux x64 server** with Docker and the Compose plugin. A [manual installation](#install-without-docker) works too.
- **HTTPS.** Devices connect only to an `https://` address with a certificate they trust. It comes either from your reverse proxy or from the server itself.
- **Disk space** for the database, one copy of every attached file, and the backups. Every full backup contains all files again.

Make the server reachable only through a VPN such as WireGuard if you can. Every device then needs the VPN to synchronize, but nobody else can reach the server. The data and the backups are not encrypted on the server: whoever administers it can read them.

Choose one of two variants:

| Variant    | Accounts                                    | Choose it if                                     |
| ---------- | ------------------------------------------- | ------------------------------------------------ |
| SQLite     | Exactly one, with any number of devices     | You synchronize your own devices                 |
| PostgreSQL | One or more, each with its own private data | Several people use the server with separate data |

The data cannot be moved from one variant to the other. If you change your mind, run `docker compose down` first, set up the other variant as a new server, and pair and compare the devices again.

## Install with Docker Compose

Clone the repository on the server and create your settings:

```bash
git clone https://github.com/codemorra/inventory-manager.git
cd inventory-manager/deploy/sync-server
install -m 600 .env.example .env
```

All further commands run in `deploy/sync-server`. Your settings belong in two files that Git ignores: `.env` for values and `compose.local.yaml` for ports, networks and certificates. Do not edit the other files, so that updates apply cleanly. In `.env`, remove the `#` in front of a setting to use it.

### 1. Choose the variant

SQLite is preset. For PostgreSQL, set these lines in `.env`:

```ini
COMPOSE_FILE=compose.postgresql.yaml:compose.local.yaml
POSTGRES_PASSWORD=<password>
```

Create the password with `openssl rand -hex 24`. Use only letters and digits, and set it before the first start: changing the line later does not change it in the database.

### 2. Choose how devices reach the server

Create `compose.local.yaml` for **one** of these cases. The server does not start without one of them, because it refuses unencrypted connections from a network.

#### A reverse proxy in a container

The proxy and the server share a Docker network. This example assumes that it is called `proxy`:

```yaml
services:
  sync:
    networks:
      default:
      proxy:
        aliases:
          - inventory-sync

networks:
  proxy:
    external: true
```

Find the addresses of that network:

```bash
docker network inspect proxy -f '{{range .IPAM.Config}}{{println .Subnet}}{{end}}'
```

Enter them in `.env`, separated by commas if there are several:

```ini
INVENTORY_TRUSTED_PROXIES=172.20.0.0/16
```

Let the proxy forward your host name to `http://inventory-sync:8000`.

#### A reverse proxy on the host

The server listens only on the host itself, here on port 8010. The fixed network makes the address predictable from which the proxy's requests arrive. Choose another range if this one is in use:

```yaml
services:
  sync:
    ports:
      - "127.0.0.1:8010:8000"

networks:
  default:
    ipam:
      config:
        - subnet: 172.31.250.0/24
          gateway: 172.31.250.1
```

In `.env`:

```ini
INVENTORY_TRUSTED_PROXIES=172.31.250.1
```

Let the proxy forward your host name to `http://127.0.0.1:8010`.

#### No proxy: the server uses a certificate itself

```yaml
services:
  sync:
    ports:
      - "443:8000"
    volumes:
      - ./tls:/run/tls:ro
```

To listen on one address only, for example that of a VPN, write `"10.8.0.1:443:8000"`. Ports published by Docker can bypass the firewall rules of the host, so check from outside what is reachable.

In `.env`:

```ini
INVENTORY_TLS_CERT_FILE=/run/tls/fullchain.pem
INVENTORY_TLS_KEY_FILE=/run/tls/key.pem
```

Create the directory `tls` and put the certificate with its chain (`fullchain.pem`) and the private key (`key.pem`) into it. The server runs as user 10001 and accepts only a key that nobody else can read:

```bash
sudo chown 10001:10001 tls/key.pem
sudo chmod 600 tls/key.pem
```

#### What a proxy must do

- Set `X-Forwarded-Proto` to `https` and `X-Forwarded-For` to the address of the device, replacing values sent by the device.
- Accept request bodies as large as your largest attached file. Many proxies limit them to a few megabytes by default.
- Pass uploads and downloads through instead of collecting them first, or have enough disk space for that.

### 3. Start and check

```bash
docker compose up --build -d --wait
docker compose ps
```

The service `sync` must be `healthy`. If it is not, `docker compose logs sync` names the reason.

Then check the address the devices will use, from one of the devices:

```bash
curl https://inventory.example.org/health/ready
curl -o /dev/null -w '%{http_code}\n' https://inventory.example.org/api/v1/device
```

The first answer contains `"status":"ready"`. The second is `401`, because the request has no credential. If it is `403`, the server does not trust your proxy: check `INVENTORY_TRUSTED_PROXIES` and that the proxy sends `X-Forwarded-Proto`.

### 4. Create an account and pair devices

```bash
docker compose run --rm sync bootstrap home
docker compose run --rm sync pairing-code create home
```

`home` is the name of the account; choose your own. Enter the code in the application under **Settings > Synchronization**. It is valid for ten minutes and for one device, so create a new one for each device.

## Accounts and devices

| Command, after `docker compose run --rm sync` | Effect                                                            |
| --------------------------------------------- | ----------------------------------------------------------------- |
| `account list`                                | Show all accounts                                                 |
| `account create NAME`                         | Add an account (PostgreSQL only)                                  |
| `account lock NAME`, `account unlock NAME`    | Stop all devices of an account, or allow them again; data is kept |
| `device list NAME`                            | Show the devices of an account with their IDs                     |
| `device revoke NAME DEVICE-ID`                | Shut out a device at once, for example a lost one                 |
| `sync status NAME`                            | Show open conflicts and how far each device is                    |

A revoked device keeps the data it already has. The [backend documentation](../backend/python/README.md#server-accounts) lists all commands.

## Certificates

After a renewal, replace the files in `tls`, set owner and mode of the key again and restart the server. Devices reconnect by themselves.

```bash
docker compose restart sync
```

If the certificate comes from your own certificate authority, every device must trust that authority: add its certificate to the operating system, or start the application with the environment variable `INVENTORY_SERVER_CA_FILE` set to the absolute path of the PEM file.

## Backups

A full backup contains all accounts, devices and files. It can be created while the server runs:

```bash
docker compose run --rm sync backup create full
docker compose run --rm sync backup list
```

Let the server create one every night and keep the last seven:

```bash
docker compose run --rm sync backup schedule set --interval daily --time 03:00 --max-count 7
docker compose run --rm sync backup schedule enable
docker compose run --rm sync backup schedule show
```

The time is UTC unless you set `TZ` in `.env`, for example `TZ=Europe/Berlin`, and run `docker compose up -d`. If that time has already passed today, the first backup starts within a minute. Only scheduled backups are deleted automatically; delete others yourself.

The backups are stored in a Docker volume on the same server. Copy them to another machine regularly. This copies one of the listed files to the current directory:

```bash
docker compose cp sync:/srv/backups/<file> .
```

The archives are not encrypted, so keep the copies private. They do not contain `.env`, `compose.local.yaml` or the certificate. **`docker compose down -v` deletes the data and the backups on the server.**

### Restore

A restore replaces everything on the server with the state of the backup. The current state is saved as another backup first.

```bash
docker compose stop sync
docker compose run --rm sync restore full /srv/backups/<file> --confirm full
docker compose up -d --wait
```

Afterwards, every device shows **Comparison needed**. Compare the data on each one; changes made since the backup are still on the devices. **Merge both** keeps them, **Keep the server's data** returns the device to the state of the backup.

To restore on a new server, install it up to step 2 with the same variant. Copy the archive to the current directory and then into the volume:

```bash
docker compose build
docker compose run --rm -T --entrypoint sh sync -c 'umask 077; cat > /srv/backups/<file>' < <file>
```

Then restore as above. On a new server the devices are suspended until you allow each one, so that a stolen backup does not let anyone in:

```bash
docker compose run --rm sync device list home
docker compose run --rm sync device resume home <device-id>
```

Then choose **Retry** on each device and compare its data. If the address of the server changed, pair the devices again instead.

## Update

Get the new version and start it:

```bash
git pull
docker compose up --build -d --wait
```

If the new version changes the database, the server first writes a full backup with the origin `pre-migration` and starts only once that backup is complete. This needs as much free space as a full backup and can take a while; `docker compose logs -f sync` shows it. The server does not start and changes nothing if the backup fails. These backups are not deleted automatically.

If the versions of the server and an application no longer fit together, the application shows **Update needed**. Work on the device continues, and synchronization resumes after the update.

### Return to the previous version

First find out whether the update changed the database:

```bash
docker compose run --rm sync backup list
```

If there is no `pre-migration` backup from the update, check out the previous version and run `docker compose up --build -d --wait` again. That is all.

Otherwise the previous version cannot read the changed database. Stop the server, check out the previous version and build it:

```bash
docker compose stop sync
git checkout <previous-version>
docker compose build
```

Move the changed database away. With SQLite:

```bash
docker compose run --rm --entrypoint sh sync -c 'cd /srv/sync/data && mkdir newer && mv server.db* newer/'
```

With PostgreSQL:

```bash
docker compose exec database psql -U inventory -d postgres -c 'ALTER DATABASE inventory RENAME TO inventory_newer' -c 'CREATE DATABASE inventory'
```

Then [restore](#restore) the `pre-migration` backup, start the server, and allow the devices with `device resume` as on a new server. What was synchronized after the update is still on the devices, and **Merge both** sends it again.

## Install without Docker

This needs Git, [uv](https://docs.astral.sh/uv/) 0.13.10 or later and systemd. uv installs the Python version the server needs. The server runs as its own user, who can read the program but not change it:

```bash
sudo useradd --system --home-dir /var/lib/inventory-sync --shell /usr/sbin/nologin inventory-sync
sudo git clone https://github.com/codemorra/inventory-manager.git /opt/inventory-manager
sudo env UV_PYTHON_INSTALL_DIR=/opt/inventory-manager-python "$(command -v uv)" sync --locked --extra server --no-default-groups --directory /opt/inventory-manager/backend/python
sudo install -m 600 /dev/null /etc/inventory-sync.env
```

Without `UV_PYTHON_INSTALL_DIR`, uv would install Python in the home directory of the administrator, where the server's user cannot read it.

Put the settings into `/etc/inventory-sync.env`. This example is for a reverse proxy on the same host that forwards to `http://127.0.0.1:8010`:

```ini
INVENTORY_DATA_DIR=/var/lib/inventory-sync
INVENTORY_HOST=127.0.0.1
INVENTORY_PORT=8010
INVENTORY_TRUSTED_PROXIES=127.0.0.1
```

Without a proxy, set `INVENTORY_HOST=0.0.0.0`, `INVENTORY_TLS_CERT_FILE` and `INVENTORY_TLS_KEY_FILE` instead of the last line. The key must belong to `inventory-sync` and have mode 0600. The server cannot use ports below 1024 this way. The [backend documentation](../backend/python/README.md#sync-server) describes all settings.

Create `/etc/systemd/system/inventory-sync.service`:

```ini
[Unit]
Description=Inventory Manager sync server
Wants=network-online.target
After=network-online.target

[Service]
User=inventory-sync
Group=inventory-sync
EnvironmentFile=/etc/inventory-sync.env
WorkingDirectory=/opt/inventory-manager/backend/python
ExecStart=/opt/inventory-manager/backend/python/.venv/bin/python -m inventory_server.sync
StateDirectory=inventory-sync
StateDirectoryMode=0700
UMask=0077
Restart=on-failure
RestartSec=10
# Running transfers and backups may finish before the server stops.
TimeoutStopSec=5min
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

Start it and look at the log:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now inventory-sync
systemctl status inventory-sync
curl http://127.0.0.1:8010/health/ready
```

For the commands in this guide, create the script `/usr/local/sbin/inventory-sync`. It runs them as the server's user with the server's settings:

```sh
#!/bin/sh
exec systemd-run --quiet --pipe --wait --collect \
  -p User=inventory-sync -p EnvironmentFile=/etc/inventory-sync.env -p UMask=0077 \
  -p WorkingDirectory=/opt/inventory-manager/backend/python \
  /opt/inventory-manager/backend/python/.venv/bin/python -m inventory_server.sync "$@"
```

```bash
sudo chmod 755 /usr/local/sbin/inventory-sync
sudo inventory-sync bootstrap home
sudo inventory-sync pairing-code create home
```

Use `sudo inventory-sync` wherever this guide says `docker compose run --rm sync`, and `sudo systemctl stop inventory-sync` and `start` around a restore. Backups are stored in `/var/lib/inventory-sync/backups`; scheduled ones use the time zone of the host.

To update, stop the service, run `sudo git -C /opt/inventory-manager pull`, repeat the `uv sync` command above and start the service again.

### Use your own PostgreSQL

The server needs a database of its own whose owner is its user, because a restore creates a temporary schema:

```sql
CREATE ROLE inventory LOGIN PASSWORD '<password>';
CREATE DATABASE inventory OWNER inventory;
```

Add the address to `/etc/inventory-sync.env` before the first start. Use only letters and digits in the password:

```ini
INVENTORY_DATABASE_URL=postgresql://inventory:<password>@127.0.0.1/inventory
```

If several servers with their own data directories share this database, stop all of them before a restore or an update.

## If something does not work

| What you see                                                                | What to do                                                                                                       |
| --------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `Plain HTTP is only served on a loopback address or behind …` in the log    | Set `INVENTORY_TRUSTED_PROXIES` or the certificate, see [step 2](#2-choose-how-devices-reach-the-server)         |
| The application says that the certificate is not trusted                    | Use a certificate with its complete chain, or see [Certificates](#certificates)                                  |
| The application says that a file could not be transferred when connecting   | Check the body limit and timeouts of the proxy, then compare again                                               |
| The application says that the server refused the device                     | Look at `device list` and `account list`: the device is revoked or suspended, or the account is locked           |
| The server does not start after an update                                   | The log names the reason, for example too little free space for the backup. The database is unchanged until then |
| A restore is refused because the server or another command is still running | Stop the server and wait for running commands to finish                                                          |
