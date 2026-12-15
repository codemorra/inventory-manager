import { spawn } from "node:child_process";
import { once } from "node:events";
import {
  access,
  cp,
  mkdir,
  mkdtemp,
  readFile,
  rm,
  writeFile,
} from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { npm } from "../desktop/scripts/prepare.mjs";
import { verifyPackageFiles } from "../desktop/scripts/package-content.mjs";
import { prepareDesktopApp, publishDesktopBuild } from "./build-desktop.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const project = join(root, "backend/python");
const name = "inventory-manager-python-qualification";
const productName = "Inventory Manager Python Qualification";
const windows = process.platform === "win32";

/** Run the build tool directly so paths and environment values stay opaque. */
async function run(executable, args, environment = process.env) {
  const child = spawn(executable, args, {
    cwd: root,
    env: environment,
    stdio: "inherit",
  });
  const [code] = await once(child, "exit");
  if (code !== 0) throw new Error(`${executable} exited with code ${code}.`);
}

/** Freeze Local and package the Electron qualification target for the native host. */
async function build() {
  if (!(windows || process.platform === "linux") || process.arch !== "x64")
    throw new Error(
      "The qualification packages require an AMD64 Windows or Linux host.",
    );
  if (Number(process.versions.node.split(".")[0]) < 24)
    throw new Error("Desktop builds require Node.js 24 or later.");
  const work = join(root, "build/.work");
  await mkdir(work, { recursive: true });
  const stage = await mkdtemp(join(work, "python-qualification-"));
  try {
    const frontend = join(stage, "frontend");
    const icons = join(stage, "icons");
    const frozen = join(stage, "frozen");
    const application = join(stage, "app");
    const output = join(stage, "package");
    const example = join(stage, "example");
    const version = join(stage, "app-version.json");
    const fixtures = join(root, "backend/test/fixtures/compatibility-1.1.0");
    for (const prefix of ["frontend", "desktop"])
      await npm(["--prefix", prefix, "ci"]);
    await npm(
      ["--prefix", "frontend", "run", "build", "--", "--outDir", frontend],
      {
        ...process.env,
        VITE_API_BASE_URL: "/api",
        VITE_PYTHON_LOCAL_QUALIFICATION: "true",
      },
    );
    await npm(["--prefix", "desktop", "run", "build"]);
    await prepareDesktopApp({
      appDirectory: application,
      name,
      productName,
      main: "dist/python-qualification.js",
    });
    await mkdir(icons);
    await cp(
      join(root, "assets/icons/app-logo.png"),
      join(icons, "app-logo.png"),
    );
    await mkdir(example);
    for (const file of [
      "backup.zip",
      "inventory.zip",
      "inventory.db",
      "attachment.txt",
      "SHA256SUMS",
    ]) {
      await cp(join(fixtures, file), join(example, file));
    }
    // The frozen backend keeps the version it was built with, like the generated APP_VERSION.
    const manifest = JSON.parse(
      await readFile(join(root, "package.json"), "utf8"),
    );
    await writeFile(version, JSON.stringify({ version: manifest.version }));

    await run(
      process.env.INVENTORY_QUALIFICATION_UV || "uv",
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
        "3.14.10",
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
        `${example}:inventory_local/example`,
        "--add-data",
        `${version}:inventory_local`,
        "--add-data",
        `${join(root, "backend/src/openapi.json")}:inventory_local/docs`,
        "--add-data",
        `${join(root, "backend/src/docs-assets")}:inventory_local/docs/docs-assets`,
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

    const bundledPython = join(frozen, "inventory-local");
    const config = join(stage, "electron-builder.json");
    const electronLock = JSON.parse(
      await readFile(join(root, "desktop/package-lock.json"), "utf8"),
    );
    await writeFile(
      config,
      JSON.stringify({
        appId: "io.github.codemorra.inventorymanager.pythonqualification",
        electronVersion: electronLock.packages["node_modules/electron"].version,
        productName,
        directories: { app: application, output },
        files: ["dist/**", "package.json", "LICENSE"],
        extraResources: [
          { from: bundledPython, to: "app-runtime/python" },
          { from: icons, to: "app-runtime/icons" },
        ],
        npmRebuild: false,
        linux: {
          executableName: name,
          icon: join(icons, "app-logo.png"),
          category: "Utility",
        },
        win: {
          icon: join(root, "assets/icons/app-logo.ico"),
          signAndEditExecutable: false,
        },
      }),
    );
    await npm([
      "--prefix",
      "desktop",
      "exec",
      "--",
      "electron-builder",
      "--config",
      config,
      "--publish",
      "never",
      windows ? "--win" : "--linux",
      "--x64",
      "--dir",
    ]);

    const packaged = join(output, windows ? "win-unpacked" : "linux-unpacked");
    const runtime = join(packaged, "resources", "app-runtime");
    await verifyPackageFiles(bundledPython, join(runtime, "python"));
    await verifyPackageFiles(icons, join(runtime, "icons"));
    await access(join(packaged, windows ? `${productName}.exe` : name));
    const destination = join(root, "dist", "python-qualification", name);
    await publishDesktopBuild(packaged, destination);
    console.log(`Python qualification package available in ${destination}`);
  } finally {
    await rm(stage, { recursive: true, force: true });
  }
}

await build();
