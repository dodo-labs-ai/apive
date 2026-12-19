import { readFileSync } from "node:fs";

/** The server's real `GET /genes` and config-schema answers, as the unit tests read them. */
export const FORMS = JSON.parse(readFileSync(new URL("../../src/test/fixtures/sourceTypeForms.json", import.meta.url), "utf8")) as {
  genes: unknown[];
  schemas: Record<string, unknown>;
};
