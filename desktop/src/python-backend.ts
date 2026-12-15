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

/** Launch the Local backend using inherited private process streams. */
export function startPythonBackend(
  launch: PythonLaunch,
  paths: DesktopPaths,
  environment: NodeJS.ProcessEnv,
  onUnexpectedExit: (error: Error) => void,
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
  return connectBackend(new PythonControl(child), onUnexpectedExit);
}
