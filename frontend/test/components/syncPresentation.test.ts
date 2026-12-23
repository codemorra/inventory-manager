import { expect, test } from "vitest";
import {
  bindingDescription,
  choiceImpact,
  needsComparison,
  replaces,
  syncControls,
  syncErrorKey,
  syncIndicator,
} from "../../src/components/syncPresentation";
import type { SyncAutomatic, SyncBinding } from "../../src/types/sync";
import { syncJob, syncPreview, syncStatus } from "../helpers/sync";

const binding = {
  origin: "https://sync.example",
  account_data: { id: "data-1", generation: 1 },
  device_id: "device-1",
  state: "active" as const,
  reason: null,
  missing: null,
  position: 3,
  rejoin: false,
};

test("each choice counts what it replaces and transfers", () => {
  const preview = syncPreview(
    {
      equal: 5,
      local_only: 1,
      server_only: 2,
      deleted_here: 3,
      deleted_on_server: 4,
      different: 6,
    },
    {
      transfers: {
        upload: { files: 1, bytes: 10 },
        download: { files: 2, bytes: 20 },
      },
    },
  );
  expect(choiceImpact(preview, "take-local")).toMatchObject({
    replaced: 2 + 3 + 6,
    upload: { files: 1, bytes: 10 },
    download: { files: 0, bytes: 0 },
  });
  expect(choiceImpact(preview, "take-server")).toMatchObject({
    replaced: 1 + 4 + 6,
    upload: { files: 0, bytes: 0 },
    download: { files: 2, bytes: 20 },
  });
  expect(choiceImpact(preview, "merge")).toMatchObject({
    replaced: 0,
    onlyHere: 1,
    onlyServer: 2,
    restored: 3,
    conflicts: 4 + 6,
  });
  expect(
    ["take-local", "take-server", "merge", "connect"].map((choice) =>
      replaces(choice as never),
    ),
  ).toEqual([true, true, false, false]);
});

test("a comparison is needed when paired without a usable binding", () => {
  expect(needsComparison(syncStatus())).toBe(true);
  expect(needsComparison(syncStatus({ binding }))).toBe(false);
  expect(
    needsComparison(
      syncStatus({
        binding: {
          ...binding,
          state: "paused",
          reason: "generation-changed",
          rejoin: true,
        },
      }),
    ),
  ).toBe(true);
  expect(
    needsComparison(
      syncStatus({
        credential: {
          storage: "memory",
          persistent: false,
          protected: false,
          credential: null,
        },
      }),
    ),
  ).toBe(false);
});

test("states, reasons and error codes map to explanations, unknown ones to a generic text", () => {
  expect(bindingDescription(binding)).toEqual({
    state: "sync.states.active",
    reason: null,
  });
  expect(
    bindingDescription({ ...binding, state: "paused", reason: "unauthorized" }),
  ).toEqual({
    state: "sync.states.paused",
    reason: "sync.reasons.unauthorized",
  });
  expect(
    bindingDescription({
      ...binding,
      state: "paused",
      reason: "replay-mismatch",
    }).reason,
  ).toBe("sync.reasons.other");
  expect(
    bindingDescription({
      ...binding,
      state: "locked",
      reason: "client-update-required",
    }).reason,
  ).toBe("sync.locks.client-update-required");
  expect(
    bindingDescription({ ...binding, state: "locked", reason: "new-lock" })
      .reason,
  ).toBe("sync.reasons.locked");
  // Paired again: the binding is still active until a run pauses it.
  expect(bindingDescription({ ...binding, rejoin: true })).toEqual({
    state: "sync.states.paused",
    reason: "sync.reasons.device-mismatch",
  });
  expect(syncErrorKey("pairing_code_invalid")).toBe(
    "sync.errors.pairing_code_invalid",
  );
  expect(syncErrorKey("something_new")).toBe("sync.errors.unknown");
  expect(syncErrorKey(undefined)).toBe("sync.errors.unknown");
});

const automatic: SyncAutomatic = {
  enabled: true,
  running: false,
  next_run: null,
  last_run: null,
  backoff: null,
};

/**
 * Build the status of a connected device.
 * @param changes Binding members that differ.
 * @param running Members of the automatic sync that differ.
 * @returns The status.
 */
function connected(
  changes: Partial<SyncBinding> = {},
  running: Partial<SyncAutomatic> = {},
) {
  return syncStatus({
    binding: { ...binding, ...changes },
    automatic: { ...automatic, ...running },
  });
}

/**
 * The result of a run that ended with an outcome.
 * @param outcome The outcome.
 * @returns The last run.
 */
function lastRun(outcome: string) {
  return {
    outcome,
    code: outcome === "synchronized" ? null : "transport",
    sent: 0,
    applied: 0,
    uploaded: 0,
    downloaded: 0,
    cases: 0,
    finished_at: "2030-01-01T10:00:00.000Z",
  };
}

test("the navigation state follows credential, binding and the last run", () => {
  const unpaired = syncStatus({
    credential: { ...syncStatus().credential, credential: null },
  });
  expect(syncIndicator(unpaired)).toBeNull();
  expect(syncIndicator(syncStatus())).toBe("notConnected");
  expect(syncIndicator(syncStatus({ job: syncJob() }))).toBe("syncing");
  expect(syncIndicator(connected())).toBe("synchronized");
  expect(syncIndicator(connected({}, { running: true }))).toBe("syncing");
  expect(
    syncIndicator(connected({}, { last_run: lastRun("interrupted") })),
  ).toBe("offline");
  expect(
    syncIndicator(connected({}, { last_run: lastRun("synchronized") })),
  ).toBe("synchronized");
  expect(syncIndicator(connected({ state: "paused", reason: "user" }))).toBe(
    "paused",
  );
  expect(
    syncIndicator(connected({ state: "paused", reason: "replay-mismatch" })),
  ).toBe("error");
  expect(
    syncIndicator(
      connected({
        state: "paused",
        reason: "generation-changed",
        rejoin: true,
      }),
    ),
  ).toBe("compare");
  expect(
    syncIndicator(
      connected({ state: "locked", reason: "server-update-required" }),
    ),
  ).toBe("update");
  // Bound, but the credential kept in memory is gone after a restart.
  expect(
    syncIndicator(
      syncStatus({
        credential: { ...syncStatus().credential, credential: null },
        binding,
      }),
    ),
  ).toBe("error");
});

test("controls follow the pause and resume rules", () => {
  expect(syncControls(syncStatus())).toEqual({
    run: false,
    pause: false,
    resume: null,
  });
  expect(syncControls(connected())).toEqual({
    run: true,
    pause: true,
    resume: null,
  });
  expect(syncControls(connected({ state: "paused", reason: "user" }))).toEqual({
    run: false,
    pause: false,
    resume: "resume",
  });
  for (const stopped of [
    { state: "paused" as const, reason: "unauthorized" },
    { state: "paused" as const, reason: "original-missing" },
    { state: "paused" as const, reason: "sequence-mismatch" },
    { state: "locked" as const, reason: "client-update-required" },
  ])
    expect(syncControls(connected(stopped)).resume).toBe("retry");
  // Only a comparison resumes a rejoin.
  expect(
    syncControls(
      connected({ state: "paused", reason: "unknown-device", rejoin: true }),
    ),
  ).toEqual({ run: false, pause: false, resume: null });
});
