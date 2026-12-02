/**
 * The site a device token can be kept for, from the value of the type's `credential_site_field` (`GET /api/v1/genes`):
 * the URL's origin, with the scheme and host in lower case and a default port left out, for an http or https URL;
 * null for any other value, or one that does not parse as a URL.
 *
 * It mirrors the server's `credential_site()` in `memforge.local_agent.device_credentials`, with the WHATWG URL
 * parser's origin in place of Python's `urlsplit`. Configure uses it only before a Source runs on a computer, to offer
 * **Use it for** with the site's host, and, applied to a site the server reports, to compare the two in one form
 * (punycode hosts, compressed IPv6). It never decides where a token is stored: the sealed entry binds the site the
 * server reports for the saved Source (`execution.device.credential_site`), or keeps the token for that Source alone
 * where the server reports none, and the device derives the site again from the saved configuration and refuses a
 * binding that does not match. A value the two parsers read differently therefore never stores a token under a site
 * the server does not name.
 *
 * Example: `credentialSite("HTTPS://Jira.Example.TEST:443/browse")` returns `"https://jira.example.test"`.
 */
export function credentialSite(value: unknown): string | null {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value.trim());
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin : null;
  } catch {
    return null;
  }
}
