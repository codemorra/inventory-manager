// @vitest-environment node
import { execFile, spawn, type ChildProcess } from "node:child_process";
import { createHash, randomBytes, randomUUID } from "node:crypto";
import { once } from "node:events";
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { expect, test, vi } from "vitest";
import { compareCompatibility } from "../../backend/test/fixtures/compatibility-1.1.0/compare";
import type { ApiError } from "../src/services/api";
import type {
  InventoryItem,
  UpdateInventoryItemsInput,
} from "../src/types/inventoryItem";

const backend = fileURLToPath(new URL("../../backend/", import.meta.url));
const pythonDirectory = join(backend, "python");
const fixture = join(backend, "test/fixtures/compatibility-1.1.0");
const python = process.env.INVENTORY_QUALIFICATION_PYTHON;
const run = promisify(execFile);
const globalFetch = globalThis.fetch;
/** The backend behind each started origin, for the operation coverage check. */
const backends = new Map<string, "ts" | "python">();
/** Requests sent to each backend, as `METHOD /path`. */
const exercised = { ts: new Set<string>(), python: new Set<string>() };
/** Send a request over the network and record which backend operation it exercised. */
const networkFetch: typeof fetch = (input, init) => {
  const url = new URL(input instanceof Request ? input.url : input);
  const backend = backends.get(url.origin);
  const method =
    init?.method ?? (input instanceof Request ? input.method : "GET");
  if (backend)
    exercised[backend].add(`${method.toUpperCase()} ${url.pathname}`);
  return globalFetch(input, init);
};
const tsEntry = `
import { loadConfig } from "./src/config.ts";
import { startServer } from "./src/server.ts";
const runtime = await startServer({
  ...loadConfig({
    INVENTORY_DATA_DIR: process.env.INVENTORY_DATA_DIR,
    INVENTORY_FRONTEND_DIR: process.env.INVENTORY_FRONTEND_DIR,
  }), port: 0,
});
console.log(JSON.stringify({ event: "ready", port: runtime.server.address().port }));
process.once("SIGTERM", () => void runtime.stop());
`;

/** Wait for the bound port from either backend and preserve startup diagnostics. */
async function endpoint(child: ChildProcess) {
  let diagnostics = "";
  child.stderr?.setEncoding("utf8").on("data", (chunk: string) => {
    diagnostics += chunk;
  });
  if (!child.stdout) throw new Error("Missing backend stdout.");
  const lines = createInterface({ input: child.stdout });
  try {
    for await (const line of lines) {
      if (!line.startsWith('{"event"')) continue;
      const event = JSON.parse(line) as { event: string; port: number };
      if (event.event === "ready") return `http://127.0.0.1:${event.port}`;
    }
    throw new Error(`Backend stopped before readiness. ${diagnostics}`);
  } finally {
    lines.close();
    child.stdout.resume();
  }
}

/** Add a deterministic ID field to the shared disposable baseline. */
function addAutomaticField(root: string) {
  const database = new DatabaseSync(join(root, "data", "inventory.db"));
  const id = randomUUID();
  try {
    const inventory = database.prepare("SELECT id FROM inventories").get();
    const timestamp = "2026-12-03T00:00:00.000Z";
    database
      .prepare(
        `
      INSERT INTO inventory_fields
        (id, inventory_id, name, field_type, position, created_at, updated_at, last_assigned_id)
      VALUES (?, ?, 'Number', 'id', 4, ?, ?, 2)
    `,
      )
      .run(id, String(inventory?.id), timestamp, timestamp);
    const insert = database.prepare(`
      INSERT INTO inventory_item_values
        (id, item_id, field_id, value, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)
    `);
    database
      .prepare("SELECT id FROM inventory_items ORDER BY position")
      .all()
      .forEach((item, index) => {
        insert.run(
          randomUUID(),
          String(item.id),
          id,
          String(index + 1),
          timestamp,
          timestamp,
        );
      });
  } finally {
    database.close();
  }
  return id;
}

/** Compare public results while accounting for separately generated IDs and dates. */
function normalized(items: InventoryItem[]) {
  return items.map(({ revision, values, attachments = [] }) => ({
    revision,
    values: values.map(({ field_id, value }) => ({
      field_id,
      value: Array.isArray(value)
        ? value.map(
            (id: unknown) =>
              attachments.find((file) => file.id === id)?.filename ?? id,
          )
        : value,
    })),
    attachments: attachments.map(({ filename, media_type, byte_size }) => ({
      filename,
      media_type,
      byte_size,
    })),
  }));
}

/** Set explicit HTTP transport headers that fetch derives from the request URL. */
async function sendWithForeignHost(
  method: string,
  url: string,
  origin: string,
  value: unknown,
) {
  const body = JSON.stringify(value);
  return new Promise<number | undefined>((resolve, reject) => {
    const request = httpRequest(
      url,
      {
        method,
        headers: {
          Host: "example.test",
          Origin: origin,
          "X-Inventory-Local": "1",
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(body),
        },
      },
      (response) => {
        response.resume();
        response.once("end", () => resolve(response.statusCode));
      },
    );
    request.once("error", reject);
    request.end(body);
  });
}

/** Remember which backend serves an origin. */
async function registered(backend: "ts" | "python", started: Promise<string>) {
  const origin = await started;
  backends.set(origin, backend);
  return origin;
}

/** Start the TypeScript backend on a data root and return its origin. */
function startTsBackend(
  root: string,
  children: ChildProcess[],
  frontendDirectory?: string,
) {
  const child = spawn(
    process.execPath,
    ["--import", "tsx", "--input-type=module", "-e", tsEntry],
    {
      cwd: backend,
      env: {
        ...process.env,
        INVENTORY_DATA_DIR: root,
        INVENTORY_FRONTEND_DIR: frontendDirectory,
      },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  children.push(child);
  return registered("ts", endpoint(child));
}

/** Start the Python backend with a bearer token file and return its origin. */
function startPythonBackend(
  root: string,
  tokenFile: string,
  children: ChildProcess[],
  options: string[] = [],
) {
  const child = spawn(
    python!,
    [
      "-m",
      "inventory_local",
      "--data-root",
      root,
      "--api-token-file",
      tokenFile,
      ...options,
    ],
    { cwd: pythonDirectory, stdio: ["ignore", "pipe", "pipe"] },
  );
  children.push(child);
  return registered("python", endpoint(child));
}

/**
 * Load fresh frontend services bound to one backend, sending the browser Origin
 * the Python Local protection expects for same-origin writes.
 */
async function clients(origin: string, usePython: boolean) {
  vi.stubEnv("VITE_API_BASE_URL", `${origin}/api`);
  vi.stubEnv("VITE_PYTHON_LOCAL_QUALIFICATION", String(usePython));
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
    const headers = new Headers(init?.headers);
    if (headers.has("X-Inventory-Local")) headers.set("Origin", origin);
    return networkFetch(input, { ...init, headers });
  });
  vi.resetModules();
  return Promise.all([
    import("../src/services/inventories"),
    import("../src/services/inventoryFields"),
    import("../src/services/inventoryItems"),
    import("../src/services/attachments"),
    import("../src/services/inventoryEditor"),
    import("../src/services/inventoryTemplates"),
    import("../src/services/preferences"),
  ]);
}

/** Wait for the process to release its copied data root. */
async function stopChild(child: ChildProcess) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  const exited = once(child, "exit");
  child.kill();
  await exited;
}

test.skipIf(!python)(
  "the Local table draft matches TypeScript on separate 1.1.0 copies",
  async () => {
    const work = await mkdtemp(
      join(tmpdir(), "inventory-local-qualification-"),
    );
    const tsRoot = join(work, "ts");
    const pyRoot = join(work, "python");
    const apiToken = randomBytes(32).toString("base64url");
    const tokenFile = join(work, "token");
    const children: ChildProcess[] = [];

    const startTs = (root: string) => startTsBackend(root, children);
    const startPython = (root: string) =>
      startPythonBackend(root, tokenFile, children);

    try {
      await run(
        python!,
        [
          "-m",
          "inventory_local",
          "--data-root",
          tsRoot,
          "--restore-backup",
          join(fixture, "backup.zip"),
        ],
        { cwd: pythonDirectory },
      );
      const numberField = addAutomaticField(tsRoot);
      await cp(join(tsRoot, "data"), join(pyRoot, "data"), { recursive: true });
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const ts = await startTs(tsRoot);
      const py = await startPython(pyRoot);
      await expect(
        run(python!, ["-m", "inventory_local", "--data-root", tsRoot], {
          cwd: pythonDirectory,
        }),
      ).rejects.toMatchObject({
        stderr: expect.stringContaining("already in use"),
      });

      const source = await readFile(join(fixture, "attachment.txt"));
      const expectedHash = createHash("sha256").update(source).digest("hex");
      const results = [];
      let writtenRows: InventoryItem[] = [];
      let writtenInventory = "";
      for (const [origin, usePython] of [
        [ts, false],
        [py, true],
      ] as const) {
        const [inventories, definitions, rows, attachments] = await clients(
          origin,
          usePython,
        );
        const [inventory] = await inventories.getInventories();
        const savedFields = await definitions.getInventoryFields(inventory.id);
        const label = savedFields.find((entry) => entry.name === "Label")!.id;
        const files = savedFields.find((entry) => entry.name === "Files")!.id;
        const initial = await rows.getInventoryItems(inventory.id);
        const [first, second] = initial;
        const original = first.attachments![0];
        for (const method of ["HEAD", "GET"]) {
          const downloaded = await networkFetch(
            attachments.attachmentDownloadUrl(original),
            { method },
          );
          expect(downloaded.status).toBe(200);
          expect(downloaded.headers.get("content-disposition")).toMatch(
            /Pr%C3%BCfung\.txt/,
          );
          expect(downloaded.headers.get("content-length")).toBe(
            String(source.length),
          );
          expect(downloaded.headers.get("x-content-type-options")).toBe(
            "nosniff",
          );
          const bytes = Buffer.from(await downloaded.arrayBuffer());
          expect(bytes).toEqual(method === "HEAD" ? Buffer.alloc(0) : source);
        }

        const staged = await attachments.uploadAttachment(
          inventory.id,
          files,
          new File([new Uint8Array(source)], "Qualified.txt", {
            type: "text/plain",
          }),
        );
        const draft: UpdateInventoryItemsInput = {
          expected_configuration_revision: inventory.configuration_revision,
          items: [
            {
              item_id: first.id,
              expected_revision: first.revision,
              values: first.values
                .filter((cell) => cell.field_id !== numberField)
                .map(({ field_id, value }) => ({
                  field_id,
                  value: field_id === label ? "Edited A" : value,
                })),
            },
          ],
          new_items: [
            {
              values: [
                { field_id: label, value: "New row" },
                { field_id: files, value: [staged.id] },
              ],
            },
          ],
          order: [
            { item_id: second.id, expected_revision: second.revision },
            { new_item_index: 0 },
            { item_id: first.id, expected_revision: first.revision },
          ],
        };
        const path = `${origin}/api/inventories/${inventory.id}/items`;
        if (usePython) {
          const unauthorizedHeaders: Record<string, string>[] = [
            { Origin: "http://example.test", "X-Inventory-Local": "1" },
            { Origin: origin.replace(/:\d+$/, ":9"), "X-Inventory-Local": "1" },
            { Origin: "null", Authorization: `Bearer ${apiToken}` },
            { Origin: origin },
            { "X-Inventory-Local": "1" },
            { Authorization: "Bearer unauthorized" },
          ];
          for (const headers of unauthorizedHeaders) {
            const denied = await networkFetch(path, {
              method: "PATCH",
              headers: {
                "Content-Type": "application/json",
                ...headers,
              },
              body: JSON.stringify(draft),
            });
            expect(denied.status).toBe(403);
            await denied.arrayBuffer();
          }
          expect(await sendWithForeignHost("PATCH", path, origin, draft)).toBe(
            400,
          );
          expect(await rows.getInventoryItems(inventory.id)).toEqual(initial);
        }
        await expect(
          rows.updateInventoryItems(inventory.id, {
            ...draft,
            order: undefined,
            new_items: [
              ...draft.new_items!,
              { values: [{ field_id: label, value: false }] },
            ],
          }),
        ).rejects.toMatchObject({
          status: 422,
          code: "invalid_inventory_item_value",
        });
        expect(await rows.getInventoryItems(inventory.id)).toEqual(initial);
        const stagedMetadata = await networkFetch(
          attachments.attachmentDownloadUrl(staged).replace(/\/download$/, ""),
        );
        expect(await stagedMetadata.json()).toMatchObject({ item_id: null });
        const database = new DatabaseSync(
          join(usePython ? pyRoot : tsRoot, "data", "inventory.db"),
          { readOnly: true },
        );
        try {
          expect(
            database
              .prepare(
                "SELECT last_assigned_id FROM inventory_fields WHERE id = ?",
              )
              .get(numberField),
          ).toMatchObject({ last_assigned_id: 2 });
        } finally {
          database.close();
        }

        const saved = await rows.updateInventoryItems(inventory.id, draft);
        const ordered = await rows.getInventoryItems(inventory.id);
        expect(
          ordered.map(
            (row) => row.values.find((cell) => cell.field_id === label)?.value,
          ),
        ).toEqual(["Gerät B", "New row", "Edited A"]);
        expect(
          ordered[1].values.find((cell) => cell.field_id === numberField)
            ?.value,
        ).toBe(3);
        expect(ordered[1].attachments![0].item_id).toBe(ordered[1].id);
        const content = await networkFetch(
          attachments.attachmentDownloadUrl(staged),
        );
        const hash = createHash("sha256")
          .update(Buffer.from(await content.arrayBuffer()))
          .digest("hex");
        expect(hash).toBe(expectedHash);
        await expect(
          rows.updateInventoryItems(inventory.id, {
            ...draft,
            order: undefined,
            new_items: undefined,
          }),
        ).rejects.toMatchObject({
          status: 409,
          code: "inventory_item_conflict",
          itemId: first.id,
          message: "The inventory item has changed. Reload it before saving.",
        });
        results.push({
          initial,
          saved: normalized(saved),
          ordered: normalized(ordered),
          hash,
        });

        if (usePython) {
          const write = {
            ...draft,
            order: undefined,
            new_items: undefined,
            items: [
              { ...draft.items[0], expected_revision: ordered[2].revision },
            ],
          };
          const concurrent = await Promise.all(
            [0, 1].map(() =>
              networkFetch(path, {
                method: "PATCH",
                headers: {
                  "Content-Type": "application/json",
                  Authorization: `Bearer ${apiToken}`,
                },
                body: JSON.stringify(write),
              }),
            ),
          );
          expect(concurrent.map((response) => response.status).sort()).toEqual([
            200, 409,
          ]);
          await Promise.all(
            concurrent.map((response) => response.arrayBuffer()),
          );
          writtenRows = await rows.getInventoryItems(inventory.id);
          writtenInventory = inventory.id;
          expect(writtenRows[2].revision).toBe(ordered[2].revision + 1);
        }
      }
      expect(results[1]).toEqual(results[0]);
      await stopChild(children[1]);
      const output = join(work, "export.zip");
      await run(
        python!,
        [
          "-m",
          "inventory_local",
          "--data-root",
          pyRoot,
          "--export-archive",
          writtenInventory,
          output,
        ],
        { cwd: pythonDirectory },
      );
      const imported = await networkFetch(`${ts}/api/inventory-imports`, {
        method: "POST",
        headers: { "Content-Type": "application/zip" },
        body: new Uint8Array(await readFile(output)),
      });
      expect(imported.status).toBe(201);
      const preview = (await imported.json()) as {
        id: string;
        item_count: number;
        attachment_count: number;
      };
      expect([preview.item_count, preview.attachment_count]).toEqual([3, 2]);
      const confirmed = await networkFetch(
        `${ts}/api/inventory-imports/${preview.id}/confirm`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: "Python export" }),
        },
      );
      expect(confirmed.status).toBe(200);
      await confirmed.arrayBuffer();
      const reopened = await startTs(pyRoot);
      const [, , reopenedRows] = await clients(reopened, false);
      expect(await reopenedRows.getInventoryItems(writtenInventory)).toEqual(
        writtenRows,
      );
    } finally {
      vi.unstubAllEnvs();
      vi.unstubAllGlobals();
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

const tsRules = `
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { caseFold } from "./src/validation/case-folding.ts";
import { integerSchema, nameSchema } from "./src/validation/common.ts";
import { validateTemporalValue } from "./src/items/temporal.ts";
import { urlValueSchema } from "./src/items/url.ts";
import { inspectPreview } from "./src/attachments/preview.ts";
const input = JSON.parse(readFileSync(process.env.RULE_INPUT, "utf8"));
const fold = createHash("sha256");
for (const [start, end] of input.assigned) {
  for (let point = start; point < end; point++)
    fold.update(caseFold(String.fromCodePoint(point))).update("\\0");
}
const check = (schema, value) => {
  const result = schema.safeParse(value);
  return result.success
    ? { value: result.data }
    : { issues: result.error.issues.map((issue) => ({
        type: issue.code === "custom" ? "value_error" : issue.code,
        msg: issue.message,
      })) };
};
const view = new DataView(new ArrayBuffer(8));
console.log(JSON.stringify({
  assigned: input.assigned,
  fold: fold.digest("hex"),
  numbers: input.doubles.map((bits) => {
    view.setBigUint64(0, BigInt("0x" + bits));
    return JSON.stringify(view.getFloat64(0));
  }),
  parsed: input.literals.map((text) => JSON.stringify(JSON.parse(text))),
  names: input.names.map((value) => check(nameSchema, value)),
  integers: input.integers.map((value) => check(integerSchema(0, 1000), value)),
  temporal: input.temporal.map((value) =>
    ["date", "time", "datetime"].map((type) => {
      try {
        validateTemporalValue(type, value);
        return true;
      } catch {
        return false;
      }
    }),
  ),
  urls: input.urls.map((url) => urlValueSchema.safeParse({ url }).success),
  previews: input.previews.map((hex) => {
    try {
      return inspectPreview(Buffer.from(hex, "hex"));
    } catch {
      return null;
    }
  }),
}));
`;

const pythonRules = `
import hashlib, struct, sys, unicodedata
from pathlib import Path
from urllib.parse import unquote
from inventory_domain import json_values
from inventory_domain.errors import DomainError, InputError
from inventory_domain.previews import inspect_preview
from inventory_domain.temporal import valid_temporal
from inventory_domain.urls import is_web_address
from inventory_domain.validation import case_fold, integer_value, name_value
data = json_values.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
# Compare the code points assigned in CPython's Unicode database (see case_fold).
assigned, start = [], None
for point in range(0x110001):
    used = point < 0x110000 and unicodedata.category(chr(point)) not in {"Cn", "Cs"}
    if used and start is None:
        start = point
    elif not used and start is not None:
        assigned.append([start, point])
        start = None
fold = hashlib.sha256()
for first, end in assigned:
    for point in range(first, end):
        fold.update(case_fold(chr(point)).encode())
        fold.update(b"\\0")
# Node builds disagree on the Bidi rule of right-to-left domains (RFC 5893);
# Python's own tests cover those hosts with fixed expectations.
def right_to_left(url):
    text = unicodedata.normalize("NFKC", unquote(url))
    return any(unicodedata.bidirectional(char) in {"R", "AL", "AN"} for char in text)
urls = [url for url in data["urls"] if not right_to_left(url)]
def check(rule, value):
    try:
        return {"value": rule(value)}
    except InputError as error:
        return {"issues": [{"type": issue.type, "msg": issue.msg} for issue in error.issues]}
def preview(hex_header):
    try:
        return inspect_preview(bytes.fromhex(hex_header))
    except DomainError:
        return None
print(json_values.dumps({
    "assigned": assigned,
    "fold": fold.hexdigest(),
    "numbers": [json_values.dumps(struct.unpack(">d", bytes.fromhex(bits))[0]) for bits in data["doubles"]],
    "parsed": [json_values.dumps(json_values.loads(text)) for text in data["literals"]],
    "names": [check(name_value, value) for value in data["names"]],
    "integers": [check(lambda value: integer_value(value, 0, 1000), value) for value in data["integers"]],
    "temporal": [[valid_temporal(kind, value) for kind in ("date", "time", "datetime")] for value in data["temporal"]],
    "urls": [is_web_address(url) for url in urls],
    "previews": [preview(header) for header in data["previews"]],
    "url_inputs": urls,
}))
`;

/**
 * List the first differing inputs per rule; a deep comparison of corpora this
 * large truncates its diff and hides the cause.
 */
function ruleDifferences(input: object, python: object, typescript: object) {
  const sources: Record<string, string> = {
    numbers: "doubles",
    parsed: "literals",
  };
  const inputs = input as Record<string, unknown[]>;
  const actual = python as Record<string, unknown>;
  const expected = typescript as Record<string, unknown>;
  return Object.keys({ ...expected, ...actual }).flatMap((key) => {
    const [left, right] = [actual[key], expected[key]];
    if (!Array.isArray(left) || !Array.isArray(right) || key === "assigned")
      return JSON.stringify(left) === JSON.stringify(right)
        ? []
        : [{ key, python: left, typescript: right }];
    return right
      .map((value, index) => ({
        key,
        input: inputs[sources[key] ?? key]?.[index],
        python: left[index],
        typescript: value,
      }))
      .filter(
        (entry) =>
          JSON.stringify(entry.python) !== JSON.stringify(entry.typescript),
      )
      .concat(
        left.length === right.length
          ? []
          : [
              {
                key,
                input: "length",
                python: left.length,
                typescript: right.length,
              },
            ],
      )
      .slice(0, 5);
  });
}

/** Produce finite IEEE doubles from a fixed-seed generator plus formatting boundaries. */
function doubleBits() {
  const bits: string[] = [];
  const view = new DataView(new ArrayBuffer(8));
  for (const value of [
    0,
    -0,
    1,
    0.1,
    0.1 + 0.2,
    1e21,
    1e-7,
    1e-6,
    1.5e-7,
    123e-20,
    2 ** 53,
    2 ** 53 + 2,
    9.999999999999999e20,
    5e-324,
    Number.MAX_VALUE,
    -4.35,
  ]) {
    view.setFloat64(0, value);
    bits.push(view.getBigUint64(0).toString(16).padStart(16, "0"));
  }
  let state = 0x2545f4914f6cdd1dn;
  while (bits.length < 5000) {
    state =
      (state * 6364136223846793005n + 1442695040888963407n) & (2n ** 64n - 1n);
    // Skip NaN and Infinity, which JSON cannot represent.
    if (((state >> 52n) & 0x7ffn) !== 0x7ffn)
      bits.push(state.toString(16).padStart(16, "0"));
  }
  return bits;
}

/**
 * Derive raster headers from the preview fixtures: truncations, single-byte
 * mutations of signatures, segment lengths and dimensions, and crafted
 * WebP, JPEG and boundary-size headers.
 */
async function previewHeaders() {
  const images = await Promise.all(
    ["png", "jpeg", "gif", "webp"].map((kind) =>
      readFile(join(backend, `test/fixtures/preview/image.${kind}`)),
    ),
  );
  const headers: Buffer[] = [];
  let state = 0x9e3779b97f4a7c15n;
  const next = () => {
    state =
      (state * 6364136223846793005n + 1442695040888963407n) & (2n ** 64n - 1n);
    return Number(state >> 56n);
  };
  for (const image of images) {
    for (let length = 0; length <= image.length; length++)
      headers.push(image.subarray(0, length));
    for (let index = 0; index < Math.min(image.length, 200); index++)
      for (const value of [
        0x00,
        0x01,
        0x2f,
        0xd9,
        0xda,
        0xff,
        next(),
        next(),
      ]) {
        const mutated = Buffer.from(image);
        mutated[index] = value;
        headers.push(mutated);
      }
  }
  const le = (value: number, bytes: number) => {
    const buffer = Buffer.alloc(bytes);
    buffer.writeUIntLE(value, 0, bytes);
    return buffer;
  };
  const webp = (chunk: string, body: Buffer) =>
    Buffer.concat([
      Buffer.from("RIFF\0\0\0\0WEBP" + chunk, "latin1"),
      body,
      Buffer.alloc(16),
    ]);
  for (const [width, height] of [
    [1, 1],
    [32768, 1],
    [32769, 1],
    [6000, 6666],
    [6000, 6667],
    [16384, 16384],
  ]) {
    headers.push(
      webp(
        "VP8X",
        Buffer.concat([
          le(10, 4),
          Buffer.alloc(4),
          le(width! - 1, 3),
          le(height! - 1, 3),
        ]),
      ),
      webp(
        "VP8L",
        Buffer.concat([
          Buffer.alloc(4),
          Buffer.from([0x2f]),
          le(((width! - 1) & 0x3fff) | (((height! - 1) & 0x3fff) << 14), 4),
        ]),
      ),
      webp(
        "VP8 ",
        Buffer.concat([
          Buffer.alloc(7),
          Buffer.from([0x9d, 0x01, 0x2a]),
          le(width! & 0x3fff, 2),
          le(height! & 0x3fff, 2),
        ]),
      ),
    );
    const png = Buffer.from(images[0]!);
    png.writeUInt32BE(width!, 16);
    png.writeUInt32BE(height!, 20);
    headers.push(png);
  }
  // JPEG segment walks with fill bytes, restart markers and truncated lengths.
  for (const segments of [
    [0xff, 0xff, 0xc0, 0x00, 0x11, 0x08, 0x00, 0x10, 0x00, 0x20],
    [0x01, 0xff, 0xd0, 0xff, 0xc2, 0x00, 0x08, 0x08, 0x00, 0x10, 0x00, 0x20],
    [
      0xe0, 0x00, 0x02, 0xff, 0xc4, 0x00, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00,
      0x00,
    ],
    [0xe0, 0x00, 0x01],
    [0xc0, 0x00, 0x07, 0x08, 0x00, 0x10, 0x00],
    [0xc0, 0x00, 0x40],
  ])
    headers.push(Buffer.from([0xff, 0xd8, 0xff, ...segments]));
  for (let count = 0; count < 2000; count++) {
    const signature = [
      [
        0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13, 0x49, 0x48,
        0x44, 0x52,
      ],
      [0x47, 0x49, 0x46, 0x38, 0x39, 0x61],
      [0x52, 0x49, 0x46, 0x46, 0, 0, 0, 0, 0x57, 0x45, 0x42, 0x50],
      [0xff, 0xd8, 0xff],
    ][count % 4]!;
    headers.push(
      Buffer.from([...signature, ...Array.from({ length: next() % 48 }, next)]),
    );
  }
  return headers.map((header) => header.toString("hex"));
}

/** Concatenate fixed-seed random fragments into strings of one to `parts` pieces. */
function corpus(pool: string[], count: number, parts: number, seed: bigint) {
  let state = seed;
  const next = (limit: number) => {
    state =
      (state * 6364136223846793005n + 1442695040888963407n) & (2n ** 64n - 1n);
    return Number((state >> 33n) % BigInt(limit));
  };
  return Array.from({ length: count }, () =>
    Array.from({ length: next(parts) + 1 }, () => pool[next(pool.length)]).join(
      "",
    ),
  );
}

const temporalPool = [
  ..."0123456789-:.,+ZTWtx ",
  "2024",
  "0000",
  "9999",
  "2020",
  "2021",
  "01",
  "12",
  "13",
  "29",
  "31",
  "53",
  "24",
  "59",
  "60",
  "2024-02-29",
  "2023-02-29",
  "20201231",
  "2020-W53",
  "2021-W53-1",
  "2024W017",
  "9999-12-31",
  "12:30",
  "1230",
  "24:00",
  "24:00:00.0000001",
  "12:30:15.123456789",
  "12:30:15,5",
  "+05:30",
  "-23:59:59.999999",
  "+24:00",
  "+00:90",
  "Z",
  "T",
  "\n",
  "٣",
  "１",
];
const urlPool = [
  "http",
  "https",
  "HTTP",
  "Https",
  "ftp",
  ":",
  "//",
  "/",
  "\\",
  "@",
  "u",
  "p:w",
  "[",
  "]",
  "::",
  "::1",
  "1:2:3:4:5:6:7:8",
  "1.2.3.4",
  "::ffff:1.2.3.4",
  "1::1.2.3.04",
  "1:2:3:4:5:6:7:1.2.3.4",
  "12345::",
  "example.com",
  ":80",
  ":65535",
  ":65536",
  ":08",
  "?",
  "#",
  "%",
  "%41",
  "%2f",
  "%C3%A4",
  "ä",
  "💩",
  " ",
  "\t",
  "\u0000",
  "0x7f.1",
  "0.0.0.256",
  "4294967295",
  "4294967296",
  "..",
  "xn--a",
  "ſ",
];
const hostPool = [
  ..."abcXY019.-",
  "%41",
  "%2e",
  "%C3%A4",
  "%zz",
  "xn--",
  "0x",
  ":",
  "@",
  "256",
  "08",
  ..."äßςİⅣ½０Ａ。⁄־אا١۱💩〇ǅﬁﷺ㈱ΣÅǈİıΣ．｡․ﬁⒶ①²₂ʰᴬㅤᅟ",
  "\u0300",
  "\u094d",
  "\u0915",
  "\u200d",
  "\u200c",
  "\u00ad",
  "\u200b",
  "\u2060",
  "\ufe0f",
  "\ufeff",
  "\u0378",
  "\u2028",
  "\u00a0",
  "\u3000",
  "\u0080",
  "\ue000",
  "\ufffd",
  "\ud800",
  "\u1e9e",
  "\u0640",
  "\u0644\u0627",
  "\u0661",
  "\u06f1",
  "\u05be",
  "\u05d0",
  "\u200f",
  "\u0f73",
  "\u0340",
  "\uff0f",
  "\u2100",
];

test.skipIf(!python)(
  "shared value rules match TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-rules-"));
    try {
      const input = join(work, "input.json");
      await writeFile(
        input,
        JSON.stringify({
          doubles: doubleBits(),
          literals: [
            "1.0",
            "-0",
            "9007199254740993",
            "1e400",
            "[1e-7, 2.50]",
            '"\\ud800"',
            '{"a":1,"a":2}',
            "123456789012345678901234567890",
            "0.1e1",
            "-1.5E+3",
            '" ä"',
          ],
          names: [
            5,
            null,
            "",
            "  ",
            "x".repeat(255),
            "x".repeat(256),
            " a ",
            "　b\n",
            "﻿c",
            true,
            [],
            {},
            "\u0085d\u001c",
          ],
          integers: [
            1.5,
            -1,
            1001,
            "3",
            " 4 ",
            "1_0",
            "1.00",
            "x",
            true,
            null,
            2 ** 60,
            "٣",
            "1e2",
            "-0",
            "+5",
            " 7 ",
            "\u00857",
            "_1",
            [],
          ],
          temporal: corpus(temporalPool, 80_000, 6, 5n),
          urls: [
            ...corpus(urlPool, 30_000, 8, 11n),
            ...["http://", "https://", "HTTP://", "http:", "http:\\"].flatMap(
              (prefix, index) =>
                corpus(urlPool, 4_000, 6, BigInt(20 + index)).map(
                  (rest) => prefix + rest,
                ),
            ),
            ...corpus(hostPool, 30_000, 6, 13n).map(
              (host) => `http://${host}/`,
            ),
          ],
          previews: await previewHeaders(),
        }),
      );
      const { url_inputs: urls, ...py } = JSON.parse(
        (
          await run(python!, ["-c", pythonRules, input], {
            cwd: pythonDirectory,
            maxBuffer: 64 * 1024 * 1024,
          })
        ).stdout,
      ) as { assigned: unknown; url_inputs: string[] };
      // Fold exactly the code points known to Python's Unicode database and
      // check only the URLs whose result does not depend on the Node build.
      const rules = {
        ...(JSON.parse(await readFile(input, "utf8")) as object),
        assigned: py.assigned,
        urls,
      };
      await writeFile(input, JSON.stringify(rules));
      const ts = await run(
        process.execPath,
        ["--import", "tsx", "--input-type=module", "-e", tsRules],
        {
          cwd: backend,
          env: { ...process.env, RULE_INPUT: input },
          maxBuffer: 64 * 1024 * 1024,
        },
      );
      expect(ruleDifferences(rules, py, JSON.parse(ts.stdout))).toEqual([]);
    } finally {
      await rm(work, { recursive: true, force: true });
    }
  },
  60_000,
);

test.skipIf(!python)(
  "HTTP envelopes match TypeScript for routing and body failures",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-contract-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const origins = await Promise.all([
        startTsBackend(join(work, "ts"), children),
        startPythonBackend(join(work, "python"), tokenFile, children),
      ]);
      const unknown = randomUUID();
      const items = `/api/inventories/${unknown}/items`;
      const cases: [string, string, string?][] = [
        ["GET", "/api/unknown"],
        ["DELETE", "/api/inventories"],
        ["GET", "/api/inventories/"],
        ["HEAD", "/api/inventories"],
        ["GET", `/api/inventories/${unknown}`],
        ["GET", items],
        ["PATCH", items, "{"],
        ["PATCH", items, '"text"'],
        ["PATCH", items, "NaN"],
        ["PATCH", items, " ".repeat(1024 * 1024 + 1)],
        ["DELETE", `/api/inventories/${unknown}`, "{"],
        ["DELETE", `/api/inventories/${unknown}`],
      ];
      const [tsResults, pyResults] = await Promise.all(
        origins.map((origin) =>
          Promise.all(
            cases.map(async ([method, path, body]) => {
              const response = await networkFetch(origin + path, {
                method,
                headers: {
                  "Content-Type": "application/json",
                  Authorization: `Bearer ${apiToken}`,
                },
                body,
              });
              return {
                case: `${method} ${path}`,
                status: response.status,
                type: response.headers.get("content-type"),
                body: await response.text(),
              };
            }),
          ),
        ),
      );
      expect(pyResults).toEqual(tsResults);
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

type Call = (
  method: string,
  path: string,
  body?: unknown,
) => Promise<{ id: string }>;
type Raw = (
  method: string,
  path: string,
  headers: Record<string, string>,
  body?: Buffer,
  archive?: boolean,
) => Promise<{ id: string; bytes: Buffer }>;

/** Record one backend's responses with generated IDs and times replaced in order of appearance. */
function recorder(origin: string, token: string) {
  const log: unknown[] = [];
  const ids = new Map<string, string>();
  const normalize = (text: string) =>
    text
      .replace(
        /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g,
        (id) => {
          if (!ids.has(id)) ids.set(id, `id-${ids.size + 1}`);
          return ids.get(id)!;
        },
      )
      .replace(/\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z/g, "<time>")
      // Creation times in generated backup filenames.
      .replace(/\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{3}Z/g, "<time>");
  // Backup ZIPs and their database pages are encoded differently by each backend.
  const sizes = (path: string, text: string) =>
    path.startsWith("/backups")
      ? text.replace(/"byte_size":\d+/g, '"byte_size":"<zip size>"')
      : text;
  const call: Call = async (method, path, body) => {
    const response = await networkFetch(`${origin}/api${path}`, {
      method,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await response.text();
    log.push({
      request: `${method} ${normalize(path)}`,
      status: response.status,
      cache: response.headers.get("cache-control"),
      body: sizes(path, normalize(text)),
    });
    return (text ? JSON.parse(text) : {}) as { id: string };
  };
  // Binary requests and responses: JSON bodies are normalized, others hashed.
  // ZIP encodings differ between the backends; their contents are compared by importing them.
  const raw: Raw = async (method, path, headers, body, archive = false) => {
    const response = await networkFetch(`${origin}/api${path}`, {
      method,
      headers: { ...headers, Authorization: `Bearer ${token}` },
      body: body && new Uint8Array(body),
    });
    const bytes = Buffer.from(await response.arrayBuffer());
    const type = response.headers.get("content-type") ?? "";
    const json = type.startsWith("application/json");
    log.push({
      request: `${method} ${normalize(path)}`,
      status: response.status,
      headers: Object.fromEntries(
        [
          "content-type",
          ...(archive ? [] : ["content-length"]),
          "content-disposition",
          "cache-control",
          "x-content-type-options",
          "content-security-policy",
        ].map((name) => {
          const value = response.headers.get(name);
          return [name, value === null ? null : normalize(value)];
        }),
      ),
      body: json
        ? sizes(path, normalize(bytes.toString("utf8"))).replace(
            /("filename":"[^"]*\.zip","byte_size":)\d+/,
            "$1<zip size>",
          )
        : archive
          ? "<archive>"
          : createHash("sha256").update(bytes).digest("hex"),
    });
    return {
      ...(json && bytes.length ? JSON.parse(bytes.toString("utf8")) : {}),
      bytes,
    } as { id: string; bytes: Buffer };
  };
  return { call, raw, log };
}

/** Exercise group, inventory, field and option writes including their failures. */
async function configurationScenario(call: Call) {
  const group = await call("POST", "/inventory-groups", {
    name: " Tools\u3000",
  });
  await call("POST", "/inventory-groups", { name: "" });
  await call("POST", "/inventory-groups", {});
  await call("PATCH", `/inventory-groups/${group.id}`, { name: "Hardware" });
  await call("PATCH", "/inventory-groups/unknown", { name: "x" });
  const inventory = await call("POST", "/inventories", {
    name: "Shelf",
    group_id: group.id,
    extra: true,
  });
  await call("POST", "/inventories", { name: "Other", group_id: "unknown" });
  await call("POST", "/inventories", { name: 5, description: 6, group_id: "" });
  const base = `/inventories/${inventory.id}`;
  await call("PATCH", base, { description: "Back room", name: null });
  await call("PATCH", base, { description: "Back room" });
  await call("PATCH", base, { group_id: "unknown" });
  const fields = `${base}/fields`;
  const label = await call("POST", fields, { name: "Label", max_length: "40" });
  await call("POST", fields, { name: "Count", field_type: "number" });
  await call("POST", fields, { name: "No.", field_type: "id" });
  const state = await call("POST", fields, {
    name: "State",
    field_type: "select",
    options: [{ name: "New" }, { name: "Used" }],
  });
  for (const body of [
    { name: "a", field_type: "select" },
    {
      name: "a",
      field_type: "select",
      options: [{ name: "x" }, { name: "X" }],
    },
    { name: "a", field_type: "text", reuse_deleted_ids: true, max_length: 5 },
    { name: "a", options: [{ name: "" }, 5] },
    { name: "a", field_type: "unknown", is_required: "yes" },
    { name: "a", max_length: 1001 },
    { name: "a", max_length: 0.5 },
    { name: "", reuse_deleted_ids: true, options: [{ name: "" }] },
  ])
    await call("POST", fields, body);
  await call("PATCH", `${fields}/${label.id}`, {
    name: "Title",
    position: "9",
    is_required: true,
  });
  await call("PATCH", `${fields}/${label.id}`, { reuse_deleted_ids: true });
  await call("PATCH", `${fields}/${label.id}`, { position: -1 });
  await call("GET", `${fields}/${label.id}`);
  await call("GET", `${fields}/unknown`);
  const options = `${fields}/${state.id}/options`;
  const broken = await call("POST", options, { name: "Broken" });
  await call("POST", `${fields}/${label.id}/options`, { name: "x" });
  await call("PATCH", `${options}/${broken.id}`, { name: "Defect" });
  await call("PATCH", `${options}/${broken.id}`, {});
  await call("PATCH", `${options}/unknown`, { name: "x" });
  await call("GET", options);
  await call("GET", `${base}/configuration`);
  await call("DELETE", `/inventory-groups/${group.id}`);
  await call("DELETE", `/inventory-groups/${group.id}`);
  await call("GET", "/inventory-groups");
  await call("GET", "/inventories");
}

/** Exercise atomic editor drafts, their validation, conflicts and rollbacks. */
async function editorScenario(call: Call) {
  const inventory = await call("POST", "/inventories", { name: "Draft" });
  const base = `/inventories/${inventory.id}`;
  const configuration = `${base}/configuration`;
  const label = await call("POST", `${base}/fields`, { name: "Label" });
  const state = (await call("POST", `${base}/fields`, {
    name: "State",
    field_type: "select",
    options: [{ name: "New" }],
  })) as unknown as { id: string; options: { id: string }[] };
  const revision = async () =>
    (
      (await call("GET", configuration)) as unknown as {
        inventory: { configuration_revision: number };
      }
    ).inventory.configuration_revision;
  const twice = [
    { action: "delete", field_id: "a" },
    { action: "delete", field_id: "a" },
  ];
  for (const body of [
    {},
    { expected_revision: "1" },
    { expected_revision: 1.5, inventory: 5 },
    { expected_revision: 2 ** 53 },
    { expected_revision: 0, fields: twice },
    { expected_revision: 1, extra: 1, fields: twice },
    { expected_revision: 1, inventory: { group_id: null, name: 3 } },
    { expected_revision: 1, inventory: null, fields: null, field_order: null },
    { expected_revision: 1, fields: [{ action: "nope" }, 5, {}] },
    {
      expected_revision: 1,
      fields: [{ action: "update", field_id: "", data: { x: 1 } }],
    },
    {
      expected_revision: 1,
      fields: [{ action: "create", data: { name: "a" }, extra: 1 }],
    },
    {
      expected_revision: 1,
      field_order: [{}, { field_id: "a", client_id: "b" }, { field_id: 5 }, 5],
    },
    {
      expected_revision: 1,
      fields: [
        { action: "update", field_id: "a", data: { position: null } },
        { action: "delete", field_id: "a" },
        { action: "create", client_id: "", data: { name: "x" } },
        { action: "create", client_id: "", data: { name: "" } },
      ],
      options: [
        { action: "delete", field_id: "a", option_id: "o" },
        { action: "update", field_id: "b", option_id: "o", data: {} },
        { action: "update", field_id: "b", option_id: "o", data: { y: 1 } },
      ],
      field_order: [],
    },
    { expected_revision: 1, fields: Array(1001).fill(twice[0]) },
  ])
    await call("PATCH", configuration, body);
  await call("PATCH", "/inventories/unknown/configuration", {
    expected_revision: 1,
  });
  await call("PATCH", configuration, { expected_revision: 1 });
  const current = await revision();
  // Each failure below must leave the revision and the configuration unchanged.
  for (const body of [
    {
      inventory: { name: "Lost" },
      fields: [{ action: "update", field_id: "unknown", data: {} }],
    },
    {
      fields: [
        {
          action: "update",
          field_id: label.id,
          data: { reuse_deleted_ids: true },
        },
      ],
    },
    { fields: [{ action: "delete", field_id: "unknown" }] },
    {
      options: [{ action: "delete", field_id: state.id, option_id: "unknown" }],
    },
    {
      options: [{ action: "create", field_id: label.id, data: { name: "x" } }],
    },
    {
      fields: [{ action: "create", client_id: "c", data: { name: "Size" } }],
      field_order: [{ client_id: "c" }, { field_id: label.id }],
    },
  ])
    await call("PATCH", configuration, { expected_revision: current, ...body });
  await call("PATCH", configuration, {
    expected_revision: current,
    inventory: { name: " Draft 2 ", description: "Notes" },
    fields: [
      {
        action: "create",
        client_id: "size",
        data: { name: "Size", field_type: "number", extra: true },
      },
      {
        action: "create",
        client_id: "seq",
        data: { name: "No.", field_type: "id" },
      },
      {
        action: "update",
        field_id: label.id,
        data: { name: "Title", is_required: true },
      },
    ],
    options: [
      { action: "create", field_id: state.id, data: { name: "Used" } },
      {
        action: "update",
        field_id: state.id,
        option_id: state.options[0].id,
        data: { name: "Fresh" },
      },
    ],
    field_order: [
      { client_id: "size" },
      { field_id: state.id },
      { client_id: "seq" },
      { field_id: label.id },
    ],
  });
  await call("PATCH", configuration, { expected_revision: current });
  await call("PATCH", configuration, { expected_revision: current + 1 });
}

/** Exercise template validation, revisions, capture, instantiation and deletion. */
async function templateScenario(call: Call) {
  const templates = "/inventory-templates";
  for (const body of [
    {},
    [],
    { name: "a" },
    { name: 5, fields: 3 },
    { name: "", fields: [] },
    { name: "a", description: 5, fields: [] },
    { name: "a", fields: null },
    { name: "a", fields: [], extra: 1 },
    { name: "a", fields: [{ name: "x" }] },
    { name: "a", fields: [{ name: "x", field_type: "number", max_length: 3 }] },
    {
      name: "a",
      fields: [
        {
          name: "x",
          field_type: "text",
          max_length: "5",
          options: [{ name: "o" }],
        },
        {
          name: "y",
          field_type: "text",
          options: [{ name: "o" }],
          extra: 1,
        },
      ],
    },
    { name: "a", source_inventory_id: "x" },
    {
      name: "a",
      source_inventory_id: "s",
      expected_configuration_revision: 1.5,
    },
    { name: "a", source_inventory_id: "", expected_configuration_revision: 0 },
    {
      name: "a",
      source_inventory_id: "x",
      expected_configuration_revision: 1,
      fields: [],
    },
  ])
    await call("POST", templates, body);
  const kit = await call("POST", templates, {
    name: " Kit ",
    description: "Parts",
    fields: [
      { name: "Label", field_type: "text" },
      {
        name: "State",
        field_type: "select",
        is_required: true,
        options: [{ name: "A" }, { name: "A" }],
      },
      { name: "No.", field_type: "id", reuse_deleted_ids: true },
      { name: "Note", field_type: "text", max_length: 20, is_sortable: false },
    ],
  });
  const source = await call("POST", "/inventories", { name: "Source" });
  await call("POST", `/inventories/${source.id}/fields`, {
    name: "Size",
    field_type: "number",
  });
  await call("POST", `/inventories/${source.id}/fields`, {
    name: "Kind",
    field_type: "multiselect",
    options: [{ name: "x" }, { name: "y" }],
  });
  const capture = { name: "Captured", source_inventory_id: source.id };
  await call("POST", templates, {
    ...capture,
    expected_configuration_revision: 4,
  });
  const captured = await call("POST", templates, {
    ...capture,
    expected_configuration_revision: 5,
  });
  await call("POST", templates, {
    name: "x",
    source_inventory_id: "unknown",
    expected_configuration_revision: 1,
  });
  const path = `${templates}/${kit.id}`;
  await call("GET", templates);
  await call("GET", path);
  await call("GET", `${templates}/unknown`);
  await call("PATCH", path, { expected_revision: 0 });
  await call("PATCH", path, { expected_revision: 1, name: null, x: 1 });
  await call("PATCH", path, { expected_revision: 2, name: "Late" });
  await call("PATCH", path, { expected_revision: 1 });
  await call("PATCH", path, {
    expected_revision: 2,
    name: "Kit 2",
    description: null,
    fields: [
      { name: "Only", field_type: "text" },
      { name: "Pick", field_type: "select", options: [{ name: "p" }] },
      { name: "Seq", field_type: "id" },
    ],
  });
  await call("PATCH", `${templates}/unknown`, { expected_revision: 1 });
  const instances = `${path}/inventories`;
  for (const body of [
    { name: "a", expected_revision: 3, field_indexes: [0, 0] },
    { name: "a", expected_revision: 3, field_indexes: [-1, 1.5] },
    { name: "a", expected_revision: 3, field_indexes: [-1, -1] },
    { name: "a", expected_revision: 3, other: 1 },
    { name: "a", expected_revision: 2 },
    { name: "a", expected_revision: 3, field_indexes: [5] },
    { name: "a", expected_revision: 3, group_id: "unknown" },
  ])
    await call("POST", instances, body);
  await call("POST", `${templates}/unknown/inventories`, {
    name: "a",
    expected_revision: 1,
  });
  await call("POST", instances, {
    name: "From kit",
    description: "x",
    expected_revision: 3,
    field_indexes: [2, 0],
  });
  await call("POST", instances, { name: "Full kit", expected_revision: 3 });
  await call("POST", `${templates}/${captured.id}/inventories`, {
    name: "Copy",
    expected_revision: 1,
    field_indexes: [],
  });
  await call("DELETE", path);
  await call("DELETE", path, { expected_revision: 1 });
  await call("DELETE", path, { expected_revision: 3, x: 1 });
  await call("DELETE", path, { expected_revision: 3 });
  await call("GET", path);
  await call("DELETE", path, { expected_revision: 4 });
  await call("GET", templates);
  await call("GET", "/inventories");
}

/** Exercise single-row writes and the value rules of every field type. */
async function itemScenario(call: Call) {
  const inventory = await call("POST", "/inventories", { name: "Types" });
  const base = `/inventories/${inventory.id}`;
  const fields: Record<string, { id: string; options: { id: string }[] }> = {};
  for (const type of [
    "id",
    "text",
    "number",
    "boolean",
    "checkbox",
    "date",
    "time",
    "datetime",
    "duration",
    "select",
    "multiselect",
    "url",
    "attachment",
  ])
    fields[type] = (await call("POST", `${base}/fields`, {
      name: type,
      field_type: type,
      ...(type === "text" ? { max_length: 3 } : {}),
      ...(type.endsWith("select")
        ? { options: [{ name: "A" }, { name: "B" }] }
        : {}),
    })) as unknown as { id: string; options: { id: string }[] };
  const [a, b] = fields.select!.options.map((option) => option.id);
  const [ma, mb] = fields.multiselect!.options.map((option) => option.id);
  const candidates: Record<string, unknown[]> = {
    id: [1],
    text: ["", "abc", "😀😀😀", "abcd", 5, null],
    number: [0, -1.5, 1e308, true, "1", null],
    boolean: [true, false, 0, "true"],
    checkbox: [false, 1],
    date: ["2024-02-29", "2023-02-29", "2020-W53-7", "2021-W53", 20240101],
    time: ["24:00", "T12:30+05:30", "24:01", "12:00Z+", "1:00"],
    datetime: ["2024-01-01", "2024-01-01T24:00Z", "9999-12-31T24:00", ""],
    duration: [0, 2 ** 53 - 1, -1, 1.5, 2 ** 53],
    select: [a, [a], "unknown", null],
    multiselect: [[ma, mb], [mb, mb], [], ["unknown"], ma],
    url: [
      { url: "https://example.com/a?b#c", label: "Example" },
      { url: "HTTP://[::1]:80" },
      { url: "http://müller.de" },
      "https://example.com",
      { url: "ftp://example.com" },
      { url: "https://example.com", label: null },
      { url: "https://example.com", extra: 1 },
      { url: "http://256.0.0.1" },
    ],
    attachment: [["unknown"], [], ["a", "a"], [""]],
  };
  for (const [type, values] of Object.entries(candidates))
    for (const value of values)
      await call("POST", `${base}/items`, {
        values: [{ field_id: fields[type]!.id, value }],
      });
  for (const body of [
    [],
    { values: 5 },
    { values: [{ field_id: 5 }, 3] },
    { values: [{ field_id: "unknown", value: 1 }] },
    {
      values: [
        { field_id: fields.text!.id, value: "a" },
        { field_id: fields.text!.id, value: "b" },
      ],
    },
  ])
    await call("POST", `${base}/items`, body);
  const item = await call("POST", `${base}/items`, {
    values: [
      { field_id: fields.text!.id, value: "abc" },
      { field_id: fields.select!.id, value: b },
    ],
    extra: true,
  });
  const path = `${base}/items/${item.id}`;
  await call("GET", path);
  await call("GET", `${base}/items/unknown`);
  await call("GET", `/inventories/unknown/items/${item.id}`);
  const replacement = {
    expected_revision: 1,
    values: [{ field_id: fields.date!.id, value: "2024-W01" }],
  };
  await call("PATCH", path, { ...replacement, expected_revision: "1" });
  await call("PATCH", path, { values: [{ field_id: 5 }] });
  await call("PATCH", path, {
    ...replacement,
    values: [{ field_id: fields.id!.id, value: 9 }],
  });
  await call("PATCH", `${base}/items/unknown`, replacement);
  await call("PATCH", path, replacement);
  await call("PATCH", path, replacement);
  await call("GET", `${base}/items`);

  const strict = await call("POST", "/inventories", { name: "Required" });
  const required = `/inventories/${strict.id}`;
  const title = await call("POST", `${required}/fields`, {
    name: "Title",
    is_required: true,
  });
  await call("POST", `${required}/fields`, {
    name: "No.",
    field_type: "id",
    is_required: true,
  });
  for (const value of [undefined, " \u3000\ufeff", "\u0085", "x"])
    await call("POST", `${required}/items`, {
      values: value === undefined ? [] : [{ field_id: title.id, value: value }],
    });
}

/** Read the current configuration revision of an inventory. */
async function configurationRevision(call: Call, base: string) {
  const configuration = (await call(
    "GET",
    `${base}/configuration`,
  )) as unknown as {
    inventory: { configuration_revision: number };
  };
  return configuration.inventory.configuration_revision;
}

/** Exercise atomic table saves with new rows, ordering, conflicts and rollbacks. */
async function tableScenario(call: Call) {
  const inventory = await call("POST", "/inventories", { name: "Table" });
  const base = `/inventories/${inventory.id}`;
  const items = `${base}/items`;
  const title = await call("POST", `${base}/fields`, {
    name: "Title",
    is_required: true,
  });
  await call("POST", `${base}/fields`, { name: "No.", field_type: "id" });
  const [first, second] = [
    await call("POST", items, { values: [{ field_id: title.id, value: "A" }] }),
    await call("POST", items, { values: [{ field_id: title.id, value: "B" }] }),
  ];
  const revision = await configurationRevision(call, base);
  const cells = (value: unknown) => [{ field_id: title.id, value }];
  const edit = (id: string, value: unknown, expected = 1) => ({
    item_id: id,
    expected_revision: expected,
    values: cells(value),
  });
  for (const body of [
    {},
    [],
    { expected_configuration_revision: "1", items: 5, extra: true },
    { expected_configuration_revision: revision, items: [] },
    { expected_configuration_revision: revision, items: [], order: [] },
    { expected_configuration_revision: revision, items: [], new_items: [] },
    {
      expected_configuration_revision: revision,
      items: [edit(first.id, "x"), edit(first.id, "y")],
      new_items: [{ values: [] }],
      order: [
        { item_id: first.id, expected_revision: 1 },
        { item_id: first.id, expected_revision: 1 },
        { new_item_index: 3 },
      ],
    },
    {
      expected_configuration_revision: revision,
      items: [{ ...edit(first.id, "x"), extra: 1 }],
      order: [
        { item_id: first.id, expected_revision: 1, extra: 1 },
        { new_item_index: -1 },
        { item_id: "", expected_revision: 0 },
      ],
    },
    {
      expected_configuration_revision: revision + 5,
      items: [edit(first.id, "x")],
    },
    {
      expected_configuration_revision: revision,
      items: [edit(first.id, "x"), edit(second.id, "y", 7)],
    },
    {
      expected_configuration_revision: revision,
      items: [edit(first.id, "x"), edit("unknown", "y")],
    },
    {
      expected_configuration_revision: revision,
      items: [edit(first.id, "x"), edit(second.id, " ")],
    },
    {
      expected_configuration_revision: revision,
      items: [],
      order: [{ item_id: first.id, expected_revision: 1 }],
    },
    {
      expected_configuration_revision: revision,
      items: [edit(first.id, "x")],
      new_items: [{ values: [] }],
      order: [
        { new_item_index: 0 },
        { item_id: second.id, expected_revision: 9 },
        { item_id: first.id, expected_revision: 1 },
      ],
    },
  ])
    await call("PATCH", items, body);
  await call("GET", items);
  await call("PATCH", items, {
    expected_configuration_revision: revision,
    items: [edit(first.id, "Changed")],
    new_items: [{ values: cells("New 1") }, { values: cells("New 2") }],
    order: [
      { new_item_index: 1 },
      { item_id: second.id, expected_revision: 1 },
      { new_item_index: 0 },
      { item_id: first.id, expected_revision: 1 },
    ],
  });
  await call("PATCH", items, {
    expected_configuration_revision: revision,
    items: [],
    new_items: [{ values: cells("Appended") }],
  });
  const rows = (await call("GET", items)) as unknown as {
    id: string;
    revision: number;
  }[];
  const order = rows.map((row) => ({
    item_id: row.id,
    expected_revision: row.revision,
  }));
  await call("PATCH", items, {
    expected_configuration_revision: revision,
    items: [],
    order: [...order].reverse(),
  });
  // The order-only save advanced every revision, so the old order is stale.
  await call("PATCH", items, {
    expected_configuration_revision: revision,
    items: [],
    order,
  });
  await call("PATCH", `/inventories/unknown/items`, {
    expected_configuration_revision: 1,
    items: [edit(first.id, "x")],
  });
  await call("GET", items);

  const numbered = await call("POST", "/inventories", { name: "Backfill" });
  const target = `/inventories/${numbered.id}`;
  for (let index = 0; index < 3; index += 1)
    await call("POST", `${target}/items`, {});
  await call("POST", `${target}/fields`, { name: "No.", field_type: "id" });
  await call("PATCH", `${target}/configuration`, {
    expected_revision: await configurationRevision(call, target),
    fields: [
      {
        action: "create",
        data: { name: "Ref", field_type: "id", reuse_deleted_ids: true },
      },
    ],
  });
  await call("GET", `${target}/items`);
}

/** Exercise saved views, their normalization, conflicts and strict validation. */
async function viewScenario(call: Call) {
  const inventory = await call("POST", "/inventories", { name: "Views" });
  const base = `/inventories/${inventory.id}`;
  const path = `${base}/view-preferences`;
  const name = await call("POST", `${base}/fields`, { name: "Name" });
  const size = await call("POST", `${base}/fields`, {
    name: "Size",
    field_type: "number",
  });
  const defaults = {
    version: 1,
    sort: null,
    hiddenFieldIds: [],
    wrapText: true,
    attachmentPreviews: false,
    columnWidths: {},
  };
  await call("GET", path);
  await call("GET", "/inventory-view-preferences");
  for (const body of [
    {},
    { expected_revision: 0, preferences: { version: 1 } },
    { expected_revision: -1, preferences: { ...defaults, version: 2 } },
    { expected_revision: "0", preferences: defaults, extra: true },
    {
      expected_revision: 0,
      preferences: {
        ...defaults,
        sort: { fieldId: "", direction: "up", extra: 1 },
        hiddenFieldIds: [""],
        wrapText: "yes",
        columnWidths: { [name.id]: 47, [size.id]: 48.5, "": 50, x: 40000 },
        extra: 1,
      },
    },
  ])
    await call("PUT", path, body);
  await call("PUT", path, {
    expected_revision: 0,
    preferences: {
      ...defaults,
      sort: { fieldId: size.id, direction: "descending" },
      hiddenFieldIds: [name.id, "missing", name.id],
      attachmentPreviews: true,
      columnWidths: { [size.id]: 48, missing: 100, [name.id]: 32768 },
    },
  });
  await call("PUT", path, { expected_revision: 0, preferences: defaults });
  await call("PUT", path, {
    expected_revision: 1,
    preferences: {
      ...defaults,
      hiddenFieldIds: [name.id, size.id],
      sort: { fieldId: size.id, direction: "ascending" },
    },
  });
  await call("PUT", path, {
    expected_revision: 2,
    preferences: {
      ...defaults,
      sort: { fieldId: size.id, direction: "ascending" },
    },
  });
  await call("PATCH", `${base}/fields/${size.id}`, { is_sortable: false });
  await call("GET", "/inventory-view-preferences");
  await call("GET", path);
  await call("GET", "/inventories/unknown/view-preferences");
  await call("PUT", "/inventories/unknown/view-preferences", {
    expected_revision: 0,
    preferences: defaults,
  });
}

/** Exercise deletions of rows, options, fields and inventories with their cascades. */
/** Upload, preview, download and discard originals, including rejected uploads. */
async function attachmentScenario(call: Call, raw: Raw) {
  const inventory = await call("POST", "/inventories", { name: "Files" });
  const base = `/inventories/${inventory.id}`;
  const files = await call("POST", `${base}/fields`, {
    name: "Files",
    field_type: "attachment",
  });
  const text = await call("POST", `${base}/fields`, { name: "Text" });
  const path = `${base}/fields/${files.id}/attachments`;
  const upload = (
    content: Buffer,
    headers: Record<string, string> = {},
    target = path,
  ) =>
    raw(
      "POST",
      target,
      {
        "Content-Type": "application/octet-stream",
        "X-File-Name": "file.bin",
        ...headers,
      },
      content,
    );
  const data = Buffer.from("data");
  const rejected: Record<string, string>[] = [
    { "X-File-Name": "" },
    { "X-File-Name": "%ZZ" },
    { "X-File-Name": encodeURIComponent("../outside") },
    { "X-File-Name": encodeURIComponent("a\\file") },
    { "X-File-Name": encodeURIComponent("bad\nname") },
    { "X-File-Name": "." },
    { "X-File-Name": ".." },
    { "X-File-Name": "a".repeat(256) },
    { "X-File-Name": "%20" },
    { "X-File-Type": "invalid" },
    { "X-File-Name": "", "X-File-Type": "invalid" },
    { "Content-Type": "text/plain" },
    { "Content-Type": "application/octet-stream; charset=x" },
  ];
  for (const headers of rejected) await upload(data, headers);
  await upload(data, {}, `${base}/fields/${text.id}/attachments`);
  await upload(data, {}, `/inventories/unknown/fields/${files.id}/attachments`);
  const stored: { id: string }[] = [];
  for (const kind of ["png", "jpeg", "gif", "webp"])
    stored.push(
      await upload(
        await readFile(join(backend, `test/fixtures/preview/image.${kind}`)),
        {
          "X-File-Name": encodeURIComponent(`Bild ä "${kind}".${kind}`),
          "X-File-Type": `image/${kind}`,
        },
      ),
    );
  const documents = [];
  for (const content of [
    '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    "%PDF-1.7 document",
    "",
  ])
    documents.push(
      await upload(Buffer.from(content), { "X-File-Name": "doc.txt" }),
    );
  for (const file of [...stored, ...documents]) {
    await raw("GET", `${path}/${file.id}`, {});
    await raw("GET", `${path}/${file.id}/preview`, {});
    await raw("HEAD", `${path}/${file.id}/preview`, {});
    await raw("GET", `${path}/${file.id}/download`, {});
    await raw("HEAD", `${path}/${file.id}/download`, {});
  }
  await raw("GET", `${path}/unknown/preview`, {});
  await raw(
    "GET",
    `${base}/fields/${text.id}/attachments/${stored[0]!.id}/preview`,
    {},
  );
  const row = await call("POST", `${base}/items`, {
    values: [{ field_id: files.id, value: [stored[0]!.id, stored[1]!.id] }],
  });
  await call("DELETE", `${path}/${stored[0]!.id}`);
  await call("DELETE", `${path}/${documents[0]!.id}`);
  await call("DELETE", `${path}/${documents[0]!.id}`);
  await raw("GET", `${path}/${documents[0]!.id}/preview`, {});
  await call("PATCH", `${base}/items/${row.id}`, {
    expected_revision: 1,
    values: [{ field_id: files.id, value: [stored[1]!.id] }],
  });
  await raw("GET", `${path}/${stored[0]!.id}/download`, {});
  await call("GET", `${base}/items/${row.id}`);
}

const exportedArchives: Buffer[] = [];

/** Import an archive and confirm it, then read the published inventory back. */
async function importArchive(
  raw: Raw,
  archive: Buffer,
  overrides: Record<string, unknown>,
) {
  const preview = await raw(
    "POST",
    "/inventory-imports",
    { "Content-Type": "application/zip" },
    archive,
  );
  const json = { "Content-Type": "application/json" };
  await raw("GET", `/inventory-imports/${preview.id}`, {});
  const created = await raw(
    "POST",
    `/inventory-imports/${preview.id}/confirm`,
    json,
    Buffer.from(JSON.stringify(overrides)),
  );
  // An identical retry returns the receipt; differing metadata conflicts.
  await raw(
    "POST",
    `/inventory-imports/${preview.id}/confirm`,
    json,
    Buffer.from(JSON.stringify(overrides)),
  );
  await raw(
    "POST",
    `/inventory-imports/${preview.id}/confirm`,
    json,
    Buffer.from(JSON.stringify({ name: "Different" })),
  );
  await raw("GET", `/inventory-imports/${preview.id}`, {});
  await raw("DELETE", `/inventory-imports/${preview.id}`, {});
  await raw("GET", `/inventories/${created.id}/fields`, {});
  await raw("GET", `/inventories/${created.id}/items`, {});
  return created;
}

/** Export archives and tables, then import archives, including invalid input. */
async function exchangeScenario(call: Call, raw: Raw) {
  const inventory = await call("POST", "/inventories", {
    name: 'CON. "Lab" <ä>/1 ',
    description: "Shared",
  });
  const base = `/inventories/${inventory.id}`;
  const text = await call("POST", `${base}/fields`, { name: "Text" });
  const number = await call("POST", `${base}/fields`, {
    name: "Number",
    field_type: "number",
  });
  const check = await call("POST", `${base}/fields`, {
    name: "Done",
    field_type: "boolean",
  });
  const link = await call("POST", `${base}/fields`, {
    name: "Link",
    field_type: "url",
  });
  const tags = (await call("POST", `${base}/fields`, {
    name: "Tags",
    field_type: "multiselect",
    options: [{ name: "red|*" }, { name: "blue" }, { name: "gone" }],
  })) as unknown as { id: string; options: { id: string }[] };
  await call("POST", `${base}/fields`, { name: "No", field_type: "id" });
  const files = await call("POST", `${base}/fields`, {
    name: "Files",
    field_type: "attachment",
  });
  const file = await raw(
    "POST",
    `${base}/fields/${files.id}/attachments`,
    {
      "Content-Type": "application/octet-stream",
      "X-File-Name": encodeURIComponent("Prüfung.txt"),
    },
    Buffer.from("original"),
  );
  const [red, blue, gone] = tags.options.map((option) => option.id);
  const rows: [unknown, unknown, unknown, unknown, unknown][] = [
    [
      'a "quoted", | cell\nline\r\n😀 \ud800',
      0.1 + 0.2,
      true,
      { url: "https://example.com/a?b", label: "Ex [1]" },
      [red, gone],
    ],
    [
      "<b>&amp;</b> `x` _y_ #",
      1e21,
      false,
      { url: "https://example.org" },
      [blue],
    ],
    ["", -0, null, null, null],
  ];
  for (const [index, row] of rows.entries())
    await call("POST", `${base}/items`, {
      values: [
        { field_id: text.id, value: row[0] },
        { field_id: number.id, value: row[1] },
        ...(row[2] === null ? [] : [{ field_id: check.id, value: row[2] }]),
        ...(row[3] === null ? [] : [{ field_id: link.id, value: row[3] }]),
        ...(row[4] === null ? [] : [{ field_id: tags.id, value: row[4] }]),
        ...(index === 0 ? [{ field_id: files.id, value: [file.id] }] : []),
      ],
    });
  await call("DELETE", `${base}/fields/${tags.id}/options/${gone}`);
  const json = { "Content-Type": "application/json" };
  const prepare = (body: unknown, path = `${base}/exports`) =>
    raw("POST", path, json, Buffer.from(JSON.stringify(body)));
  for (const body of [{ format: "csv" }, { format: "markdown" }]) {
    const prepared = await prepare(body);
    await raw("GET", `${base}/exports/${prepared.id}/download`, {});
  }
  for (const body of [{ format: "pdf" }, { other: 1 }, []]) await prepare(body);
  await prepare({}, "/inventories/unknown/exports");
  await raw("POST", `${base}/exports`, {});
  const discarded = await prepare({ format: "zip" });
  await raw("DELETE", `${base}/exports/${discarded.id}`, {});
  await raw("GET", `${base}/exports/${discarded.id}/download`, {});
  await raw("DELETE", `/inventories/unknown/exports/${discarded.id}`, {});
  const prepared = await prepare({});
  const download = `${base}/exports/${prepared.id}/download`;
  await raw("HEAD", download, {});
  await raw("GET", `/inventories/unknown/exports/${prepared.id}/download`, {});
  const archive = (await raw("GET", download, {}, undefined, true)).bytes;
  await raw("GET", download, {});
  exportedArchives.push(archive);
  await importArchive(raw, archive, { name: "Copy", description: null });

  const onlyFiles = await call("POST", "/inventories", { name: "Only files" });
  await call("POST", `/inventories/${onlyFiles.id}/fields`, {
    name: "Files",
    field_type: "attachment",
  });
  await prepare({ format: "csv" }, `/inventories/${onlyFiles.id}/exports`);

  const fixtureArchive = await readFile(join(fixture, "inventory.zip"));
  const flipped = (position: number) => {
    const copy = Buffer.from(fixtureArchive);
    copy[position]! ^= 0xff;
    return copy;
  };
  for (const [headers, body] of [
    [{ "Content-Type": "application/zip" }, Buffer.from("not a zip")],
    [{ "Content-Type": "application/zip" }, Buffer.alloc(0)],
    [{ "Content-Type": "application/zip" }, fixtureArchive.subarray(0, 600)],
    [{ "Content-Type": "application/zip" }, flipped(100)],
    [{ "Content-Type": "application/zip" }, flipped(593 + 30 + 14 + 10)],
    [{ "Content-Type": "application/x-zip" }, fixtureArchive],
    [{}, fixtureArchive],
  ] as const)
    await raw("POST", "/inventory-imports", headers, body);
  const preview = await raw(
    "POST",
    "/inventory-imports",
    { "Content-Type": "application/octet-stream; x=1" },
    fixtureArchive,
  );
  const confirm = `/inventory-imports/${preview.id}/confirm`;
  for (const body of [{ name: "" }, { extra: 1 }, { group_id: "missing" }])
    await raw("POST", confirm, json, Buffer.from(JSON.stringify(body)));
  await raw("POST", confirm, {});
  await raw("DELETE", `/inventory-imports/${preview.id}`, {});
  await raw("DELETE", `/inventory-imports/${preview.id}`, {});
  await raw("GET", "/inventory-imports/unknown", {});
}

/** Read, page, validate and publish foreign tables, including malformed files and mappings. */
async function tableImportScenario(call: Call, raw: Raw) {
  const json = { "Content-Type": "application/json" };
  const upload = (query: string, body: string | Buffer, type = "text/csv") =>
    raw(
      "POST",
      `/inventory-table-imports${query}`,
      { "Content-Type": type },
      Buffer.isBuffer(body) ? body : Buffer.from(body),
    );
  const post = (path: string, body: unknown) =>
    raw("POST", path, json, Buffer.from(JSON.stringify(body)));
  const many = Array.from({ length: 101 }, (_, index) => `n${index}`);
  const csv = [
    "﻿Text,Number,Flag,Date,Time,Moment,Span,Link,One,Many,Check",
    ` keep ,1e999,true,2024-02-30,25:00,2024-01-01T10:00:00Z,1.5,[Doc](https://example.com/x),A,"a;b;;A",false`,
    `"multi\nline",.5,TRUE,2024-02-29,23:59,2024-01-01T10:00,7,Label (http://e.org),a,c;C,maybe`,
    `${"x".repeat(1001)},+1,false,,, ,  ,https://example.com,${"y".repeat(256)},${many.join(";")},true`,
    `"",1,5,0,0,0,-1,not a link,B,d,`,
  ].join("\r\n");
  const prepared = await upload("?format=csv", csv);
  const base = `/inventory-table-imports/${prepared.id}`;
  await raw("GET", base, {});
  for (const query of [
    "",
    "?offset=1&limit=2",
    "?offset=&limit=%201%20",
    "?offset=1e1",
    "?limit=0x2",
    "?limit=abc",
    "?limit=1.5",
    "?offset=-1",
    "?limit=201",
    "?limit=1&limit=2",
    "?page=1",
  ])
    await raw("GET", `${base}/rows${query}`, {});
  const types = [
    "text",
    "number",
    "boolean",
    "date",
    "time",
    "datetime",
    "duration",
    "url",
    "select",
    "multiselect",
    "checkbox",
  ];
  const columns = types.map((field_type, column) => ({
    column,
    name: ` Column ${column} `,
    field_type,
  }));
  for (const body of [
    { columns },
    { columns: [{ column: 0, name: "A", field_type: "text", separator: "|" }] },
    {
      columns: [
        {
          column: 9,
          name: "M",
          field_type: "multiselect",
          separator: "x".repeat(17),
        },
      ],
    },
    {
      columns: [
        { column: 9, name: "M", field_type: "multiselect", separator: "" },
      ],
    },
    {
      columns: [
        { column: 0, name: "A", field_type: "text" },
        { column: 0, name: "", field_type: "id" },
      ],
    },
    {
      columns: [
        { column: 11, name: "Gone", field_type: "text" },
        { column: 999, name: "B", field_type: "text" },
      ],
    },
    { columns: [{ column: 1000, name: "A", field_type: "text", extra: 1 }] },
    { columns: [] },
    { columns: "all" },
    {},
    [],
  ])
    await post(`${base}/validate`, body);
  await raw("POST", `${base}/validate`, {});
  await post(`${base}/confirm`, { name: "Table", columns });
  await raw("DELETE", base, {});
  const clean = await upload(
    "?format=csv&delimiter=%3B",
    "Name;Tags;Count\r\n Lamp ;red|Blue||red;2\r\nDesk;;-0\r\n;Blue; 1e3 \r\n",
  );
  const path = `/inventory-table-imports/${clean.id}`;
  const valid = [
    { column: 2, name: "Count", field_type: "number" },
    { column: 1, name: "Tags", field_type: "multiselect", separator: "|" },
    { column: 0, name: "Name", field_type: "text" },
  ];
  await post(`${path}/validate`, { columns: valid });
  await post(`${path}/confirm`, {
    name: "Table",
    columns: valid,
    group_id: "missing",
  });
  await post(`${path}/confirm`, { columns: valid, extra: true });
  const created = await post(`${path}/confirm`, {
    name: "Table",
    columns: valid,
  });
  await post(`${path}/confirm`, {
    name: "Table",
    columns: [...valid].reverse(),
    description: null,
  });
  await post(`${path}/confirm`, { name: "Other", columns: valid });
  await raw("GET", `${path}/rows`, {});
  await post(`${path}/validate`, { columns: valid });
  await raw("GET", path, {});
  await raw("DELETE", path, {});
  await raw("GET", path, {});
  await call("GET", `/inventories/${created.id}/fields`);
  await call("GET", `/inventories/${created.id}/items`);

  const markdown = [
    "",
    "| Name | Note | Link |",
    "|:----|:---:|----:|",
    "| a \\| b | x<BR />&AMP;lt; &#x1F600; &#0; &#xD800; &apoſ; \\*y\\* | [A](https://a.example) |",
    "|  | &nbsp; | plain |",
    "",
  ].join("\n");
  const table = await upload("?format=markdown", markdown, "text/markdown");
  await raw("GET", `/inventory-table-imports/${table.id}/rows`, {});
  await post(`/inventory-table-imports/${table.id}/validate`, {
    columns: [
      { column: 0, name: "Name", field_type: "select" },
      { column: 2, name: "Link", field_type: "url" },
    ],
  });
  for (const [query, body, type] of [
    ["?format=csv&delimiter=%3B", "a;b\n1;2", "text/plain"],
    [
      "?format=csv&delimiter=%09",
      "a\tb\n1\t2",
      "application/octet-stream; x=1",
    ],
    ["?format=csv", "a", "text/html"],
    ["?format=csv", "a", "application/json"],
    ["", "a", "text/csv"],
    ["?format=xml&delimiter=x&other=1", "a", "text/csv"],
    ["?format=csv&format=csv", "a", "text/csv"],
    ["?format=csv", Buffer.from([0xff]), "text/csv"],
    ["?format=csv", "", "text/csv"],
    ["?format=csv", " , \n1,2", "text/csv"],
    ["?format=csv", 'a\n"open', "text/csv"],
    ["?format=csv", 'a\nx"y', "text/csv"],
    ["?format=csv", "a,b\n1", "text/csv"],
    ["?format=csv", "x,".repeat(1000) + "x", "text/csv"],
    ["?format=markdown", "| a |\n| -- |", "text/markdown"],
    ["?format=markdown", "| a |\n|---|\n\n| b |", "text/markdown"],
    ["?format=markdown", "text", "text/markdown"],
  ] as const)
    await upload(query, body, type);
  await raw("GET", "/inventory-table-imports/unknown/rows", {});
  await post("/inventory-table-imports/unknown/validate", { columns: [] });
}

async function deletionScenario(call: Call) {
  const inventory = await call("POST", "/inventories", { name: "Deletions" });
  const base = `/inventories/${inventory.id}`;
  const items = `${base}/items`;
  const name = await call("POST", `${base}/fields`, { name: "Name" });
  const state = (await call("POST", `${base}/fields`, {
    name: "State",
    field_type: "select",
    options: [{ name: "New" }, { name: "Used" }],
  })) as unknown as { id: string; options: { id: string }[] };
  const size = await call("POST", `${base}/fields`, {
    name: "Size",
    field_type: "number",
  });
  await call("POST", `${base}/fields`, { name: "No.", field_type: "id" });
  const [used, unused] = state.options.map((option) => option.id);
  const rows = [];
  for (const [label, choice] of [
    ["A", used],
    ["B", unused],
    ["C", undefined],
  ])
    rows.push(
      await call("POST", items, {
        values: [
          { field_id: name.id, value: label },
          ...(choice ? [{ field_id: state.id, value: choice }] : []),
          { field_id: size.id, value: 1 },
        ],
      }),
    );
  const [first, second, third] = rows as { id: string }[];
  const row = `${items}/${first!.id}`;
  for (const body of [
    undefined,
    {},
    { expected_revision: "1" },
    { expected_revision: 0, extra: true },
    { expected_revision: 2 },
  ])
    await call("DELETE", row, body);
  await call("DELETE", `${items}/unknown`, { expected_revision: 1 });
  await call("DELETE", row, { expected_revision: 1 });
  await call("DELETE", row, { expected_revision: 2 });
  const options = `${base}/fields/${state.id}/options`;
  await call("DELETE", `${options}/${used}`);
  await call("DELETE", `${options}/${used}`);
  await call("DELETE", `${base}/fields/${name.id}/options/${used}`);
  await call("GET", options);
  await call("GET", `${items}/${second!.id}`);
  await call("DELETE", `${base}/fields/${size.id}`);
  await call("DELETE", `${base}/fields/${size.id}`);
  await call("DELETE", `${base}/fields/unknown`);
  await call("GET", items);
  await call("PATCH", `${items}/${third!.id}`, {
    expected_revision: 1,
    values: [{ field_id: name.id, value: "stale" }],
  });
  const configuration = (await call(
    "GET",
    `${base}/configuration`,
  )) as unknown as {
    inventory: { configuration_revision: number };
  };
  const revision = configuration.inventory.configuration_revision;
  await call("PATCH", `${base}/configuration`, {
    expected_revision: revision,
    fields: [
      { action: "delete", field_id: name.id },
      { action: "update", field_id: "unknown", data: {} },
    ],
  });
  await call("PATCH", `${base}/configuration`, {
    expected_revision: revision,
    fields: [{ action: "delete", field_id: name.id }],
    options: [{ action: "delete", field_id: state.id, option_id: unused }],
  });
  await call("GET", items);
  await call("PUT", `${base}/view-preferences`, {
    expected_revision: 0,
    preferences: {
      version: 1,
      sort: null,
      hiddenFieldIds: [],
      wrapText: false,
      attachmentPreviews: false,
      columnWidths: {},
    },
  });
  await call("DELETE", base);
  await call("DELETE", base);
  await call("GET", base);
  await call("GET", items);
  await call("GET", `${base}/view-preferences`);
  await call("GET", "/inventory-view-preferences");
  await call("GET", "/inventories");
}

test.skipIf(!python)(
  "configuration, editor, template, item, table, view, attachment, exchange, table import and deletion writes match TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-config-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const origins = await Promise.all([
        startTsBackend(join(work, "ts"), children),
        startPythonBackend(join(work, "python"), tokenFile, children),
      ]);
      const [ts, py] = origins.map((origin) => recorder(origin, apiToken));
      for (const scenario of [
        configurationScenario,
        editorScenario,
        templateScenario,
        itemScenario,
        tableScenario,
        viewScenario,
        attachmentScenario,
        exchangeScenario,
        tableImportScenario,
        deletionScenario,
      ]) {
        await scenario(ts.call, ts.raw);
        await scenario(py.call, py.raw);
      }
      // Each backend publishes the other's archive with the same result.
      const [fromTs, fromPython] = exportedArchives;
      await importArchive(ts.raw, fromPython!, { name: "Cross" });
      await importArchive(py.raw, fromTs!, { name: "Cross" });
      // Guard against both backends failing the scenario in the same way.
      expect(
        new Set(ts.log.map((entry) => (entry as { status: number }).status)),
      ).toEqual(new Set([200, 201, 204, 404, 405, 409, 415, 422]));
      expect(py.log).toEqual(ts.log);
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

test.skipIf(!python)(
  "the published 1.1.0 contracts hold on a fresh Python install with a development origin",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-compat-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const origin = await startPythonBackend(
        join(work, "python"),
        tokenFile,
        children,
        ["--dev-origin", "http://localhost:5173"],
      );
      // HTTP restore, CORS for the development origin and the exchange round trip.
      vi.stubGlobal("fetch", networkFetch);
      await compareCompatibility(`${origin}/api`, "current", {
        headers: { Authorization: `Bearer ${apiToken}` },
      });
    } finally {
      vi.unstubAllGlobals();
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

const pixel = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
  "base64",
);

/** Read every domain table to prove that rejected requests change nothing. */
function databaseState(root: string) {
  const database = new DatabaseSync(join(root, "data", "inventory.db"), {
    readOnly: true,
  });
  try {
    return [
      "inventories",
      "inventory_fields",
      "inventory_field_options",
      "inventory_items",
      "inventory_item_values",
      "inventory_attachments",
      "inventory_templates",
      "inventory_views",
    ].map((table) =>
      database.prepare(`SELECT * FROM ${table} ORDER BY rowid`).all(),
    );
  } finally {
    database.close();
  }
}

/**
 * Walk one editing session through the unchanged frontend services: template,
 * selection, image, automatic IDs, two open drafts and stale row revisions.
 * @returns The observed results with generated IDs and times replaced in order.
 */
async function regression(origin: string, usePython: boolean) {
  const [inventories, , rows, attachments, editor, templates, views] =
    await clients(origin, usePython);
  const log: unknown[] = [];
  const failures: string[] = [];
  const failure = async (label: string, operation: Promise<unknown>) => {
    try {
      await operation;
      failures.push(`${label}: success`);
    } catch (error) {
      const { status, code, message, itemId } = error as ApiError;
      failures.push(`${label}: ${status} ${code}`);
      log.push({ label, status, code, message, itemId });
    }
  };

  const source = await inventories.createInventory({ name: "Workshop" });
  const empty = await editor.getInventoryConfiguration(source.id);
  const configured = await editor.saveInventoryConfiguration(source.id, {
    expected_revision: empty.inventory.configuration_revision,
    inventory: { name: "Workshop", description: "Tools" },
    fields: [
      { action: "create", data: { name: "Name", is_required: true } },
      {
        action: "create",
        data: {
          name: "Condition",
          field_type: "select",
          options: [{ name: "New" }, { name: "Used" }],
        },
      },
      { action: "create", data: { name: "Photo", field_type: "attachment" } },
      { action: "create", data: { name: "No.", field_type: "id" } },
    ],
    options: [],
  });
  const template = await templates.saveInventoryTemplate({
    name: "Workshop kit",
    description: null,
    source_inventory_id: source.id,
    expected_configuration_revision:
      configured.inventory.configuration_revision,
  });
  const created = await templates.instantiateInventoryTemplate(template.id, {
    name: "Workshop A",
    expected_revision: template.revision,
  });
  log.push({ template, created });
  const id = created.inventory.id;
  const field = (name: string) =>
    created.fields.find((entry) => entry.name === name)!;
  const [fresh, used] = field("Condition").options;

  const image = await attachments.uploadAttachment(
    id,
    field("Photo").id,
    new File([new Uint8Array(pixel)], "photo.png", { type: "image/png" }),
  );
  const first = await rows.createInventoryItem(id, {
    values: [
      { field_id: field("Name").id, value: "Drill" },
      { field_id: field("Condition").id, value: used!.id },
      { field_id: field("Photo").id, value: [image.id] },
    ],
  });
  const second = await rows.createInventoryItem(id, {
    values: [{ field_id: field("Name").id, value: "Saw" }],
  });
  const download = await networkFetch(
    attachments.attachmentDownloadUrl(first.attachments![0]!),
  );
  log.push({
    first,
    second,
    status: download.status,
    type: download.headers.get("content-type"),
    identical: Buffer.from(await download.arrayBuffer()).equals(pixel),
  });

  // Two editors open the same configuration; the second save must not overwrite the first.
  const snapshot = await editor.getInventoryConfiguration(id);
  const metadata = {
    name: snapshot.inventory.name,
    description: snapshot.inventory.description,
  };
  const rename = {
    expected_revision: snapshot.inventory.configuration_revision,
    inventory: metadata,
    fields: [
      {
        action: "update" as const,
        field_id: field("Name").id,
        data: { name: "Title" },
      },
    ],
    options: [],
  };
  const removal = {
    ...rename,
    fields: [],
    options: [
      {
        action: "delete" as const,
        field_id: field("Condition").id,
        option_id: fresh!.id,
      },
    ],
  };
  log.push(await editor.saveInventoryConfiguration(id, rename));
  await failure("second draft", editor.saveInventoryConfiguration(id, removal));
  const reloaded = await editor.getInventoryConfiguration(id);
  log.push(
    await editor.saveInventoryConfiguration(id, {
      ...removal,
      expected_revision: reloaded.inventory.configuration_revision,
    }),
  );

  const edited = await rows.updateInventoryItem(id, first.id, {
    expected_revision: first.revision,
    values: [
      { field_id: field("Name").id, value: "Drill 2" },
      { field_id: field("Photo").id, value: [image.id] },
    ],
  });
  await failure(
    "stale row",
    rows.updateInventoryItem(id, first.id, {
      expected_revision: first.revision,
      values: [{ field_id: field("Name").id, value: "Lost" }],
    }),
  );
  await failure(
    "stale deletion",
    rows.deleteInventoryItem(id, second.id, second.revision + 1),
  );
  await rows.deleteInventoryItem(id, second.id, second.revision);
  const third = await rows.createInventoryItem(id, {
    values: [{ field_id: field("Name").id, value: "Plane" }],
  });
  const view = await views.updateInventoryView(id, 0, {
    version: 1,
    sort: { fieldId: field("No.").id, direction: "descending" },
    hiddenFieldIds: [field("Photo").id],
    wrapText: false,
    attachmentPreviews: false,
    columnWidths: { [field("Name").id]: 120 },
  });
  log.push({
    edited,
    third,
    view,
    rows: await rows.getInventoryItems(id),
    views: await views.getInventoryViews(),
  });
  return { id, log, failures };
}

/** Replace generated IDs and times in order of appearance, as the HTTP recorder does. */
function anonymized(value: unknown) {
  const ids = new Map<string, string>();
  return JSON.stringify(value)
    .replace(
      /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g,
      (id) => {
        if (!ids.has(id)) ids.set(id, `id-${ids.size + 1}`);
        return ids.get(id)!;
      },
    )
    .replace(/\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z/g, "<time>");
}

test.skipIf(!python)(
  "an editing session through the frontend services matches TypeScript and rejects foreign writes",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-session-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const pyRoot = join(work, "python");
      const [ts, py] = await Promise.all([
        startTsBackend(join(work, "ts"), children),
        startPythonBackend(pyRoot, tokenFile, children),
      ]);
      const expected = await regression(ts, false);
      const actual = await regression(py, true);
      expect(expected.failures).toEqual([
        "second draft: 409 inventory_configuration_conflict",
        "stale row: 409 inventory_item_conflict",
        "stale deletion: 409 inventory_item_conflict",
      ]);
      expect(actual.failures).toEqual(expected.failures);
      expect(anonymized(actual.log)).toEqual(anonymized(expected.log));

      // The routes ported in this branch reject foreign and originless writes without changes.
      const configuration = (await (
        await networkFetch(`${py}/api/inventories/${actual.id}/configuration`)
      ).json()) as {
        inventory: { configuration_revision: number };
        fields: { id: string; options: { id: string }[] }[];
      };
      const base = `${py}/api/inventories/${actual.id}`;
      const rows = (await (
        await networkFetch(`${base}/items`)
      ).json()) as InventoryItem[];
      const select = configuration.fields.find(
        (entry) => entry.options.length,
      )!;
      const writes: [string, string, unknown][] = [
        ["POST", `${py}/api/inventories`, { name: "Intruder" }],
        ["DELETE", base, undefined],
        [
          "PATCH",
          `${base}/configuration`,
          {
            expected_revision: configuration.inventory.configuration_revision,
            inventory: { name: "Intruder" },
          },
        ],
        ["DELETE", `${base}/fields/${configuration.fields[0]!.id}`, undefined],
        [
          "DELETE",
          `${base}/fields/${select.id}/options/${select.options[0]!.id}`,
          undefined,
        ],
        [
          "DELETE",
          `${base}/items/${rows[0]!.id}`,
          { expected_revision: rows[0]!.revision },
        ],
        [
          "PUT",
          `${base}/view-preferences`,
          { expected_revision: 1, preferences: {} },
        ],
        ["POST", `${py}/api/inventory-templates`, { name: "Intruder" }],
      ];
      const before = databaseState(pyRoot);
      for (const [method, url, body] of writes) {
        for (const headers of [
          { Origin: "http://example.test", "X-Inventory-Local": "1" },
          { "X-Inventory-Local": "1" },
          { Authorization: "Bearer unauthorized" },
        ] as Record<string, string>[]) {
          const denied = await networkFetch(url, {
            method,
            headers: { "Content-Type": "application/json", ...headers },
            body: body === undefined ? undefined : JSON.stringify(body),
          });
          expect([method, url, denied.status]).toEqual([method, url, 403]);
          await denied.arrayBuffer();
        }
        expect(await sendWithForeignHost(method, url, py, body ?? {})).toBe(
          400,
        );
      }
      expect(databaseState(pyRoot)).toEqual(before);
    } finally {
      vi.unstubAllEnvs();
      vi.unstubAllGlobals();
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

/** Exercise manual backups, the catalog and restores, including their failures. */
async function backupScenario(call: Call, raw: Raw) {
  await call("GET", "/backups");
  const inventory = await call("POST", "/inventories", { name: "Backed up" });
  const base = `/inventories/${inventory.id}`;
  const files = await call("POST", `${base}/fields`, {
    name: "Files",
    field_type: "attachment",
  });
  const file = await raw(
    "POST",
    `${base}/fields/${files.id}/attachments`,
    {
      "Content-Type": "application/octet-stream",
      "X-File-Name": "saved.txt",
    },
    Buffer.from("saved original"),
  );
  await call("POST", `${base}/items`, {
    values: [{ field_id: files.id, value: [file.id] }],
  });
  const backup = (await call("POST", "/backups")) as unknown as {
    filename: string;
  };
  await call("GET", "/backups");
  const download = `/backups/${backup.filename}/download`;
  await raw("HEAD", download, {}, undefined, true);
  const { bytes } = await raw("GET", download, {}, undefined, true);
  await call("GET", "/backups/not-a-backup/download");
  await call("DELETE", "/backups/not-a-backup");
  await call("POST", "/backup-restores", {});
  await call("POST", "/backup-restores", { filename: 1, extra: true });
  await call("POST", "/backup-restores", { filename: "missing.zip" });
  await raw(
    "POST",
    "/backup-restores",
    { "Content-Type": "text/plain" },
    Buffer.from("x"),
  );
  const zip = { "Content-Type": "application/zip" };
  await raw("POST", "/backup-restores", zip, Buffer.from("invalid ZIP"));
  await call("GET", "/backup-restores/not-a-uuid");
  await call("GET", `/backup-restores/${randomUUID()}`);
  await call("DELETE", `/backup-restores/${randomUUID()}`);
  const uploaded = await raw("POST", "/backup-restores", zip, bytes);
  await call("DELETE", `/backup-restores/${uploaded.id}`);
  await call("POST", `/backup-restores/${uploaded.id}/confirm`);
  const preview = await call("POST", "/backup-restores", {
    filename: backup.filename,
  });
  await call("GET", `/backup-restores/${preview.id}`);
  await call("POST", "/inventories", { name: "Later" });
  // The preview owns a copy, so the selected backup can be deleted meanwhile.
  await call("DELETE", `/backups/${backup.filename}`);
  await call("POST", `/backup-restores/${preview.id}/confirm`);
  await call("POST", `/backup-restores/${preview.id}/confirm`);
  await call("GET", `/backup-restores/${preview.id}`);
  await call("GET", "/inventories");
  await call("GET", `${base}/items`);
  await call("GET", "/backups");
}

/** Download the latest backup of one backend for a restore on the other. */
async function latestBackup(call: Call, raw: Raw) {
  const [latest] = (await call("GET", "/backups")) as unknown as {
    filename: string;
  }[];
  return (
    await raw(
      "GET",
      `/backups/${latest!.filename}/download`,
      {},
      undefined,
      true,
    )
  ).bytes;
}

/** Restore an uploaded backup and read the restored data back. */
async function restoreUpload(call: Call, raw: Raw, archive: Buffer) {
  const preview = await raw(
    "POST",
    "/backup-restores",
    { "Content-Type": "application/zip" },
    archive,
  );
  await call("POST", `/backup-restores/${preview.id}/confirm`);
  const inventories = (await call("GET", "/inventories")) as unknown as {
    id: string;
  }[];
  for (const inventory of inventories)
    await call("GET", `/inventories/${inventory.id}/items`);
}

test.skipIf(!python)(
  "backup and restore requests match TypeScript and each backend restores the other's backups",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-backups-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const origins = await Promise.all([
        startTsBackend(join(work, "ts"), children),
        startPythonBackend(join(work, "python"), tokenFile, children),
      ]);
      const [ts, py] = origins.map((origin) => recorder(origin, apiToken));
      await backupScenario(ts.call, ts.raw);
      await backupScenario(py.call, py.raw);
      // Both safety backups hold the data from before the restore, including "Later".
      const fromTs = await latestBackup(ts.call, ts.raw);
      const fromPython = await latestBackup(py.call, py.raw);
      await restoreUpload(ts.call, ts.raw, fromPython);
      await restoreUpload(py.call, py.raw, fromTs);
      expect(
        new Set(ts.log.map((entry) => (entry as { status: number }).status)),
      ).toEqual(new Set([200, 201, 204, 404, 415, 422]));
      expect(py.log).toEqual(ts.log);
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

test.skipIf(!python)(
  "after a restore the frontend services reject unsaved drafts and stale data generations like TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-generation-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const [ts, py] = await Promise.all([
        startTsBackend(join(work, "ts"), children),
        startPythonBackend(join(work, "python"), tokenFile, children),
      ]);
      const results = [];
      for (const [origin, usePython] of [
        [ts, false],
        [py, true],
      ] as const) {
        const [inventories, definitions, rows] = await clients(
          origin,
          usePython,
        );
        const backups = await import("../src/services/backups");
        const inventory = await inventories.createInventory({
          name: "Restorable",
        });
        const label = await definitions.createInventoryField(inventory.id, {
          name: "Label",
        });
        const row = await rows.createInventoryItem(inventory.id, {
          values: [{ field_id: label.id, value: "Saved" }],
        });
        const backup = await backups.createBackup();
        await inventories.createInventory({ name: "Later" });
        const [current] = (await inventories.getInventories()).filter(
          (entry) => entry.id === inventory.id,
        );
        const draft: UpdateInventoryItemsInput = {
          expected_configuration_revision: current!.configuration_revision,
          items: [
            {
              item_id: row.id,
              expected_revision: row.revision,
              values: [{ field_id: label.id, value: "Unsaved draft" }],
            },
          ],
        };
        const health = await networkFetch(`${origin}/api/health`);
        const pinned = health.headers.get("x-inventory-generation")!;
        await health.arrayBuffer();
        const preview = await backups.prepareBackupRestore(backup.filename);
        const receipt = await backups.confirmBackupRestore(preview.id);
        const failures = [];
        for (const pending of [
          rows.updateInventoryItems(inventory.id, draft),
          inventories.getInventories(),
        ])
          failures.push(
            await pending.then(
              () => "accepted",
              (error: ApiError) => `${error.status} ${error.code}`,
            ),
          );
        // A write queued with the old generation is refused by the backend itself.
        const stale = await networkFetch(`${origin}/api/inventories`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${apiToken}`,
            "X-Inventory-Generation": pinned,
          },
          body: JSON.stringify({ name: "Stale" }),
        });
        failures.push(
          `${stale.status} ${((await stale.json()) as { detail: { code: string } }).detail.code}`,
        );
        expect(stale.headers.get("x-inventory-generation")).not.toBe(pinned);
        const [fresh, , freshRows] = await clients(origin, usePython);
        results.push({
          preview: {
            status: preview.status,
            counts: preview.counts,
            kind: preview.backup.kind,
          },
          receipt: receipt.backup_id === backup.id,
          failures,
          inventories: (await fresh.getInventories()).map(
            (entry) => entry.name,
          ),
          values: (await freshRows.getInventoryItems(inventory.id)).map(
            (entry) => entry.values.map((cell) => cell.value),
          ),
        });
      }
      expect(results[0]).toEqual({
        preview: {
          status: "ready",
          counts: { inventories: 1, items: 1, attachments: 0 },
          kind: "manual",
        },
        receipt: true,
        failures: [
          "409 application_data_changed",
          "409 application_data_changed",
          "409 application_data_changed",
        ],
        inventories: ["Restorable"],
        values: [["Saved"]],
      });
      expect(results[1]).toEqual(results[0]);
    } finally {
      vi.unstubAllEnvs();
      vi.unstubAllGlobals();
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

/** Wait without recording until the check started by a saved schedule has published its backup. */
async function automaticBackupSettled(origin: string, token: string) {
  for (let check = 0; check < 100; check++) {
    const response = await networkFetch(`${origin}/api/backups/schedule`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    const status = (await response.json()) as {
      running: boolean;
      last_success: unknown;
    };
    if (status.last_success && !status.running) return;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  throw new Error("The saved schedule did not create an automatic backup.");
}

/** Exercise schedule validation, revisions and the check after saving a due schedule. */
async function scheduleScenario(call: Call, settled: () => Promise<void>) {
  await call("GET", "/backups/schedule");
  await call("PUT", "/backups/schedule", {
    expected_revision: 0,
    policy: { frequency: "hourly", retention: 0 },
    extra: true,
  });
  await call("PUT", "/backups/schedule", {
    expected_revision: "0",
    policy: { frequency: "daily" },
  });
  await call("PUT", "/backups/schedule", {});
  await call("PUT", "/backups/schedule", {
    expected_revision: 3,
    policy: { frequency: "daily", retention: 2 },
  });
  await call("PUT", "/backups/schedule", {
    expected_revision: 0,
    policy: { frequency: "disabled", retention: 1000 },
  });
  await call("PUT", "/backups/schedule", {
    expected_revision: 1,
    policy: { frequency: "daily", retention: 1 },
  });
  await settled();
  await call("GET", "/backups/schedule");
  await call("POST", "/backups");
  // The automatic backup of this day also satisfies the week.
  await call("PUT", "/backups/schedule", {
    expected_revision: 2,
    policy: { frequency: "weekly", retention: 1 },
  });
  await call("GET", "/backups/schedule");
  await call("GET", "/backups");
  await call("DELETE", "/backups/schedule");
  await call("POST", "/backups/schedule");
}

test.skipIf(!python)(
  "automatic backup schedules match TypeScript and each backend continues the other's schedule state",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-schedule-"));
    const children: ChildProcess[] = [];
    const tsRoot = join(work, "ts");
    const pyRoot = join(work, "python");
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const started = await Promise.all([
        startTsBackend(tsRoot, children),
        startPythonBackend(pyRoot, tokenFile, children),
      ]);
      const [ts, py] = started.map((origin) => recorder(origin, apiToken));
      await scheduleScenario(ts.call, () =>
        automaticBackupSettled(started[0]!, apiToken),
      );
      await scheduleScenario(py.call, () =>
        automaticBackupSettled(started[1]!, apiToken),
      );
      expect(
        new Set(ts.log.map((entry) => (entry as { status: number }).status)),
      ).toEqual(new Set([200, 201, 404, 409, 422]));
      expect(py.log).toEqual(ts.log);
      await Promise.all(children.splice(0).map(stopChild));

      // Each backend reads the other's settings and ledger: the week stays satisfied.
      const swapped = await Promise.all([
        startTsBackend(pyRoot, children),
        startPythonBackend(tsRoot, tokenFile, children),
      ]);
      const [tsOnPython, pyOnTs] = swapped.map((origin) =>
        recorder(origin, apiToken),
      );
      for (const { call } of [tsOnPython, pyOnTs]) {
        await call("GET", "/backups/schedule");
        await call("PUT", "/backups/schedule", {
          expected_revision: 3,
          policy: { frequency: "daily", retention: 1 },
        });
        await call("GET", "/backups");
      }
      expect(pyOnTs.log).toEqual(tsOnPython.log);
      await Promise.all(children.splice(0).map(stopChild));
      const settings = (root: string) =>
        readFile(join(root, "config", "settings.json"), "utf8");
      expect(await settings(tsRoot)).toBe(await settings(pyRoot));
      const ledger = async (root: string) =>
        (
          await readFile(
            join(root, "config", ".automatic-backups.json"),
            "utf8",
          )
        )
          .replace(/backup-[^"]+\.zip/g, "<filename>")
          .replace(/[0-9a-f-]{36}/g, "<id>")
          .replace(/\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z/g, "<time>");
      expect(await ledger(tsRoot)).toBe(await ledger(pyRoot));
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

const tsInterruptedRestore = `
import { randomUUID } from "node:crypto";
import { mkdtemp, rename } from "node:fs/promises";
import { join } from "node:path";
import { loadConfig } from "./src/config.ts";
import { initializeStorage } from "./src/storage.ts";
import { openDatabase } from "./src/db/connection.ts";
import { createServices } from "./src/services.ts";
import { createBackup } from "./src/backups/service.ts";
import { verifyBackup } from "./src/backups/archive.ts";
import {
  commitRestore, publishRestore, restoreContainers, stageRestore,
} from "./src/backups/restore-storage.ts";
const config = loadConfig({ INVENTORY_DATA_DIR: process.env.INVENTORY_DATA_DIR });
await initializeStorage(config);
const connection = openDatabase(config.databasePath);
const services = createServices(connection.db);
services.inventories.create({ name: "Backed up" });
const backup = await createBackup(config, connection);
services.inventories.create({ name: "Current" });
const safety = await createBackup(config, connection, "pre-restore");
const workspace = await mkdtemp(join(config.tempDirectory, "restore-check-"));
const manifest = await verifyBackup(join(config.backupsDirectory, backup.filename), workspace, true);
const id = randomUUID();
const journal = await stageRestore(config, workspace, manifest, {
  id, backup_id: manifest.id, safety_backup: safety.filename, completed_at: new Date().toISOString(),
});
connection.close();
if (process.env.POINT === "committed") {
  await publishRestore(journal);
  await commitRestore(config, journal);
} else {
  const [database] = restoreContainers(journal);
  await rename(config.databasePath, join(database, "previous"));
  await rename(join(database, "incoming"), config.databasePath);
}
console.log(JSON.stringify({ id }));
`;

const pythonInterruptedRestore = `
import json, os, sys, uuid
from contextlib import closing
from pathlib import Path
from inventory_domain.identity import new_id, timestamp
from inventory_local.backups import create_backup, verify_backup
from inventory_local.database import connect, load_migrations, prepare_database
from inventory_local.exchange import private_workspace
from inventory_local.paths import LocalPaths
from inventory_local.restores import commit_restore, publish_restore, restore_containers, stage_restore
root, point = Path(sys.argv[1]), sys.argv[2]
paths = LocalPaths.for_root(root)
paths.config_directory.mkdir(parents=True)
paths.create_directories()
prepare_database(paths.database, load_migrations(Path("..") / "drizzle"))
def add(name):
    with closing(connect(paths.database)) as db:
        db.execute("INSERT INTO inventories (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                   (new_id(), name, timestamp(), timestamp()))
add("Backed up")
backup = create_backup(paths)
add("Current")
safety = create_backup(paths, "pre-restore")
workspace = private_workspace(paths.temp, "restore-check")
manifest = verify_backup(paths.backups / backup["filename"], workspace, True)
restore_id = str(uuid.uuid4())
journal = stage_restore(paths, workspace, manifest, {
    "id": restore_id, "backup_id": manifest["id"], "safety_backup": safety["filename"],
    "completed_at": timestamp(),
})
if point == "committed":
    publish_restore(journal)
    commit_restore(paths, journal)
else:
    database, _ = restore_containers(journal)
    os.rename(paths.database, database / "previous")
    os.rename(database / "incoming", paths.database)
print(json.dumps({"id": restore_id}))
`;

test.skipIf(!python)(
  "each backend recovers a restore the other one interrupted",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-recovery-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      for (const point of ["database-published", "committed"])
        for (const writer of ["ts", "python"] as const) {
          const root = join(work, `${writer}-${point}`);
          const { stdout } =
            writer === "ts"
              ? await run(
                  process.execPath,
                  [
                    "--import",
                    "tsx",
                    "--input-type=module",
                    "-e",
                    tsInterruptedRestore,
                  ],
                  {
                    cwd: backend,
                    env: {
                      ...process.env,
                      INVENTORY_DATA_DIR: root,
                      POINT: point,
                    },
                  },
                )
              : await run(
                  python!,
                  ["-c", pythonInterruptedRestore, root, point],
                  { cwd: pythonDirectory },
                );
          const { id } = JSON.parse(stdout) as { id: string };
          const origin =
            writer === "ts"
              ? await startPythonBackend(root, tokenFile, children)
              : await startTsBackend(root, children);
          const committed = point === "committed";
          const names = (
            (await (
              await networkFetch(`${origin}/api/inventories`)
            ).json()) as { name: string }[]
          ).map((entry) => entry.name);
          expect([writer, point, names.sort()]).toEqual([
            writer,
            point,
            committed ? ["Backed up"] : ["Backed up", "Current"],
          ]);
          const status = await networkFetch(
            `${origin}/api/backup-restores/${id}`,
          );
          expect([writer, point, status.status]).toEqual([
            writer,
            point,
            committed ? 200 : 404,
          ]);
          if (committed)
            expect(
              ((await status.json()) as { receipt: { id: string } }).receipt.id,
            ).toBe(id);
          else await status.arrayBuffer();
          await expect(
            readFile(join(root, "config", ".restore-journal.json")),
          ).rejects.toMatchObject({ code: "ENOENT" });
          await stopChild(children.pop()!);
        }
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  60_000,
);

/** Exercise preference writes, storage plans and a live move with its way back. */
async function settingsScenario(call: Call, root: string) {
  await call("GET", "/application-settings");
  for (const body of [
    {},
    { expected_revision: 0, preferences: {} },
    { expected_revision: 0, preferences: { accent: "brand", extra: 1 } },
    { expected_revision: "0", preferences: { theme: "dark" } },
    { expected_revision: 4, preferences: { theme: "dark" } },
    { expected_revision: 0, preferences: { theme: "dark", accent: "blue" } },
    { expected_revision: 1, preferences: { language: "de" } },
  ])
    await call("PATCH", "/application-settings", body);
  await call("GET", "/storage-locations");
  const moved = `${root}-moved`;
  const occupied = `${root}-occupied`;
  await mkdir(occupied);
  await writeFile(join(occupied, "keep.txt"), "Keep");
  const target = {
    expected_revision: 2,
    dataDirectory: `${moved}/data`,
    backupsDirectory: `${moved}/backups`,
  };
  for (const change of [
    { dataDirectory: "relative", backupsDirectory: "" },
    { dataDirectory: root },
    { backupsDirectory: occupied },
    { backupsDirectory: `${moved}/data/backups` },
    { expected_revision: 9 },
    { extra: true },
  ])
    await call("PUT", "/storage-locations", { ...target, ...change });
  await call("DELETE", "/storage-locations", { expected_revision: 9 });
  await call("DELETE", "/storage-locations", {});
  await call("DELETE", "/storage-locations", { expected_revision: 2 });
  await call("PUT", "/storage-locations", { ...target, expected_revision: 3 });
  await call("PUT", "/storage-locations", { ...target, expected_revision: 3 });
  await call("POST", "/inventories", { name: "Moved" });
  await call("GET", "/inventories");
  await call("POST", "/backups");
  await call("GET", "/backups");
  // Planning, activation and the source cleanup each advanced the revision.
  await call("PUT", "/storage-locations", {
    expected_revision: 6,
    dataDirectory: `${root}/data`,
    backupsDirectory: `${root}/backups`,
  });
  await call("GET", "/inventories");
  await call("GET", "/application-settings");
}

test.skipIf(!python)(
  "settings and live storage moves match TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-settings-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const roots = [join(work, "ts"), join(work, "python")] as const;
      const origins = await Promise.all([
        startTsBackend(roots[0], children),
        startPythonBackend(roots[1], tokenFile, children),
      ]);
      const [ts, py] = origins.map((origin) => recorder(origin, apiToken));
      await settingsScenario(ts.call, roots[0]);
      await settingsScenario(py.call, roots[1]);
      const paths = (log: unknown[], root: string) =>
        JSON.parse(JSON.stringify(log).replaceAll(root, "<root>")) as unknown[];
      expect(
        new Set(ts.log.map((entry) => (entry as { status: number }).status)),
      ).toEqual(new Set([200, 201, 409, 422]));
      expect(paths(py.log, roots[1])).toEqual(paths(ts.log, roots[0]));
      await Promise.all(children.splice(0).map(stopChild));
      const settings = async (root: string) =>
        (
          await readFile(join(root, "config", "settings.json"), "utf8")
        ).replaceAll(root, "<root>");
      expect(await settings(roots[1])).toBe(await settings(roots[0]));
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

const tsInterruptedMove = `
import { cp, readFile, rename, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { loadConfig } from "./src/config.ts";
import { openDatabase } from "./src/db/connection.ts";
import { createServices } from "./src/services.ts";
import { initializeStorage } from "./src/storage.ts";
import { createStorageLocationService } from "./src/storage-relocation.ts";
const config = loadConfig({ INVENTORY_DATA_DIR: process.env.INVENTORY_DATA_DIR });
await initializeStorage(config);
const connection = openDatabase(config.databasePath);
createServices(connection.db).inventories.create({ name: "Moved" });
connection.close();
await createStorageLocationService(config).schedule({
  expected_revision: 0,
  dataDirectory: join(process.env.TARGET, "data"),
  backupsDirectory: join(process.env.TARGET, "backups"),
});
// The state of a move interrupted after publishing the data copy and retiring its source.
const move = JSON.parse(await readFile(config.settingsPath, "utf8")).storage.relocation;
await cp(move.source.dataDirectory, move.target.dataDirectory, { recursive: true });
for (const path of [move.source.dataDirectory, move.target.dataDirectory])
  await writeFile(join(path, ".inventory-manager-move.json"), JSON.stringify({ id: move.id }));
await rename(move.source.dataDirectory, move.source.dataDirectory + ".inventory-old-" + move.id);
`;

const pythonInterruptedMove = `
import sys
from contextlib import closing
from pathlib import Path
from inventory_domain.identity import new_id, timestamp
from inventory_local.database import connect, load_migrations, prepare_database
from inventory_local.paths import LocalPaths
from inventory_local.relocation import StorageLocations, complete_storage_relocation
from inventory_local.settings import Settings
from inventory_local.storage import prepare_storage
root, target = Path(sys.argv[1]), Path(sys.argv[2])
base = LocalPaths.for_root(root)
paths = prepare_storage(base)
prepare_database(paths.database, load_migrations(Path("..") / "drizzle"))
with closing(connect(paths.database)) as db:
    db.execute("INSERT INTO inventories (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
               (new_id(), "Moved", timestamp(), timestamp()))
StorageLocations(paths, Settings(paths.settings)).schedule({
    "expected_revision": 0, "dataDirectory": str(target / "data"), "backupsDirectory": str(target / "backups"),
})
class Crash(BaseException):
    pass
def crash(step):
    if step == "retired:dataDirectory":
        raise Crash(step)
try:
    complete_storage_relocation(base, fault=crash)
except Crash:
    pass
`;

test.skipIf(!python)(
  "each backend completes a storage move the other one interrupted",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-move-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      for (const writer of ["ts", "python"] as const) {
        const root = join(work, writer);
        const target = join(work, `${writer}-target`);
        if (writer === "ts")
          await run(
            process.execPath,
            ["--import", "tsx", "--input-type=module", "-e", tsInterruptedMove],
            {
              cwd: backend,
              env: { ...process.env, INVENTORY_DATA_DIR: root, TARGET: target },
            },
          );
        else
          await run(python!, ["-c", pythonInterruptedMove, root, target], {
            cwd: pythonDirectory,
          });
        const origin =
          writer === "ts"
            ? await startPythonBackend(root, tokenFile, children)
            : await startTsBackend(root, children);
        const state = (await (
          await networkFetch(`${origin}/api/storage-locations`)
        ).json()) as {
          paths: { dataDirectory: string; backupsDirectory: string };
          pending: unknown;
          cleanupPending: boolean;
          moveFailed: boolean;
        };
        expect([writer, state]).toMatchObject([
          writer,
          {
            paths: {
              dataDirectory: join(target, "data"),
              backupsDirectory: join(target, "backups"),
            },
            pending: null,
            cleanupPending: false,
            moveFailed: false,
          },
        ]);
        const names = (
          (await (await networkFetch(`${origin}/api/inventories`)).json()) as {
            name: string;
          }[]
        ).map((entry) => entry.name);
        expect([writer, names]).toEqual([writer, ["Moved"]]);
        const settings = JSON.parse(
          await readFile(join(root, "config", "settings.json"), "utf8"),
        ) as { storage: Record<string, unknown> };
        expect(settings.storage).toEqual({
          dataDirectory: join(target, "data"),
          backupsDirectory: join(target, "backups"),
          moveFailed: false,
        });
        await expect(
          readFile(join(root, "data", "inventory.db")),
        ).rejects.toMatchObject({ code: "ENOENT" });
        await stopChild(children.pop()!);
      }
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  60_000,
);

test.skipIf(!python)(
  "application logs, update routing and orderly shutdown match TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-logs-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const roots = [join(work, "ts"), join(work, "python")] as const;
      const origins = await Promise.all([
        startTsBackend(roots[0], children),
        startPythonBackend(roots[1], tokenFile, children),
      ]);
      const [ts, py] = origins.map((origin) => recorder(origin, apiToken));
      // The check itself queries GitHub; only its routing is compared here.
      for (const { call } of [ts, py]) {
        await call("GET", "/application-update/latest");
        await call("POST", "/application-update");
        await call("POST", "/backups");
      }
      expect(py.log).toEqual(ts.log);
      await Promise.all(children.splice(0).map(stopChild));
      const lines = async (root: string) =>
        (await readFile(join(root, "logs", "inventory-manager.log"), "utf8"))
          .replace(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z /gm, "<time> ")
          .split("\n");
      const expected = await lines(roots[0]);
      expect(expected).toEqual([
        "<time> INFO inventory_manager Application started",
        "<time> INFO inventory_manager Manual application backup completed",
        "<time> INFO inventory_manager Application stopped",
        "",
      ]);
      expect(await lines(roots[1])).toEqual(expected);
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  30_000,
);

const prefixDatabase = `
import sys
from contextlib import closing
from pathlib import Path
from inventory_local.database import apply_migrations, connect, load_migrations
path, count = Path(sys.argv[1]), int(sys.argv[2])
path.parent.mkdir(parents=True)
with closing(connect(path)) as db:
    apply_migrations(db, load_migrations(Path("../drizzle"))[:count])
    db.execute(
        "INSERT INTO inventories (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        ("legacy-inventory", "Legacy", "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"),
    )
`;

/** Read the schema, migration ledger and every table row of a closed database. */
function databaseContents(root: string) {
  const database = new DatabaseSync(join(root, "data", "inventory.db"), {
    readOnly: true,
  });
  try {
    const schema = database
      .prepare(
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name",
      )
      .all() as { type: string; name: string }[];
    return {
      schema,
      rows: schema
        .filter((entry) => entry.type === "table")
        .map((entry) => [
          entry.name,
          database
            .prepare(`SELECT * FROM "${entry.name}" ORDER BY rowid`)
            .all(),
        ]),
    };
  } finally {
    database.close();
  }
}

test.skipIf(!python)(
  "fresh installs and older migration prefixes start like TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-prefixes-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const migrations = JSON.parse(
        await readFile(join(backend, "drizzle/meta/_journal.json"), "utf8"),
      ) as { entries: unknown[] };
      // Zero applied migrations is a fresh install; the complete history is the 1.1.0 corpus.
      for (let count = 0; count < migrations.entries.length; count++) {
        const roots = [
          join(work, `ts-${count}`),
          join(work, `python-${count}`),
        ] as const;
        if (count > 0) {
          const source = join(work, `prefix-${count}`, "inventory.db");
          await run(python!, ["-c", prefixDatabase, source, String(count)], {
            cwd: pythonDirectory,
          });
          for (const root of roots) {
            await mkdir(join(root, "data"), { recursive: true });
            await cp(source, join(root, "data", "inventory.db"));
          }
        }
        const origins = await Promise.all([
          startTsBackend(roots[0], children),
          startPythonBackend(roots[1], tokenFile, children),
        ]);
        const answers = await Promise.all(
          origins.map(async (origin) =>
            (await networkFetch(`${origin}/api/inventories`)).text(),
          ),
        );
        expect([count, answers[1]]).toEqual([count, answers[0]]);
        await Promise.all(children.splice(0).map(stopChild));
        expect([count, databaseContents(roots[1])]).toEqual([
          count,
          databaseContents(roots[0]),
        ]);
        const settings = async (root: string) =>
          (
            await readFile(join(root, "config", "settings.json"), "utf8")
          ).replaceAll(root, "<root>");
        expect(await settings(roots[1])).toBe(await settings(roots[0]));
      }
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  120_000,
);

/** Request a path like a browser or client and keep the observable response contract. */
async function surface(
  origin: string,
  method: string,
  path: string,
  headers: Record<string, string> = {},
) {
  const response = await networkFetch(origin + path, { method, headers });
  const bytes = Buffer.from(await response.arrayBuffer());
  const type = response.headers.get("content-type") ?? "";
  return {
    request: `${method} ${path} ${JSON.stringify(headers)}`,
    status: response.status,
    // Express and Starlette spell the charset differently.
    type: type.toLowerCase(),
    headers: Object.fromEntries(
      [
        "cache-control",
        "access-control-allow-origin",
        "access-control-allow-methods",
        "access-control-allow-headers",
        "access-control-expose-headers",
        "vary",
        "content-length",
      ].map((name) => [name, response.headers.get(name)]),
    ),
    body: type.startsWith("application/json")
      ? bytes.toString("utf8")
      : createHash("sha256").update(bytes).digest("hex"),
  };
}

test.skipIf(!python)(
  "frontend serving, API modes, documentation and development CORS match TypeScript",
  async () => {
    const work = await mkdtemp(join(tmpdir(), "inventory-local-serving-"));
    const children: ChildProcess[] = [];
    try {
      const apiToken = randomBytes(32).toString("base64url");
      const tokenFile = join(work, "token");
      await writeFile(tokenFile, apiToken, { mode: 0o600 });
      const ui = join(work, "ui");
      await mkdir(join(ui, "assets"), { recursive: true });
      await writeFile(
        join(ui, "index.html"),
        "<!doctype html><title>UI</title>",
      );
      await writeFile(join(ui, "assets", "app.js"), "console.log(1);");
      await writeFile(join(ui, "logo.png"), "png");
      await writeFile(join(ui, ".secret"), "hidden");
      const html = { Accept: "text/html" };
      const dev = { Origin: "http://localhost:5173" };
      // Express has no write protection; rejected writes are checked by the Python tests.
      const token = { Authorization: `Bearer ${apiToken}` };
      const common: [string, string, Record<string, string>?][] = [
        ["GET", "/api/health", dev],
        ["GET", "/api/health", { Origin: "http://localhost:5174" }],
        ["HEAD", "/api/health"],
        ["GET", "/api/openapi.json"],
        ["GET", "/api/docs"],
        ["GET", "/api/redoc"],
        ["GET", "/api/docs-assets/swagger-init.js"],
        ["GET", "/api/docs-assets/redoc/redoc.standalone.js"],
        ["GET", "/api/docs-assets/missing.js"],
        ["GET", "/api/docs-assets/"],
        ["GET", "/api/unknown", html],
        ["GET", "/api/inventories/"],
        ["POST", "/api/inventories", { ...dev, "X-Inventory-Local": "1" }],
        [
          "OPTIONS",
          "/api/inventories",
          {
            ...dev,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-inventory-local",
          },
        ],
        ["OPTIONS", "/settings", { Origin: "http://127.0.0.1:5173" }],
      ];
      const served: typeof common = [
        ...common,
        ["GET", "/", html],
        ["HEAD", "/", html],
        ["GET", "/", { Accept: "application/json" }],
        ["GET", "/", { Accept: "text/html;q=0, */*" }],
        ["GET", "/settings", html],
        ["GET", "/settings//", html],
        ["GET", "/inventories/x/items", html],
        ["GET", "/inventories/x/fields/", html],
        ["GET", "/inventories/x", html],
        ["GET", "/inventories", html],
        ["POST", "/", { ...html, ...token }],
        ["GET", "/assets/app.js"],
        ["HEAD", "/assets/app.js"],
        ["GET", "/logo.png"],
        ["GET", "/.secret"],
        ["GET", "/assets/"],
        ["GET", "/assets/app.js/"],
        ["GET", "/health"],
        ["GET", "/health/"],
        ["POST", "/health", token],
        ["GET", "/docs"],
        ["GET", "/redoc/"],
        ["GET", "/openapi.json"],
        ["GET", "/docs-assets/swagger-init.js"],
      ];
      const unprefixed: typeof common = [
        ...common,
        ["GET", "/"],
        ["GET", "/inventories"],
        ["GET", "/inventories/"],
        ["GET", "/health"],
        ["GET", "/docs"],
        ["GET", "/openapi.json"],
        ["GET", "/backups"],
        ["GET", "/settings", html],
      ];
      const devOrigins = [
        "--dev-origin",
        "http://localhost:5173",
        "--dev-origin",
        "http://127.0.0.1:5173",
      ];
      for (const [mode, requests, frontend] of [
        ["served", served, ui],
        ["unprefixed", unprefixed, undefined],
      ] as const) {
        const origins = await Promise.all([
          startTsBackend(join(work, `ts-${mode}`), children, frontend),
          startPythonBackend(
            join(work, `python-${mode}`),
            tokenFile,
            children,
            [...devOrigins, ...(frontend ? ["--frontend-dir", frontend] : [])],
          ),
        ]);
        const [ts, py] = await Promise.all(
          origins.map(async (origin) => {
            const results = [];
            for (const [method, path, headers] of requests)
              results.push(await surface(origin, method, path, headers));
            return results;
          }),
        );
        expect(py).toEqual(ts);
        await Promise.all(children.splice(0).map(stopChild));
      }
    } finally {
      await Promise.all(children.map(stopChild));
      await rm(work, { recursive: true, force: true });
    }
  },
  60_000,
);

// Runs last: the tests above record the requests each backend received.
test.skipIf(!python)(
  "the comparison exercises all 71 operations on both backends except the live update check",
  async () => {
    const specification = JSON.parse(
      await readFile(join(backend, "src/openapi.json"), "utf8"),
    ) as { paths: Record<string, Record<string, unknown>> };
    const methods = ["get", "head", "post", "put", "patch", "delete"];
    const operations = Object.entries(specification.paths).flatMap(
      ([path, item]) =>
        Object.keys(item)
          .filter((method) => methods.includes(method))
          .map((method) => {
            const pattern = path
              .replace(/[.*+?^$()|[\]\\]/g, "\\$&")
              .replace(/\{[^}]+\}/g, "[^/]+");
            return {
              operation: `${method.toUpperCase()} ${path}`,
              matches: new RegExp(`^${method.toUpperCase()} /api${pattern}/?$`),
            };
          }),
    );
    expect(operations).toHaveLength(71);
    const missing = (requests: Set<string>) =>
      operations
        .filter(
          ({ matches }) => ![...requests].some((key) => matches.test(key)),
        )
        .map(({ operation }) => operation);
    // The update check queries GitHub, so only its routing is compared here; the
    // Python unit tests check its results against the TypeScript service.
    const live = ["GET /application-update"];
    expect({
      ts: missing(exercised.ts),
      python: missing(exercised.python),
    }).toEqual({ ts: live, python: live });
  },
);
