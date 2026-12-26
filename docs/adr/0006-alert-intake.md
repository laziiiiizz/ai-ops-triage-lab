# ADR 0006: Authenticated alert intake

Status: proposed (2026-12-22): an HMAC-signed webhook, offline replay only.

## Context

Alerts from the lab's Alertmanager should reach the triage queue without a broker to operate (options: a webhook, a file drop, or a message queue). The web app is loopback-only and every other route needs a browser session. A machine sender has no session and cannot do CSRF, so it needs its own proof of origin.

## Decision

1. **One route, `POST /alerts`, authenticated by HMAC, not by session.**
   - The sender signs `f"{timestamp}.{nonce}.".encode() + body` with HMAC-SHA256 and sends `X-Timestamp`, `X-Nonce` and `X-Signature: sha256=<hex>`. Signature comparison is constant-time.
   - The route sits in `SIGNED_ROUTES`. A test keeps `PUBLIC_ROUTES`, `SIGNED_ROUTES` and `ROUTE_PERMISSIONS` disjoint and equal to the app's routes.
   - A session cookie gives no access: an unsigned request with a valid session is refused.
2. **Off unless configured.** `AIOPS_INTAKE_KEY` (hex, at least 32 bytes) turns it on. Without it the route answers 404. A shorter key stops startup.
3. **Freshness and replay.**
   - The timestamp must be within 300 s of the receiver's clock.
   - Each nonce is accepted once and kept for 600 s (two windows), so a replay inside the window is refused (409) and one outside it fails the freshness check.
   - The nonce is recorded only after the signature passes, so forged requests cannot fill the table.
4. **Idempotency.** Each alert is keyed by SHA-256 of `fingerprint` and `startsAt`. A re-fire of the same alert is counted as a duplicate and stored once. The same fingerprint with a new `startsAt` is a new occurrence. A `resolved` alert is counted on its own and not stored, so a resolve that arrives first cannot hide the alert. The reply gives the counts: `new`, `duplicate` and `resolved`.
5. **Size.** At most 64 KiB. The reader stops one chunk past the limit, so a large body is refused (413) without being read whole.
6. **Order of checks:** size, headers, freshness, signature, payload, store. Nonce and alert writes share one `BEGIN IMMEDIATE` transaction, so concurrent deliveries resolve in SQLite.

## Trust boundary

The [Alertmanager docs](https://prometheus.io/docs/alerting/latest/configuration/) list basic auth, an authorization header, OAuth 2.0 and TLS certificates for webhooks, but no option that signs the request body (checked 2026-12-24). So a small signing adapter must run beside Alertmanager: it holds the key, signs each delivery, and is the trust boundary. Anyone who can read the key, or reach the adapter, can submit alerts. The receiver cannot tell the difference. Keep the key out of the repo and the adapter on the same host or VNet only.

## Consequences

- Alerts are stored as `intake_alerts` rows and listed on the queue page for anyone signed in. Turning an accepted alert into a triage case (choosing ticket text, a category and a model run) is not built. It needs its own decision.
- No exposure: the app still binds only to loopback and checks the Host header. There is no tunnel, VPN or public endpoint.
- The key is a shared secret. Rotating it means restarting the app with the new key. There is no overlap period.

## Verification

`tests/test_intake.py` and `tests/test_web_intake.py` cover: accept, refire, resolved, wrong key, changed body, stale, future, replay, size, unsigned with a session, no key, short key, non-loopback host, the bounded reader, and the environment parsing. Ten mutants of the module and five of the route were each caught.
