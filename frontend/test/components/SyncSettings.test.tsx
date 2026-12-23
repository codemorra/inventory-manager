import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render as renderView,
  screen,
  within,
} from "@testing-library/react";
import type { ReactElement } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { SyncComparisonDialog } from "../../src/components/SyncComparisonDialog";
import { SyncSettings } from "../../src/components/SyncSettings";
import { ApiError } from "../../src/services/api";
import * as sync from "../../src/services/sync";
import { deferred } from "../helpers/inventoryArchives";
import {
  caseInventory,
  caseItem,
  syncBinding,
  syncCase,
  syncJob,
  syncPreview,
  syncStatus,
} from "../helpers/sync";

vi.mock("../../src/services/sync", () => ({
  readSyncStatus: vi.fn(),
  pairDevice: vi.fn(),
  compareSyncData: vi.fn(),
  confirmSyncComparison: vi.fn(),
  disconnectSync: vi.fn(),
  runSync: vi.fn(),
  pauseSync: vi.fn(),
  resumeSync: vi.fn(),
  readSyncCases: vi.fn(),
  readSyncIntegrityReports: vi.fn(),
  readSyncCaseChoices: vi.fn(),
  resolveSyncCase: vi.fn(),
  dismissSyncCase: vi.fn(),
}));
beforeEach(() => {
  vi.mocked(sync.readSyncCases).mockResolvedValue([]);
  vi.mocked(sync.readSyncIntegrityReports).mockResolvedValue([]);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

/**
 * Render with an isolated query cache, as the settings share the polled sync status.
 * @param view The view.
 * @returns The rendered view.
 */
function render(view: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderView(
    <QueryClientProvider client={client}>{view}</QueryClientProvider>,
  );
}

const unpaired = syncStatus({
  credential: {
    storage: "memory",
    persistent: false,
    protected: false,
    credential: null,
  },
});

test("pairs with the suggested device name and explains a refused code", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(unpaired);
  vi.mocked(sync.pairDevice).mockRejectedValueOnce(
    new ApiError(409, "invalid", "pairing_code_invalid"),
  );
  const user = userEvent.setup();
  render(<SyncSettings />);
  const form = await screen.findByRole("region", {
    name: "Pair with a server",
  });
  expect(within(form).getByLabelText("Device name")).toHaveValue("laptop");
  await user.clear(within(form).getByLabelText(/Server address/));
  await user.type(
    within(form).getByLabelText(/Server address/),
    " https://sync.example ",
  );
  await user.type(within(form).getByLabelText("Pairing code"), "ABCD-EFGH");
  await user.click(within(form).getByRole("button", { name: "Pair" }));
  expect(sync.pairDevice).toHaveBeenCalledWith(
    "https://sync.example",
    "ABCD-EFGH",
    "laptop",
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The pairing code is not valid, already used or expired.",
  );
  vi.mocked(sync.pairDevice).mockResolvedValueOnce();
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({
      credential: { ...syncStatus().credential, protected: false },
    }),
  );
  await user.click(within(form).getByRole("button", { name: "Pair" }));
  expect(
    await screen.findByText("Paired. Compare the data to connect."),
  ).toBeVisible();
  expect(
    screen.getByText(/No system keychain protects the credential/),
  ).toBeVisible();
  expect(screen.getByRole("button", { name: "Compare data" })).toBeVisible();
});

test("warns about a credential kept in memory only", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({
      credential: {
        ...syncStatus().credential,
        storage: "memory",
        persistent: false,
        protected: false,
      },
    }),
  );
  render(<SyncSettings />);
  expect(await screen.findByText(/kept in memory only/)).toBeVisible();
  expect(screen.queryByText(/No system keychain/)).not.toBeInTheDocument();
});

test("shows the connection, explains a rejoin and disconnects after showing what is unsent", async () => {
  const binding = {
    origin: "https://sync.example",
    account_data: { id: "data-1", generation: 1 },
    device_id: "device-1",
    state: "paused" as const,
    reason: "generation-changed",
    missing: null,
    position: 4,
    rejoin: true,
  };
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({
      binding,
      pending_changes: 3,
      pending_operations: 1,
      open_cases: 2,
    }),
  );
  vi.mocked(sync.disconnectSync).mockResolvedValue(unpaired);
  const user = userEvent.setup();
  render(<SyncSettings />);
  expect(await screen.findByText("Paused")).toBeVisible();
  expect(
    screen.getByText(/The server's data was replaced or restored/),
  ).toBeVisible();
  expect(screen.getByRole("button", { name: "Compare data" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Disconnect" }));
  const dialog = screen.getByRole("dialog", {
    name: "Disconnect from the server?",
  });
  expect(
    within(dialog).getByText("Unsent changes").nextSibling,
  ).toHaveTextContent("3");
  expect(
    within(dialog).getByText("Unanswered sends").nextSibling,
  ).toHaveTextContent("1");
  expect(
    within(dialog).getByText("Open conflicts").nextSibling,
  ).toHaveTextContent("2");
  expect(
    within(dialog).getByText(/The data of this device stays/),
  ).toBeVisible();
  await user.click(within(dialog).getByRole("button", { name: "Disconnect" }));
  expect(sync.disconnectSync).toHaveBeenCalledOnce();
  expect(
    await screen.findByText("Disconnected. The data of this device stays."),
  ).toBeVisible();
  expect(
    screen.getByRole("region", { name: "Pair with a server" }),
  ).toBeVisible();
});

test("a replacing choice needs an explicit confirmation and a finished take server asks for a reload", async () => {
  vi.mocked(sync.compareSyncData).mockResolvedValue(
    syncPreview(
      { equal: 2, local_only: 1, server_only: 2, different: 1 },
      {
        local: {
          empty: false,
          pending_changes: 4,
          pending_operations: 0,
          earlier_conflicts: 0,
          unpublishable: [],
        },
      },
    ),
  );
  const status = deferred<never>();
  vi.mocked(sync.confirmSyncComparison).mockResolvedValue(
    syncJob({ choice: "take-server", phase: "backing-up" }),
  );
  vi.mocked(sync.readSyncStatus).mockReturnValue(status.promise);
  const user = userEvent.setup();
  render(<SyncComparisonDialog onClose={() => {}} pollInterval={0} />);
  const table = await screen.findByRole("table");
  const items = within(table).getByRole("row", { name: /Items/ });
  expect(
    within(items)
      .getAllByRole("cell")
      .map((cell) => cell.textContent),
  ).toEqual(["2", "1", "2", "0", "0", "1"]);
  const confirm = screen.getByRole("button", { name: "Confirm" });
  expect(confirm).toBeDisabled();
  await user.click(
    screen.getByRole("radio", { name: /Keep the server's data/ }),
  );
  expect(
    screen.getByText(
      /Objects replaced or removed here: 2; unsent changes discarded: 4\./,
    ),
  ).toBeVisible();
  expect(confirm).toBeDisabled();
  await user.click(
    screen.getByRole("checkbox", {
      name: /A backup of this device is created first/,
    }),
  );
  await user.click(confirm);
  expect(sync.confirmSyncComparison).toHaveBeenCalledWith(
    "preview-1",
    "take-server",
  );
  expect(
    await screen.findByText("Creating the backup of this device…"),
  ).toBeVisible();
  expect(screen.getByRole("button", { name: "Close dialog" })).toBeDisabled();
  // The status read after the replacement reports the new data generation.
  expect(sync.readSyncStatus).toHaveBeenCalledWith(undefined, true);
  await act(async () =>
    status.reject(new ApiError(409, "changed", "application_data_changed")),
  );
  expect(
    await screen.findByText(/Reload the application to continue/),
  ).toBeVisible();
  expect(
    screen.getByRole("button", { name: "Reload application" }),
  ).toBeVisible();
});

test("an outdated comparison is reported and compared again", async () => {
  vi.mocked(sync.compareSyncData).mockResolvedValue(
    syncPreview({ different: 1 }),
  );
  vi.mocked(sync.confirmSyncComparison).mockResolvedValue(
    syncJob({ phase: "binding" }),
  );
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({
      job: syncJob({
        state: "failed",
        error: { code: "sync_preview_outdated", message: "changed" },
      }),
    }),
  );
  const user = userEvent.setup();
  render(<SyncComparisonDialog onClose={() => {}} pollInterval={0} />);
  await user.click(await screen.findByRole("radio", { name: /Merge both/ }));
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The data changed since the comparison. Compare again.",
  );
  expect(
    screen.queryByRole("button", { name: "Confirm" }),
  ).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Compare again" }));
  expect(sync.compareSyncData).toHaveBeenCalledTimes(2);
});

test("with one empty side the only choice is to connect", async () => {
  vi.mocked(sync.compareSyncData).mockResolvedValue(
    syncPreview(
      { local_only: 3 },
      {
        mode: "connect",
        choices: ["connect"],
        server: {
          account_data: { id: "data-1", generation: 1 },
          empty: true,
          open_cases: 0,
          requires: [],
        },
        transfers: {
          upload: { files: 2, bytes: 2048 },
          download: { files: 0, bytes: 0 },
        },
      },
    ),
  );
  vi.mocked(sync.confirmSyncComparison).mockResolvedValue(
    syncJob({ choice: "connect", state: "succeeded" }),
  );
  const user = userEvent.setup();
  render(<SyncComparisonDialog onClose={() => {}} pollInterval={0} />);
  expect(
    await screen.findByText(
      /The server holds no data yet\. The data of this device is sent \(files: 2, 2 KiB\)/,
    ),
  ).toBeVisible();
  expect(screen.queryByRole("radio")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Connect" }));
  expect(sync.confirmSyncComparison).toHaveBeenCalledWith(
    "preview-1",
    "connect",
  );
  expect(
    await screen.findByText("Done. This device is connected."),
  ).toBeVisible();
});

test("a connected device shows its runs and offers sync now, pause and resume", async () => {
  const connected = syncStatus({
    binding: syncBinding(),
    automatic: {
      enabled: true,
      running: false,
      next_run: "2030-01-01T10:05:00.000Z",
      last_run: {
        outcome: "interrupted",
        code: "transport",
        sent: 2,
        applied: 3,
        uploaded: 1,
        downloaded: 0,
        cases: 0,
        finished_at: "2030-01-01T10:00:00.000Z",
      },
      backoff: 10,
    },
  });
  const paused = syncStatus({
    binding: syncBinding({ state: "paused", reason: "user" }),
    automatic: { ...connected.automatic!, enabled: false, next_run: null },
  });
  vi.mocked(sync.readSyncStatus).mockResolvedValue(connected);
  vi.mocked(sync.runSync).mockResolvedValue({
    ...connected,
    automatic: { ...connected.automatic!, running: true },
  });
  vi.mocked(sync.pauseSync).mockResolvedValue(paused);
  vi.mocked(sync.resumeSync).mockResolvedValue(connected);
  const user = userEvent.setup();
  render(<SyncSettings />);
  const runs = await screen.findByRole("region", {
    name: "Automatic synchronization",
  });
  expect(within(runs).getByText("Offline")).toBeVisible();
  expect(
    within(runs).getByText(/interrupted, retried automatically \(transport\)/),
  ).toBeVisible();
  expect(
    within(runs).getByText("Sent: 2 · received: 3 · files sent: 1, loaded: 0"),
  ).toBeVisible();
  await user.click(
    within(runs).getByRole("button", { name: "Synchronize now" }),
  );
  expect(sync.runSync).toHaveBeenCalledOnce();
  expect(await within(runs).findByText("Running now")).toBeVisible();
  await user.click(within(runs).getByRole("button", { name: "Pause" }));
  expect(await screen.findByText(/You paused synchronization/)).toBeVisible();
  expect(
    within(runs).queryByRole("button", { name: "Synchronize now" }),
  ).not.toBeInTheDocument();
  await user.click(within(runs).getByRole("button", { name: "Resume" }));
  expect(sync.resumeSync).toHaveBeenCalledOnce();
  expect(
    await within(runs).findByRole("button", { name: "Pause" }),
  ).toBeVisible();
});

test("a stop that needs no comparison offers retry and explains a refused retry", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({
      binding: syncBinding({ state: "paused", reason: "unauthorized" }),
    }),
  );
  vi.mocked(sync.resumeSync).mockRejectedValue(
    new ApiError(409, "stopped", "sync_rejoin_needed"),
  );
  const user = userEvent.setup();
  render(<SyncSettings />);
  expect(
    await screen.findByText(/The server refused this device/),
  ).toBeVisible();
  expect(
    screen.queryByRole("button", { name: "Compare data" }),
  ).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Compare the data to connect again.",
  );
});

test("an open conflict is decided with the numbers and copy IDs it offered", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({ binding: syncBinding(), open_cases: 1 }),
  );
  const copy = "30000000-0000-4000-8000-000000000009";
  const number = "20000000-0000-4000-8000-000000000002";
  const conflict = syncCase();
  conflict.objects[number] = {
    kind: "field",
    id: number,
    inventory_id: caseInventory,
    name: "No.",
    field_type: "id",
    order_key: "b",
  };
  vi.mocked(sync.readSyncCases).mockResolvedValue([conflict]);
  vi.mocked(sync.readSyncCaseChoices).mockResolvedValue({
    case_id: "case-1",
    case_version: 2,
    choices: [
      { choice: "confirmed", numbers: {} },
      { choice: "proposed", numbers: {} },
      {
        choice: "both",
        numbers: { [copy]: { [number]: 5 } },
        new_ids: { [caseItem]: copy },
        order_key: "aV",
      },
    ],
  });
  vi.mocked(sync.resolveSyncCase)
    .mockRejectedValueOnce(
      new ApiError(409, "changed", "sync_choices_outdated"),
    )
    .mockResolvedValueOnce(
      syncCase({
        resolution: {
          sequence: 7,
          state: "pending",
          case_version: 2,
          choice: "both",
          numbers: { [copy]: { [number]: 5 } },
          answer: null,
        },
      }),
    );
  const user = userEvent.setup();
  render(<SyncSettings />);
  const conflicts = await screen.findByRole("region", {
    name: "Open conflicts",
  });
  expect(
    within(conflicts).getByText(
      'Different changes to Item "Hammer" in "Tools"',
    ),
  ).toBeVisible();
  await user.click(within(conflicts).getByRole("button", { name: "Decide…" }));
  const dialog = screen.getByRole("dialog", {
    name: 'Different changes to Item "Hammer" in "Tools"',
  });
  const row = within(dialog).getByRole("rowheader", {
    name: "Name",
  }).parentElement!;
  expect(row).toHaveTextContent("NameHammerMallet");
  expect(
    within(dialog).getByText(/the other change was not applied and is kept/),
  ).toBeVisible();
  const both = await within(dialog).findByRole("radio", { name: /Keep both/ });
  expect(within(dialog).getByText("the copy, No.: 5")).toBeVisible();
  await user.click(both);
  await user.click(within(dialog).getByRole("button", { name: "Decide" }));
  expect(await within(dialog).findByRole("alert")).toHaveTextContent(
    "The data of the conflict changed meanwhile.",
  );
  // The choices are loaded again and chosen anew.
  await vi.waitFor(() =>
    expect(sync.readSyncCaseChoices).toHaveBeenCalledTimes(2),
  );
  await user.click(within(dialog).getByRole("radio", { name: /Keep both/ }));
  await user.click(within(dialog).getByRole("button", { name: "Decide" }));
  expect(sync.resolveSyncCase).toHaveBeenLastCalledWith("case-1", {
    case_version: 2,
    choice: "both",
    numbers: { [copy]: { [number]: 5 } },
    new_ids: { [caseItem]: copy },
    order_key: "aV",
  });
  await vi.waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(
    within(conflicts).getByText(
      'Your decision "Keep both" waits to be sent to the server.',
    ),
  ).toBeVisible();
  expect(within(conflicts).getByRole("button", { name: "Show" })).toBeVisible();
});

test("a decision is followed until the conflict is resolved, also after a failed run", async () => {
  /**
   * The status after a run.
   * @param end The end of the last run.
   * @param outcome How it ended.
   * @param open The number of open conflicts.
   * @returns The status.
   */
  const ran = (end: string, outcome: string, open: number) =>
    syncStatus({
      binding: syncBinding(),
      open_cases: open,
      automatic: {
        enabled: true,
        running: false,
        next_run: null,
        last_run: {
          outcome,
          code: null,
          sent: 0,
          applied: 0,
          uploaded: 0,
          downloaded: 0,
          cases: 0,
          finished_at: end,
        },
        backoff: null,
      },
    });
  const decided = syncCase({
    resolution: {
      sequence: 7,
      state: "pending",
      case_version: 2,
      choice: "proposed",
      numbers: {},
      answer: null,
    },
  });
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    ran("2030-01-01T10:00:00.000Z", "interrupted", 1),
  );
  vi.mocked(sync.readSyncCases).mockResolvedValue([syncCase()]);
  vi.mocked(sync.readSyncCaseChoices).mockResolvedValue({
    case_id: "case-1",
    case_version: 2,
    choices: [{ choice: "proposed", numbers: {} }],
  });
  vi.mocked(sync.resolveSyncCase).mockResolvedValue(decided);
  const user = userEvent.setup();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  renderView(
    <QueryClientProvider client={client}>
      <SyncSettings />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("button", { name: "Decide…" }));
  const dialog = screen.getByRole("dialog");
  await user.click(await within(dialog).findByRole("radio"));
  vi.mocked(sync.readSyncCases).mockResolvedValue([decided]);
  await user.click(within(dialog).getByRole("button", { name: "Decide" }));
  const sending = "Decision saved. It is being sent…";
  expect(await screen.findByText(sending)).toBeVisible();

  // The server was not reached: only the conflict says that the decision waits.
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    ran("2030-01-01T10:01:00.000Z", "interrupted", 1),
  );
  await act(() => client.refetchQueries({ queryKey: ["sync-status"] }));
  await vi.waitFor(() =>
    expect(screen.queryByText(sending)).not.toBeInTheDocument(),
  );
  expect(screen.getByText(/waits to be sent to the server/)).toBeVisible();

  // The last conflict is resolved: the list is read once more and does not keep it.
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    ran("2030-01-01T10:02:00.000Z", "synchronized", 0),
  );
  vi.mocked(sync.readSyncCases).mockResolvedValue([
    syncCase({ status: "resolved" }),
  ]);
  await act(() => client.refetchQueries({ queryKey: ["sync-status"] }));
  expect(await screen.findByText("Conflict resolved.")).toBeVisible();
  expect(
    screen.queryByRole("region", { name: "Open conflicts" }),
  ).not.toBeInTheDocument();
});

test("a followed link shows the open conflicts once they are loaded", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({ binding: syncBinding(), open_cases: 1 }),
  );
  vi.mocked(sync.readSyncCases).mockResolvedValue([syncCase()]);
  render(<SyncSettings conflictsLink="link-1" />);
  expect(
    await screen.findByRole("region", { name: "Open conflicts" }),
  ).toHaveFocus();
});

test("an earlier conflict is shown read-only and dismissed", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({ earlier_conflicts: 1 }),
  );
  vi.mocked(sync.readSyncCases).mockResolvedValue([
    syncCase({ earlier: true }),
  ]);
  vi.mocked(sync.dismissSyncCase).mockResolvedValue();
  const user = userEvent.setup();
  render(<SyncSettings />);
  const earlier = await screen.findByRole("region", {
    name: "Earlier conflicts",
  });
  await user.click(within(earlier).getByRole("button", { name: "Show" }));
  const dialog = screen.getByRole("dialog");
  expect(within(dialog).queryByRole("radio")).not.toBeInTheDocument();
  expect(sync.readSyncCaseChoices).not.toHaveBeenCalled();
  await user.click(within(dialog).getByRole("button", { name: "Dismiss" }));
  expect(sync.dismissSyncCase).toHaveBeenCalledWith("case-1");
  expect(await screen.findByText("Earlier conflict dismissed.")).toBeVisible();
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

test("integrity reports name the object and say what to do", async () => {
  vi.mocked(sync.readSyncStatus).mockResolvedValue(
    syncStatus({ binding: syncBinding(), integrity_reports: 2 }),
  );
  vi.mocked(sync.readSyncIntegrityReports).mockResolvedValue([
    {
      kind: "attachment",
      id: "a-1",
      problem: "original-missing",
      detail: "missing",
      reported_at: "2030-01-01T10:00:00.000Z",
      name: "photo.jpg",
      inventory: "Tools",
    },
    {
      kind: "item",
      id: "i-1",
      problem: "something-new",
      detail: "Too odd.",
      reported_at: "2030-01-01T10:00:00.000Z",
      name: null,
      inventory: null,
    },
  ]);
  render(<SyncSettings />);
  const reports = await screen.findByRole("region", {
    name: "Objects that cannot be sent",
  });
  expect(
    await within(reports).findByText('File "photo.jpg" in "Tools"'),
  ).toBeVisible();
  expect(
    within(reports).getByText(/Add the file again or remove it, then retry/),
  ).toBeVisible();
  expect(within(reports).getByText("Cannot be sent: Too odd.")).toBeVisible();
});
