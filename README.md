# Zibal payment adapter

This service adapts Zibal's payment API to Shop's payment contract at
`/api/zibal/v1`. It records the Mirza payment UID separately from Zibal's
track ID and marks a payment successful only after verification. Payment
amounts are rial.

Copy `.env.example` to `.env` and set `ZIBAL_MERCHANT`. The public callback
origin is `PUBLIC_BASE_URL`. Health is available at `/api/zibal/v1/health`;
readiness returns unavailable until the merchant is configured. Only the start
and callback routes are exposed through Traefik; Shop creates and reads
payments through the internal IPG network after checking the Shop key scope.

Payment records are stored in the isolated MongoDB database `mirza_zibal`.
Existing records in `/data/zibal.sqlite3` are imported on the first startup
without replacing MongoDB documents and remain mounted for rollback.

Run the adapter tests with `uv run --extra dev pytest -q`. Run the service from
the Mirza root compose file with `docker compose --profile commerce up -d
--build zibal`.

## Payment outcomes and reconciliation

The callback never trusts its own query parameters: it calls Zibal verify and
records the answer. Verified payments (`100`, or `201` already verified, with a
matching amount) become `SUCCESS`; Zibal failure statuses (cancelled by the
payer, card errors, refunded, reversed) become `FAILED` with `failure_code` and
`failure_reason`; anything else leaves the payment `PENDING`. Every outcome
redirects the payer back to Shop.

`POST /api/zibal/v1/payments/{uid}/reconcile` (internal only; Traefik routes
just `start` and `callback`) asks Zibal for the real state of a payment whose
payer never returned. Shop's payment reconciler calls it. A payment still
"waiting for payment" after `ZIBAL_PAYMENT_EXPIRY_MINUTES` (default 60) is
recorded as expired, and one that never received a track ID is recorded as
`creation_failed`. A late but genuine success replaces a recorded failure; a
failure never replaces a success. Each status change is an atomic conditional
update that appends `{from, to, reason, gateway_code, source, trace_id, at}`
to the payment's `transitions`.
