import { cp, rm } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const source = fileURLToPath(new URL("../src/docs-assets/", import.meta.url));
const destination = fileURLToPath(
  new URL("../dist/docs-assets/", import.meta.url),
);
await rm(destination, { recursive: true, force: true });
await cp(source, destination, { recursive: true });
