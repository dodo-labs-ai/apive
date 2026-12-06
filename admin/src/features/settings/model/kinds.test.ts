import { expect, test } from "vitest";
import { kindDescription, withoutAModel } from "./kinds";

test("only a server with the Memory module writes memories with the generation model", () => {
  expect(kindDescription("generation", true)).toBe("Reads source content and writes memories.");
  expect(withoutAModel("generation", true)).toBe("Until one is set up, a source sync stores content but writes no memories.");
  expect(kindDescription("generation", false)).toBe("Not used by the open-source edition, which writes no memories.");
  expect(withoutAModel("generation", false)).toBeNull();
  expect(withoutAModel("embedding", false)).toBe("Until one is set up, search ranks by matching words.");
});
