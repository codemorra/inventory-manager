import {
  existsSync,
  renameSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";

/** The part of Electron's `safeStorage` used here; injectable for tests. */
export interface SecretStorage {
  isEncryptionAvailable(): boolean;
  getSelectedStorageBackend?(): string;
  encryptString(plainText: string): Buffer;
  decryptString(encrypted: Buffer): string;
}

/** A device credential document as the Local backend sends and receives it. */
export interface DeviceCredentialDocument {
  origin: string;
  device_id: string;
  account_id: string | null;
  credential: string;
}

/** Linux backends that do not protect the secret: Chromium's hard-coded key, or none detected. */
const UNPROTECTED_LINUX_BACKENDS = new Set(["basic_text", "unknown"]);

/**
 * Decide whether the operating system can keep the device credential protected.
 * @param storage Electron's `safeStorage`, after the app is ready.
 * @param platform The running platform.
 * @returns Whether the keychain protects secrets; otherwise the credential is stored as an owner-only plain file.
 */
export function protectedStorageAvailable(
  storage: SecretStorage,
  platform: NodeJS.Platform,
): boolean {
  if (!storage.isEncryptionAvailable()) return false;
  if (platform !== "linux") return true;
  const backend = storage.getSelectedStorageBackend?.() ?? "unknown";
  return !UNPROTECTED_LINUX_BACKENDS.has(backend);
}

/** A credential read from disk and whether the operating system keychain protected it. */
export interface StoredCredential {
  document: DeviceCredentialDocument;
  protected: boolean;
}

/**
 * Keep the device credential below the Local root's `config/`: encrypted by the operating system
 * (`device-credential.bin`) when its keychain protects secrets, otherwise as an owner-only file
 * (`device-credential.json`, mode 0600) whose status is reported as unprotected. The keychain is
 * only consulted once a credential is stored or must be read, so a start without pairing never
 * prompts for it.
 */
export class DeviceCredentialVault {
  readonly encryptedFile: string;
  readonly plainFile: string;
  private keychain: boolean | undefined;

  /**
   * @param configDirectory The Local root's `config/` directory.
   * @param storage Electron's `safeStorage`.
   * @param available Decides once, when first needed, whether the keychain protects secrets
   *   (see {@link protectedStorageAvailable}).
   */
  constructor(
    configDirectory: string,
    private readonly storage: SecretStorage,
    private readonly available: () => boolean,
  ) {
    this.encryptedFile = join(configDirectory, "device-credential.bin");
    this.plainFile = join(configDirectory, "device-credential.json");
  }

  /** Whether the keychain protects secrets; asks it on first use. */
  get keychainAvailable(): boolean {
    this.keychain ??= this.available();
    return this.keychain;
  }

  /**
   * Read the stored credential.
   * @returns The credential and its protection, or undefined if none is stored.
   * @throws {Error} When a stored file cannot be decrypted, read safely or parsed; the message holds no secret.
   */
  read(): StoredCredential | undefined {
    if (existsSync(this.encryptedFile)) {
      if (!this.keychainAvailable)
        throw new Error(
          "The stored device credential is encrypted, but the system keychain is not available; unlock it or pair the device again.",
        );
      let document: unknown;
      try {
        document = JSON.parse(
          this.storage.decryptString(readFileSync(this.encryptedFile)),
        );
      } catch {
        throw new Error(
          "The stored device credential cannot be decrypted; pair the device again.",
        );
      }
      return { document: checked(document), protected: true };
    }
    if (!existsSync(this.plainFile)) return undefined;
    if (process.platform !== "win32") {
      const info = statSync(this.plainFile);
      if (
        !info.isFile() ||
        info.mode & 0o077 ||
        info.uid !== process.getuid?.()
      )
        throw new Error(
          "The stored device credential file must be readable by its owner only (chmod 600).",
        );
    }
    let document: unknown;
    try {
      document = JSON.parse(readFileSync(this.plainFile, "utf8"));
    } catch {
      throw new Error("The stored device credential is malformed.");
    }
    return { document: checked(document), protected: false };
  }

  /**
   * Replace the stored credential atomically with owner-only permissions; encrypted when the
   * keychain protects secrets, otherwise as a plain owner-only file. The other form is removed.
   * @param document The credential from the Local backend.
   * @returns Whether the keychain protects the stored credential.
   */
  write(document: DeviceCredentialDocument): boolean {
    const encrypted = this.keychainAvailable;
    const target = encrypted ? this.encryptedFile : this.plainFile;
    const content = encrypted
      ? this.storage.encryptString(JSON.stringify(document))
      : JSON.stringify(document);
    const temporary = `${target}.${process.pid}.tmp`;
    writeFileSync(temporary, content, { mode: 0o600, flag: "wx" });
    try {
      renameSync(temporary, target);
    } catch (error) {
      rmSync(temporary, { force: true });
      throw error;
    }
    rmSync(encrypted ? this.plainFile : this.encryptedFile, { force: true });
    return encrypted;
  }

  /** Remove the stored credential in either form. */
  clear() {
    rmSync(this.encryptedFile, { force: true });
    rmSync(this.plainFile, { force: true });
  }
}

function checked(document: unknown): DeviceCredentialDocument {
  if (!isCredentialDocument(document))
    throw new Error("The stored device credential is malformed.");
  return document;
}

/**
 * Check the shape of a credential document without looking at the secret's value.
 * @param value Parsed JSON.
 * @returns Whether origin, device ID and credential are strings and the account ID a string or null.
 */
export function isCredentialDocument(
  value: unknown,
): value is DeviceCredentialDocument {
  if (!value || typeof value !== "object") return false;
  const record = value as Record<string, unknown>;
  return (
    typeof record.origin === "string" &&
    typeof record.device_id === "string" &&
    typeof record.credential === "string" &&
    (record.account_id === null || typeof record.account_id === "string")
  );
}
