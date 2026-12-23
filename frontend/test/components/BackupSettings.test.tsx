import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { BackupSettings } from "../../src/components/BackupSettings";
import { SettingsPage } from "../../src/pages/SettingsPage";
import { ApiError } from "../../src/services/api";
import * as api from "../../src/services/backups";
import { deferred } from "../helpers/inventoryArchives";
import type { CreatedBackup, StoredBackup } from "../../src/types/backup";
import i18n from "../../src/i18n";
import { restorePreview } from "../helpers/backupRestores";
import * as automaticApi from "../../src/services/automaticBackups";
import { automaticSchedule } from "../helpers/automaticBackups";

vi.mock("../../src/services/automaticBackups", () => ({
  getBackupSchedule: vi.fn(),
  updateBackupSchedule: vi.fn(),
}));

vi.mock("../../src/services/backups", () => ({
  listBackups: vi.fn(),
  createBackup: vi.fn(),
  downloadBackup: vi.fn(),
  deleteBackup: vi.fn(),
  prepareBackupRestore: vi.fn(),
  confirmBackupRestore: vi.fn(),
  readBackupRestore: vi.fn(),
  discardBackupRestore: vi.fn(),
  reloadAfterRestore: vi.fn(),
}));
const created: CreatedBackup = {
  id: "backup-id",
  filename: "backup.zip",
  created_at: "2026-10-28T11:00:00.000Z",
  byte_size: 2048,
  kind: "manual",
};
const stored: StoredBackup = {
  filename: created.filename,
  byte_size: created.byte_size,
  metadata: {
    id: created.id,
    created_at: created.created_at,
    kind: created.kind,
  },
};
beforeEach(() => {
  vi.mocked(automaticApi.getBackupSchedule).mockResolvedValue(
    automaticSchedule,
  );
  vi.mocked(api.listBackups).mockResolvedValue([]);
  vi.mocked(api.createBackup).mockResolvedValue(created);
  vi.mocked(api.deleteBackup).mockResolvedValue(undefined);
  vi.mocked(api.prepareBackupRestore).mockResolvedValue(restorePreview);
  vi.mocked(api.discardBackupRestore).mockResolvedValue(undefined);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

test("loads backups only when their settings section is selected", async () => {
  render(<SettingsPage />, { wrapper: MemoryRouter });
  expect(api.listBackups).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("tab", { name: "Backups" }));
  expect(await screen.findByText("No backups yet.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Create backup" })).toBeEnabled();
});

test("shows metadata and unreadable entries and delegates downloads to the native downloader", async () => {
  vi.mocked(api.listBackups).mockResolvedValue([
    stored,
    { filename: "damaged.zip", byte_size: 10, metadata: null },
  ]);
  render(<BackupSettings onBusyChange={() => {}} />);
  expect(await screen.findByText("backup.zip")).toBeVisible();
  expect(screen.getByText("Manual")).toBeVisible();
  expect(screen.getByText("2 KiB")).toBeVisible();
  expect(
    screen.getByText("Backup information could not be read"),
  ).toBeVisible();
  await userEvent.click(
    screen.getByRole("button", { name: "Download backup.zip" }),
  );
  expect(api.downloadBackup).toHaveBeenCalledExactlyOnceWith("backup.zip");
});

test("keeps an accepted creation mounted and blocks section and appearance changes until it finishes", async () => {
  const pending = deferred<CreatedBackup>();
  vi.mocked(api.createBackup).mockReturnValue(pending.promise);
  render(<SettingsPage />, { wrapper: MemoryRouter });
  await userEvent.click(screen.getByRole("tab", { name: "Backups" }));
  await screen.findByText("No backups yet.");
  await userEvent.dblClick(
    screen.getByRole("button", { name: "Create backup" }),
  );
  expect(api.createBackup).toHaveBeenCalledOnce();
  expect(screen.getByLabelText("Appearance")).toBeDisabled();
  expect(screen.getByRole("combobox", { name: "Frequency" })).toBeDisabled();
  expect(screen.getByRole("tab", { name: "General" })).toBeDisabled();
  await userEvent.keyboard("{Escape}");
  expect(screen.getByRole("tab", { name: "Backups" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  await userEvent.click(screen.getByRole("tab", { name: "Backups" }));
  await userEvent.click(screen.getByRole("tab", { name: "Backups" }));
  expect(api.listBackups).toHaveBeenCalledOnce();
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  await act(async () => {
    pending.resolve(created);
  });
  expect(await screen.findByText("Backup saved.")).toBeVisible();
  expect(screen.getByLabelText("Appearance")).toBeEnabled();
  expect(screen.getByRole("tab", { name: "General" })).toBeEnabled();
  expect(screen.getByText("backup.zip")).toBeVisible();
  await userEvent.click(screen.getByRole("tab", { name: "General" }));
  await userEvent.click(screen.getByRole("tab", { name: "Backups" }));
  await waitFor(() =>
    expect(screen.queryByText("Backup saved.")).not.toBeInTheDocument(),
  );
  expect(screen.getByText("backup.zip")).toBeVisible();
  expect(api.createBackup).toHaveBeenCalledOnce();
});

test("requires a list refresh after an uncertain creation response without automatically creating another backup", async () => {
  vi.mocked(api.createBackup).mockRejectedValueOnce(
    new TypeError("Connection lost"),
  );
  render(<BackupSettings onBusyChange={() => {}} />);
  await screen.findByText("No backups yet.");
  await userEvent.click(screen.getByRole("button", { name: "Create backup" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "could not be confirmed",
  );
  expect(screen.getByRole("button", { name: "Create backup" })).toBeDisabled();
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  await userEvent.click(screen.getByRole("button", { name: "Refresh list" }));
  expect(await screen.findByText("backup.zip")).toBeVisible();
  expect(screen.getByRole("button", { name: "Create backup" })).toBeEnabled();
  expect(api.createBackup).toHaveBeenCalledOnce();
});

test("preserves a successfully created entry if the following catalog refresh fails", async () => {
  const busy = vi.fn();
  render(<BackupSettings onBusyChange={busy} />);
  await screen.findByText("No backups yet.");
  vi.mocked(api.listBackups).mockRejectedValueOnce(new Error("Read failed"));
  await userEvent.click(screen.getByRole("button", { name: "Create backup" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "list could not be loaded",
  );
  expect(screen.getByText("backup.zip")).toBeVisible();
  expect(screen.getByRole("alert")).toHaveTextContent(
    "list could not be loaded",
  );
  expect(busy.mock.calls).toEqual([[true], [false]]);
  expect(api.createBackup).toHaveBeenCalledOnce();
});

test("recovers a failed list load and reports checked creation failures without losing the list", async () => {
  vi.mocked(api.listBackups).mockRejectedValueOnce(new Error("Read failed"));
  render(<BackupSettings onBusyChange={() => {}} />);
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "list could not be loaded",
  );
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  await userEvent.click(screen.getByRole("button", { name: "Refresh list" }));
  await screen.findByText("backup.zip");
  vi.mocked(api.createBackup).mockRejectedValueOnce(
    new ApiError(422, "Bad file", "invalid_backup_archive"),
  );
  await userEvent.click(screen.getByRole("button", { name: "Create backup" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "backup could not be created",
  );
  expect(screen.getByText("backup.zip")).toBeVisible();
  expect(screen.getByRole("button", { name: "Create backup" })).toBeEnabled();
});

test("aborts a pending list request when its view is dismissed", async () => {
  const pending = deferred<StoredBackup[]>();
  vi.mocked(api.listBackups).mockReturnValue(pending.promise);
  const view = render(<BackupSettings onBusyChange={() => {}} />);
  await waitFor(() => expect(api.listBackups).toHaveBeenCalledOnce());
  const signal = vi.mocked(api.listBackups).mock.calls[0]![0]!;
  view.unmount();
  expect(signal.aborted).toBe(true);
  await act(async () => pending.resolve([stored]));
});

test("renders backup controls in German", async () => {
  await i18n.changeLanguage("de");
  render(<BackupSettings onBusyChange={() => {}} />);
  expect(
    await screen.findByText("Noch keine Backups vorhanden."),
  ).toBeVisible();
  expect(
    screen.getByRole("button", { name: "Backup erstellen" }),
  ).toBeEnabled();
});

test("requires explicit confirmation and restores focus after canceling deletion", async () => {
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  render(<BackupSettings onBusyChange={() => {}} />);
  const action = await screen.findByRole("button", {
    name: "Delete backup.zip",
  });
  await userEvent.click(action);
  expect(
    screen.getByRole("dialog", { name: "Delete backup" }),
  ).toHaveTextContent("backup.zip");
  expect(api.deleteBackup).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(action).toHaveFocus();
  expect(api.deleteBackup).not.toHaveBeenCalled();
});

test("opens stored and external restore selections from backup settings", async () => {
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  render(<BackupSettings onBusyChange={() => {}} />);
  await userEvent.click(
    await screen.findByRole("button", { name: "Restore backup.zip" }),
  );
  expect(await screen.findByText("Inventories")).toBeVisible();
  expect(api.prepareBackupRestore).toHaveBeenCalledWith(
    "backup.zip",
    expect.any(AbortSignal),
  );
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(api.discardBackupRestore).toHaveBeenCalledExactlyOnceWith(
    "restore-id",
  );
  const input = screen.getByLabelText("Backup file");
  const picker = vi.spyOn(input, "click");
  await userEvent.click(
    screen.getByRole("button", { name: "Restore from file" }),
  );
  expect(picker).toHaveBeenCalledOnce();
  picker.mockRestore();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  fireEvent(input, new Event("cancel"));
  expect(api.prepareBackupRestore).toHaveBeenCalledOnce();
  const file = new File(["zip"], "external.zip", { type: "application/zip" });
  await userEvent.upload(input, file);
  expect(await screen.findByText("external.zip")).toBeVisible();
  expect(api.prepareBackupRestore).toHaveBeenLastCalledWith(
    file,
    expect.any(AbortSignal),
  );
  expect(screen.getByRole("dialog", { name: "Restore backup" })).toBeVisible();
});

test("deletes only the confirmed entry once and protects the pending confirmation from dismissal", async () => {
  const pending = deferred<void>();
  const busy = vi.fn();
  vi.mocked(api.listBackups).mockResolvedValue([
    stored,
    { ...stored, filename: "keep.zip" },
  ]);
  vi.mocked(api.deleteBackup).mockReturnValue(pending.promise);
  render(<BackupSettings onBusyChange={busy} />);
  await userEvent.click(
    await screen.findByRole("button", { name: "Delete backup.zip" }),
  );
  await userEvent.dblClick(screen.getByRole("button", { name: "Delete" }));
  expect(api.deleteBackup).toHaveBeenCalledExactlyOnceWith("backup.zip");
  expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  await userEvent.keyboard("{Escape}");
  expect(screen.getByRole("dialog")).toBeVisible();
  await act(async () => pending.resolve());
  expect(await screen.findByText("Backup deleted.")).toBeVisible();
  expect(screen.queryByText("backup.zip")).not.toBeInTheDocument();
  expect(screen.getByText("keep.zip")).toBeVisible();
  expect(screen.getByRole("button", { name: "Refresh list" })).toHaveFocus();
  expect(busy.mock.calls).toEqual([[true], [false]]);
});

test("keeps an in-use backup selected for an explicit retry", async () => {
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  vi.mocked(api.deleteBackup).mockRejectedValueOnce(
    new ApiError(409, "In use", "backup_conflict"),
  );
  render(<BackupSettings onBusyChange={() => {}} />);
  await userEvent.click(
    await screen.findByRole("button", { name: "Delete backup.zip" }),
  );
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "backup is in use",
  );
  expect(screen.getByRole("dialog")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));
  expect(await screen.findByText("Backup deleted.")).toBeVisible();
  expect(api.deleteBackup).toHaveBeenCalledTimes(2);
});

test("refreshes an uncertain deletion result without silently repeating the deletion", async () => {
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  vi.mocked(api.deleteBackup).mockRejectedValueOnce(
    new TypeError("Lost response"),
  );
  render(<BackupSettings onBusyChange={() => {}} />);
  await userEvent.click(
    await screen.findByRole("button", { name: "Delete backup.zip" }),
  );
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "deletion result could not be confirmed",
  );
  expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  vi.mocked(api.listBackups).mockResolvedValue([]);
  const dialog = screen.getByRole("dialog");
  await userEvent.click(
    within(dialog).getByRole("button", { name: "Refresh list" }),
  );
  expect(await screen.findByText("No backups yet.")).toBeVisible();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(api.deleteBackup).toHaveBeenCalledOnce();
});

test("removes an unavailable selection from the list and reports its changed state", async () => {
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  vi.mocked(api.deleteBackup).mockRejectedValueOnce(
    new ApiError(404, "Missing", "backup_not_found"),
  );
  render(<BackupSettings onBusyChange={() => {}} />);
  await userEvent.click(
    await screen.findByRole("button", { name: "Delete backup.zip" }),
  );
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "no longer available",
  );
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.queryByText("backup.zip")).not.toBeInTheDocument();
  expect(screen.getByText("No backups yet.")).toBeVisible();
});

test("replaces loading, creation and success feedback in the same status area", async () => {
  const catalog = deferred<StoredBackup[]>();
  const creation = deferred<CreatedBackup>();
  vi.mocked(api.listBackups).mockReturnValueOnce(catalog.promise);
  vi.mocked(api.createBackup).mockReturnValueOnce(creation.promise);
  render(<BackupSettings onBusyChange={() => {}} />);
  const loading = await screen.findByText("Loading backups…");
  const status = loading.parentElement;
  await act(async () => catalog.resolve([]));
  await userEvent.click(screen.getByRole("button", { name: "Create backup" }));
  expect((await screen.findByText("Creating backup…")).parentElement).toBe(
    status,
  );
  expect(screen.queryByText("Loading backups…")).not.toBeInTheDocument();
  await act(async () => creation.resolve(created));
  expect((await screen.findByText("Backup saved.")).parentElement).toBe(status);
  expect(screen.queryByText("Creating backup…")).not.toBeInTheDocument();
});

test("fades out success feedback after four seconds without removing the backup", async () => {
  render(<BackupSettings onBusyChange={() => {}} />);
  await screen.findByText("No backups yet.");
  vi.mocked(api.listBackups).mockResolvedValue([stored]);
  vi.useFakeTimers();
  try {
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Create backup" }));
    });
    await act(async () => vi.advanceTimersByTimeAsync(150));
    expect(screen.getByText("Backup saved.")).toHaveClass("opacity-100");
    await act(async () => vi.advanceTimersByTimeAsync(3_850));
    expect(screen.getByText("Backup saved.")).toHaveClass("opacity-0");
    await act(async () => vi.advanceTimersByTimeAsync(150));
    expect(screen.queryByText("Backup saved.")).not.toBeInTheDocument();
    expect(screen.getByText("backup.zip")).toBeVisible();
  } finally {
    vi.useRealTimers();
  }
});

test("confirms a fast manual list refresh in the shared status area", async () => {
  render(<BackupSettings onBusyChange={() => {}} />);
  await screen.findByText("No backups yet.");
  await userEvent.click(screen.getByRole("button", { name: "Refresh list" }));
  expect(await screen.findByText("Backup list refreshed.")).toBeVisible();
  expect(api.listBackups).toHaveBeenCalledTimes(2);
});
