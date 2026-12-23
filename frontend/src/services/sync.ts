import { request } from "./api";
import type {
  SyncCase,
  SyncCaseChoice,
  SyncCaseChoices,
  SyncChoice,
  SyncIntegrityReport,
  SyncJob,
  SyncNumbers,
  SyncPreview,
  SyncStatus,
} from "../types/sync";

/**
 * Load the sync state of this installation (never the credential secret).
 * @param signal Optional cancellation when the view is dismissed.
 * @param followingJob A confirmed choice is running that may replace this installation's data;
 *   the caller then handles `application_data_changed` instead of the global reload prompt.
 * @returns Credential, binding, counts, kept preview and last confirmation job.
 * @throws {ApiError} When the backend rejects the request, or with `application_data_changed`
 *   once the data of this installation was replaced.
 */
export function readSyncStatus(
  signal?: AbortSignal,
  followingJob = false,
): Promise<SyncStatus> {
  return request("/sync/status", signal ? { signal } : {}, followingJob);
}

/**
 * Pair this installation with a sync server using a one-time pairing code.
 * @param origin The server origin, `https://host[:port]`.
 * @param code The pairing code from the server operator.
 * @param name The device name shown to the operator.
 * @returns Completion once the credential is stored.
 * @throws {ApiError} With the pairing error code, for example `pairing_code_invalid`.
 */
export async function pairDevice(
  origin: string,
  code: string,
  name: string,
): Promise<void> {
  await request("/device-credential/pair", {
    method: "POST",
    body: JSON.stringify({ origin, code, name }),
  });
}

/**
 * Compare the local data with the paired server's and keep the preview for 30 minutes.
 * @returns The counts, transfers and choices of the comparison.
 * @throws {ApiError} When not paired, already connected, busy or the server cannot be asked.
 */
export function compareSyncData(): Promise<SyncPreview> {
  return request("/sync/comparison", { method: "POST" });
}

/**
 * Start carrying out a choice of the kept preview; the result appears in the status.
 * @param id The preview identity.
 * @param choice The confirmed choice.
 * @returns The started background job.
 * @throws {ApiError} When the preview expired or the choice is not offered.
 */
export function confirmSyncComparison(
  id: string,
  choice: SyncChoice,
): Promise<SyncJob> {
  return request(`/sync/comparison/${encodeURIComponent(id)}/confirm`, {
    method: "POST",
    body: JSON.stringify({ choice }),
  });
}

/**
 * Remove the binding and the device credential; local data and conflicts stay.
 * @returns The status after disconnecting.
 * @throws {ApiError} When sync work runs or the credential cannot be removed.
 */
export function disconnectSync(): Promise<SyncStatus> {
  return request("/sync/disconnect", { method: "POST" });
}

/**
 * Start a sync run now, regardless of a backoff.
 * @returns The status after requesting the run.
 * @throws {ApiError} When not connected or synchronization is stopped.
 */
export function runSync(): Promise<SyncStatus> {
  return request("/sync/run", { method: "POST" });
}

/**
 * Stop automatic sync until it is resumed; a running run finishes.
 * @returns The status after pausing.
 * @throws {ApiError} When not connected or synchronization is stopped for another reason.
 */
export function pauseSync(): Promise<SyncStatus> {
  return request("/sync/pause", { method: "POST" });
}

/**
 * Resume automatic sync and run at once; also retries after a stop that needs no comparison.
 * @returns The status after resuming.
 * @throws {ApiError} When not connected or only a comparison resumes the connection.
 */
export function resumeSync(): Promise<SyncStatus> {
  return request("/sync/resume", { method: "POST" });
}

/**
 * List the stored conflicts with their latest decision and the objects they name.
 * @param signal Optional cancellation when the view is dismissed.
 * @returns Open and resolved conflicts of the connection and earlier conflicts.
 */
export function readSyncCases(signal?: AbortSignal): Promise<SyncCase[]> {
  return request("/sync/cases", signal ? { signal } : {});
}

/**
 * List the local objects that cannot be sent as they are.
 * @param signal Optional cancellation when the view is dismissed.
 * @returns The integrity reports, oldest first.
 */
export function readSyncIntegrityReports(
  signal?: AbortSignal,
): Promise<SyncIntegrityReport[]> {
  return request("/sync/integrity-reports", signal ? { signal } : {});
}

/**
 * Load the choices of an open conflict with the numbers and copy IDs each would use.
 * @param caseId The conflict.
 * @returns The choices at the conflict's current version.
 * @throws {ApiError} When the conflict is not open on the current connection.
 */
export function readSyncCaseChoices(caseId: string): Promise<SyncCaseChoices> {
  return request(`/sync/cases/${encodeURIComponent(caseId)}/choices`);
}

/** A decision as the choices offered it. */
export interface SyncDecision {
  case_version: number;
  choice: SyncCaseChoice;
  numbers: SyncNumbers;
  new_ids?: Record<string, string>;
  order_key?: string;
}

/**
 * Queue a decision on an open conflict; it is sent with the next run.
 * @param caseId The conflict.
 * @param decision The version decided on, the choice and the numbers and copy IDs shown.
 * @returns The conflict with its pending decision.
 * @throws {ApiError} When the conflict changed, a decision waits already or the choice is not possible.
 */
export function resolveSyncCase(
  caseId: string,
  decision: SyncDecision,
): Promise<SyncCase> {
  return request(`/sync/cases/${encodeURIComponent(caseId)}/resolution`, {
    method: "POST",
    body: JSON.stringify(decision),
  });
}

/**
 * Delete an earlier conflict and release the files it kept.
 * @param caseId The earlier conflict.
 * @returns Completion once deleted.
 * @throws {ApiError} When it belongs to the current connection or is gone.
 */
export async function dismissSyncCase(caseId: string): Promise<void> {
  await request(`/sync/cases/${encodeURIComponent(caseId)}`, {
    method: "DELETE",
  });
}
