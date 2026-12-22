/** Only a plain origin can enter a terminal command. Plain HTTP is for local installations. */
export function cliOrigin(value: string): string | null {
  const address = value.trim();
  if (!/^https?:\/\/[a-z0-9.\-:[\]]+\/?$/i.test(address)) return null;
  try {
    const url = new URL(address);
    if (url.protocol !== "https:" && !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) return null;
    return url.origin;
  } catch {
    return null;
  }
}
