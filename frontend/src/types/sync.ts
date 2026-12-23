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

/** Automatic sync of the Local backend; times are ISO 8601. */
export interface SyncAutomatic {
  /** Whether the binding lets runs start. */
  enabled: boolean;
  running: boolean;
  next_run: string | null;
  last_run: (SyncRunResult & { finished_at: string }) | null;
  /** Seconds until the next attempt after a transient failure. */
  backoff: number | null;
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
  /** Null when this backend runs no automatic sync. */
  automatic: SyncAutomatic | null;
  /** Grows whenever sync wrote local data or conflicts; starts at 0 per backend process. */
  data_version: number;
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

/** A synchronized object as the sync contract describes it (`contracts/sync/spec.md`). */
export type SyncDocument = {
  kind: SyncKind;
  id: string;
  deleted?: boolean;
} & Record<string, unknown>;

/** Names an object of a conflict. */
export interface SyncObjectRef {
  kind: SyncKind;
  id: string;
}

/** A change or value of one object: the whole document for an empty path, else one member. */
export interface SyncUnit {
  object: SyncObjectRef;
  path: string[];
  base?: unknown;
  confirmed?: unknown;
  proposed?: unknown;
}

/** A conflict the server keeps open until a device decides it. */
export interface SyncCaseDocument {
  id: string;
  version: number;
  status: "open" | "resolved";
  kind: "integrity" | "creation" | "deletion" | "content" | "number";
  object?: SyncObjectRef;
  root?: SyncObjectRef;
  reason?: string;
  deleted_by?: "confirmed" | "proposed";
  confirmed?: SyncDocument | SyncUnit[];
  deleted?: SyncUnit[];
  members?: SyncUnit[];
  collisions?: { field_id: string; number: number; holders: string[] }[];
  withheld: SyncUnit[];
  resolution?: { choice: SyncCaseChoice; case_version: number };
}

/** A decision on a conflict. */
export type SyncCaseChoice = "confirmed" | "proposed" | "both";

/** Automatic numbers a decision assigns: `{item ID: {field ID: number}}`. */
export type SyncNumbers = Record<string, Record<string, number>>;

/** The answer of the server to a decision (`contracts/sync/spec.md` sections 11.6 and 12). */
export interface SyncResolutionAnswer {
  status: string;
  error?: string;
  numbers?: SyncNumbers;
}

/** The latest decision on a conflict sent or waiting to be sent. */
export interface SyncResolution {
  sequence: number;
  state: "pending" | "answered";
  case_version: number;
  choice: SyncCaseChoice;
  numbers: SyncNumbers;
  answer: SyncResolutionAnswer | null;
}

/** A stored conflict with what is needed to show it. */
export interface SyncCase {
  id: string;
  status: "open" | "resolved";
  version: number;
  stored_at: string;
  account_data: { id: string; generation: number };
  /** Of an earlier or no connection: shown read-only and only dismissed. */
  earlier: boolean;
  document: SyncCaseDocument;
  resolution: SyncResolution | null;
  /** The confirmed documents the conflict names, with their parents, by ID. */
  objects: Record<string, SyncDocument>;
}

/** A choice of an open conflict, as decided over the confirmed state of this device. */
export type SyncCaseOption =
  | {
      choice: SyncCaseChoice;
      numbers: SyncNumbers;
      new_ids?: Record<string, string>;
      order_key?: string;
      error?: undefined;
    }
  | { choice: SyncCaseChoice; error: string };

/** The choices of an open conflict at one version. */
export interface SyncCaseChoices {
  case_id: string;
  case_version: number;
  choices: SyncCaseOption[];
}

/** A local object that cannot be sent as it is. */
export interface SyncIntegrityReport {
  kind: SyncKind;
  id: string;
  problem: string;
  detail: string | null;
  reported_at: string;
  /** The object's name, or an attachment's file name. */
  name: string | null;
  /** The name of the object's inventory. */
  inventory: string | null;
}
