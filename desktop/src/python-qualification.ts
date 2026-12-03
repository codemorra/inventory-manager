import { app, dialog } from "electron";
import { isAbsolute, join } from "node:path";
import { startDesktop } from "./application.js";
import { desktopMessages } from "./messages.js";

/** Start the separate qualification package with its own default data root. */
async function startQualification() {
  const option = process.argv.indexOf("--data-root");
  const requested = process.argv[option + 1];
  if (option !== -1 && (!requested || !isAbsolute(requested)))
    throw new Error("--data-root requires an absolute path to a data copy.");
  const qualificationRoot =
    option === -1
      ? join(app.getPath("appData"), "inventory-manager-python-qualification")
      : requested!;
  await startDesktop({ qualificationRoot });
}

void startQualification().catch(async (error: unknown) => {
  console.error("Qualification package startup failed:", error);
  await app.whenReady();
  const messages = desktopMessages(app.getLocale());
  dialog.showErrorBox(messages.startupTitle, messages.startupFailed);
  app.quit();
});
