# ServiceDown

Fires when Prometheus cannot scrape a service's metrics for 30 seconds (`up == 0`).

## What it means

The service is not answering at all: its container stopped, crashed, is restarting in a loop, or is
too busy to answer the scrape. Everything that calls it fails with connection errors.

## First five minutes

1. Check the container (`list_containers`): is it running, did it exit, with which exit code, and
   how many times has it restarted?
2. Read its last console lines (`container_logs`): a crash, an out-of-memory kill, a failed start.
3. Check the change log (`recent_changes`): a deploy or config change can stop a service from
   starting.

## Remediation

- Stopped container with no sign of a crash: start it (`start_service`).
- Crash after a deploy: roll the deploy back (`rollback_service`).
- Crash after a config change: put the setting back (`update_config`).
- Restart loop with an unclear cause: escalate to the service's owners with the console logs.
