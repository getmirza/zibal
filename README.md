# Zibal payment adapter

This service adapts Zibal's payment API to Shop's payment contract at
`/api/zibal/v1`. It records the Mirza payment UID separately from Zibal's
track ID and marks a payment successful only after verification. Payment
amounts are rial.

Copy `.env.example` to `.env` and set `ZIBAL_MERCHANT`. The public callback
origin is `PUBLIC_BASE_URL`. Health is available at `/api/zibal/v1/health`;
readiness returns unavailable until the merchant is configured.

Run the adapter tests with `PYTHONPATH=. uv run --with-requirements
requirements-dev.txt pytest -q`.
