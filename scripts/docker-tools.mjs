import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { randomBytes } from "node:crypto";
import { createServer } from "node:net";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";

/** Runs a program and resolves with its output; rejects with the output attached if it fails. */
export const exec = promisify(execFile);
/** Distinguishes the containers, volumes and networks of this run from any other. */
export const suffix = randomBytes(4).toString("hex");
const created = { containers: [], volumes: [] };

/**
 * Run the Docker CLI.
 * @param {...string} args Arguments of the docker command.
 * @returns {Promise<string>} Trimmed standard output.
 */
export async function docker(...args) {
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
 * Create a volume that {@link removeCreated} removes.
 * @param {string} name Name prefix.
 * @returns {Promise<string>} The volume name.
 */
export async function volume(name) {
  await docker("volume", "create", `${name}-${suffix}`);
  created.volumes.push(`${name}-${suffix}`);
  return `${name}-${suffix}`;
}

/**
 * Start the application like compose does: loopback-only published port and its public port.
 * @param {string} image Image of the application.
 * @param {string} name Container name prefix.
 * @param {string} data Volume holding the application data.
 * @param {string[]} options Further options of docker run.
 * @returns {Promise<{ id: string, origin: string }>} The container and the origin a browser would use.
 */
export async function startApp(image, name, data, options = []) {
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
    ...options,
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
export function api(origin, path, init = {}) {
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
 * Remove the containers and volumes this run created with {@link startApp} and {@link volume}.
 * @returns {Promise<void>} Resolves when everything was tried; what is already gone is ignored.
 */
export async function removeCreated() {
  for (const container of created.containers)
    await docker("rm", "-f", container).catch(() => {});
  for (const name of created.volumes)
    await docker("volume", "rm", "-f", name).catch(() => {});
}
