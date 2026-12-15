import assert from "node:assert/strict";
import { test } from "node:test";
import { pythonLaunch } from "../src/python-backend.js";

const input = {
  runtimeDirectory: "/opt/app/resources/app-runtime",
  repositoryRoot: "/src/inventory-manager",
  environment: {},
};

test("a package starts its frozen backend, which serves the bundled frontend itself", () => {
  assert.deepEqual(
    pythonLaunch({ ...input, packaged: true, platform: "linux" }),
    {
      command: "/opt/app/resources/app-runtime/python/inventory-local",
      args: [],
    },
  );
  assert.match(
    pythonLaunch({ ...input, packaged: true, platform: "win32" }).command,
    /inventory-local\.exe$/,
  );
});

test("a development run starts the backend from source with the built frontend", () => {
  const launch = pythonLaunch({
    ...input,
    packaged: false,
    platform: "linux",
  });
  assert.equal(launch.command, "uv");
  assert.deepEqual(launch.args.slice(0, 7), [
    "run",
    "--directory",
    "/src/inventory-manager/backend/python",
    "--locked",
    "--extra",
    "local",
    "python",
  ]);
  assert.deepEqual(launch.args.slice(7), [
    "-m",
    "inventory_local",
    "--frontend-dir",
    "/src/inventory-manager/frontend/dist",
  ]);
  assert.equal(
    pythonLaunch({
      ...input,
      packaged: false,
      platform: "linux",
      environment: { INVENTORY_UV: "/opt/uv" },
    }).command,
    "/opt/uv",
  );
});
