import { request } from "./api";
import type {
  SyncChoice,
  SyncJob,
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
