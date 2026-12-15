import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";

type Entry = { id: string; name: string };
type Option = Entry & { position: number };
type Field = Option & { options: Option[] };
type Inventory = Entry & { configuration_revision: number };
type Attachment = { id: string; filename: string; item_id: string };
type Item = {
  id: string;
  revision: number;
  values: { field_id: string; value: unknown }[];
  attachments?: Attachment[];
};

/** Adjust the comparison for backends without the HTTP restore and archive routes. */
export interface CompatibilityOptions {
  /** Headers sent with every request, such as a bearer token. */
  headers?: Record<string, string>;
  /**
   * The runtime already holds the restored 1.1.0 backup, so the empty-runtime,
   * readiness, CORS and HTTP restore checks are skipped.
   */
  restored?: boolean;
  /** Check the HTTP export and import round trip (default true). */
  exchange?: boolean;
  /** Check the CORS answer for the development origin; the Python backend grants none (default true). */
  cors?: boolean;
}

/**
 * Verify the published 1.1.0 HTTP contracts using copied backup and archive bytes.
 * @param url A loopback API base URL on an isolated, empty runtime.
 * @param mode Use legacy expectations before K1 or current expectations after it.
 * @param options Skip the parts a backend under qualification does not serve over HTTP.
 * @throws AssertionError on a contract mismatch or when the runtime is not empty.
 */
export async function compareCompatibility(
  url: string,
  mode: "legacy" | "current" = "current",
  {
    headers = {},
    restored = false,
    exchange = true,
    cors = true,
  }: CompatibilityOptions = {},
) {
  const base = new URL(url);
  assert.equal(base.protocol, "http:");
  assert.ok(["127.0.0.1", "localhost", "[::1]"].includes(base.hostname));
  assert.ok(!base.username && !base.password && !base.search && !base.hash);
  const api = base.origin + base.pathname.replace(/\/$/, "");

  const checksums = await readFile(
    new URL("SHA256SUMS", import.meta.url),
    "utf8",
  );
  const fixture = async (name: string) => {
    const bytes = await readFile(new URL(name, import.meta.url));
    assert.ok(
      checksums
        .split("\n")
        .includes(
          `${createHash("sha256").update(bytes).digest("hex")}  ${name}`,
        ),
      `Fixture checksum mismatch: ${name}`,
    );
    return bytes;
  };
  const backup = await fixture("backup.zip");
  const archive = await fixture("inventory.zip");
  const original = await fixture("attachment.txt");

  const request = async (
    path: string,
    expected: number,
    init?: RequestInit,
  ) => {
    const response = await fetch(api + path, {
      redirect: "error",
      ...init,
      headers: { ...headers, ...init?.headers },
    });
    if (response.status !== expected)
      assert.fail(
        `${init?.method ?? "GET"} ${path}: expected ${expected}, got ${response.status}: ${await response.text()}`,
      );
    return response;
  };
  const json = async <T>(path: string, status = 200, init?: RequestInit) => {
    const response = await request(path, status, init);
    assert.match(
      response.headers.get("content-type") ?? "",
      /^application\/json\b/,
    );
    return (await response.json()) as T;
  };
  const write = (value: object, method = "POST"): RequestInit => ({
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(value),
  });
  const upload = (bytes: Uint8Array): RequestInit => ({
    method: "POST",
    headers: { "Content-Type": "application/zip" },
    body: Uint8Array.from(bytes),
  });
  const named = <T extends Entry>(entries: T[], name: string) => {
    const entry = entries.find((candidate) => candidate.name === name);
    assert.ok(entry, `Missing ${name}`);
    return entry;
  };

  if (!restored) await restoreBackup();

  /** Restore the backup over HTTP on an empty runtime, checking readiness and CORS. */
  async function restoreBackup() {
    assert.deepEqual(
      await json("/inventories"),
      [],
      "Use an empty test runtime",
    );
    const readiness = await request("/health", 200, {
      headers: { Origin: "http://localhost:5173" },
    });
    assert.deepEqual(await readiness.json(), { status: "ok" });
    if (cors)
      assert.equal(
        readiness.headers.get("access-control-allow-origin"),
        "http://localhost:5173",
      );
    const generation = readiness.headers.get("x-inventory-generation");
    assert.ok(generation);
    const head = await request("/health", 200, { method: "HEAD" });
    assert.equal(await head.text(), "");

    const restore = await json<{ id: string; status: string; counts: object }>(
      "/backup-restores",
      201,
      upload(backup),
    );
    assert.equal(restore.status, "ready");
    assert.deepEqual(restore.counts, {
      inventories: 1,
      items: 2,
      attachments: 1,
    });
    assert.deepEqual(await json("/inventories"), []);
    const confirmation = await request(
      `/backup-restores/${restore.id}/confirm`,
      200,
      {
        method: "POST",
        headers: { "X-Inventory-Generation": generation },
      },
    );
    await confirmation.json();
    const after = await request("/health", 200);
    assert.ok(after.headers.get("x-inventory-generation"));
    assert.notEqual(after.headers.get("x-inventory-generation"), generation);
    await after.json();
  }

  /**
   * Check saved cells and the attachment through public routes, resolving generated IDs by name.
   * @param inventory The restored or imported inventory identity.
   * @returns The fields and rows for ordering and identity assertions.
   */
  async function checkInventory(inventory: Inventory) {
    const path = `/inventories/${inventory.id}`;
    const fields = await json<Field[]>(`${path}/fields`);
    const label = named(fields, "Label");
    const condition = named(fields, "Condition");
    const files = named(fields, "Files");
    const count = named(fields, "Count");
    const [first, second, ...extra] = await json<Item[]>(`${path}/items`);
    assert.ok(first && second);
    assert.equal(extra.length, 0);
    const cells = (item: Item) =>
      new Map(item.values.map(({ field_id, value }) => [field_id, value]));
    const [attachment, ...additional] = first.attachments ?? [];
    assert.ok(attachment);
    assert.equal(additional.length, 0);
    assert.equal(attachment.filename, "Prüfung.txt");
    assert.equal(attachment.item_id, first.id);
    assert.deepEqual(
      cells(first),
      new Map<string, unknown>([
        [label.id, "Gerät A"],
        [condition.id, named(condition.options, "Ready").id],
        [files.id, [attachment.id]],
        [count.id, 0],
      ]),
    );
    assert.deepEqual(
      cells(second),
      new Map<string, unknown>([
        [label.id, "Gerät B"],
        [condition.id, named(condition.options, "Repair").id],
      ]),
    );
    const file = `${path}/fields/${files.id}/attachments/${attachment.id}/download`;
    for (const method of ["HEAD", "GET"]) {
      const response = await request(file, 200, { method });
      assert.match(
        response.headers.get("content-disposition") ?? "",
        /^attachment;.*Pr%C3%BCfung\.txt/i,
      );
      assert.equal(
        response.headers.get("content-length"),
        String(original.length),
      );
      assert.equal(response.headers.get("x-content-type-options"), "nosniff");
      assert.deepEqual(
        Buffer.from(await response.arrayBuffer()),
        method === "HEAD" ? Buffer.alloc(0) : original,
      );
    }
    return { fields, condition, first, path };
  }

  const inventories = await json<Inventory[]>("/inventories");
  assert.equal(inventories.length, 1);
  const inventory = named(inventories, "Synthetic equipment");
  const saved = await checkInventory(inventory);
  const positions = (entries: Option[]) =>
    Object.fromEntries(entries.map(({ name, position }) => [name, position]));
  assert.deepEqual(positions(saved.fields), {
    Label: 0,
    Condition: 2,
    Files: 3,
    Count: 3,
  });
  assert.deepEqual(positions(saved.condition.options), {
    Ready: 0,
    Repair: 2,
    Spare: 2,
  });
  const optionsPath = `${saved.path}/fields/${saved.condition.id}/options`;
  assert.deepEqual(await json(optionsPath), saved.condition.options);
  const configuration = await json<{ fields: Field[] }>(
    `${saved.path}/configuration`,
  );
  assert.deepEqual(configuration.fields, saved.fields);
  if (mode === "current") {
    const ordered = (entries: Option[]) =>
      entries.toSorted(
        (a, b) => a.position - b.position || (a.id < b.id ? -1 : 1),
      );
    assert.deepEqual(saved.fields, ordered(saved.fields));
    assert.deepEqual(saved.condition.options, ordered(saved.condition.options));
  }

  const error = await json<{ detail: { code: string } }>(
    `${saved.path}/items`,
    409,
    write(
      {
        expected_configuration_revision: inventory.configuration_revision + 1,
        items: [
          {
            item_id: saved.first.id,
            expected_revision: saved.first.revision,
            values: [],
          },
        ],
      },
      "PATCH",
    ),
  );
  assert.equal(error.detail.code, "inventory_configuration_conflict");
  const invalid = await json<{
    detail: { loc: string[]; type: string; msg: string }[];
  }>("/inventories", 422, write({}));
  assert.ok(
    invalid.detail.some(
      ({ loc, type, msg }) =>
        loc[0] === "body" && loc[1] === "name" && type && msg,
    ),
  );

  if (exchange) await roundTrip();

  /** Export the restored inventory and import it and the K0 archive again. */
  async function roundTrip() {
    const exported = await json<{ id: string }>(`${saved.path}/exports`, 201, {
      method: "POST",
    });
    const download = `${saved.path}/exports/${exported.id}/download`;
    await request(download, 405, { method: "HEAD" });
    const result = await request(download, 200);
    assert.equal(result.headers.get("content-type"), "application/zip");
    assert.match(
      result.headers.get("content-disposition") ?? "",
      /^attachment;/,
    );
    assert.equal(result.headers.get("cache-control"), "no-store");
    const zip = new Uint8Array(await result.arrayBuffer());
    assert.equal(result.headers.get("content-length"), String(zip.length));
    await json(download, 404);

    for (const [name, bytes] of [
      ["K0 archive", archive],
      ["Export round trip", zip],
    ] as const) {
      const preview = await json<{
        id: string;
        status: string;
        field_count: number;
        item_count: number;
        attachment_count: number;
      }>("/inventory-imports", 201, upload(bytes));
      assert.equal(preview.status, "ready");
      assert.deepEqual(
        [preview.field_count, preview.item_count, preview.attachment_count],
        [4, 2, 1],
      );
      const imported = await json<Inventory>(
        `/inventory-imports/${preview.id}/confirm`,
        200,
        write({ name }),
      );
      assert.equal(imported.name, name);
      assert.notEqual(imported.id, inventory.id);
      const importedState = await checkInventory(imported);
      assert.notEqual(importedState.first.id, saved.first.id);
    }
  }

  // The added entries make the gap visible to the old count-based append rule.
  await json(`${saved.path}/fields`, 201, write({ name: "Before field gap" }));
  await json(optionsPath, 201, write({ name: "Before option gap" }));
  const deleteField = await request(
    `${saved.path}/fields/${named(saved.fields, "Count").id}`,
    204,
    { method: "DELETE" },
  );
  assert.equal(await deleteField.text(), "");
  const deleteOption = await request(
    `${optionsPath}/${named(saved.condition.options, "Spare").id}`,
    204,
    { method: "DELETE" },
  );
  assert.equal(await deleteOption.text(), "");
  const appendedField = await json<Field>(
    `${saved.path}/fields`,
    201,
    write({ name: "After field gap" }),
  );
  const appendedOption = await json<Option>(
    optionsPath,
    201,
    write({ name: "After option gap" }),
  );
  assert.equal(appendedField.position, mode === "legacy" ? 4 : 5);
  assert.equal(appendedOption.position, mode === "legacy" ? 3 : 4);
}

if (import.meta.main) {
  const [url, mode = "current", ...extra] = process.argv.slice(2);
  assert.ok(
    url && extra.length === 0 && ["legacy", "current"].includes(mode),
    "Usage: node compare.ts <loopback-api-base-url> [legacy|current]",
  );
  await compareCompatibility(url, mode as "legacy" | "current");
  console.log(`Compatibility HTTP cases passed (${mode}).`);
}
