import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { cp, mkdir, mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";
import { runApplication } from "./packaged-test-runner.mjs";

const run = promisify(execFile);
const windows = process.platform === "win32";
const packagePath = resolve(process.argv[2] ?? "dist/onedir/inventory-manager");
const electronName = windows ? "Inventory Manager.exe" : "inventory-manager";
const backendName = windows ? "inventory-local.exe" : "inventory-local";
const backendDir = join(packagePath, "resources/app-runtime/python");
const binary = join(backendDir, backendName);
// The synthetic 1.1.0 corpus stays in the repository; packages do not ship it.
const example = fileURLToPath(
  new URL("../../backend/test/fixtures/compatibility-1.1.0", import.meta.url),
);
const work = await mkdtemp(join(tmpdir(), "inventory-frozen-smoke-"));

/** Call the frozen CLI with an isolated environment and a bounded runtime. */
async function frozen(args) {
  const { stdout } = await run(binary, args, {
    timeout: 20000,
    windowsHide: true,
  });
  return JSON.parse(stdout);
}

/** Check a same-origin API read via the bound server address. */
async function read(origin, path) {
  const response = await fetch(origin + "/api" + path, {
    signal: AbortSignal.timeout(3000),
  });
  assert.equal(response.status, 200, path);
  return response.json();
}

/** Poll renderer or process state within the real package startup deadline. */
async function until(check, description) {
  for (let attempt = 0; attempt < 150; attempt++) {
    if (await check()) return;
    await delay(100);
  }
  throw new Error(description);
}

/** Read the readiness message from the private stream and bound the wait. */
async function controlEvent(child) {
  const messages = createInterface({ input: child.stdout });
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  child.stderr.on("data", (chunk) => process.stderr.write(chunk));
  try {
    const [line] = await once(messages, "line", { signal: controller.signal });
    return JSON.parse(line);
  } finally {
    clearTimeout(timer);
    messages.close();
    child.stdout.resume();
  }
}

/** Check the bundled offline API documentation and its build version. */
async function checkDocumentation(origin) {
  const { version } = JSON.parse(
    await readFile(new URL("../../package.json", import.meta.url), "utf8"),
  );
  const specification = await read(origin, "/openapi.json");
  assert.equal(specification.info.version, version);
  assert.deepEqual(specification.servers, [{ url: "/api" }]);
  for (const path of [
    "/api/docs",
    "/api/redoc",
    "/api/docs-assets/swagger-init.js",
    "/api/docs-assets/swagger-ui/swagger-ui-bundle.js",
    "/api/docs-assets/redoc/redoc.standalone.js",
    "/docs",
  ]) {
    const response = await fetch(origin + path, {
      signal: AbortSignal.timeout(3000),
    });
    assert.equal(response.status, 200, path);
    await response.arrayBuffer();
  }
}

/** Start on a copy of the 1.1.0 corpus database: the package migrates it after both upgrade backups. */
async function checkUpgrade(root) {
  await mkdir(join(root, "data/attachments"), { recursive: true });
  await cp(join(example, "inventory.db"), join(root, "data/inventory.db"));
  const child = spawn(binary, ["--data-root", root, "--desktop-control"], {
    stdio: "pipe",
    windowsHide: true,
  });
  const exited = once(child, "exit", { signal: AbortSignal.timeout(20000) });
  try {
    const ready = await controlEvent(child);
    assert.equal(ready.event, "ready");
    assert.equal(ready.database, "upgraded");
    const [inventory] = await read(
      `http://127.0.0.1:${ready.port}`,
      "/inventories",
    );
    assert.equal(inventory.name, "Synthetic equipment");
  } finally {
    child.stdin.end();
    assert.deepEqual(await exited, [0, null]);
  }
  const backups = (await readdir(join(root, "upgrade-backups"))).sort();
  assert.equal(backups.length, 2);
  assert.match(backups[0], /^python-/);
  assert.match(backups[1], /^schema-drizzle-0009-/);
}

/** Qualify stoppage by closing the private stream and through real parent loss. */
async function checkControl(root) {
  const args = ["--data-root", root, "--desktop-control"];
  const child = spawn(binary, args, { stdio: "pipe", windowsHide: true });
  const exited = once(child, "exit", { signal: AbortSignal.timeout(20000) });
  let origin;
  try {
    const ready = await controlEvent(child);
    assert.equal(ready.event, "ready");
    assert.equal(ready.database, "initialized");
    origin = `http://127.0.0.1:${ready.port}`;
    assert.deepEqual(await read(origin, "/health"), { status: "ok" });
    await checkDocumentation(origin);
    assert.deepEqual(await read(origin, "/inventories"), []);
    await assert.rejects(run(binary, args, { timeout: 10000 }), (error) => {
      assert.equal(JSON.parse(error.stdout).event, "failed");
      assert.match(error.stderr, /already in use/);
      return true;
    });
  } finally {
    child.stdin.end();
    assert.deepEqual(await exited, [0, null]);
  }

  const parentScript = `
    import { spawn } from "node:child_process";
    const [binary, root] = process.argv.slice(1);
    const child = spawn(binary, ["--data-root", root, "--desktop-control"], { stdio: "pipe" });
    child.stdout.pipe(process.stdout);
    child.stderr.pipe(process.stderr);
    child.on("exit", code => process.exit(code ?? 1));
  `;
  const parent = spawn(
    process.execPath,
    ["--input-type=module", "-e", parentScript, binary, root],
    {
      stdio: "pipe",
      windowsHide: true,
    },
  );
  const parentExited = once(parent, "exit", {
    signal: AbortSignal.timeout(20000),
  });
  try {
    const message = await controlEvent(parent);
    assert.equal(message.event, "ready");
    assert.equal(message.database, "existing");
    origin = `http://127.0.0.1:${message.port}`;
    assert.deepEqual(await read(origin, "/health"), { status: "ok" });
  } finally {
    parent.kill("SIGKILL");
    await parentExited;
  }
  await until(async () => {
    try {
      await read(origin, "/health");
      return false;
    } catch (error) {
      if (
        error.cause?.code !== "ECONNREFUSED" &&
        error.cause?.code !== "ECONNRESET"
      )
        throw error;
      return true;
    }
  }, "The packaged Python process survived losing its parent.");
}

/** Poll a renderer condition, treating evaluation during navigation as not yet true. */
function rendered(renderer, expression) {
  return async () => {
    try {
      return Boolean(await renderer.evaluate(expression));
    } catch {
      return false;
    }
  };
}

/**
 * Upload an image as the renderer would and check that its preview dialog renders it,
 * including under the content policy of the served page.
 */
async function checkImagePreview(origin, renderer, inventoryId) {
  const fields = await read(origin, `/inventories/${inventoryId}/fields`);
  const files = fields.find((field) => field.field_type === "attachment");
  // A 1 × 1 PNG.
  const pixel =
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";
  const statuses = await renderer.evaluate(`(async () => {
    const base = "/api/inventories/${inventoryId}";
    const upload = await fetch(base + "/fields/${files.id}/attachments", {
      method: "POST",
      headers: {
        "X-Inventory-Local": "1",
        "Content-Type": "application/octet-stream",
        "X-File-Name": "preview.png",
        "X-File-Type": "image/png",
      },
      body: Uint8Array.from(atob("${pixel}"), (character) => character.charCodeAt(0)),
    });
    const file = await upload.json();
    const row = await fetch(base + "/items", {
      method: "POST",
      headers: { "X-Inventory-Local": "1", "Content-Type": "application/json" },
      body: JSON.stringify({ values: [{ field_id: "${files.id}", value: [file.id] }] }),
    });
    return [upload.status, row.status];
  })()`);
  assert.deepEqual(statuses, [201, 201]);
  await renderer.navigate(`${origin}/inventories/${inventoryId}/items`);
  const link = `document.querySelector('a[title="preview.png"]')`;
  await until(rendered(renderer, `!!${link}`), "The preview link is missing.");
  await renderer.evaluate(`${link}.click(), true`);
  await until(
    rendered(
      renderer,
      `(() => {
        const image = document.querySelector('img[alt="preview.png"]');
        return !!image && image.complete && image.naturalWidth === 1;
      })()`,
    ),
    "The packaged attachment preview did not render.",
  );
}

/** Save a draft through the real packaged React controls in the Electron renderer. */
async function editTable(origin, renderer, inventoryId) {
  await renderer.navigate(`${origin}/inventories/${inventoryId}/items`);
  const edit =
    'button:is([aria-label="Edit table"], [aria-label="Tabelle bearbeiten"])';
  const label = 'textarea[aria-label="Label"]';
  const attach = 'input[type="file"][aria-label="Files"]';
  await until(
    () =>
      renderer.evaluate(`!!document.querySelector(${JSON.stringify(edit)})`),
    "The table editor did not appear.",
  );
  assert.equal(
    await renderer.evaluate(
      `document.querySelector(${JSON.stringify(edit)}).click(); true`,
    ),
    true,
  );
  await until(
    () =>
      renderer.evaluate(
        `document.querySelectorAll(${JSON.stringify(label)}).length === 2`,
      ),
    "The old rows did not load for editing.",
  );
  await renderer.evaluate(
    `[...document.querySelectorAll("button")].find(button => /^(Add row|Zeile hinzufügen)$/.test(button.textContent.trim())).click()`,
  );
  await until(
    () =>
      renderer.evaluate(
        `document.querySelectorAll(${JSON.stringify(label)}).length === 3`,
      ),
    "The editor did not add the new row.",
  );
  await renderer.evaluate(`(() => {
    const labels = document.querySelectorAll(${JSON.stringify(label)});
    const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
    for (const [field, value] of [[labels[0], "Packaged A"], [labels[2], "Packaged new row"]]) {
      set.call(field, value);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    const filesInput = document.querySelectorAll(${JSON.stringify(attach)})[2];
    const transfer = new DataTransfer();
    transfer.items.add(new File(["Qualification original"], "packaged.txt", { type: "text/plain" }));
    filesInput.files = transfer.files;
    filesInput.dispatchEvent(new Event("change", { bubbles: true }));
    const handle = [...document.querySelectorAll("button")].filter(button => /^(Move row|Zeile verschieben)$/.test(button.getAttribute("aria-label") ?? ""))[2];
    handle.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowUp", bubbles: true }));
  })()`);
  const save = `[...document.querySelectorAll("button")].find(button => /^(Save changes|Änderungen speichern)$/.test(button.textContent.trim()))`;
  await until(
    () =>
      renderer.evaluate(
        `Boolean((${save}) && !(${save}).disabled && document.body.textContent.includes("packaged.txt"))`,
      ),
    "The attachment stage did not reach the draft.",
  );
  await renderer.evaluate(`(${save}).click()`);
  await until(
    () =>
      renderer.evaluate(`!!document.querySelector(${JSON.stringify(edit)})`),
    "The packaged table save did not finish.",
  );
}

try {
  for (const line of (await readFile(join(example, "SHA256SUMS"), "utf8"))
    .trim()
    .split(/\r?\n/)) {
    const [expected, name] = line.split("  ");
    const actual = createHash("sha256")
      .update(await readFile(join(example, name)))
      .digest("hex");
    assert.equal(actual, expected, name);
  }
  const wrong = join(work, "incompatible");
  await mkdir(join(wrong, "data"), { recursive: true });
  const foreign = new DatabaseSync(join(wrong, "data/inventory.db"));
  foreign.exec("CREATE TABLE unrelated (value text)");
  foreign.close();
  await assert.rejects(
    run(binary, ["--data-root", wrong, "--desktop-control"], {
      timeout: 15000,
    }),
    ({ stdout }) => JSON.parse(stdout).event === "failed",
  );
  await checkControl(join(work, "empty"));
  await checkUpgrade(join(work, "corpus"));

  const copy = join(work, "example");
  await frozen([
    "--data-root",
    copy,
    "--prepare-example",
    join(example, "backup.zip"),
  ]);
  const originalArchive = await frozen([
    "--inspect-archive",
    join(example, "inventory.zip"),
  ]);
  assert.equal(originalArchive.attachments.length, 1);
  let identity;
  let saved;
  await runApplication(
    join(packagePath, electronName),
    copy,
    async (origin, renderer) => {
      const [inventory] = await read(origin, "/inventories");
      assert.equal(inventory.name, "Synthetic equipment");
      identity = inventory.id;
      const path = `/inventories/${identity}`;
      const fields = await read(origin, path + "/fields");
      const auto = fields.find((field) => field.field_type === "id");
      const label = fields.find((field) => field.name === "Label");
      await editTable(origin, renderer, identity);
      saved = await read(origin, path + "/items");
      assert.deepEqual(
        saved.map(
          (row) => row.values.find((cell) => cell.field_id === label.id).value,
        ),
        ["Packaged A", "Packaged new row", "Gerät B"],
      );
      assert.equal(
        saved[1].values.find((cell) => cell.field_id === auto.id).value,
        3,
      );
      const [attachment] = saved[1].attachments;
      assert.equal(attachment.item_id, saved[1].id);
      const download = await fetch(
        `${origin}/api${path}/fields/${attachment.field_id}/attachments/${attachment.id}/download`,
      );
      assert.equal(await download.text(), "Qualification original");
    },
  );

  const output = join(work, "packaged-export.zip");
  const archive = await frozen([
    "--data-root",
    copy,
    "--export-archive",
    identity,
    output,
  ]);
  assert.deepEqual(await frozen(["--inspect-archive", output]), archive);
  assert.equal(archive.attachments.length, 2);
  const replacement = join(work, "replacement-package");
  await cp(packagePath, replacement, {
    recursive: true,
    verbatimSymlinks: true,
  });
  await runApplication(
    join(replacement, electronName),
    copy,
    async (origin, renderer) => {
      assert.deepEqual(
        await read(origin, `/inventories/${identity}/items`),
        saved,
      );
      await checkImagePreview(origin, renderer, identity);
    },
  );
  console.log(
    "PASS: frozen migration, process control, parent loss, Electron table save, files, image preview, v1 exchange and restart with a replacement package.",
  );
} finally {
  await rm(work, { recursive: true, force: true });
}
