import { ApiError } from "../services/api";
import type {
  SyncBinding,
  SyncCategory,
  SyncChoice,
  SyncKind,
  SyncPreview,
  SyncStatus,
  SyncTransfer,
} from "../types/sync";

export const syncKinds: SyncKind[] = [
  "group",
  "inventory",
  "field",
  "option",
  "template",
  "item",
  "attachment",
];

export const syncCategories: SyncCategory[] = [
  "equal",
  "local_only",
  "server_only",
  "deleted_here",
  "deleted_on_server",
  "different",
];

// Error codes with their own explanation; others use the generic one.
const knownErrors = new Set([
  "sync_not_paired",
  "sync_already_bound",
  "sync_busy",
  "sync_job_running",
  "sync_preview_not_found",
  "sync_preview_outdated",
  "invalid_sync_choice",
  "sync_unauthorized",
  "sync_server_refused",
  "server_unreachable",
  "server_certificate_untrusted",
  "sync_replacement_pending",
  "sync_replacement_failed",
  "sync_backup_failed",
  "sync_original_unavailable",
  "sync_failed",
  "device_credential_not_removed",
  "pairing_code_invalid",
  "invalid_server_origin",
  "redirect_refused",
  "invalid_response",
  "pairing_failed",
  "invalid_pairing_request",
  "device_credential_unsaved",
  "too_many_attempts",
  "sync_not_bound",
  "sync_not_active",
  "sync_rejoin_needed",
  "sync_case_not_found",
  "sync_case_earlier",
  "sync_case_resolved",
  "sync_case_current",
  "sync_case_changed",
  "sync_resolution_pending",
  "sync_resolution_invalid",
  "sync_choices_outdated",
]);

// Binding pause reasons with their own explanation.
const knownReasons = new Set([
  "generation-changed",
  "foreign-account-data",
  "unknown-generation",
  "unknown-device",
  "device-mismatch",
  "unauthorized",
  "user",
  "original-missing",
]);

// Lock reasons that say which side needs an update.
const knownLocks = new Set([
  "unsupported-contract",
  "client-update-required",
  "server-update-required",
  "unsupported-requires",
]);

/**
 * Translate a sync or pairing error code into its message key.
 * @param code The backend's `detail.code`, if any.
 * @returns A key below `sync.errors`.
 */
export function syncErrorKey(code: string | undefined): string {
  return `sync.errors.${code && knownErrors.has(code) ? code : "unknown"}`;
}

/**
 * Read the error code of a failed sync request.
 * @param failure What the request threw.
 * @returns The code, or `undefined` for transport failures.
 */
export function failureCode(failure: unknown): string | undefined {
  return failure instanceof ApiError ? failure.code : undefined;
}

/**
 * Whether a paired device has to compare before it synchronizes.
 * @param status The sync status.
 * @returns True without a binding or when only a comparison resumes it.
 */
export function needsComparison(status: SyncStatus): boolean {
  return (
    status.credential.credential !== null &&
    (status.binding === null || status.binding.rejoin)
  );
}

/**
 * Describe the state of a binding.
 * @param binding The binding.
 * @returns A key below `sync` for the state and one for its reason, if any.
 */
export function bindingDescription(binding: SyncBinding): {
  state: string;
  reason: string | null;
} {
  // Pairing again leaves the binding active until the next run pauses it; sync cannot go on meanwhile.
  if (binding.state === "active" && binding.rejoin)
    return {
      state: "sync.states.paused",
      reason: "sync.reasons.device-mismatch",
    };
  const state = `sync.states.${binding.state}`;
  if (binding.state === "active" || binding.reason === null)
    return { state, reason: null };
  if (binding.state === "locked")
    return {
      state,
      reason: knownLocks.has(binding.reason)
        ? `sync.locks.${binding.reason}`
        : "sync.reasons.locked",
    };
  return {
    state,
    reason: `sync.reasons.${knownReasons.has(binding.reason) ? binding.reason : "other"}`,
  };
}

/** What a choice does, in numbers for its description. */
export interface ChoiceImpact {
  /** Objects this choice replaces or removes on the replaced side. */
  replaced: number;
  onlyHere: number;
  onlyServer: number;
  restored: number;
  conflicts: number;
  pending: number;
  upload: SyncTransfer;
  download: SyncTransfer;
}

const none: SyncTransfer = { files: 0, bytes: 0 };

/**
 * Count what a choice changes, as the comparison dialog explains it.
 * @param preview The comparison.
 * @param choice The choice.
 * @returns The numbers of the choice's description and the originals it transfers.
 */
export function choiceImpact(
  preview: SyncPreview,
  choice: SyncChoice,
): ChoiceImpact {
  const totals = preview.totals;
  const base = {
    onlyHere: totals.local_only,
    onlyServer: totals.server_only,
    restored: totals.deleted_here,
    conflicts: totals.deleted_on_server + totals.different,
    pending: preview.local.pending_changes,
  };
  switch (choice) {
    case "take-local":
      return {
        ...base,
        replaced: totals.server_only + totals.deleted_here + totals.different,
        upload: preview.transfers.upload,
        download: none,
      };
    case "take-server":
      return {
        ...base,
        replaced:
          totals.local_only + totals.deleted_on_server + totals.different,
        upload: none,
        download: preview.transfers.download,
      };
    default:
      return {
        ...base,
        replaced: 0,
        upload: preview.transfers.upload,
        download: preview.transfers.download,
      };
  }
}

/**
 * Whether a choice replaces data and therefore needs an explicit confirmation.
 * @param choice The choice.
 * @returns True for "take local" and "take server".
 */
export function replaces(choice: SyncChoice): boolean {
  return choice === "take-local" || choice === "take-server";
}

/** What the navigation shows about sync. */
export type SyncIndicatorState =
  | "synchronized"
  | "syncing"
  | "offline"
  | "paused"
  | "compare"
  | "update"
  | "error"
  | "notConnected";

/**
 * Summarize the sync status for the navigation.
 * @param status The sync status.
 * @returns The state, or null when this device is neither paired nor connected.
 */
export function syncIndicator(status: SyncStatus): SyncIndicatorState | null {
  const binding = status.binding;
  if (!status.credential.credential && !binding) return null;
  if (status.job?.state === "running" || status.replacement) return "syncing";
  if (!binding) return "notConnected";
  if (needsComparison(status)) return "compare";
  // A credential kept in memory only is gone after a restart: pairing again is needed.
  if (!status.credential.credential) return "error";
  if (binding.state === "locked") return "update";
  if (binding.state === "paused")
    return binding.reason === "user" ? "paused" : "error";
  const automatic = status.automatic;
  if (automatic?.running) return "syncing";
  const outcome = automatic?.last_run?.outcome;
  if (outcome === "interrupted") return "offline";
  if (outcome === "unavailable") return "syncing";
  return "synchronized";
}

/** The controls of a connection that needs no comparison. */
export interface SyncControls {
  /** "Sync now" is possible. */
  run: boolean;
  pause: boolean;
  /** Resume after a user pause, or retry after a stop that needs no comparison. */
  resume: "resume" | "retry" | null;
}

/**
 * Decide which run controls a connection offers (pause and resume rules of the sync client).
 * @param status The sync status.
 * @returns The controls; none without a usable connection or while only a comparison helps.
 */
export function syncControls(status: SyncStatus): SyncControls {
  const binding = status.binding;
  if (!binding || !status.credential.credential || needsComparison(status))
    return { run: false, pause: false, resume: null };
  if (binding.state === "active")
    return { run: true, pause: true, resume: null };
  return {
    run: false,
    pause: false,
    resume:
      binding.state === "paused" && binding.reason === "user"
        ? "resume"
        : "retry",
  };
}
