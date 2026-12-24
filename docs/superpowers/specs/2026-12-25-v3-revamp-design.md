# PitStop v3: interface, SSO, portable infrastructure

Date: 2026-12-25. Status: approved for build (scope delegated by the owner).

## Why

The app works, but three things hold it back. The interface is two
stylesheets arguing with each other, with body text as small as 8px. Sign-in
only knows Google, and there is no way to exercise an SSO flow without a real
provider. And everything runs on Vercel plus GitHub Actions, so the bots have
nowhere to live and moving host means starting again.

## Goals

- One visual system, used by every page, in light, dark and on a phone.
- An SSO flow that can be tried today with a dummy provider and swapped for a
  real one by changing environment variables.
- The same container image deployable to AWS, Cloudflare or a self-hosted box
  by changing one word.
- A pipeline that is green when the code is good.

## Non-goals

React or a front-end build step. Document uploads. Multi-tenancy. SAML.
Applying anything to a live cloud account or to the shared database.

## Anti-goals

- A dummy SSO that could ever let a stranger into production.
- A host switch that destroys the previous host's infrastructure.
- A deploy that breaks renewals because a migration has not been applied yet.

## Approaches considered

**Interface.** (a) React + shadcn/ui; (b) Tailwind over Jinja; (c) Jinja with
token CSS. Chosen: (c). (a) replaces a tested server-rendered app and adds a
build; (b) adds a build for what custom properties already do.

**Dummy SSO.** (a) a second bypass button; (b) an external mock IdP container;
(c) a simulated provider inside the app that issues a signed, single-use-window
code to the normal callback. Chosen: (c). (a) skips the code path real SSO will
use; (b) cannot be demonstrated without Docker.

**Infrastructure.** (a) one Terraform root with a `target` variable; (b) one
root and state per target behind a shared contract. Chosen: (b). With (a),
changing the variable plans the destruction of the other cloud.

## Design

### Interface

- `theme.css` owns tokens, base elements and primitives. `app.css` owns page
  layouts and introduces no colour. `workspace.css` goes away.
- System font stack. No request to Google Fonts. Nothing below 12px.
- Red, amber and green mean overdue, due soon and clear, and nothing else.
- Registration marks are drawn as number plates: the one decorative idea, and
  it makes a vehicle recognisable at a glance.
- Motion: presses respond on pointer-down (`scale(.97)`, 160ms), popovers
  150-200ms, dialogs and sheets up to 300ms, strong ease-out, only `transform`
  and `opacity`. Keyboard-initiated surfaces do not animate. Reduced motion,
  reduced transparency and increased contrast are each honoured.
- Dialogs use the native `<dialog>`. On a phone they become a bottom sheet that
  can be dragged away.

### SSO

- `AUTH_MODE` is `dev`, `google`, `oidc` or `mock`.
- `mock` needs `ALLOW_MOCK_SSO=1` as well, and is a blocking configuration
  error on any serverless host.
- Accounts are namespaced `mock|<persona>`, go through the same table and the
  same approval gate, and are never bootstrapped as admin, whatever their
  address. The development seed holds one pre-approved admin persona.
- An owner address is only trusted when the provider says it is verified. A
  missing claim counts as verified for Google alone.

### Infrastructure

- One image, three commands: web, bot, sweep.
- `infra/aws`, `infra/cloudflare` and `infra/selfhosted` accept the same names
  and publish the same outputs. `infra/Makefile` takes `TARGET=`.
- The sweep is off by default everywhere, because GitHub Actions runs it.
- CI validates every target. Nothing applies without a manual run.

### Extras

- Costs: amount, date and note per document, an optional amount when renewing,
  totals by year, document and vehicle.
- Calendar feed (one private link per person) and CSV export.
- Command palette on Cmd/Ctrl+K.
- A warning when the reminder sweep has not run recently, and a dry run that
  sends and records nothing.

## Constraints

- Code reaches production before its migration does. New tables must be
  optional at runtime.
- The repository is public: no addresses, project refs or real registrations.
- The database is shared with another project.
