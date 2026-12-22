// Independent check of the sync contract vectors: every case that names canonical `bytes` and a
// `sha256` must reproduce both with ECMAScript JSON semantics, without the Python implementation;
// so must every replacement digest (spec section 11.7).
import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";

const directory = new URL("../contracts/sync/vectors/", import.meta.url);

/**
 * Encode a parsed JSON value canonically (RFC 8785; lone surrogates escaped like JSON.stringify).
 * @param {unknown} value A value produced by JSON.parse.
 * @returns {string} The canonical JSON text.
 * @throws {Error} For non-finite numbers, which JSON.stringify would silently write as null.
 */
function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value !== null && typeof value === "object") {
    // Array.prototype.sort without a comparator orders by UTF-16 code units, as RFC 8785 requires.
    const members = Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`);
    return `{${members.join(",")}}`;
  }
  if (typeof value === "number" && !Number.isFinite(value))
    throw new Error("Numbers must be finite.");
  return JSON.stringify(value);
}

/**
 * Collect every object in a vector file that carries expected canonical bytes.
 * @param {unknown} node Any part of a parsed vector file.
 * @param {object[]} found The accumulator.
 * @returns {object[]} The cases.
 */
function cases(node, found = []) {
  if (Array.isArray(node)) node.forEach((entry) => cases(entry, found));
  else if (node !== null && typeof node === "object") {
    if (typeof node.bytes === "string" && typeof node.sha256 === "string")
      found.push(node);
    else Object.values(node).forEach((entry) => cases(entry, found));
  }
  return found;
}

const failures = [];
let checked = 0;
for (const name of readdirSync(directory).filter((file) =>
  file.endsWith(".json"),
)) {
  const file = JSON.parse(readFileSync(new URL(name, directory), "utf8"));
  if (file.format !== "inventory-sync-vectors" || file.contract !== 1)
    failures.push(`${name}: not a contract 1 vector file`);
  for (const test of cases(file)) {
    const source =
      typeof test.input === "string" ? JSON.parse(test.input) : test.document;
    const bytes = canonical(source);
    const sha256 = createHash("sha256").update(bytes, "utf8").digest("hex");
    if (bytes !== test.bytes || sha256 !== test.sha256)
      failures.push(`${name}: ${test.name}: got ${bytes} (${sha256})`);
    checked++;
  }
}
const sha256 = (text) =>
  createHash("sha256").update(text, "utf8").digest("hex");
const protocol = JSON.parse(
  readFileSync(new URL("protocol.json", directory), "utf8"),
);
for (const test of protocol.replacement_digests ?? []) {
  // Object IDs are lowercase ASCII, so code unit order is the contract's ID order.
  const lines = [...test.documents]
    .sort((left, right) =>
      left.id < right.id ? -1 : left.id > right.id ? 1 : 0,
    )
    .map((document) => `${sha256(canonical(document))}\n`);
  const digest = sha256(lines.join(""));
  if (digest !== test.digest)
    failures.push(`protocol.json: ${test.name}: got digest ${digest}`);
  checked++;
}
if (checked === 0) failures.push("No canonical vectors found.");
if (failures.length) {
  console.error(failures.join("\n"));
  process.exit(1);
}
console.log(`Sync canonical vectors: ${checked} cases match.`);
