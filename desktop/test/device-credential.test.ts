import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import {
  chmodSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { PassThrough } from "node:stream";
import { join } from "node:path";
import { test } from "node:test";
import {
  DeviceCredentialVault,
  protectedStorageAvailable,
  type SecretStorage,
} from "../src/device-credential.js";
import {
  connectCredentials,
  PythonControl,
  type CredentialRequest,
} from "../src/python-backend.js";

const SECRET = "S".repeat(43);
const DOCUMENT = {
  origin: "https://inventory.example.org",
  device_id: "0f8fad5b-d9cb-469f-a165-70867728950e",
  account_id: null,
  credential: `0f8fad5b-d9cb-469f-a165-70867728950e.${SECRET}`,
};

/** A stand-in for safeStorage that visibly transforms the text. */
function storage(backend = "kwallet6", available = true): SecretStorage {
  return {
    isEncryptionAvailable: () => available,
    getSelectedStorageBackend: () => backend,
    encryptString: (text) =>
      Buffer.from(`enc:${Buffer.from(text).toString("base64")}`),
    decryptString: (data) => {
      const text = data.toString();
      if (!text.startsWith("enc:")) throw new Error(`bad ciphertext ${text}`);
      return Buffer.from(text.slice(4), "base64").toString();
    },
  };
}

function folder(): string {
  const path = mkdtempSync(join(tmpdir(), "inventory-credential-"));
  test.after(() => rmSync(path, { recursive: true, force: true }));
  return path;
}

test("only an OS keychain counts as protected storage; the Linux fallback does not", () => {
  for (const backend of ["gnome_libsecret", "kwallet", "kwallet5", "kwallet6"])
    assert.equal(protectedStorageAvailable(storage(backend), "linux"), true);
  for (const backend of ["basic_text", "unknown"])
    assert.equal(protectedStorageAvailable(storage(backend), "linux"), false);
  const withoutBackend = storage();
  delete withoutBackend.getSelectedStorageBackend;
  assert.equal(protectedStorageAvailable(withoutBackend, "linux"), false);
  assert.equal(protectedStorageAvailable(storage("unknown"), "win32"), true);
  assert.equal(
    protectedStorageAvailable(storage("kwallet6", false), "linux"),
    false,
  );
  assert.equal(
    protectedStorageAvailable(storage("unknown", false), "win32"),
    false,
  );
});

test("with a keychain the credential is encrypted, owner-only and read back", () => {
  const config = folder();
  const vault = new DeviceCredentialVault(config, storage(), () => true);
  assert.equal(vault.read(), undefined);
  assert.equal(vault.write(DOCUMENT), true);
  const raw = readFileSync(vault.encryptedFile);
  assert.ok(!raw.toString().includes(SECRET));
  if (process.platform !== "win32")
    assert.equal(statSync(vault.encryptedFile).mode & 0o777, 0o600);
  assert.deepEqual(readdirSync(config), ["device-credential.bin"]);
  assert.deepEqual(vault.read(), { document: DOCUMENT, protected: true });
  vault.write({ ...DOCUMENT, account_id: "a" });
  assert.equal(vault.read()?.document.account_id, "a");
  vault.clear();
  assert.equal(vault.read(), undefined);
  assert.deepEqual(readdirSync(config), []);
});

test("without a keychain the credential is an owner-only plain file reported as unprotected", () => {
  const config = folder();
  const vault = new DeviceCredentialVault(
    config,
    storage("basic_text"),
    () => false,
  );
  assert.equal(vault.write(DOCUMENT), false);
  assert.deepEqual(readdirSync(config), ["device-credential.json"]);
  if (process.platform !== "win32") {
    assert.equal(statSync(vault.plainFile).mode & 0o777, 0o600);
    chmodSync(vault.plainFile, 0o644);
    assert.throws(
      () => vault.read(),
      (error: Error) =>
        error.message.includes("owner only") && !error.message.includes(SECRET),
    );
    chmodSync(vault.plainFile, 0o600);
  }
  assert.deepEqual(vault.read(), { document: DOCUMENT, protected: false });
  // A later keychain replaces the plain file with the encrypted one.
  const protectedVault = new DeviceCredentialVault(
    config,
    storage(),
    () => true,
  );
  assert.equal(protectedVault.write(DOCUMENT), true);
  assert.deepEqual(readdirSync(config), ["device-credential.bin"]);
});

test("an encrypted credential without keychain or with another key is reported without its content", () => {
  const config = folder();
  new DeviceCredentialVault(config, storage(), () => true).write(DOCUMENT);
  const other: SecretStorage = {
    ...storage(),
    decryptString: () => {
      throw new Error(`key changed ${SECRET}`);
    },
  };
  assert.throws(
    () => new DeviceCredentialVault(config, other, () => true).read(),
    (error: Error) =>
      error.message.includes("cannot be decrypted") &&
      !error.message.includes(SECRET),
  );
  assert.throws(
    () =>
      new DeviceCredentialVault(
        config,
        storage("basic_text"),
        () => false,
      ).read(),
    (error: Error) => error.message.includes("keychain is not available"),
  );
});

test("the handoff sends storage state and credential on the control pipe and keeps returned ones", () => {
  const config = folder();
  const vault = new DeviceCredentialVault(config, storage(), () => true);
  vault.write(DOCUMENT);
  const sent: object[] = [];
  const reports: unknown[] = [];
  const control = Object.assign(new EventEmitter(), {
    control: (message: object) => {
      sent.push(message);
    },
  });
  connectCredentials(control, vault, (error) => reports.push(error));
  assert.deepEqual(sent, [
    { type: "credential-storage", persistent: true, protected: true },
    { type: "device-credential", ...DOCUMENT },
  ]);
  const replacement = {
    ...DOCUMENT,
    credential: `${DOCUMENT.device_id}.${"T".repeat(43)}`,
  };
  control.emit("credential", {
    action: "store",
    document: replacement,
  } satisfies CredentialRequest);
  assert.deepEqual(vault.read()?.document, replacement);
  control.emit("credential", { action: "clear" } satisfies CredentialRequest);
  assert.equal(vault.read(), undefined);
  assert.equal(reports.length, 0);

  // Nothing stored yet: the keychain is not asked at start, only when a credential arrives.
  let asked = 0;
  const unpairedConfig = folder();
  const fallback = new DeviceCredentialVault(
    unpairedConfig,
    storage("basic_text"),
    () => {
      asked += 1;
      return false;
    },
  );
  const quiet: object[] = [];
  const unpaired = Object.assign(new EventEmitter(), {
    control: (message: object) => {
      quiet.push(message);
    },
  });
  connectCredentials(unpaired, fallback, (error) => reports.push(error));
  assert.deepEqual(quiet, [
    { type: "credential-storage", persistent: null, protected: null },
  ]);
  assert.equal(asked, 0);
  unpaired.emit("credential", {
    action: "store",
    document: DOCUMENT,
  } satisfies CredentialRequest);
  assert.deepEqual(quiet.at(-1), {
    type: "credential-storage",
    persistent: true,
    protected: false,
  });
  assert.deepEqual(readdirSync(unpairedConfig), ["device-credential.json"]);
  assert.equal(asked, 1);
  assert.equal(reports.length, 0);
});

test("an unreadable stored credential is reported and the backend starts without it", () => {
  const config = folder();
  new DeviceCredentialVault(config, storage(), () => true).write(DOCUMENT);
  const sent: object[] = [];
  const reports: unknown[] = [];
  connectCredentials(
    Object.assign(new EventEmitter(), {
      control: (message: object) => {
        sent.push(message);
      },
    }),
    new DeviceCredentialVault(config, storage("basic_text"), () => false),
    (error) => reports.push(error),
  );
  assert.deepEqual(sent, [
    { type: "credential-storage", persistent: null, protected: null },
  ]);
  assert.equal(reports.length, 1);
});

test("credential events from the backend reach only the credential listener", async () => {
  const stdout = new PassThrough();
  const stdin = new PassThrough();
  const child = Object.assign(new EventEmitter(), {
    stdout,
    stdin,
    stderr: new PassThrough(),
  });
  const control = new PythonControl(
    child as unknown as ConstructorParameters<typeof PythonControl>[0],
  );
  const messages: unknown[] = [];
  const credentials: unknown[] = [];
  control.on("message", (message) => messages.push(message));
  control.on("credential", (request) => credentials.push(request));
  stdout.write(
    `${JSON.stringify({ event: "device-credential-store", ...DOCUMENT })}\n`,
  );
  stdout.write(`${JSON.stringify({ event: "device-credential-clear" })}\n`);
  stdout.write(`${JSON.stringify({ event: "ready", port: 4000 })}\n`);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(credentials, [
    { action: "store", document: DOCUMENT },
    { action: "clear" },
  ]);
  assert.deepEqual(messages, [
    { type: "ready", port: 4000, message: undefined },
  ]);
  assert.ok(!JSON.stringify(messages).includes(SECRET));
  control.control({ type: "credential-storage", persistent: true });
  assert.equal(
    stdin.read().toString(),
    '{"type":"credential-storage","persistent":true}\n',
  );
});
