import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { EventEmitter } from "node:events";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { connectBackend, type BackendProcess } from "./backend-controller.js";
import {
  isCredentialDocument,
  type DeviceCredentialDocument,
  type DeviceCredentialVault,
  type StoredCredential,
} from "./device-credential.js";
import type { DesktopPaths } from "./paths.js";

/** A credential change the backend asks the host to keep or remove. */
export type CredentialRequest =
  { action: "store"; document: DeviceCredentialDocument } | { action: "clear" };

export class PythonControl extends EventEmitter implements BackendProcess {
  constructor(private readonly child: ChildProcessWithoutNullStreams) {
    super();
    child.once("spawn", () => this.emit("spawn"));
    child.once("error", (error) => this.emit("error", error));
    child.once("close", (code) => this.emit("exit", code));
    child.stdin.on("error", (error) => this.emit("error", error));
    child.stderr.on("data", (chunk: Buffer) => process.stderr.write(chunk));
    createInterface({ input: child.stdout }).on("line", (line) => {
      try {
        const message = JSON.parse(line) as {
          event?: string;
          port?: number;
          message?: string;
        };
        // Credential events carry the secret: they go to the vault only, never into other messages or logs.
        if (message.event === "device-credential-store") {
          const document: Record<string, unknown> = { ...message };
          delete document.event;
          if (!isCredentialDocument(document))
            throw new Error("Invalid credential event.");
          this.emit("credential", { action: "store", document });
          return;
        }
        if (message.event === "device-credential-clear") {
          this.emit("credential", { action: "clear" });
          return;
        }
        this.emit("message", {
          type: message.event,
          port: message.port,
          message: message.message,
        });
      } catch {
        this.emit(
          "error",
          new Error("Invalid Python backend control message."),
        );
      }
    });
  }

  /**
   * Send one control line on the private stdin pipe; closing the pipe still means shutdown.
   * @param message A JSON-serializable control message.
   */
  control(message: object) {
    this.child.stdin.write(`${JSON.stringify(message)}\n`);
  }

  /** End the private lifetime stream and let the existing controller await exit. */
  send(_message: { type: "stop" }, callback: (error: Error | null) => void) {
    this.child.stdin.end(() => callback(null));
    return true;
  }
}

export interface PythonLaunch {
  command: string;
  args: string[];
}

/**
 * Choose how the Local backend is started.
 * @param input Whether the application is packaged, and where the packaged runtime or the repository is.
 * @returns The frozen backend of the package, or `uv run` on the source tree during development.
 */
export function pythonLaunch(input: {
  packaged: boolean;
  platform: NodeJS.Platform;
  runtimeDirectory: string;
  repositoryRoot: string;
  environment: NodeJS.ProcessEnv;
}): PythonLaunch {
  if (input.packaged)
    return {
      command: join(
        input.runtimeDirectory,
        "python",
        input.platform === "win32" ? "inventory-local.exe" : "inventory-local",
      ),
      args: [],
    };
  // The built frontend is served by the backend like in a package; npm run dev:desktop builds it first.
  return {
    command: input.environment.INVENTORY_UV || "uv",
    args: [
      "run",
      "--directory",
      join(input.repositoryRoot, "backend/python"),
      "--locked",
      "--extra",
      "local",
      "python",
      "-m",
      "inventory_local",
      "--frontend-dir",
      join(input.repositoryRoot, "frontend/dist"),
    ],
  };
}

/**
 * Hand the stored device credential to the backend and keep the ones it sends back.
 * Secrets travel only on the private stdin/stdout pipes, never in arguments, environment or logs.
 * @param control The backend's control channel.
 * @param vault The OS-protected credential storage.
 * @param report Records failures without the secret.
 */
export function connectCredentials(
  control: {
    control(message: object): void;
    on(
      event: "credential",
      listener: (request: CredentialRequest) => void,
    ): unknown;
  },
  vault: DeviceCredentialVault,
  report: (error: unknown) => void,
) {
  let stored: StoredCredential | undefined;
  try {
    stored = vault.read();
  } catch (error) {
    report(error);
  }
  // Without a stored credential persistence stays open (null) until one arrives.
  control.control({
    type: "credential-storage",
    persistent: stored ? true : null,
    protected: stored ? stored.protected : null,
  });
  if (stored)
    control.control({ type: "device-credential", ...stored.document });
  control.on("credential", (request: CredentialRequest) => {
    try {
      if (request.action === "clear") {
        vault.clear();
        return;
      }
      const encrypted = vault.write(request.document);
      control.control({
        type: "credential-storage",
        persistent: true,
        protected: encrypted,
      });
    } catch (error) {
      report(error);
      control.control({
        type: "credential-storage",
        persistent: false,
        protected: null,
      });
    }
  });
}

/** Launch the Local backend using inherited private process streams. */
export function startPythonBackend(
  launch: PythonLaunch,
  paths: DesktopPaths,
  environment: NodeJS.ProcessEnv,
  onUnexpectedExit: (error: Error) => void,
  credentials?: {
    vault: DeviceCredentialVault;
    report: (error: unknown) => void;
  },
) {
  const child = spawn(
    launch.command,
    [
      ...launch.args,
      "--data-root",
      paths.storageRoot,
      "--temp-dir",
      paths.tempDirectory,
      "--desktop-control",
    ],
    { env: environment, stdio: "pipe", windowsHide: true },
  );
  const control = new PythonControl(child);
  if (credentials)
    connectCredentials(control, credentials.vault, credentials.report);
  return connectBackend(control, onUnexpectedExit);
}
