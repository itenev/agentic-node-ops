# Functional Testing Runbook

> **Objective:** Validate the end-to-end agentic node ops pipeline on a real `eth-docker` deployment before accumulating production data for Phase 5.
> **Prerequisite:** An active `eth-docker` deployment with Prometheus, Alertmanager, and Loki running.

---

## 1. Pre-Flight Checks

### 1.1 Verify Environment Variables
Ensure the following are set in your `.env` file (or passed via environment) before deployment:
```bash
DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
NTFY_TOPIC="https://ntfy.sh/your-secret-topic"
```

### 1.2 Verify Alertmanager Routing
Add the following route to your `eth-docker` Alertmanager configuration (`alertmanager/config.yml`) to ensure alerts are routed to the webhook receiver. (See `docs/alertmanager-hermes-routing.yml` for the full configuration).

```yaml
route:
  receiver: 'hermes-webhook'
  group_by: ['alertname', 'instance']
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h

receivers:
  - name: 'hermes-webhook'
    webhook_configs:
      - url: 'http://webhook-receiver:8090/webhook'
        send_resolved: true
```
*Note: Adjust the URL if deploying outside the same Docker network, or ensure `webhook-receiver` is resolvable.*

> **Ops note — host label is the dedup identity:** Deduplication keys on `(alert_type, host)` where `host` is the `host` **label** on the alert (`labels.host`, defaulting to `unknown`). Routed Prometheus alerts must carry a `host` label, or every alert of a given type dedups together as `host=unknown`. The `alertname` and `instance` labels do **not** form the identity — `alertname` is the type half, and `instance` is ignored by the dedup lookup.

### 1.3 Verify Prometheus Rules
Ensure the self-monitoring rules are loaded. If using `eth-docker`, place `monitoring/rules/hermes.yml` in the Prometheus rules directory and reload Prometheus.

---

## 2. Deployment

### 2.1 Build and Start the Stack
From the `agentic-node-ops` root directory:
```bash
# Ensure the eth-docker network exists
docker network ls | grep ethd_default

# Build and start the Hermes stack
docker compose up -d --build
```

### 2.2 Verify Health Endpoints
The slim images ship neither `curl` nor the `sqlite3` CLI, and the compose file publishes no host ports — probe from inside the containers instead:
```bash
# Check webhook receiver health
docker compose exec -T webhook-receiver python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8090/health').read().decode())"

# Check hermes-agent metrics (should return Prometheus text format, containing hermes_alive)
docker compose exec -T hermes-agent python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8091/metrics').read().decode())"
```
*Expected:* `hermes_alive 1.0`

---

## 3. Test Scenarios

### Scenario A: Basic Alert Processing & Notification (Tier 1)
**Goal:** Verify alert ingestion, context assembly, and two-tier notification.

1. **Trigger:** Manually fire a test alert directly to the webhook receiver (isolates the pipeline from Alertmanager configuration). The compose file publishes no host ports, so `localhost:8090` is only reachable from inside the Docker network (or after publishing a port) — e.g. run the curl from a container on the `ethd_default` network, or adapt it to the `docker compose exec -T webhook-receiver python -c "import urllib.request; ..."` probe pattern shown in §2.2:
   ```bash
   curl -X POST http://localhost:8090/webhook \
     -H "Content-Type: application/json" \
     -H "X-Hermes-Token: $WEBHOOK_AUTH_TOKEN" \
     -d '{
       "receiver": "hermes-webhook",
       "status": "firing",
       "alerts": [{
         "status": "firing",
         "labels": {
           "alertname": "ConsensusDesync",
           "severity": "high",
           "host": "test-host"
         },
         "annotations": {"summary": "Test alert"},
         "startsAt": "2025-01-01T00:00:00Z",
         "fingerprint": "test-001"
       }]
     }'
   ```
   *Auth note:* The receiver fails closed and rejects every webhook POST without the `X-Hermes-Token` header — the raw token value with no `Bearer` prefix (it is not an `Authorization` header). The example above reads it from `WEBHOOK_AUTH_TOKEN` in your environment/`.env`. Requests without the header, or with an empty or wrong value, get a 401.
2. **Validate Webhook Receiver:**
   ```bash
   docker compose logs webhook-receiver | grep "Processed alert"
   ```
   *Expected:* Log showing the alert was written to `alerts.jsonl`.
3. **Validate Hermes Agent:**
   ```bash
   docker compose logs hermes-agent | grep "Processed alert id="
   ```
   *Expected:* Log showing the alert was read, context was built, and dispatched.
4. **Validate Notifications:** Check Discord and ntfy.sh for the incoming alert. The message should include the `hermes_context` summary.

### Scenario B: Storm Protection
**Goal:** Verify that rapid, repeated alerts are bundled.

1. **Trigger:** Fire 4+ identical alerts for the same `host` within 30 seconds.
2. **Validate:** Check `webhook-receiver` logs:
   ```bash
   docker compose logs webhook-receiver | grep "storm_single_host"
   ```
   *Expected:* A single bundled alert is written to `alerts.jsonl` with `alert_type: storm_single_host`.

### Scenario C: Deduplication
**Goal:** Verify that resolved alerts do not spam, but re-firing alerts after resolution do process.

1. **Trigger:** Fire an alert, let it process, then resolve it (send `status: resolved`).
2. **Trigger Again:** Fire the exact same alert immediately.
3. **Validate:** Check `webhook-receiver` logs for `Deduplicated` or `skipped`.
   *Expected:* The second firing is skipped. If you wait past the cooldown (e.g., 1 hour for high severity) or change severity to `critical`, it should process again.

### Scenario D: Approval Flow & Execution (Tier 2/3)
**Goal:** Verify the state machine, fatigue prevention, and safe execution.

1. **Trigger:** Fire an alert that matches a runbook with `requires_approval: true` (e.g., `client_crash`).
2. **Validate Proposal:** Check `hermes-agent` logs for `Proposing action`.
3. **Validate Database:** Inspect the SQLite DB for the pending proposal (note: `outcome` is `NULL` when pending):
   ```bash
   docker compose exec -T hermes-agent python -c "import sqlite3; db = sqlite3.connect('/var/hermes/incidents.db'); print(db.execute('SELECT ap.id, i.alert_type, ap.action_id, ap.outcome FROM action_proposals ap JOIN incidents i ON ap.incident_id = i.id WHERE ap.outcome IS NULL').fetchall())"
   ```
4. **Simulate Approval:** (In a real scenario, this is done via UI/API. For testing, update the DB directly):
   ```bash
   docker compose exec -T hermes-agent python -c "import sqlite3; db = sqlite3.connect('/var/hermes/incidents.db'); db.execute(\"UPDATE action_proposals SET outcome = 'approved', resolved_at = datetime('now') WHERE outcome IS NULL\"); db.commit()"
   ```
5. **Validate Execution:** Check `hermes-agent` logs for `Executing action` and verify the `executor.py` successfully ran the command (e.g., `docker restart execution`).
6. **Validate Outcome:** Verify a record was written to the `runbook_outcomes` table.

### Scenario E: Self-Monitoring Failure
**Goal:** Verify the agent detects its own silence and recovers from backlog.

1. **Trigger:** Stop the hermes-agent container:
   ```bash
   docker compose stop hermes-agent
   ```
2. **Validate Queue Survival:** Wait 2 minutes. Check Prometheus for the `HermesAgentSilent` alert firing. Alertmanager will route this to the webhook receiver, which will append it to `alerts.jsonl`.
3. **Validate Backlog Drain:** Restart the agent:
   ```bash
   docker compose start hermes-agent
   ```
   *Expected:* Upon restart, `hermes-agent` reads the backlogged `HermesAgentSilent` alert from the queue and sends the critical notification. This validates that the queue survived the outage and the backlog is drained correctly.
   
   > **Design Limitation Note:** Self-monitoring alerts cannot notify you in real-time if `hermes-agent` itself is down, because the agent is the component that dispatches notifications. If real-time silence alerting is required, you must configure a secondary notification path (e.g., Alertmanager routing `HermesAgentSilent` directly to a Discord webhook in addition to the Hermes receiver).

---

## 4. Post-Test Cleanup & Data Verification

### 4.1 Verify Phase 5 Data Accumulation
Ensure the database is correctly logging outcomes for future synthesis:
```bash
docker compose exec -T hermes-agent python -c "import sqlite3; db = sqlite3.connect('/var/hermes/incidents.db'); print(db.execute('SELECT COUNT(*) FROM incidents').fetchone()); print(db.execute('SELECT COUNT(*) FROM runbook_outcomes').fetchone())"
```
*Expected:* Counts > 0 if Scenario A and D were successful.

### 4.2 Teardown (Optional)
```bash
docker compose down -v  # Removes volumes (WARNING: deletes accumulated test data)
```

---

## 5. Troubleshooting

| Symptom | Likely Cause | Fix |
|---|---|---|
| `webhook-receiver` returns 500 | Prometheus/Loki unreachable | Verify `PROMETHEUS_URL` and network connectivity (`docker compose exec -T webhook-receiver python -c "import urllib.request; print(urllib.request.urlopen('http://prometheus:9090/-/healthy').read().decode())"`) |
| `hermes-agent` fails to execute action | Nginx proxy blocking POST | Check `hermes-docker-proxy` logs. Ensure `nginx-docker-filter.conf` allows `POST /containers/{name}/restart` |
| Notifications not arriving | Missing env vars | Verify `DISCORD_WEBHOOK_URL` and `NTFY_TOPIC` are set in `.env` |
| `hermes_alive` is 0 | Agent crashed or deadlocked | Check `docker compose logs hermes-agent` for tracebacks |

> **Maintenance note — nginx docker filter allowlist:** the Docker CLI sends versioned API paths (`/vX.Y/containers/{name}/restart`). The allowlist pattern in `webhook-receiver/nginx-docker-filter.conf` must keep the optional `(/v[0-9.]+)?` prefix on the POST restart rule (commit `0cf2937`) so both `/containers/{name}/restart` and `/v1.43/containers/{name}/restart` match. Do not simplify the pattern back to the unversioned form — it 403s every real CLI restart. If you touch the filter, re-verify with an actual `docker restart <container>` through the proxy, not just a hand-crafted unversioned POST.

---

## 6. Validation Record — 2026-12-12 Live Bring-Up (legion host)

First live end-to-end validation of the Phase-4 stack, performed 2026-12-12 on the `legion` host.

**Results:** Scenarios A, B, C, and D pass end-to-end. Scenario E is environmentally blocked: there is no Prometheus on the host (it was removed in the 2026-06-03 eth-docker cleanup), so `HermesAgentSilent` cannot fire. Scenario E is required for a future monitoring-plane bring-up.

**Defects found live and fixed on main (all four committed before this record):**

| Defect | Fix commit |
|---|---|
| Approval/execution plane not wired into the processor loop | `951dcfc` |
| Docker CLI client missing from the hermes image (agent could not execute restarts) | `6531df0` |
| Notifications not encoded as UTF-8 end to end | `dd3494d` |
| Nginx restart filter rejected versioned Docker API paths (`/vX.Y/containers/{name}/restart`) | `0cf2937` |

**Approval-flow validation fixture:** the agent-executed restart was real — it targeted a throwaway fixture container created with `docker run -d --name execution alpine sleep 3600`. In a validator deployment the container name is the real client container.

**Live-verified dedup behaviors:**

- Same-severity cooldown holds (a repeat firing inside the cooldown window is deduplicated).
- Higher severity breaks dedup (a more urgent firing processes immediately regardless of cooldown).
- The `host` label is the identity key — alerts deduplicate per `(alert_type, host)`; see the routing-section ops note above.

**Resource baseline:** 4 containers running, roughly 110 MiB total memory, negligible CPU.
