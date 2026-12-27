# Single sign-on

PitStop signs people in through any OpenID Connect provider. Try the flow with
the built-in dummy provider first, then point the same settings at a real one.

Whichever provider you use, **signing in is not the same as being let in**. A
new account waits at `/pending` until an administrator approves it at
`/admin/users`.

---

## Try it with the dummy provider

It needs a local database with the demo data:

```bash
export DATABASE_URI=postgresql://...          # a local, empty database
python -m scripts.migrate
python -m scripts.seed_demo

export AUTH_MODE=mock
export ALLOW_MOCK_SSO=1
export SESSION_SECRET=$(python -c "import secrets;print(secrets.token_urlsafe(32))")
export SESSION_HTTPS_ONLY=0                   # plain http on localhost
python -m web
```

Open `/login`, choose **Continue with single sign-on**, and pick someone:

| Identity | What happens |
|---|---|
| Demo Admin | Reaches the dashboard and the People page |
| Demo Member | Reaches the dashboard, not the People page |
| New Starter | Lands in the waiting room until Demo Admin approves them |
| Anyone you type in | The same as New Starter |

Demo Admin and Demo Member are approved because the demo data says so. Without
`seed_demo` they wait like everybody else, and nobody can approve them.

The provider page is a simulation. It never asks for a password, and it lets
anyone be anyone. So:

- It needs both `AUTH_MODE=mock` and `ALLOW_MOCK_SSO=1`, and your own
  `SESSION_SECRET`.
- It refuses to run on a serverless host, whatever else is set.
- It cannot create an administrator, even if someone types `ADMIN_EMAIL`.
- Every page says **Demo sign-on** while it is on.

Do not turn it on anywhere other people can reach.

---

## Switch to a real provider

Register PitStop with the provider as a **web application** that has a client
secret and uses the authorization code flow. Its redirect URI is:

```
https://your-host/auth/callback
```

It must match exactly, with no trailing slash. Then set:

```bash
AUTH_MODE=oidc                  # or google
OIDC_ISSUER=...                 # see the table
OIDC_CLIENT_ID=...
OIDC_CLIENT_SECRET=...
OIDC_PROVIDER_NAME=Okta         # the words on the button
OIDC_REDIRECT_URI=https://your-host/auth/callback
ADMIN_EMAIL=you@example.com
SESSION_SECRET=...              # as above, and keep it stable
SESSION_HTTPS_ONLY=1
```

Unset `ALLOW_MOCK_SSO`. Changing `AUTH_MODE` signs everyone out, so a leftover
dev or demo session is worth nothing afterwards. Changing only `OIDC_ISSUER`
does not. Change `SESSION_SECRET` as well when you move between providers.

| Provider | `OIDC_ISSUER` | Where the redirect URI goes |
|---|---|---|
| Google | leave unset | *Authorised redirect URIs*. Full steps in [google-oauth.md](google-oauth.md) |
| Okta | `https://your-org.okta.com`, or `https://your-org.okta.com/oauth2/default` for the default custom authorization server | *Sign-in redirect URIs* |
| Entra ID | `https://login.microsoftonline.com/<tenant-id>/v2.0` | *Authentication → Web → Redirect URIs* |
| Auth0 | `https://your-tenant.us.auth0.com` (your tenant's domain) | *Allowed Callback URLs* |
| Keycloak | `https://your-keycloak/realms/<realm>` | *Valid redirect URIs*, with *Client authentication* on |

To check an issuer, open `<issuer>/.well-known/openid-configuration`. It should
return JSON. PitStop reads the endpoints from it, and checks each token against
the `issuer` value inside it. Auth0's value ends in a slash. That is expected:
leave the slash off `OIDC_ISSUER` and the check still passes.

### Claims to check

| Claim | Used for |
|---|---|
| `sub` | The account's identity. Required, and must never change for a person |
| `email` | Shown to the administrator, and compared with `ADMIN_EMAIL` |
| `email_verified` | Must be `true` before `ADMIN_EMAIL` is trusted |
| `name` | Shown in the app. Optional |

`openid email profile` is the default scope list and covers all four. If the ID
token has no `email`, or does not say whether it is verified, PitStop asks the
provider's userinfo endpoint.

A missing `email_verified` is accepted only from Google. From anyone else it
counts as unverified. The person can still sign in, but lands in the waiting
room even if their address is `ADMIN_EMAIL`.

### Notes for each provider

**Okta.** With the authorization code flow Okta can leave claims out of the ID
token and return them from userinfo instead, which is why PitStop looks there. If you use a
custom authorization server, make sure its access policy covers this app.

**Entra ID.** Use your tenant ID. `common` and `organizations` do not work here:
their configuration gives the issuer as a template containing `{tenantid}`,
which never equals the issuer in a real token.

Entra ID does not list `email_verified` among its claims, and Microsoft warns
that `email` can be changed and should not be used for authorization. The
consequence is that **`ADMIN_EMAIL` cannot make the first administrator**. Sign
in once, then follow the next section.

**Auth0.** Create a *Regular Web Application*. Someone who signs up with a
password has `email_verified: false` until they confirm the address.

**Keycloak.** `email_verified` says whether the user's address is marked as
verified in the realm. Make sure the owner's is before their first sign-in.

### Making the first administrator by hand

Do this when the owner has signed in and is stuck in the waiting room. Find the
row first and check that it is really them:

```sql
SELECT subject, email, name, created_at FROM web_users WHERE approved_at IS NULL;
```

Then approve it by `subject`. An address could belong to more than one row.

```sql
UPDATE web_users
   SET role = 'admin', approved_at = now(), approved_by = 'manual'
 WHERE subject = '<subject from above>';
```

It takes effect on their next page load. After that, approve everyone else at
`/admin/users`.

---

## Sources

- [Okta: authorization servers](https://developer.okta.com/docs/concepts/auth-servers/)
  and [claims missing from the ID token](https://support.okta.com/help/s/article/Claims-are-missing-from-ID-Token?language=en_US)
- [Entra ID: OpenID Connect](https://learn.microsoft.com/en-us/entra/identity-platform/v2-protocols-oidc)
  and [the `email` claim](https://learn.microsoft.com/en-us/entra/identity-platform/optional-claims-reference)
- [Auth0: OpenID Connect discovery](https://auth0.com/docs/get-started/applications/configure-applications-with-oidc-discovery)
- [Keycloak: OpenID Connect endpoints](https://www.keycloak.org/securing-apps/oidc-layers)
