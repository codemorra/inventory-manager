import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:net";
import { resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

/**
 * Reserve a loopback port for the temporary Chromium debugging endpoint.
 * @returns {Promise<number>} An available port.
 */
async function availablePort() {
  const server = createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  await new Promise((resolve, reject) =>
    server.close((error) => (error ? reject(error) : resolve())),
  );
  return address.port;
}

/**
 * Send a command to the isolated renderer's debugging endpoint.
 * @param {WebSocket} socket Renderer connection.
 * @param {number} id Command identifier.
 * @param {string} method Debugging protocol method.
 * @param {object} params Command arguments.
 * @returns {Promise<object>} Debugging protocol response.
 */
async function command(socket, id, method, params = {}) {
  const response = new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      socket.removeEventListener("message", onMessage);
      reject(new Error(`Timed out waiting for ${method}.`));
    }, 10000);
    /** @param {MessageEvent} event Debugging protocol response. */
    function onMessage(event) {
      const message = JSON.parse(String(event.data));
      if (message.id !== id) return;
      clearTimeout(timer);
      socket.removeEventListener("message", onMessage);
      if (message.error) reject(new Error(JSON.stringify(message.error)));
      else resolve(message.result);
    }
    socket.addEventListener("message", onMessage);
  });
  socket.send(JSON.stringify({ id, method, params }));
  return response;
}

/**
 * Stop a failed test application and, on Windows, its child processes.
 * @param {import("node:child_process").ChildProcess} child Test process.
 * @param {() => boolean} hasExited Whether the process has already exited.
 * @returns {Promise<void>} Resolves after the process has exited.
 * @throws {Error} When the test process cannot be stopped.
 */
async function stopFailedApplication(child, hasExited) {
  const stopped = once(child, "exit", { signal: AbortSignal.timeout(10000) });
  void stopped.catch(() => {});
  if (process.platform === "win32") {
    assert.ok(child.pid);
    const killer = spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
      stdio: "inherit",
    });
    const [code] = await once(killer, "exit", {
      signal: AbortSignal.timeout(10000),
    });
    if (code !== 0 && !hasExited())
      throw new Error(`Failed to stop packaged application (${code}).`);
  } else {
    child.kill();
  }
  await stopped;
}

/**
 * Start one packaged application with isolated storage, then close it cleanly.
 * @param {string} executable Application artifact.
 * @param {string} directory Temporary application root.
 * @param {(origin: string, renderer: object) => Promise<void>} exercise Backend and renderer checks.
 * @param {string[]} args Optional application launch options.
 * @returns {Promise<void>} Resolves after a clean application shutdown.
 */
export async function runApplication(
  executable,
  directory,
  exercise,
  args = [],
) {
  const port = await availablePort();
  const startupDeadline = Date.now() + 180000;
  const environment = Object.fromEntries(
    Object.entries(process.env).filter(
      ([key]) =>
        !key.toUpperCase().startsWith("INVENTORY_") &&
        key.toUpperCase() !== "ELECTRON_RUN_AS_NODE",
    ),
  );
  environment.INVENTORY_DATA_DIR = directory;
  const child = spawn(
    resolve(process.env.INIT_CWD ?? process.cwd(), executable),
    ["--ozone-platform=headless", `--remote-debugging-port=${port}`, ...args],
    { env: environment, stdio: ["ignore", "pipe", "pipe"] },
  );
  let output = "";
  let exit;
  child.stdout.on("data", (chunk) => (output += chunk.toString()));
  child.stderr.on("data", (chunk) => (output += chunk.toString()));
  child.once("error", (error) => (exit = { error }));
  child.once("exit", (code, signal) => (exit = { code, signal }));
  let socket;
  try {
    let page;
    console.log(
      "Starting packaged application with isolated temporary storage.",
    );
    while (Date.now() < startupDeadline) {
      if (exit)
        throw new Error(
          `Packaged application exited ${JSON.stringify(exit)}: ${output}`,
        );
      try {
        const response = await fetch(`http://127.0.0.1:${port}/json/list`, {
          signal: AbortSignal.timeout(1000),
        });
        if (!response.ok)
          throw new Error(`Debug endpoint returned ${response.status}.`);
        page = (await response.json()).find(
          (entry) =>
            entry.type === "page" && entry.url.startsWith("http://127.0.0.1:"),
        );
        if (page) break;
      } catch (error) {
        if (
          error.cause?.code !== "ECONNREFUSED" &&
          error.name !== "TimeoutError"
        )
          throw error;
      }
      await delay(200);
    }
    if (!page) throw new Error(`Packaged application did not start: ${output}`);
    socket = new WebSocket(page.webSocketDebuggerUrl);
    await once(socket, "open", { signal: AbortSignal.timeout(10000) });
    let ready = false;
    let commandId = 0;
    while (Date.now() < startupDeadline) {
      const result = await command(socket, ++commandId, "Runtime.evaluate", {
        expression:
          "document.readyState === 'complete' && !!document.querySelector('button')",
        returnByValue: true,
      });
      if (result.result?.value === true) {
        ready = true;
        break;
      }
      if (exit)
        throw new Error(
          `Packaged application exited ${JSON.stringify(exit)}: ${output}`,
        );
      await delay(200);
    }
    if (!ready) throw new Error(`Packaged application did not load: ${output}`);
    const previewRequests = [];
    socket.addEventListener("message", (event) => {
      const message = JSON.parse(String(event.data));
      if (
        message.method === "Network.requestWillBeSent" &&
        /\/attachments\/[^/]+\/preview$/.test(message.params.request.url)
      )
        previewRequests.push(message.params.request.url);
    });
    await command(socket, ++commandId, "Network.enable");
    // Headless Ozone can expose a 1 × 1 display; use a real viewport for layout assertions.
    await command(socket, ++commandId, "Emulation.setDeviceMetricsOverride", {
      width: 1280,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await exercise(new URL(page.url).origin, {
      async evaluate(expression) {
        const result = await command(socket, ++commandId, "Runtime.evaluate", {
          expression,
          awaitPromise: true,
          returnByValue: true,
        });
        if (result.exceptionDetails)
          throw new Error(JSON.stringify(result.exceptionDetails));
        return result.result?.value;
      },
      navigate: (url) => command(socket, ++commandId, "Page.navigate", { url }),
      previewRequests: () => previewRequests.length,
      resize: (width, height) =>
        command(socket, ++commandId, "Emulation.setDeviceMetricsOverride", {
          width,
          height,
          deviceScaleFactor: 1,
          mobile: false,
        }),
    });
    socket.send(JSON.stringify({ id: ++commandId, method: "Page.close" }));
    for (let attempt = 0; attempt < 150 && !exit; attempt++) await delay(200);
    if (!exit || exit.code !== 0)
      throw new Error(
        `Packaged application did not shut down cleanly: ${output}`,
      );
  } finally {
    socket?.close();
    if (!exit) await stopFailedApplication(child, () => Boolean(exit));
  }
}
