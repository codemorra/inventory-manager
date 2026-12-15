import {
  exerciseImagePreview,
  exerciseImagePreviewFailure,
} from "./image-preview-smoke.mjs";
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { runApplication } from "./packaged-test-runner.mjs";

const [first, second = first, ...extra] = process.argv.slice(2);
if (!first || extra.length)
  throw new Error("Provide one or two packaged application paths.");

/**
 * Request a JSON API response from the isolated application.
 * @param {string} origin Application origin.
 * @param {string} path API path.
 * @param {RequestInit & { status?: number }} options Request and expected status.
 * @returns {Promise<any>} Parsed JSON response.
 */
async function api(origin, path, options = {}) {
  const response = await fetch(`${origin}/api${path}`, {
    ...options,
    // Local writes need the backend's own origin and this header.
    headers: {
      "Content-Type": "application/json",
      Origin: origin,
      "X-Inventory-Local": "1",
      ...options.headers,
    },
    signal: AbortSignal.timeout(15000),
  });
  assert.equal(response.status, options.status ?? 200, path);
  return response.json();
}

const directory = await mkdtemp(join(tmpdir(), "inventory-packaged-"));
try {
  let saved;
  const image = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAwAAAAICAIAAABChommAAAACXBIWXMAAAPoAAAD6AG1e1JrAAAAEUlEQVQYlWNg6EgjjBhGvCIAduVZQWDem3YAAAAASUVORK5CYII=",
    "base64",
  );
  await runApplication(first, directory, async (origin, renderer) => {
    const inventory = await api(origin, "/inventories", {
      method: "POST",
      status: 201,
      body: JSON.stringify({ name: "Packaged synthetic" }),
    });
    const field = await api(origin, `/inventories/${inventory.id}/fields`, {
      method: "POST",
      status: 201,
      body: JSON.stringify({ name: "Image", field_type: "attachment" }),
    });
    const path = `/inventories/${inventory.id}/fields/${field.id}/attachments`;
    const file = await api(origin, path, {
      method: "POST",
      status: 201,
      body: image,
      headers: {
        "Content-Type": "application/octet-stream",
        "X-File-Name": "test.png",
      },
    });
    const largeFiles = [];
    for (const name of ["landscape", "portrait"]) {
      largeFiles.push(
        await api(origin, path, {
          method: "POST",
          status: 201,
          body: await readFile(
            new URL(`../test/fixtures/preview-${name}.png`, import.meta.url),
          ),
          headers: {
            "Content-Type": "application/octet-stream",
            "X-File-Name": `${name}.png`,
          },
        }),
      );
    }
    await api(origin, `/inventories/${inventory.id}/items`, {
      method: "POST",
      status: 201,
      body: JSON.stringify({
        values: [
          {
            field_id: field.id,
            value: [file.id, ...largeFiles.map((entry) => entry.id)],
          },
        ],
      }),
    });
    const corrupt = await api(origin, path, {
      method: "POST",
      status: 201,
      body: image.subarray(0, 33),
      headers: {
        "Content-Type": "application/octet-stream",
        "X-File-Name": "corrupt.png",
      },
    });
    await api(origin, `/inventories/${inventory.id}/items`, {
      method: "POST",
      status: 201,
      body: JSON.stringify({
        values: [{ field_id: field.id, value: [corrupt.id] }],
      }),
    });
    await renderer.navigate(`${origin}/inventories/${inventory.id}/items`);
    await exerciseImagePreview(
      renderer.evaluate,
      { filename: "test.png", width: 12, height: 8 },
      renderer.previewRequests,
    );
    await renderer.resize(800, 1200);
    await exerciseImagePreview(
      renderer.evaluate,
      {
        filename: "landscape.png",
        width: 6000,
        height: 4000,
        requestOffset: 2,
      },
      renderer.previewRequests,
    );
    await exerciseImagePreview(
      renderer.evaluate,
      { filename: "portrait.png", width: 1200, height: 2400, requestOffset: 4 },
      renderer.previewRequests,
    );
    await exerciseImagePreviewFailure(renderer.evaluate, "corrupt.png");
    assert.equal(renderer.previewRequests(), 7);
    const download = await fetch(`${origin}/api${path}/${file.id}/download`, {
      signal: AbortSignal.timeout(15000),
    });
    assert.equal(download.status, 200);
    assert.deepEqual(Buffer.from(await download.arrayBuffer()), image);
    const backup = await api(origin, "/backups", {
      method: "POST",
      status: 201,
    });
    saved = { inventory, field, file, backup };
  });
  await runApplication(second, directory, async (origin) => {
    assert.equal((await api(origin, "/inventories"))[0].id, saved.inventory.id);
    const path = `/inventories/${saved.inventory.id}/fields/${saved.field.id}/attachments/${saved.file.id}/download`;
    const response = await fetch(`${origin}/api${path}`);
    assert.equal(response.status, 200);
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), image);
    assert.ok(
      (await api(origin, "/backups")).some(
        (item) => item.filename === saved.backup.filename,
      ),
    );
  });
  console.log(
    "PASS: packaged startup, decoded image modal, context menu, blob cleanup, attachment, backup, clean shutdown and restart.",
  );
  if (second !== first)
    console.log(
      "PASS: data survives replacement with the second packaged application.",
    );
} finally {
  await rm(directory, { recursive: true, force: true });
}
