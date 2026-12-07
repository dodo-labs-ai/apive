import { webcrypto } from "node:crypto";
import { describe, expect, it } from "vitest";
import { associatedData, sealToDevice, type EntryBinding } from "./sealedEntry";

/**
 * A known-answer vector shared with the device's tests
 * (tests/local_agent/test_sealed_token_entry.py): with this page's key pair and IV fixed,
 * the seal must equal what the device's scheme produces, byte for byte.
 */
const VECTOR = {
  devicePublicKey: "BL18c7iLLptM7aYgIrLai-Exk6W1btwm5994QuJM0LXrBgWtp72oOsaiuA1-MUBA-kf_Frg7rIXO2wFEUbt85xo",
  browserJwk: {
    kty: "EC",
    crv: "P-256",
    d: "ChssPU5fYHGCk6S1xtfo-QobLD1OX2BxgpOktcbX6Pk",
    x: "FgsGFRWeu99_1LEZTUKymGxrLMyteZUhuLMmKStkGbM",
    y: "k6IOEkrSpW7Op0-NroTY2R0PWsSjPyISJtFoHNElUso",
  },
  browserPublicKey: "BBYLBhUVnrvff9SxGU1CsphsayzMrXmVIbizJikrZBmzk6IOEkrSpW7Op0-NroTY2R0PWsSjPyISJtFoHNElUso",
  iv: "AAECAwQFBgcICQoL",
  ciphertext: "aU1e4ePPM44dFZKQWkGp-Etuyrc2L0HaHnQWw_HFHpghG6v2lLI",
};

const BINDING: EntryBinding = {
  keyJobId: "laj-vector",
  workspaceId: "ws-vector",
  sourceId: "src-vector",
  scope: "site",
  site: "jira https://jira.example.test",
};

describe("sealToDevice", () => {
  it("seals exactly as the device's scheme does", async () => {
    const subtle = webcrypto.subtle as unknown as SubtleCrypto;
    const privateKey = await subtle.importKey("jwk", VECTOR.browserJwk, { name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
    const publicKey = await subtle.importKey(
      "jwk",
      { ...VECTOR.browserJwk, d: undefined },
      { name: "ECDH", namedCurve: "P-256" },
      true,
      [],
    );

    const sealed = await sealToDevice(VECTOR.devicePublicKey, BINDING, { pat: "vector-token" }, {
      keyPair: { privateKey, publicKey },
      iv: Uint8Array.from({ length: 12 }, (_, index) => index),
    });

    expect(sealed).toEqual({ public_key: VECTOR.browserPublicKey, iv: VECTOR.iv, ciphertext: VECTOR.ciphertext });
  });

  it("draws a fresh key pair and IV for every entry", async () => {
    const first = await sealToDevice(VECTOR.devicePublicKey, BINDING, { pat: "token" });
    const second = await sealToDevice(VECTOR.devicePublicKey, BINDING, { pat: "token" });

    expect(first.public_key).not.toBe(second.public_key);
    expect(first.iv).not.toBe(second.iv);
    expect(JSON.stringify(first)).not.toContain("token\"");
  });

  it("binds the entry as canonical JSON with sorted keys", () => {
    expect(new TextDecoder().decode(associatedData({ ...BINDING, scope: "source", site: null }))).toBe(
      '{"key_job_id":"laj-vector","scope":"source","site":null,"source_id":"src-vector","workspace_id":"ws-vector"}',
    );
  });
});
