import type {
  SyncBinding,
  SyncCase,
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
    automatic: null,
    data_version: 0,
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

/**
 * Build an active binding.
 * @param changes Members that differ.
 * @returns The binding.
 */
export function syncBinding(changes: Partial<SyncBinding> = {}): SyncBinding {
  return {
    origin: "https://sync.example",
    account_data: { id: "data-1", generation: 1 },
    device_id: "device-1",
    state: "active",
    reason: null,
    missing: null,
    position: 4,
    rejoin: false,
    ...changes,
  };
}

export const caseInventory = "10000000-0000-4000-8000-000000000001";
export const caseField = "20000000-0000-4000-8000-000000000001";
export const caseItem = "30000000-0000-4000-8000-000000000001";

/**
 * Build an open content conflict on the text cell of a row named "Hammer".
 * @param changes Members of the entry that differ.
 * @returns The conflict.
 */
export function syncCase(changes: Partial<SyncCase> = {}): SyncCase {
  const object = { kind: "item" as const, id: caseItem };
  return {
    id: "case-1",
    status: "open",
    version: 2,
    stored_at: "2030-01-01T10:00:00.000Z",
    account_data: { id: "data-1", generation: 1 },
    earlier: false,
    resolution: null,
    objects: {
      [caseInventory]: { kind: "inventory", id: caseInventory, name: "Tools" },
      [caseField]: {
        kind: "field",
        id: caseField,
        inventory_id: caseInventory,
        name: "Name",
        field_type: "text",
        order_key: "a",
      },
      [caseItem]: {
        kind: "item",
        id: caseItem,
        inventory_id: caseInventory,
        cells: { [caseField]: "Hammer" },
      },
    },
    document: {
      id: "case-1",
      version: 2,
      status: "open",
      kind: "content",
      object,
      members: [
        {
          object,
          path: ["cells", caseField],
          base: "Old",
          confirmed: "Hammer",
          proposed: "Mallet",
        },
      ],
      withheld: [],
    },
    ...changes,
  };
}
