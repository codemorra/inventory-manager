import { fileURLToPath } from "node:url";
import { Router, static as serveStatic } from "express";
import { APP_VERSION } from "../generated/app-version.js";
import specification from "../openapi.json" with { type: "json" };

const assets = fileURLToPath(new URL("../docs-assets/", import.meta.url));
const contentPolicy = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src 'self'",
  "worker-src 'self' blob:",
  "base-uri 'none'",
  "frame-ancestors 'none'",
].join("; ");

/**
 * Serve the versioned OpenAPI document and its offline browser interfaces.
 * @param apiBasePath The API mount point used by documentation and interactive requests.
 * @returns The documentation router.
 */
export function docsRoutes(apiBasePath = "") {
  const router = Router();
  const document = {
    ...specification,
    info: { ...specification.info, version: APP_VERSION },
    servers: [{ url: apiBasePath || "/" }],
  };
  const assetsPath = `${apiBasePath}/docs-assets`;

  router.get("/openapi.json", (_request, response) => response.json(document));
  router.use("/docs-assets", serveStatic(assets, { redirect: false }));

  // Keep the documentation and any interactive API requests on the application origin.
  router.get("/docs", (_request, response) =>
    response.set("Content-Security-Policy", contentPolicy).type("html")
      .send(`<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Inventory Manager API</title>
<link rel="stylesheet" href="${assetsPath}/swagger-ui/swagger-ui.css"></head>
<body><div id="swagger-ui"></div>
<script src="${assetsPath}/swagger-ui/swagger-ui-bundle.js"></script>
<script src="${assetsPath}/swagger-init.js"></script>
</body></html>`),
  );

  router.get("/redoc", (_request, response) =>
    response.set("Content-Security-Policy", contentPolicy).type("html")
      .send(`<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Inventory Manager API</title></head>
<body><redoc spec-url="${apiBasePath}/openapi.json"></redoc>
<script src="${assetsPath}/redoc/redoc.standalone.js"></script>
</body></html>`),
  );
  return router;
}
