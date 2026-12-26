# payment-provider

The external card payment provider. Another company runs it; we have no access to its servers,
metrics or logs.

## How we see it

Only through payments: `payment_provider_*` metrics, payments' logs, and the client spans from
payments to `provider:8000` in traces. Its normal latency is 60 to 150 ms.

## When it is slow or failing

1. Confirm it from payments' side: provider latency and outcomes compared with the baseline
   (`service_health` on payments), and traces whose time is spent in the call to the provider.
2. Rule out our own changes: the change log (`recent_changes`) and payments' settings
   (`get_config`).
3. Escalate to the provider with the start time, the failure rate and example trace ids.

## What not to do

Restarting payments, orders or the databases does not make the provider faster.
