import { expect, test } from "vitest";
import {
  bindingDescription,
  choiceImpact,
  needsComparison,
  replaces,
  syncErrorKey,
} from "../../src/components/syncPresentation";
import { syncPreview, syncStatus } from "../helpers/sync";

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
