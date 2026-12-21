import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { randomBytes } from "node:crypto";
import { createServer } from "node:net";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const exec = promisify(execFile);
const root = fileURLToPath(new URL("../", import.meta.url));
const fixtures = fileURLToPath(
  new URL("../backend/test/fixtures/compatibility-1.1.0", import.meta.url),
);
const image = process.argv[2] ?? "inventory-manager-smoke";
const suffix = randomBytes(4).toString("hex");
const created = { containers: [], volumes: [] };

/**
 * Run the Docker CLI.
 * @param {...string} args Arguments of the docker command.
 * @returns {Promise<string>} Trimmed standard output.
 */
async function docker(...args) {
  const { stdout } = await exec("docker", args, { maxBuffer: 1 << 26 });
  return stdout.trim();
}

/**
 * Reserve a free loopback port for publishing.
 * @returns {Promise<number>} The port.
 */
function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer().once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

/**
 * Create a volume that the smoke test removes at the end.
 * @param {string} name Name prefix.
 * @returns {Promise<string>} The volume name.
 */
async function volume(name) {
  await docker("volume", "create", `${name}-${suffix}`);
  created.volumes.push(`${name}-${suffix}`);
  return `${name}-${suffix}`;
}

/**
 * Start the application like compose does: loopback-only published port and its public port.
 * @param {string} name Container name prefix.
 * @param {string} data Volume holding the application data.
 * @returns {Promise<{ id: string, origin: string }>} The container and the origin a browser would use.
 */
async function start(name, data) {
  const port = await freePort();
  const id = await docker(
    "run",
    "-d",
    "--init",
    "--name",
    `${name}-${suffix}`,
    "-p",
    `127.0.0.1:${port}:8000`,
    "-e",
    `INVENTORY_PUBLIC_PORT=${port}`,
    "-v",
    `${data}:/app/InventoryData`,
    image,
  );
  created.containers.push(id);
  const origin = `http://localhost:${port}`;
  for (let attempt = 0; attempt < 600; attempt++) {
    try {
      const response = await fetch(`${origin}/health`, {
        signal: AbortSignal.timeout(2000),
      });
      if (response.ok) return { id, origin };
    } catch {
      /* The service is still starting. */
    }
    assert.equal(
      await docker("inspect", "-f", "{{.State.Running}}", id),
      "true",
      await docker("logs", id),
    );
    await delay(500);
  }
  throw new Error(
    `The application did not become ready.\n${await docker("logs", id)}`,
  );
}

/**
 * Send a request through the published port like the browser does: its own origin plus the local header.
 * @param {string} origin Origin of the published port.
 * @param {string} path API path.
 * @param {RequestInit} init Request options.
 * @returns {Promise<Response>} The response.
 */
function api(origin, path, init = {}) {
  return fetch(`${origin}/api${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      Origin: origin,
      "X-Inventory-Local": "1",
      ...init.headers,
    },
    signal: AbortSignal.timeout(15000),
  });
}

/**
 * Stop with SIGTERM and require the orderly shutdown; Uvicorn re-raises the signal, so the exit status is 143.
 * @param {{ id: string }} container The running container.
 * @returns {Promise<void>} Resolves after the checked shutdown.
 */
async function stop(container) {
  await docker("stop", "--time", "60", container.id);
  assert.ok(
    ["0", "143"].includes(
      await docker("inspect", "-f", "{{.State.ExitCode}}", container.id),
    ),
  );
  const { stdout, stderr } = await exec("docker", ["logs", container.id]);
  assert.match(stdout + stderr, /Application shutdown complete/);
}

try {
  await docker("build", "-t", image, root);

  // Fresh install: data survives a restart in the same volume.
  const fresh = await volume("inventory-smoke-fresh");
  let app = await start("inventory-smoke-fresh", fresh);
  assert.deepEqual(await (await api(app.origin, "/inventories")).json(), []);
  const body = JSON.stringify({ name: "Container inventory" });
  assert.equal(
    (await api(app.origin, "/inventories", { method: "POST", body })).status,
    201,
  );
  assert.equal(
    (
      await api(app.origin, "/inventories", {
        method: "POST",
        body,
        headers: { Origin: "http://evil.test" },
      })
    ).status,
    403,
  );
  assert.equal(await docker("exec", app.id, "id", "-u"), "10001");
  await stop(app);
  app = await start("inventory-smoke-fresh-again", fresh);
  assert.deepEqual(
    (await (await api(app.origin, "/inventories")).json()).map(
      (item) => item.name,
    ),
    ["Container inventory"],
  );
  await stop(app);

  // Update with an existing 1.1.0 volume: the data is backed up first and stays readable.
  const old = await volume("inventory-smoke-old");
  await docker(
    "run",
    "--rm",
    "--user",
    "0",
    "--entrypoint",
    "sh",
    "-v",
    `${old}:/data`,
    "-v",
    `${fixtures}:/fixtures:ro`,
    image,
    "-c",
    "mkdir -p /data/data /data/config && cp /fixtures/inventory.db /data/data/inventory.db && " +
      "printf '{\\n  \"version\": 1\\n}\\n' > /data/config/settings.json && chown -R 10001:10001 /data",
  );
  app = await start("inventory-smoke-old", old);
  const inventories = await (await api(app.origin, "/inventories")).json();
  assert.ok(inventories.length > 0, "The 1.1.0 inventories are readable.");
  // The root backup of the first Python start and the database backup of the schema migration.
  const [backups, schema, ...rest] = (
    await docker("exec", app.id, "ls", "/app/InventoryData/upgrade-backups")
  ).split("\n");
  assert.match(backups, /^python-\d{8}T\d{6}Z-[0-9a-f]{8}$/);
  assert.match(schema, /^schema-drizzle-0009-\d{8}T\d{6}Z-[0-9a-f]{8}$/);
  assert.deepEqual(rest, []);
  await docker(
    "exec",
    app.id,
    "test",
    "-f",
    "/app/InventoryData/config/.python-local-runtime",
  );
  await docker(
    "exec",
    app.id,
    "test",
    "-f",
    `/app/InventoryData/upgrade-backups/${backups}/manifest.json`,
  );
  await docker(
    "exec",
    app.id,
    "test",
    "-f",
    `/app/InventoryData/upgrade-backups/${schema}/inventory.db`,
  );
  await stop(app);
  console.log(
    "PASS: Docker image fresh install, restart with data, loopback origin rules and upgrade of a 1.1.0 volume with backup.",
  );
} finally {
  for (const container of created.containers)
    await docker("rm", "-f", container).catch(() => {});
  for (const name of created.volumes)
    await docker("volume", "rm", "-f", name).catch(() => {});
}
