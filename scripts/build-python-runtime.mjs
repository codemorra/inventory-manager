import {
  cp,
  mkdir,
  mkdtemp,
  readFile,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { npm, run } from "./build-tools.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const project = join(root, "backend/python");

/** Interpreter the frozen backend is built with; uv downloads exactly this managed build. */
export const pythonVersion = "3.14.10";

/**
 * Build the frontend and the desktop host, freeze the Local backend and stage everything the package ships.
 * The frozen backend serves the frontend itself, so the package needs no other server runtime.
 * @returns {Promise<string>} The runtime directory holding `python/` (the frozen backend) and `icons/`.
 * @throws {Error} When a build tool is missing, a build fails or the staged files cannot be written.
 */
export async function prepareRuntime() {
  const work = join(root, "build/.work");
  await mkdir(work, { recursive: true });
  const stage = await mkdtemp(join(work, "python-runtime-"));
  try {
    const frontend = join(stage, "frontend");
    const frozen = join(stage, "frozen");
    const version = join(stage, "app-version.json");
    await npm(
      ["--prefix", "frontend", "run", "build", "--", "--outDir", frontend],
      {
        ...process.env,
        VITE_API_BASE_URL: "/api",
      },
    );
    await npm(["--prefix", "desktop", "run", "build"]);
    // The frozen backend keeps the version it was built with, like the generated APP_VERSION.
    const { version: applicationVersion } = JSON.parse(
      await readFile(join(root, "package.json"), "utf8"),
    );
    await writeFile(version, JSON.stringify({ version: applicationVersion }));

    await run(
      process.env.INVENTORY_UV || "uv",
      [
        "run",
        "--project",
        project,
        "--locked",
        "--extra",
        "local",
        "--group",
        "package",
        "--managed-python",
        "--python",
        pythonVersion,
        "pyinstaller",
        "--noconfirm",
        "--onedir",
        "--name",
        "inventory-local",
        "--distpath",
        frozen,
        "--workpath",
        join(stage, "analysis"),
        "--specpath",
        stage,
        "--paths",
        project,
        "--add-data",
        `${join(root, "backend/drizzle")}:inventory_local/drizzle`,
        "--add-data",
        `${frontend}:inventory_local/frontend`,
        "--add-data",
        `${version}:inventory_local`,
        "--add-data",
        `${join(root, "backend/python/inventory_local/docs")}:inventory_local/docs`,
        // Alembic reads the Local revisions as files; its environment imports these modules at run time.
        "--add-data",
        `${join(root, "backend/python/inventory_local/migrations")}:inventory_local/migrations`,
        "--hidden-import",
        "alembic.context",
        "--hidden-import",
        "alembic.op",
        "--hidden-import",
        "uvicorn.loops.asyncio",
        "--hidden-import",
        "uvicorn.protocols.http.h11_impl",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "sqlalchemy.dialects.sqlite.pysqlite",
        // SQLAlchemy's hook lists optional drivers for other databases; Local uses the standard library only.
        "--exclude-module",
        "pysqlite2",
        "--exclude-module",
        "MySQLdb",
        "--exclude-module",
        "psycopg2",
        join(project, "freeze_local.py"),
      ],
      {
        ...process.env,
        UV_PROJECT_ENVIRONMENT: join(stage, "venv"),
        PYINSTALLER_CONFIG_DIR: join(stage, "pyinstaller-cache"),
      },
    );

    const runtime = join(work, "runtime");
    await rm(runtime, { recursive: true, force: true });
    await mkdir(join(runtime, "icons"), { recursive: true });
    await rename(join(frozen, "inventory-local"), join(runtime, "python"));
    await cp(
      join(root, "assets/icons/app-logo.png"),
      join(runtime, "icons/app-logo.png"),
    );
    return runtime;
  } finally {
    await rm(stage, { recursive: true, force: true });
  }
}
