import { spawn } from "node:child_process";
import { once } from "node:events";
import { delimiter, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));

/**
 * Run an npm command through the npm that started the calling script.
 * @param {string[]} args Arguments passed to npm.
 * @param {NodeJS.ProcessEnv} environment Build environment, for example the frontend API selection.
 * @returns {Promise<void>} Resolves after successful completion.
 * @throws {Error} When the script was not started through npm or the command fails.
 */
export async function npm(args, environment = process.env) {
  if (!process.env.npm_execpath)
    throw new Error("Run this script through npm.");
  const path =
    Object.keys(environment).find((key) => key.toLowerCase() === "path") ??
    "PATH";
  const child = spawn(process.execPath, [process.env.npm_execpath, ...args], {
    cwd: root,
    env: {
      ...environment,
      [path]: [dirname(process.execPath), environment[path] ?? ""].join(
        delimiter,
      ),
    },
    stdio: "inherit",
  });
  const [code, signal] = await once(child, "exit");
  if (code !== 0)
    throw new Error(`npm ${args.join(" ")} failed (${signal ?? code}).`);
}

/**
 * Run a build tool directly, so paths and environment values stay opaque.
 * @param {string} executable Tool to start.
 * @param {string[]} args Arguments passed to it.
 * @param {NodeJS.ProcessEnv} environment Environment of the tool.
 * @returns {Promise<void>} Resolves after successful completion.
 * @throws {Error} When the tool cannot be started or exits unsuccessfully.
 */
export async function run(executable, args, environment = process.env) {
  const child = spawn(executable, args, {
    cwd: root,
    env: environment,
    stdio: "inherit",
  });
  const [code] = await Promise.race([
    once(child, "exit"),
    once(child, "error").then((error) => {
      throw error[0];
    }),
  ]);
  if (code !== 0) throw new Error(`${executable} exited with code ${code}.`);
}
