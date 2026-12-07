import { describe, expect, test } from "vitest";
import { canChangeMemoryGeneration, memoryGenerationOutcome } from "./memoryGeneration";

const turnedOn = (backfill: Parameters<typeof memoryGenerationOutcome>[0]["backfill"]) =>
  memoryGenerationOutcome({ source_id: "src", enabled: true, changed: true, backfill });

describe("memoryGenerationOutcome", () => {
  test("turning it off keeps the existing memories", () => {
    expect(memoryGenerationOutcome({ source_id: "src", enabled: false, changed: true, backfill: null })).toMatchObject({
      tone: "success",
      title: "Memory creation turned off",
    });
  });

  test("turning it on reports the items it creates memories from", () => {
    expect(turnedOn({ queued: true, document_count: 3, run_id: "run-1" }).description).toBe("Creating memories from 3 items.");
    expect(turnedOn({ queued: true, document_count: 1, job_id: "job-1" }).description).toBe("Creating memories from 1 item.");
  });

  test("a source with nothing synced yet needs no reprocess", () => {
    expect(turnedOn({ queued: false, document_count: 0, reason: "source_has_no_documents" }).tone).toBe("success");
  });

  test("a refused reprocess says when to process the items again", () => {
    const outcome = turnedOn({ queued: false, document_count: 4, reason: "source_run_active" });
    expect(outcome.tone).toBe("warning");
    expect(outcome.description).toContain("once the current sync finishes");
    expect(turnedOn({ queued: false, document_count: 4, reason: "unknown_reason" }).description).toContain("once it can run");
  });
});

test("only a workspace admin changes it", () => {
  expect(canChangeMemoryGeneration("owner")).toBe(true);
  expect(canChangeMemoryGeneration("workspace_admin")).toBe(true);
  expect(canChangeMemoryGeneration("member")).toBe(false);
  expect(canChangeMemoryGeneration(undefined)).toBe(false);
});
