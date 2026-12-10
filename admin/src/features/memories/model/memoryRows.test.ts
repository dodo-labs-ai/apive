import { describe, expect, test } from "vitest";
import { makeMemory, makeRelatedMemory, makeRelation } from "@/test/memoryFixtures";
import { memoryRow, relationHints, searchHitRow, sourceName, sourceSummary } from "./memoryRows";

describe("relation hints", () => {
  test("count conflicts and point an updated memory to the newer one", () => {
    const relations = [
      makeRelation(),
      makeRelation({ counterpart: makeRelatedMemory({ memory_id: "mem-b" }) }),
      makeRelation({ label: "updates", role: "older", counterpart: makeRelatedMemory({ memory_id: "mem-newer" }) }),
    ];
    expect(relationHints("mem-a", relations)).toEqual([
      { kind: "conflicts", count: 2, target: "/memories/mem-a" },
      { kind: "updated", target: "/memories/mem-newer" },
    ]);
  });

  test("need nothing for the newer side of an update or the same knowledge", () => {
    const relations = [makeRelation({ label: "updates", role: "newer" }), makeRelation({ label: "equivalent" })];
    expect(relationHints("mem-a", relations)).toEqual([]);
  });
});

describe("memory rows", () => {
  test("carry project, access and sources from the admin listing", () => {
    const row = memoryRow(makeMemory({ visibility: "private" }));
    expect(row.context).toEqual({
      projectKey: "PAY",
      isPrivate: true,
      sources: [{ source_id: "src-handbook", source_type: "confluence", name: "Payroll handbook" }],
    });
    expect(row.target).toBe("/memories/mem-cutoff");
  });

  test("open the review a memory waits for", () => {
    expect(memoryRow(makeMemory({ status: "pending_review", open_review_id: "rev-9" })).target).toBe("/review/rev-9");
    expect(memoryRow(makeMemory({ status: "active" })).target).toBe("/memories/mem-cutoff");
  });

  test("from ranked search have no context and open the memory", () => {
    const row = searchHitRow({
      kind: "memory",
      memory_id: "mem-hit",
      memory_type: "procedure",
      summary: "Clear the blocker hint first.",
      relevance_score: 0.9,
      corroborated_by: 1,
      last_observed_at: "2026-09-29T08:00:00Z",
      freshness: "current",
      status: "pending_review",
      relations: [makeRelation()],
      score: 0.05,
      contributions: [],
    });
    expect(row).toMatchObject({
      kind: "memory",
      id: "mem-hit",
      context: null,
      supportCount: 1,
      seenAt: "2026-09-29T08:00:00Z",
      target: "/memories/mem-hit",
      relationHints: [{ kind: "conflicts", count: 1, target: "/memories/mem-hit" }],
    });
  });
});

describe("passage rows", () => {
  test("carry the passage and open each memory it holds", () => {
    const row = searchHitRow({
      kind: "passage",
      passage: {
        id: "psg-approvals",
        source_id: "src-handbook",
        title: "Confluence page\nTitle: Payroll handbook",
        heading_path: ["Payroll", "Approvals"],
        text: "A7 needs two approvers.",
        document_time: "2026-11-28T09:12:00Z",
        reference: "psg_psg-approvals",
        document_title: "Payroll guide",
        url: null,
        section: [],
      },
      memories: [
        {
          memory_id: "mem-approvers",
          memory_type: "convention",
          summary: "A7 needs two approvers.",
          relevance_score: 0.8,
          corroborated_by: 1,
          freshness: "current",
          status: "active",
          relations: [],
        },
      ],
      score: 0.09,
      contributions: [],
    });
    expect(row).toEqual({
      kind: "passage",
      id: "psg-approvals",
      title: "Confluence page\nTitle: Payroll handbook",
      headingPath: ["Payroll", "Approvals"],
      text: "A7 needs two approvers.",
      documentTime: "2026-11-28T09:12:00Z",
      memories: [{ id: "mem-approvers", summary: "A7 needs two approvers.", target: "/memories/mem-approvers" }],
    });
  });
});

describe("sources", () => {
  test("summarize as the first source and how many more", () => {
    const sources = makeMemory().sources!;
    expect(sourceSummary([...sources, ...sources])).toEqual({ first: sources[0], more: 1 });
    expect(sourceSummary([])).toBeNull();
  });

  test("fall back to a name for sources Apive records and to the type's display name", () => {
    const labels = { jira: "Jira" };
    expect(sourceName({ source_id: "user_memory", source_type: "user_memory", name: null }, labels)).toBe("Added manually");
    expect(sourceName({ source_id: "src-j", source_type: "jira", name: null }, labels)).toBe("Jira");
    expect(sourceName({ source_id: "src-x", source_type: "custom", name: null }, labels)).toBe("custom");
  });
});
