# Public onboarding and patch publication

These features are implemented but disabled until configured. They do not create
a GitHub App, Stripe product, Marketplace listing or public legal policy for you.
Apply schema migrations before starting the new API and worker versions:

```bash
python -c "from storage.db import run_migrations; run_migrations()"
```

The migrations create account, credential, OAuth state, abuse-window, billing-event
and patch-publication tables, and add installation identity and publication-policy
columns. Existing tenant keys and installation mappings continue to work. Take a
database backup and use the existing release/rollback procedure before rollout.

## GitHub installation and sign-in

1. Configure the GitHub App with repository contents **write**, pull requests
   **write**, commit statuses **write**, metadata **read**, and organization members
   **read** for verification of organization administrators. Subscribe to installation,
   pull request and issue comment events. Keep fork reviews disabled.
2. Set its webhook URL to `https://YOUR_HOST/github/webhook` and supply the same
   `GITHUB_WEBHOOK_SECRET` to the API. Set OAuth callback and setup URLs to
   `https://YOUR_HOST/`. The setup redirect supplies an installation ID; it never
   establishes ownership by itself.
3. Set `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_SLUG`,
   `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`. Inject secrets through the deployment
   secret manager. Configure a valid `BYOK_ENCRYPTION_KEY` for short-lived PKCE
   verifier storage. All API instances must share the database and encryption keys.
4. Set `PUBLIC_BASE_URL`, `PUBLIC_TERMS_URL`, `PUBLIC_PRIVACY_URL` to absolute HTTPS
   URLs and `PUBLIC_ABUSE_CONTACT` to an operator-monitored contact. Set
   `USE_CONTAINERIZED_GATE=true` on workers. The API may keep this false because
   it does not execute reviews or mount the Docker socket. Finally enable
   `PUBLIC_ONBOARDING_ENABLED=true`.
5. Install the App, return to Account, accept policies, and sign in. The API checks
   the user-access-token installation list and verifies personal account ownership
   or active organization administrator membership. A one-use state, a browser-bound
   HttpOnly/Secure/SameSite cookie and PKCE protect the exchange. The user token is
   discarded. The credential is returned once with `Cache-Control: no-store` and
   only its SHA-256 hash is persisted. OAuth codes must be redacted from reverse
   proxy access logs; the page clears them from the address bar.

New public installations use the immutable GitHub account ID as the tenant ID.
Existing operator mappings are preserved, but custom/shared mappings cannot be
claimed by a self-serve installation owner. Public accounts cannot submit local
filesystem repositories through `POST /debates`; use the verified PR webhook path.
Rotate a self-serve key through `POST /account/keys/rotate`; every previous
self-serve key for the tenant is revoked in the same transaction. Environment
keys remain operator-managed and must be removed from the environment to revoke.

Marketplace discovery uses the same install/sign-in path. Create the listing in
the App owner's GitHub account with support, pricing, terms and privacy links.
Select a listing/payment model consistent with external Stripe billing and current
GitHub requirements. Listing approval and publication are not automated here.

## Quotas and billing

Defaults are 25 reviews per UTC calendar month and two queued/running reviews for
Free; 500/month and eight queued/running for Pro. Configure
`FREE_MONTHLY_REVIEWS`, `FREE_CONCURRENT_REVIEWS`, `PRO_MONTHLY_REVIEWS` and
`PRO_CONCURRENT_REVIEWS` on every API instance. Accepted reviews consume monthly
quota even if execution later fails; failed queue transactions consume nothing.
Usage does not reset on key rotation, cancellation, upgrade or reinstall. An
account row lock serializes queue admission across API instances on PostgreSQL;
SQLite serializes writes and is intended for development.

Create a recurring Pro price in Stripe and configure `STRIPE_SECRET_KEY`,
`STRIPE_PRO_PRICE_ID` and `STRIPE_WEBHOOK_SECRET`. The adapter pins
`STRIPE_API_VERSION` (default `2026-11-18.endive`); align the webhook endpoint's
event version. Configure the Customer Portal for payment method updates and
subscription cancellation. Redirect URLs are server-configured. There is no
client-supplied price, customer ID, return URL or tenant ID in checkout requests.

Register `https://YOUR_HOST/billing/webhook` for:

- `checkout.session.completed`
- `customer.subscription.created`
- `customer.subscription.updated`
- `customer.subscription.deleted`

Signatures use the raw bounded request body and a five-minute tolerance. Event IDs
are deduplicated; current subscriptions are fetched after acquiring the tenant's
lock, so delayed events cannot restore stale access. Only the configured price on
an `active` or `trialing` subscription grants Pro. Other states fall back to Free.
Checkout reuses an open session and refuses to create a second subscription while
one is recorded. The success redirect does not grant access. Price, tax, refund
and cancellation terms are operator decisions and must be visible before payment.

## Abuse and privacy controls

Public sign-in and billing creation use persistent fixed-window rate limits;
normal authenticated request throttling remains per-process. The quota transaction
is authoritative for paid work admission. Configure TLS, request-body limits,
connection limits and distributed perimeter throttling on the public proxy.
Only trust forwarding headers from that proxy: the app uses the ASGI client
address for signup limiting, never a caller-provided `X-Forwarded-For` header.

An admin key can suspend a tenant with
`POST /admin/accounts/{tenant_id}/status` and `{"suspended": true}`. This denies
authentication, new queue admissions and queued worker starts; an already executing
debate may finish. Use operator incident procedures for immediate worker shutdown.

The privacy policy must accurately disclose storage of code/review text, model
provider processing, GitHub writes, billing processing, backup retention and
operator contacts. Tenant data is **not automatically added to retrieval or
training**. The quality tooling requires an explicit operator-supplied manifest and
permission to use each record.

`POST /account/delete` requires the exact tenant ID in `confirmation`, no active
reviews or unresolved publications, and canceled billing. It deletes debate text,
rounds, workflow events, stored patches, self-serve credentials and installation
mappings. A disabled account tombstone, usage and billing identifiers remain for
abuse prevention/accounting; backups follow the published operator retention
policy. Stripe accounting records and already-published GitHub comments/commits
are not erased by this endpoint. Deleted accounts cannot self-reactivate. Tenant
review data remains accessible through the existing authenticated debate API until
deletion; store any desired export beforehand.

## Apply-and-merge rollout

Set `apply_patch: true` on the base branch's `janus.yaml`. Enable `auto_merge`
separately and use trusted branch/author restrictions. The PR branch cannot grant
itself publication or merge privileges. The worker persists a bounded proposal
(target source plus new Python counterexample files), checks the live PR head,
then uses `createCommitOnBranch` with `expectedHeadOid` for an atomic update.
It blocks publication if the base commit changed or the PR modifies `janus.yaml`.

The published commit is downloaded and the full deterministic container gate runs
with the checkout mounted read-only. Each confirmed counterexample must also
execute and pass explicitly. A failed gate leaves the PR open.
A successful gate authorizes only that SHA for the GitHub merge endpoint. Human
review requirements still block publication and merge. Branch protection can still
reject a merge. Review outcome and publication outcome are separate API fields.

Workers resume interrupted publications after the active worker's lease
expires. A lost GitHub response queues immediate reconciliation. The worker
checks that the current PR head is a direct child of the reviewed SHA and that
its publication message, changed paths, and file bytes match the stored
proposal. It revalidates that exact commit before reporting success or trying an
opted-in merge. If bounded read retries cannot confirm a match, Janus marks the
publication blocked and leaves the PR open. A subsequent review can propose a
new fix for the current head.

Before public launch, run the workflow in an installed test App and Stripe test
mode: ownership denial, revoked keys, concurrent quota exhaustion, moved PR head,
failed published gate, protected-branch refusal, duplicate/out-of-order billing
events, payment failure, cancellation and deletion. These live checks are pending;
the automated suites mock provider calls and do not charge customers or merge PRs.

Provider contracts: [GitHub commit mutation](https://docs.github.com/en/graphql/reference/commits),
[GitHub user authorization](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app),
[Stripe Checkout](https://docs.stripe.com/api/checkout/sessions/create),
[Stripe Customer Portal](https://docs.stripe.com/api/customer_portal/sessions/create).
