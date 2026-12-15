import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { EventEmitter } from "node:events";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { connectBackend, type BackendProcess } from "./backend-controller.js";
import type { DesktopPaths } from "./paths.js";

class PythonControl extends EventEmitter implements BackendProcess {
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

  /** End the private lifetime stream and let the existing controller await exit. */
  send(_message: { type: "stop" }, callback: (error: Error | null) => void) {
    this.child.stdin.end(() => callback(null));
    return true;
  }
}

/** Launch the frozen Local backend using inherited private process streams. */
export function startPythonBackend(
  runtimeDirectory: string,
  paths: DesktopPaths,
  environment: NodeJS.ProcessEnv,
  onUnexpectedExit: (error: Error) => void,
) {
  const executable = join(
    runtimeDirectory,
    "python",
    process.platform === "win32" ? "inventory-local.exe" : "inventory-local",
  );
  const child = spawn(
    executable,
    [
      "--data-root",
      paths.storageRoot,
      "--temp-dir",
      paths.tempDirectory,
      "--desktop-control",
    ],
    { env: environment, stdio: "pipe", windowsHide: true },
  );
  return connectBackend(new PythonControl(child), onUnexpectedExit);
}
