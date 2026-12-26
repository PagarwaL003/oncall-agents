# payments

Charges customers (`POST /charge`) by calling the external payment provider
(`POST /v1/authorize` on provider:8000).

## Behaviour

- Each charge waits at most `PAYMENT_PROVIDER_TIMEOUT_MS` (default 2000 ms) for the provider.
- Provider timeout: payments answers 504 and logs "payment provider timed out after N ms".
- Other provider failures: payments answers 502.
- At startup payments logs the timeout it runs with.

## Metrics

- `payment_provider_requests_total{outcome}`: ok, timeout or error.
- `payment_provider_request_duration_seconds`: how long provider calls take. Normal p95 is under
  200 ms.

## When charges time out

A timeout means the provider did not answer within our timeout. That can mean the provider is slow,
or that our timeout is too short for normal provider latency. To tell them apart:

- Compare how long failed calls take with the configured timeout (`get_config`).
- Look at provider latency before the trouble started (`service_health` shows the baseline).
- Check the change log for changes to payments (`recent_changes`).

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `PAYMENT_PROVIDER_TIMEOUT_MS` | 2000 | how long to wait for the provider |

## Safe actions

- A wrong setting: put it back (`update_config`, empty value for the default).
- A slow or failing provider: escalate to the provider. Restarting payments does not help.
