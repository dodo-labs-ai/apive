/**
 * Sealed token entry, the browser's half (ADR 0058): a device Source's token
 * is sealed in this page to a one-time key its device made, so the server
 * relays it without holding it in plain form.
 *
 * The scheme is pinned in the design record and in
 * `memforge.local_agent.sealed_entry`, which opens what this seals:
 *
 * 1. ECDH P-256 between a fresh key pair of this page and the device's
 *    public key gives the raw 32-byte shared secret.
 * 2. HKDF-SHA256 derives an AES-256-GCM key from it, with the UTF-8 key job
 *    id as salt and, as info, the label `memforge device credential v1`
 *    followed by this page's and then the device's uncompressed public key.
 * 3. The token fields, as compact JSON, are sealed with a random 96-bit IV;
 *    the additional data is the canonical JSON of the entry's binding.
 *
 * Example: `await sealToDevice(key.public_key, binding, { pat: "…" })`
 * returns `{ public_key, iv, ciphertext }`, the `sealed` object of the
 * `credential_store` job.
 */

const INFO_LABEL = new TextEncoder().encode("memforge device credential v1");
const ECDH_P256 = { name: "ECDH", namedCurve: "P-256" } as const;

/** What a sealed token is for; the device builds the same binding from its job and refuses any other. */
export interface EntryBinding {
  keyJobId: string;
  workspaceId: string;
  sourceId: string;
  scope: "site" | "source";
  /** The type and origin, as `jira https://jira.example.com`, or null for a type that keeps each token per Source. */
  site: string | null;
}

/** The `sealed` object of a `credential_store` job, each part base64url without padding. */
export interface SealedToken {
  public_key: string;
  iv: string;
  ciphertext: string;
}

/** What the seal draws at random; a test fixes it to check the scheme against the device's. */
export interface SealRandomness {
  keyPair?: CryptoKeyPair;
  iv?: Uint8Array<ArrayBuffer>;
}

/** Whether this page may seal a token: WebCrypto exists only in a secure context, an https page or a loopback one. */
export function canSealTokens(): boolean {
  return globalThis.isSecureContext !== false && globalThis.crypto?.subtle !== undefined;
}

/** The binding's canonical JSON: keys sorted, no spaces, as the device builds it. */
export function associatedData(binding: EntryBinding): Uint8Array<ArrayBuffer> {
  const canonical = {
    key_job_id: binding.keyJobId,
    scope: binding.scope,
    site: binding.site,
    source_id: binding.sourceId,
    workspace_id: binding.workspaceId,
  };
  return new TextEncoder().encode(JSON.stringify(canonical));
}

export function toBase64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

export function fromBase64Url(text: string): Uint8Array<ArrayBuffer> {
  const base64 = text.replaceAll("-", "+").replaceAll("_", "/");
  const binary = atob(base64 + "=".repeat((4 - (base64.length % 4)) % 4));
  return Uint8Array.from(binary, (char) => char.charCodeAt(0));
}

function concat(...parts: Uint8Array[]): Uint8Array<ArrayBuffer> {
  const joined = new Uint8Array(parts.reduce((length, part) => length + part.length, 0));
  let offset = 0;
  for (const part of parts) {
    joined.set(part, offset);
    offset += part.length;
  }
  return joined;
}

/** Seals `secrets`, the token's fields by key, to the device's public key for the entry `binding` names. */
export async function sealToDevice(
  devicePublicKey: string,
  binding: EntryBinding,
  secrets: Record<string, string>,
  randomness: SealRandomness = {},
): Promise<SealedToken> {
  const subtle = globalThis.crypto.subtle;
  const deviceKeyBytes = fromBase64Url(devicePublicKey);
  const deviceKey = await subtle.importKey("raw", deviceKeyBytes, ECDH_P256, false, []);
  const keyPair = randomness.keyPair ?? (await subtle.generateKey(ECDH_P256, true, ["deriveBits"]));
  const browserKeyBytes = new Uint8Array(await subtle.exportKey("raw", keyPair.publicKey));
  const shared = await subtle.deriveBits({ name: "ECDH", public: deviceKey }, keyPair.privateKey, 256);
  const hkdfKey = await subtle.importKey("raw", shared, "HKDF", false, ["deriveKey"]);
  const aesKey = await subtle.deriveKey(
    {
      name: "HKDF",
      hash: "SHA-256",
      salt: new TextEncoder().encode(binding.keyJobId),
      info: concat(INFO_LABEL, browserKeyBytes, deviceKeyBytes),
    },
    hkdfKey,
    { name: "AES-GCM", length: 256 },
    false,
    ["encrypt"],
  );
  const iv = randomness.iv ?? globalThis.crypto.getRandomValues(new Uint8Array(12));
  const ciphertext = await subtle.encrypt(
    { name: "AES-GCM", iv, additionalData: associatedData(binding) },
    aesKey,
    new TextEncoder().encode(JSON.stringify(secrets)),
  );
  return { public_key: toBase64Url(browserKeyBytes), iv: toBase64Url(iv), ciphertext: toBase64Url(new Uint8Array(ciphertext)) };
}
