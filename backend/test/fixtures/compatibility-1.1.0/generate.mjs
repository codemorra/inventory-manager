import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  copyFile,
  mkdir,
  mkdtemp,
  readFile,
  rm,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { loadConfig } from "../../../src/config.js";
import { startServer } from "../../../src/server.js";

const destination = process.argv[2];
assert.ok(destination, "Pass a new output directory.");
const output = resolve(destination);
const root = await mkdtemp(join(tmpdir(), "inventory-compatibility-"));
const config = loadConfig({ INVENTORY_DATA_DIR: root });

try {
  const runtime = await startServer({ ...config, port: 0 });
  try {
    const base = `http://127.0.0.1:${runtime.server.address().port}/api`;

    /**
     * Call the original HTTP API and verify the status before consuming the response.
     * @param {string} path The path relative to the API mount.
     * @param {number} status The expected status.
     * @param {RequestInit} [init] Fetch options.
     * @returns {Promise<Response>} The checked response.
     */
    async function request(path, status, init) {
      const response = await fetch(base + path, init);
      if (response.status !== status) {
        assert.fail(
          `${path}: expected ${status}, got ${response.status}: ${await response.text()}`,
        );
      }
      return response;
    }

    /**
     * Submit a JSON write through the original API.
     * @param {string} path The path relative to the API mount.
     * @param {object} body The request payload.
     * @param {string} [method] The HTTP method.
     * @param {number} [status] The expected status.
     * @returns {Promise<any>} The decoded response.
     */
    async function write(path, body, method = "POST", status = 201) {
      return (
        await request(path, status, {
          method,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        })
      ).json();
    }

    const inventory = await write("/inventories", {
      name: "Synthetic equipment",
    });
    const path = `/inventories/${inventory.id}`;
    const fields = `${path}/fields`;
    const label = await write(fields, { name: "Label", field_type: "text" });
    const removed = await write(fields, {
      name: "Removed field",
      field_type: "text",
    });
    const status = await write(fields, {
      name: "Condition",
      field_type: "select",
      options: [{ name: "Ready" }],
    });
    const files = await write(fields, {
      name: "Files",
      field_type: "attachment",
    });
    await request(`${fields}/${removed.id}`, 204, { method: "DELETE" });
    const count = await write(fields, { name: "Count", field_type: "number" });
    assert.equal(files.position, count.position);

    const options = `${fields}/${status.id}/options`;
    const ready = status.options[0];
    const retired = await write(options, { name: "Retired" });
    const repair = await write(options, { name: "Repair" });
    await request(`${options}/${retired.id}`, 204, { method: "DELETE" });
    const spare = await write(options, { name: "Spare" });
    assert.equal(repair.position, spare.position);

    const original = Buffer.from("Synthetic inspection for Gerät A.\n");
    const attachment = await (
      await request(`${fields}/${files.id}/attachments`, 201, {
        method: "POST",
        headers: {
          "Content-Type": "application/octet-stream",
          "X-File-Name": encodeURIComponent("Prüfung.txt"),
          "X-File-Type": "text/plain",
        },
        body: original,
      })
    ).json();
    const items = `${path}/items`;
    const first = await write(items, {
      values: [
        { field_id: label.id, value: "Gerät A" },
        { field_id: status.id, value: ready.id },
        { field_id: files.id, value: [attachment.id] },
        { field_id: count.id, value: 0 },
      ],
    });
    const second = await write(items, {
      values: [
        { field_id: label.id, value: "Gerät B" },
        { field_id: status.id, value: repair.id },
      ],
    });
    const current = await (await request(path, 200)).json();
    await write(
      items,
      {
        expected_configuration_revision: current.configuration_revision,
        items: [],
        order: [first, second].map((row) => ({
          item_id: row.id,
          expected_revision: row.revision,
        })),
      },
      "PATCH",
      200,
    );
    const ordered = await (await request(items, 200)).json();
    assert.deepEqual(
      ordered.map((row) => row.id),
      [first.id, second.id],
    );

    const backup = await (
      await request("/backups", 201, { method: "POST" })
    ).json();
    const exported = await (
      await request(`${path}/exports`, 201, { method: "POST" })
    ).json();
    const filesToSave = [
      ["attachment.txt", original],
      [
        "backup.zip",
        Buffer.from(
          await (
            await request(`/backups/${backup.filename}/download`, 200)
          ).arrayBuffer(),
        ),
      ],
      [
        "inventory.zip",
        Buffer.from(
          await (
            await request(`${path}/exports/${exported.id}/download`, 200)
          ).arrayBuffer(),
        ),
      ],
    ];
    await mkdir(output);
    for (const [name, data] of filesToSave)
      await writeFile(join(output, name), data);
  } finally {
    await runtime.stop();
  }
  await copyFile(config.databasePath, join(output, "inventory.db"));
  const checksums = [];
  for (const name of [
    "attachment.txt",
    "backup.zip",
    "inventory.db",
    "inventory.zip",
  ]) {
    const digest = createHash("sha256")
      .update(await readFile(join(output, name)))
      .digest("hex");
    checksums.push(`${digest}  ${name}`);
  }
  await writeFile(join(output, "SHA256SUMS"), checksums.join("\n") + "\n");
} finally {
  await rm(root, { recursive: true, force: true });
}
