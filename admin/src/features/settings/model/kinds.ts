import type { ModelKind } from "./types";

/** The card title of each kind of model. */
export const KIND_TITLES: Record<ModelKind, string> = {
  generation: "Generation model",
  embedding: "Embedding model",
};

/** What each kind of model does, by whether the server has the Memory module, which alone writes memories. */
export function kindDescription(kind: ModelKind, hasMemory: boolean): string {
  if (kind === "embedding") return "Turns source content into vectors for search.";
  return hasMemory ? "Reads source content and writes memories." : "Not used by the open-source edition, which writes no memories.";
}

/** What Apive does without a model of each kind, said on the card while none is set up; `null` when nothing is missing. */
export function withoutAModel(kind: ModelKind, hasMemory: boolean): string | null {
  if (kind === "embedding") return "Until one is set up, search ranks by matching words.";
  return hasMemory ? "Until one is set up, a source sync stores content but writes no memories." : null;
}

/** The environment variable the server reads the API key of each kind of model from. */
export const KEY_VARIABLES: Record<ModelKind, string> = {
  generation: "APIVE_ENRICHMENT_API_KEY",
  embedding: "APIVE_EMBEDDING_API_KEY",
};

/** "Generation model", "Generation model and Embedding model". */
export function kindList(kinds: readonly ModelKind[]): string {
  return kinds.map((kind) => KIND_TITLES[kind]).join(" and ");
}
