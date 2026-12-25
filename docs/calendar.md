# Calendar feed and CSV

`/calendar` gives each person a private link (`/calendar/<token>.ics`) that
Apple Calendar, Google Calendar and most others can subscribe to. `/fleet.csv`
downloads the fleet page as a spreadsheet and needs a normal sign-in.

## The link is a credential

A calendar app cannot sign in, so whoever has the link can read the feed: the
vehicle names, registrations, document names, expiry dates and which documents
are snoozed. Owners, policy numbers and snooze reasons are not in it.

The token is signed with `SESSION_SECRET` and names the account, the
`AUTH_MODE` and the moment the account was approved. Nothing is stored. The
account is read again on every fetch, and a bad, foreign or revoked link gets
the same 404 as a page that does not exist.

| To end | Do this |
| --- | --- |
| One person's link for good | Revoke their access at `/admin/users`, or remove the account |
| One person's link, and give them a new one | Revoke, then approve again. An admin needs another admin to do it |
| Every link | Change `SESSION_SECRET`. Everybody is signed out too |

A calendar app may keep the events it already has after the link stops.

## Logs

The link is in the request path. PitStop masks it in uvicorn's access log
(`/calendar/[link]`) and never writes it itself. It cannot mask the logs of
whatever is in front: Vercel, Cloudflare, a load balancer or a reverse proxy
records paths in its own request log. Treat those logs as holding live links.

## How often it updates

The feed asks for a refresh every 12 hours. Apple Calendar has its own setting
per subscription. Google decides for itself and can take a day. It also has to
be able to reach the app, so `localhost` or a private network will not work.

Behind a proxy that ends TLS, set `OIDC_REDIRECT_URI`: the link uses the same
address, and would otherwise start with `http://`.
