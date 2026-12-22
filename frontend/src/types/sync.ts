/** Object kinds the sync comparison counts. */
export type SyncKind =
  | "group"
  | "inventory"
  | "field"
  | "option"
  | "template"
  | "item"
  | "attachment";

/** How an object relates on this device and on the server. */
export type SyncCategory =
  | "equal"
  | "local_only"
  | "server_only"
  | "deleted_here"
  | "deleted_on_server"
  | "different";

/** What a confirmed comparison does. */
export type SyncChoice = "connect" | "take-local" | "take-server" | "merge";

/** The paired server credential, without its secret. */
export interface SyncCredential {
  origin: string;
  device_id: string;
  account_id: string;
}

/** Where the credential is kept and whether it survives a restart. */
export interface SyncCredentialStatus {
  storage: "file" | "desktop" | "memory";
  persistent: boolean;
  protected: boolean;
  credential: SyncCredential | null;
}

/** The binding of the local data to the server's account data. */
export interface SyncBinding {
  origin: string;
  account_data: { id: string; generation: number };
  device_id: string;
  state: "active" | "paused" | "locked";
  reason: string | null;
  missing: string[] | null;
  position: number;
  /** Only a comparison resumes this binding. */
  rejoin: boolean;
}

/** Counts a sync run reports. */
export interface SyncRunResult {
  outcome: string;
  code: string | null;
  sent: number;
  applied: number;
  uploaded: number;
  downloaded: number;
  cases: number;
}

/** A sync error answer or job error. */
export interface SyncErrorDetail {
  code: string;
  message: string;
  reason?: string;
}

/** The background confirmation of a comparison. */
export interface SyncJob {
  id: string;
  choice: SyncChoice;
  phase: string;
  started_at: string;
  state: "running" | "succeeded" | "failed";
  finished_at: string | null;
  error: SyncErrorDetail | null;
  run: SyncRunResult | null;
}

/** What the sync settings show. */
export interface SyncStatus {
  credential: SyncCredentialStatus;
  device_name: string;
  binding: SyncBinding | null;
  replacement: { id: string; origin: string; phase: string } | null;
  pending_changes: number;
  pending_operations: number;
  open_cases: number;
  earlier_conflicts: number;
  integrity_reports: number;
  preview: { id: string; expires_at: string } | null;
  job: SyncJob | null;
}

/** Number and size of originals to transfer. */
export interface SyncTransfer {
  files: number;
  bytes: number;
}

/** A comparison of the local data with the server's, kept for confirmation. */
export interface SyncPreview {
  id: string;
  expires_at: string;
  mode: "connect" | "choose";
  choices: SyncChoice[];
  server: {
    account_data: { id: string; generation: number };
    empty: boolean;
    open_cases: number;
    requires: string[];
  };
  local: {
    empty: boolean;
    pending_changes: number;
    pending_operations: number;
    earlier_conflicts: number;
    unpublishable: {
      kind: SyncKind;
      id: string;
      problem: string;
      detail: string | null;
    }[];
  };
  counts: Record<SyncKind, Record<SyncCategory, number>>;
  totals: Record<SyncCategory, number>;
  transfers: { upload: SyncTransfer; download: SyncTransfer };
}
