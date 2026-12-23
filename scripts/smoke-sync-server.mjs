import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { chmod, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import {
  api,
  docker,
  exec,
  removeCreated,
  startApp,
  suffix,
  volume,
} from "./docker-tools.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const localImage = process.argv[2] ?? "inventory-manager-smoke";
const serverImage = `inventory-sync-server-smoke-${suffix}`;
const stacks = [];
const networks = [];
// The shell's variables win over .env, so none that the Compose files read may come from outside.
const environment = Object.fromEntries(
  Object.entries(process.env).filter(
    ([name]) => !/^(COMPOSE|INVENTORY|POSTGRES)_/.test(name) && name !== "TZ",
  ),
);

// Creates the database of an earlier version with one account, as its server left it.
const OLD_DATABASE = `
import os
from pathlib import Path
from sqlalchemy import text
from inventory_domain.identity import new_id
from inventory_server.configuration import parse_database_url
from inventory_server.database import create_database_engine, upgrade_to, write_connection
from inventory_server.root import ServerPaths, create_directories
paths = ServerPaths(Path(os.environ["INVENTORY_DATA_DIR"]))
create_directories(paths)
url = os.environ.get("INVENTORY_DATABASE_URL")
now, account = "2026-12-01T00:00:00.000Z", new_id()
with write_connection(create_database_engine(paths, parse_database_url(url) if url else None)) as db, db.begin():
    upgrade_to(db, "0009")
    db.execute(text("INSERT INTO accounts VALUES (:a, :n)"), {"a": account, "n": now})
    db.execute(text("INSERT INTO account_data VALUES (:a, :d, 1, 0, 0)"), {"a": account, "d": new_id()})
    db.execute(text("INSERT INTO account_profiles VALUES (:a, 'home', 'home', 'active', :n)"), {"a": account, "n": now})
`;
// Prints status and error code of a device request without a credential.
const REQUEST = `
import http.client, json, sys
connection = http.client.HTTPConnection(sys.argv[1], 8000, timeout=10)
connection.request("GET", "/api/v1/device", headers=dict(part.split("=") for part in sys.argv[2:]))
answer = connection.getresponse()
print(answer.status, json.loads(answer.read())["detail"]["code"])
`;
const CONNECT = `
import socket, sys
socket.create_connection((sys.argv[1], 5432), timeout=5).close()
`;

/**
 * Set up a Compose project of a shipped Compose file as an operator does: with an own .env and compose.local.yaml.
 * @param {string} name Project name prefix.
 * @param {"sqlite" | "postgresql"} variant The Compose file.
 * @param {(directory: string) => { settings: Record<string, string>, local?: object }} configure Settings for .env and
 *   the content of compose.local.yaml, given the project's temporary directory.
 * @returns {Promise<{ name: string, directory: string, compose: (...args: string[]) => Promise<string> }>} The project;
 *   `compose` runs `docker compose` for it and resolves with the trimmed standard output.
 */
async function createStack(name, variant, configure) {
  const directory = await mkdtemp(join(tmpdir(), "inventory-sync-smoke-"));
  const { settings, local = {} } = configure(directory);
  const shipped = join(root, "deploy/sync-server", `compose.${variant}.yaml`);
  const own = join(directory, "compose.local.yaml");
  const env = join(directory, ".env");
  // JSON is valid YAML.
  await writeFile(own, JSON.stringify(local));
  await writeFile(
    env,
    Object.entries({ COMPOSE_FILE: `${shipped}:${own}`, ...settings })
      .map(([key, value]) => `${key}=${value}\n`)
      .join(""),
    { mode: 0o600 },
  );
  const project = `${name}-${suffix}`;
  const stack = {
    name: project,
    directory,
    async compose(...args) {
      const running = exec(
        "docker",
        ["compose", "-p", project, "--env-file", env, ...args],
        { env: environment, maxBuffer: 1 << 26 },
      );
      running.child.stdin.end();
      return (await running).stdout.trim();
    },
  };
  stacks.push(stack);
  return stack;
}

/** Run an operator command in its own container, as the guide describes. */
function command(stack, ...args) {
  return stack.compose("run", "--rm", "-T", "sync", ...args);
}

/** Start the project and wait until the health check of the image passes. */
async function up(stack) {
  await stack.compose("up", "-d", "--wait", "--wait-timeout", "300");
  assert.equal(
    await docker(
      "inspect",
      "-f",
      "{{.State.Health.Status}}",
      await stack.compose("ps", "-q", "sync"),
    ),
    "healthy",
  );
}

/** Stop the server and require the orderly end; Uvicorn re-raises the signal, so the exit status is 143. */
async function stopServer(stack) {
  await stack.compose("stop", "sync");
  const id = await stack.compose("ps", "-aq", "sync");
  assert.ok(
    ["0", "143"].includes(
      await docker("inspect", "-f", "{{.State.ExitCode}}", id),
    ),
  );
  const last = await stack.compose(
    ...["run", "--rm", "-T", "--entrypoint", "tail", "sync"],
    ...["-n", "1", "/srv/sync/logs/inventory-server.log"],
  );
  assert.equal(JSON.parse(last).message, "Application stopped");
}

/** The user and the modes of a running server's directories. */
async function checkOwnership(stack) {
  const run = (...args) => stack.compose("exec", "-T", "sync", ...args);
  assert.equal(await run("id", "-u"), "10001");
  const directories = ["/srv/sync", "/srv/backups", "/srv/sync/data/originals"];
  assert.equal(
    await run("stat", "-c", "%a %u:%g", ...directories),
    directories.map(() => "700 10001:10001").join("\n"),
  );
}

/** Back up the running server, restore the archive and start it again on the same volumes. */
async function backUpAndRestore(stack) {
  const accounts = await command(stack, "account", "list");
  const [, archive] = (await command(stack, "backup", "create", "full")).match(
    /^Created full backup (\S+) /,
  );
  assert.match(
    await command(stack, "backup", "list"),
    /\tfull\tmanual\t.*\tcomplete$/m,
  );
  const restore = ["restore", "full", archive, "--confirm", "full"];
  await assert.rejects(
    command(stack, ...restore),
    /The server is running on this data root/,
  );
  await stopServer(stack);
  assert.match(await command(stack, ...restore), /generation 2/);
  await up(stack);
  assert.equal(await command(stack, "account", "list"), accounts);
}

/** Create a pairing code of an account and return it. */
async function pairingCode(stack, account) {
  const output = await command(stack, "pairing-code", "create", account);
  return output.match(/: (\S+) \(valid until/)[1];
}

/** Send a request to a device and return its JSON answer, which must be successful. */
async function call(device, method, path, body, headers) {
  const response = await api(device.origin, path, {
    method,
    headers,
    body: headers ? body : body && JSON.stringify(body),
  });
  const text = await response.text();
  assert.ok(response.ok, `${method} ${path}: ${response.status} ${text}`);
  return JSON.parse(text);
}

/** Pair a device with the server and carry out its first comparison; one side must be empty. */
async function connect(device, origin, code, name) {
  await call(device, "POST", "/device-credential/pair", { origin, code, name });
  const { id } = await call(device, "POST", "/sync/comparison");
  await call(device, "POST", `/sync/comparison/${id}/confirm`, {
    choice: "connect",
  });
  for (let attempt = 0; attempt < 120; attempt++) {
    const { job } = await call(device, "GET", "/sync/status");
    if (job.state === "succeeded") return;
    assert.equal(job.state, "running", JSON.stringify(job));
    await delay(500);
  }
  throw new Error(`${name} did not finish its first comparison.`);
}

/** SQLite with its own certificate: two devices sync an attachment; then the operator's daily work. */
async function directTls() {
  const stack = await createStack("sync-smoke-tls", "sqlite", (directory) => ({
    settings: {
      INVENTORY_TLS_CERT_FILE: "/run/tls/cert.pem",
      INVENTORY_TLS_KEY_FILE: "/run/tls/key.pem",
    },
    local: {
      services: { sync: { volumes: [`${directory}/tls:/run/tls:ro`] } },
    },
  }));
  const tls = join(stack.directory, "tls");
  await mkdir(tls);
  await exec("openssl", [
    ...["req", "-x509", "-newkey", "ec", "-pkeyopt"],
    ...["ec_paramgen_curve:P-256", "-nodes", "-days", "1", "-subj", "/CN=sync"],
    ...["-addext", "subjectAltName=DNS:sync"],
    ...["-addext", "basicConstraints=critical,CA:TRUE"],
    ...["-keyout", join(tls, "key.pem"), "-out", join(tls, "cert.pem")],
  ]);
  await chmod(tls, 0o755);
  await chmod(join(tls, "cert.pem"), 0o644);
  await chmod(join(tls, "key.pem"), 0o600);
  await stack.compose("build");
  // Only root can give the key to the server's user.
  await stack.compose(
    ...["run", "--rm", "-T", "--user", "0", "--entrypoint", "chown"],
    ...["-v", `${tls}:/tls`, "sync", "10001:10001", "/tls/key.pem"],
  );

  // Without a certificate or a trusted proxy, nothing listens on the network.
  await assert.rejects(
    docker("run", "--rm", `${stack.name}-sync`),
    /Plain HTTP is only served on a loopback address or behind INVENTORY_TRUSTED_PROXIES/,
  );

  await up(stack);
  await checkOwnership(stack);
  await command(stack, "bootstrap", "home");
  const options = [
    ...["--network", `${stack.name}_default`],
    ...["-v", `${join(tls, "cert.pem")}:/run/ca.pem:ro`],
    ...["-e", "INVENTORY_SERVER_CA_FILE=/run/ca.pem"],
  ];
  const [laptop, phone] = await Promise.all([
    startApp(
      localImage,
      "sync-smoke-laptop",
      await volume("sync-smoke-laptop"),
      options,
    ),
    startApp(
      localImage,
      "sync-smoke-phone",
      await volume("sync-smoke-phone"),
      options,
    ),
  ]);
  const inventory = await call(laptop, "POST", "/inventories", {
    name: "Tools",
  });
  const fields = `/inventories/${inventory.id}/fields`;
  const field = await call(laptop, "POST", fields, {
    name: "Manual",
    field_type: "attachment",
  });
  const files = `${fields}/${field.id}/attachments`;
  const content = randomBytes(1 << 20);
  const file = await call(laptop, "POST", files, content, {
    "Content-Type": "application/octet-stream",
    "X-File-Name": "manual.bin",
  });
  await call(laptop, "POST", `/inventories/${inventory.id}/items`, {
    values: [{ field_id: field.id, value: [file.id] }],
  });
  const origin = "https://sync:8000";
  await connect(laptop, origin, await pairingCode(stack, "home"), "Laptop");
  await connect(phone, origin, await pairingCode(stack, "home"), "Phone");
  assert.deepEqual(
    (await call(phone, "GET", "/inventories")).map((item) => item.name),
    ["Tools"],
  );
  const received = await api(phone.origin, `${files}/${file.id}/download`);
  assert.ok(content.equals(Buffer.from(await received.arrayBuffer())));

  await backUpAndRestore(stack);
  await stopServer(stack);
}

/** PostgreSQL behind a proxy in a container on a shared network: forwarded requests, accounts, isolation. */
async function behindProxy() {
  const network = `sync-smoke-proxy-${suffix}`;
  await docker("network", "create", network);
  networks.push(network);
  const subnet = await docker(
    ...["network", "inspect", "-f"],
    ...["{{(index .IPAM.Config 0).Subnet}}", network],
  );
  const alias = `sync-server-${suffix}`;
  const stack = await createStack("sync-smoke-proxy", "postgresql", () => ({
    settings: {
      POSTGRES_PASSWORD: randomBytes(24).toString("hex"),
      INVENTORY_TRUSTED_PROXIES: subnet,
    },
    local: {
      services: { sync: { networks: { proxy: { aliases: [alias] } } } },
      networks: { proxy: { external: true, name: network } },
    },
  }));
  await stack.compose("build");
  await up(stack);
  await checkOwnership(stack);
  await command(stack, "bootstrap", "home");
  await command(stack, "account", "create", "club");
  const accounts = (await command(stack, "account", "list")).split("\n");
  assert.equal(accounts.length, 3, "A header and two accounts.");

  // The proxy's position: a container on the shared network.
  const onNetwork = (...args) =>
    docker(
      ...["run", "--rm", "--network", network, "--entrypoint", "python"],
      ...[`${stack.name}-sync`, "-c", ...args],
    );
  const forwarded = "X-Forwarded-Proto=https";
  assert.equal(await onNetwork(REQUEST, alias), "403 https_required");
  assert.match(await onNetwork(REQUEST, alias, forwarded), /^401 /);
  const inside = (...args) =>
    stack.compose("exec", "-T", "sync", "python", "-c", ...args);
  assert.equal(
    await inside(REQUEST, "127.0.0.1", forwarded),
    "403 https_required",
    "The header counts only from a trusted address.",
  );

  const [database] = JSON.parse(
    await docker("inspect", await stack.compose("ps", "-q", "database")),
  );
  const own = `${stack.name}_database`;
  assert.deepEqual(Object.keys(database.NetworkSettings.Networks), [own]);
  assert.deepEqual(
    Object.values(database.NetworkSettings.Ports).filter(Boolean),
    [],
  );
  const { IPAddress: address } = database.NetworkSettings.Networks[own];
  await inside(CONNECT, address);
  await assert.rejects(onNetwork(CONNECT, address), /TimeoutError|OSError/);
  await assert.rejects(
    onNetwork(CONNECT, "inventory-sync-database"),
    /gaierror/,
  );

  await backUpAndRestore(stack);
  await stopServer(stack);
}

/** A volume of an earlier version is backed up before its database is upgraded. */
async function upgrade(variant) {
  const stack = await createStack(`sync-smoke-old-${variant}`, variant, () => ({
    settings: {
      POSTGRES_PASSWORD: randomBytes(24).toString("hex"),
      INVENTORY_TRUSTED_PROXIES: "127.0.0.1",
    },
  }));
  await stack.compose("build");
  await stack.compose(
    ...["run", "--rm", "-T", "--entrypoint", "python", "sync"],
    ...["-c", OLD_DATABASE],
  );
  await up(stack);
  const [backup, ready] = (
    await stack.compose("logs", "--no-log-prefix", "--no-color", "sync")
  )
    .split("\n")
    .map((line) => JSON.parse(line));
  assert.deepEqual([backup.event, backup.from], ["migration-backup", "0009"]);
  assert.deepEqual([ready.event, ready.database], ["ready", "upgraded"]);
  assert.match(
    await command(stack, "backup", "verify", `/srv/backups/${ready.backup}`),
    /full backup \(pre-migration\) of 1 account/,
  );
  assert.match(await command(stack, "account", "list"), /\thome\t/);
  await stopServer(stack);
}

try {
  // Built once here; the projects then build their own image from the cache.
  await Promise.all([
    docker("build", "-t", localImage, root),
    docker(
      ...["build", "-t", serverImage],
      ...["-f", join(root, "deploy/sync-server/Dockerfile"), root],
    ),
  ]);
  // The projects are independent. All are awaited, so none still runs while everything is removed.
  const results = await Promise.allSettled([
    directTls(),
    behindProxy(),
    upgrade("sqlite"),
    upgrade("postgresql"),
  ]);
  const failed = results.filter(({ status }) => status === "rejected");
  if (failed.length)
    throw new AggregateError(failed.map(({ reason }) => reason));
  console.log(
    "PASS: Sync server image with both Compose files: fresh start, direct TLS with two devices, trusted proxy, " +
      "database isolation, backup, restore, restart, orderly stop and upgrade with backup.",
  );
} catch (error) {
  for (const { name, compose } of stacks)
    console.error(
      `--- ${name}\n${await compose("logs", "--tail", "50").catch(String)}`,
    );
  throw error;
} finally {
  // The devices first: they are on a network of a project.
  await removeCreated();
  await Promise.all(
    stacks.map(async ({ name, directory, compose }) => {
      await compose("down", "-v", "--rmi", "local", "--timeout", "30").catch(
        (error) => console.error(`${name} was not removed: ${error.message}`),
      );
      await rm(directory, { recursive: true, force: true });
    }),
  );
  await docker("rmi", serverImage).catch(() => {});
  for (const network of networks)
    await docker("network", "rm", network).catch((error) =>
      console.error(`${network} was not removed: ${error.message}`),
    );
}
