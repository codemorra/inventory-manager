import type {
  SyncCategory,
  SyncJob,
  SyncKind,
  SyncPreview,
  SyncStatus,
} from "../../src/types/sync";

const kinds: SyncKind[] = [
  "group",
  "inventory",
  "field",
  "option",
  "template",
  "item",
  "attachment",
];

/**
 * Build a sync status; by default paired, not connected, with a persistent protected credential.
 * @param changes Members that differ from the default.
 * @returns The status.
 */
export function syncStatus(changes: Partial<SyncStatus> = {}): SyncStatus {
  return {
    credential: {
      storage: "desktop",
      persistent: true,
      protected: true,
      credential: {
        origin: "https://sync.example",
        device_id: "device-1",
        account_id: "account-1",
      },
    },
    device_name: "laptop",
    binding: null,
    replacement: null,
    pending_changes: 0,
    pending_operations: 0,
    open_cases: 0,
    earlier_conflicts: 0,
    integrity_reports: 0,
    preview: null,
    job: null,
    ...changes,
  };
}

/**
 * Build a comparison with data on both sides.
 * @param totals Category totals, also used as the item counts.
 * @param changes Members that differ from the default.
 * @returns The preview.
 */
export function syncPreview(
  totals: Partial<Record<SyncCategory, number>> = {},
  changes: Partial<SyncPreview> = {},
): SyncPreview {
  const all: Record<SyncCategory, number> = {
    equal: 0,
    local_only: 0,
    server_only: 0,
    deleted_here: 0,
    deleted_on_server: 0,
    different: 0,
    ...totals,
  };
  const empty = Object.fromEntries(Object.keys(all).map((key) => [key, 0]));
  return {
    id: "preview-1",
    expires_at: "2030-01-01T10:30:00.000Z",
    mode: "choose",
    choices: ["take-local", "take-server", "merge"],
    server: {
      account_data: { id: "data-1", generation: 1 },
      empty: false,
      open_cases: 0,
      requires: [],
    },
    local: {
      empty: false,
      pending_changes: 0,
      pending_operations: 0,
      earlier_conflicts: 0,
      unpublishable: [],
    },
    counts: Object.fromEntries(
      kinds.map((kind) => [kind, kind === "item" ? all : empty]),
    ) as SyncPreview["counts"],
    totals: all,
    transfers: {
      upload: { files: 0, bytes: 0 },
      download: { files: 0, bytes: 0 },
    },
    ...changes,
  };
}

/**
 * Build a confirmation job.
 * @param changes Members that differ from a running merge.
 * @returns The job.
 */
export function syncJob(changes: Partial<SyncJob> = {}): SyncJob {
  return {
    id: "job-1",
    choice: "merge",
    phase: "binding",
    started_at: "2030-01-01T10:00:00.000Z",
    state: "running",
    finished_at: null,
    error: null,
    run: null,
    ...changes,
  };
}
