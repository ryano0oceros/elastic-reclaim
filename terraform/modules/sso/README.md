# SSO module (placeholder - later phase)

**Status: not implemented. Nothing in this folder is wired into the root
module.** It exists so the SSO design decision is recorded where the
implementation will live.

Scoped as the subject of a dedicated follow-up write-up, together with team
memory - the two belong together, because shared recall is what turns
self-reported identity from a documented caveat into a data-leak vector.

## Why this is deferred

The PoC authenticates every developer with one shared bearer token, and
attributes usage via a self-reported `X-EIS-User` header that each
developer's generated config sends (see `scripts/dev-setup.sh`). That is
honor-system attribution: fine for a trusted internal pilot, unacceptable
for anything with per-user billing, quotas, or audit requirements.

## What self-reported identity does and does not block

Worth being precise, because the gap is narrower than it first appears and
the cheap alternatives cover most of it:

| Capability | Works today with the header? |
|---|---|
| Separate seeded/demo traffic from real usage | **Yes** - `seed-memory.py --user`, and the dashboards group on `user` |
| Per-user spend attribution on the dashboards | **Yes** - already in use |
| Scope memory recall to one developer's history | **Yes** - `term` filter on `user` |
| Prevent a caller setting `X-EIS-User: someone-else` | **No** - needs verified identity |
| Safely return *another* person's exchanges (team memory) | **No** - needs verified identity |

Only the last two require OIDC. Everything above them is why this is not
urgent for a single-tenant PoC.

## Decisions required before implementation

None of these are settled. Each blocks the work.

1. **A domain, and DNS control over it.** ALB OIDC requires an HTTPS
   listener, which requires an ACM certificate, which requires a domain
   whose DNS validation you can complete. This is the hard prerequisite and
   currently unmet.
2. **Which IdP.** No SSO method is currently available for testing. Options
   considered:
   - **AWS Cognito** (`authenticate-cognito`) - native to the existing
     account, no third-party signup, a user pool with two test users is
     enough to demonstrate chargeback. Least friction.
   - **Generic OIDC** via an Auth0 or Okta free developer tenant
     (`authenticate-oidc`) - more representative of what a reader would
     actually deploy, at the cost of an external account.
3. **How non-browser clients authenticate** (see the blocker below).
4. **Whether `PROXY_API_KEY` is retired or kept as break-glass.**

## The blocker that shapes the whole design

**ALB OIDC authenticates browser sessions by redirect.** An unauthenticated
request gets a 302 to the IdP's login page; after login the ALB sets a
session cookie and injects `x-amzn-oidc-identity` / `x-amzn-oidc-data`.

Both of this project's clients - OpenCode and the MCP client - send
`Authorization: Bearer <token>` and expect JSON. Neither follows a redirect
to a login page. **Attaching `authenticate-oidc` to a rule covering `/v1/*`
or `/mcp` breaks every API client immediately.**

So the implementation cannot be "turn on OIDC". It has to be a split:

- A **browser-reachable path** (dashboards, a future admin or consent UI for
  team-memory opt-in) behind `authenticate-oidc`, where the redirect flow is
  the correct behaviour.
- **`/v1/*` and `/mcp` staying on bearer auth**, with per-user credentials
  replacing the single shared token if attribution needs to be trustworthy
  for API traffic too.

A related correction to an earlier assumption: **AWS IAM users cannot be
used to log in here.** IAM identities and ALB OIDC are unrelated systems -
"authenticate as my IAM user" is not something the ALB can do. AWS-native
identity means a Cognito user pool, whose users are distinct from IAM users.

## Intermediate options, if verified identity is needed before OIDC lands

Both avoid TLS, a domain, and an IdP entirely:

- **Per-user bearer tokens.** Mint one token per developer (Terraform
  `for_each` over a developer list, stored in Secrets Manager) and map token
  to username *server-side* in the proxy. The client can no longer choose
  who it claims to be, because the identity is derived from the credential
  rather than a header. Roughly an hour of work; no infrastructure changes.
  This is the pragmatic answer for making seeded traffic genuinely
  unforgeable.
- **Separate seeding credential.** A narrower version of the above: one
  extra token pinned to a `seed` user, so demo traffic can never be
  attributed to a real developer.

## Planned design (unchanged, once the prerequisites exist)

1. **ALB `authenticate-oidc` listener action** in front of the forward
   action, pointed at the chosen IdP. Scoped by path condition to
   browser-reachable routes only - see the blocker above.
2. **Proxy reads `x-amzn-oidc-data`** (a JWT signed by the ALB) in
   preference to the self-reported `X-EIS-User` header, and **verifies the
   JWT signature** against the ALB's regional public key. Do not trust the
   header alone if the container port is ever reachable without the ALB.
3. **Keep the header path as a documented fallback** for local development
   and for MCP clients that cannot carry an interactive login - and be
   explicit in the docs that any request on that path is self-attested.
4. **Usage events** then carry a verified identity, making the per-user
   dashboards trustworthy for chargeback/showback.

## Files

- `variables.tf` - the interface the module will expose (commented out).
- `main.tf` - resource sketch (commented out).
