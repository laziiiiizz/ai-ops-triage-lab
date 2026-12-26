# ADR 0005: Login, sessions and route authorization for the web queue

Status: accepted (2026-12-22). Requirements: synthetic identities, least privilege, secure sessions, CSRF, route-level authorization, fail closed, loopback only.

## Context

Before this change, anyone who could reach 127.0.0.1:8000 could open cases, trigger execution and expire cases. Reviewer identity came only from the per-decision token, and the form's `approver` field named the reviewer. The architecture doc listed this as "not built".

## Decision

1. **Login with a synthetic out-of-band token.**
   - The token is minted with `python -m triage.demo login-token --principal <id>`. It is HMAC-signed with the same synthetic key as review tokens, but with a different payload type (`login.v2`, which adds a random nonce), so neither kind can stand in for the other.
   - It expires after at most 10 minutes and can be used once; its hash is stored when used.
   - There are no passwords to store.
2. **Server-side sessions.**
   - The cookie holds a random 256-bit ID. The database keeps only its SHA-256, so a copy of the DB does not hold usable sessions.
   - Cookie flags: `HttpOnly`, `SameSite=Strict`, `Path=/`.
   - Timeouts: idle 15 minutes, absolute 8 hours.
   - A new ID is issued at every login, so a planted ID is never upgraded (session fixation).
   - Logout revokes the row on the server.
3. **Roles are read from the synthetic directory on every request,** so removing a role takes effect at once. The permission matrix is fixed in code:

   | Permission | Roles | Routes |
   |---|---|---|
   | view | ops.l1, ops.l2, ops.lead, ops.recovery | `GET /`, `GET /cases/{id}`, `GET /status`, `GET /features`, `GET /architecture.svg` |
   | open | ops.l1, ops.l2, ops.lead | `POST /cases` |
   | decide | ops.l2, ops.lead | `POST /cases/{id}/decision` |
   | execute | ops.l2, ops.lead | `POST /cases/{id}/execute` |
   | expire | ops.lead | `POST /expire` |
   | repair | ops.lead | `POST /repair` |
   | view, or the scrape token | as view | `GET /metrics` |
   | public | none | `GET /login`, `POST /login`, `GET /health`, `GET /style.css` |
   | signed request | none (HMAC per request, ADR 0006) | `POST /alerts` |
   | any signed-in user | any role | `POST /logout` |

   - A test lists every route of the app. It fails if a route is in neither the public set nor the matrix, so a new route cannot ship without a decision.
   - Without a session, a page redirects to `/login` and a POST gets 401. A session without the needed role gets 403.
4. **The decision's approver is the session principal.** The form no longer names one. The per-decision token is still required, bound to case, verdict, reason and digest. A stolen token is therefore useless without that reviewer's session, and a session is useless without a fresh token.
5. **Four-eyes on execution.**
   - The person who approved a case may not trigger its execution.
   - The executor recorded in the ledger stays `service:executor`, as ADR 0004 requires.
   - The workflow and ledger still re-check everything on their own (tier, digest, window, replay).
6. **CSRF.** The existing double-submit cookie stays on every POST, login included, and the session cookie is `SameSite=Strict`.
7. **Health is public, metrics are not.** `/health` needs no login and holds no case data. `/metrics` needs a signed-in user, or the bearer token in `AIOPS_METRICS_TOKEN` so a local Prometheus can scrape it. The first version left `/metrics` public; that was tightened on 2026-12-22.
8. **Read-only access uses the existing view permission.** An auditor signs in as someone whose only web permission is view (`ops.recovery` in the synthetic directory). No new role or right was added.

## Alternatives

| Option | For | Against |
|---|---|---|
| Out-of-band login token + server session (chosen) | Reuses the reviewed HMAC design; no password storage; instant revocation | Anyone with the synthetic key can mint logins (already true for approvals; lab only) |
| Username + password (scrypt) | Familiar | Password storage and reset for identities that are synthetic anyway |
| Signed stateless session cookie | No session table | Cannot be revoked before expiry; logout is only cosmetic |
| OIDC against a local IdP (Keycloak) | Real protocol | New service and container; out of scope for a loopback lab |

## Consequences

- Every web test must sign in first. The browser run needs a login token as well.
- The case's audit trail names the person who triggered an execution (`initiated_by`); the ledger still records the service executor.
- This is still not a production identity system: the synthetic key mints everything.

## Verification

`tests/test_web_auth.py` covers:
- the route inventory;
- 401 and redirect without a session;
- 403 for each role that lacks a permission;
- login token expiry, single use, wrong principal, and a review token rejected as a login token;
- session idle and absolute expiry;
- ID rotation and logout revocation;
- the approver taken from the session;
- the person who opened a case cannot approve it;
- pages show only the controls the role may use;
- four-eyes refusal.

Mutants are run against the matrix and the session checks.
