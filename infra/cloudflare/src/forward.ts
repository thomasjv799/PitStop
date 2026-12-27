/** True for `wrangler dev`, the only place plain http is expected. */
export function isLocal(url: URL): boolean {
  return url.hostname === "localhost" || url.hostname === "127.0.0.1";
}

/**
 * The request as the container should see it.
 *
 * TLS ends at Cloudflare, so the app only knows the scheme and the visitor's
 * address from headers, and it is told to believe them. Anything of that kind
 * the visitor sent is therefore dropped and replaced with what Cloudflare saw.
 * The host is left alone: the app builds its sign-in callback from it.
 */
export function forContainer(request: Request): Request {
  const url = new URL(request.url);
  const scheme = url.protocol.replace(":", "");

  const headers = new Headers(request.headers);
  for (const name of [...headers.keys()]) {
    if (name === "forwarded" || name === "x-real-ip" || name.startsWith("x-forwarded-")) {
      headers.delete(name);
    }
  }
  headers.set("X-Forwarded-Proto", scheme);
  // Set by Cloudflare itself; a visitor cannot supply it.
  const visitor = request.headers.get("CF-Connecting-IP");
  if (visitor) headers.set("X-Forwarded-For", visitor);

  url.protocol = "http:"; // inside Cloudflare the container speaks plain http
  // manual: redirects, and the cookies on them, belong to the browser.
  return new Request(new Request(url, request), { headers, redirect: "manual" });
}
