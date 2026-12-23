import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import {
  api,
  docker,
  exec,
  removeCreated,
  startApp,
  volume,
} from "./docker-tools.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const fixtures = fileURLToPath(
  new URL("../backend/test/fixtures/compatibility-1.1.0", import.meta.url),
);
const image = process.argv[2] ?? "inventory-manager-smoke";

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
  let app = await startApp(image, "inventory-smoke-fresh", fresh);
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
  app = await startApp(image, "inventory-smoke-fresh-again", fresh);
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
  app = await startApp(image, "inventory-smoke-old", old);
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
  await removeCreated();
}
