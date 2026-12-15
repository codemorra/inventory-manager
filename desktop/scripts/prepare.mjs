import { fileURLToPath } from "node:url";
import { npm } from "../../scripts/build-tools.mjs";

/**
 * Build what a development run of the desktop application serves: the frontend (same-origin API) and the host.
 * @returns {Promise<void>} Resolves after both builds succeed.
 * @throws {Error} When a build fails.
 */
export async function prepareDevelopment() {
  await npm(["--prefix", "frontend", "run", "build"], {
    ...process.env,
    VITE_API_BASE_URL: "/api",
  });
  await npm(["--prefix", "desktop", "run", "build"]);
}

if (process.argv[1] === fileURLToPath(import.meta.url))
  await prepareDevelopment();
