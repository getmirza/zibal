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
