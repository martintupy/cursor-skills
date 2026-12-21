---
name: grafana
description: >-
  Query logs, metrics, traces, alerts, and dashboards in the Jarvis Grafana
  (VictoriaLogs, VictoriaMetrics, VictoriaTraces) via the grafana MCP server,
  for services such as datamap and dataapi. Optionally followed by a service
  and environment (prod or dev). Use when the user asks about production/dev
  errors, log search, latency, request rates, 5xx/4xx, traces or trace_id
  lookups, firing alerts, alert rules, Grafana dashboards, or observability
  for any Jarvis service.
---

# Grafana (Jarvis observability)

All access goes through the `grafana` MCP server ([mcp-grafana](https://github.com/grafana/mcp-grafana), dynamic namespace usually `user-grafana`). Discover tool schemas with `GetDynamicTools` before the first call.

## Rules

- **Read-only.** The server runs with `--disable-write`. Never create, edit, or delete alert rules, silences, dashboards, or annotations — not via MCP and not via shell. The token carries Editor permissions, so this is a policy, not a technical guarantee.
- Never fetch, read, or print the token, never call `op`, and never call the Grafana HTTP API from the shell. Use the MCP tools.
- Always scope queries by service **and** environment. Start with 1h windows; the log tool rejects ranges of 24h or more.
- Defaults: environment `prod`; service inferred from the current repo (`datamap`, `dataapi`) or the user's message.

## Datasources

| UID                    | Signal            | Query language     |
| ---------------------- | ----------------- | ------------------ |
| `victorialogs`         | Logs              | LogsQL (not LogQL) |
| `victoriametrics`      | Metrics (default) | PromQL / MetricsQL |
| `victoriatraces-tempo` | Traces            | TraceQL            |
| `azure-monitor`        | Azure resources   | not enabled in MCP |

## Services and Selectors

Namespace `dataworkload`; clusters `prod-aks`, `dev-aks`.

| Service            | Logs | Span metrics | Traces                                |
| ------------------ | ---- | ------------ | ------------------------------------- |
| `datamap`          | yes  | yes          | yes                                   |
| `dataapi`          | yes  | no           | no (correlate via `trace_id` in logs) |
| `waypoint` (Istio) | yes  | —            | root span of every request            |

Selectors, with `$SVC` and `$ENV` substituted:

- Logs: `{k8s.deployment.name="$SVC", deployment.environment.name="$ENV"}`
- Metrics: `deployment_environment_name="$ENV"` plus `service_name="$SVC"` (span metrics) or `k8s_deployment_name="$SVC"` (pod resources)

For other services, list streams first: `{k8s.namespace.name="<ns>"} | stats by (k8s.deployment.name, deployment.environment.name) count()` (via the proxy, see below).

## Logs (VictoriaLogs / LogsQL)

datamap and dataapi share the same Loguru JSON format: `level` (lowercase `debug|info|warning|error`), `message`, `logger` (e.g. `services.instance_service`, `clients.datamap`), `file` (`/app/services/x.py:217`), `trace_id`, `span_id`, `exception`. Request middleware logs `message:=Request` and `message:=Response` with `method`, `path`, `client`, and on Response `status`, `duration_ms`, `user_id`. Health/probe paths are excluded from request logs. Startup logs a `settings.*` snapshot (secrets masked).

**Two ways to query, pick by result shape:**

1. **Raw lines** → `query_loki_logs` with `datasourceUid: "victorialogs"`, LogsQL in `logql`, a `limit`, and `format: "compact"`.
2. **Aggregations (`| stats ...`)** → `query_loki_logs` returns empty for these. Use `grafana_api_request` (GET) on the datasource proxy instead, with the query URL-encoded:

   ```text
   /api/datasources/proxy/uid/victorialogs/select/logsql/query?start=1h&query=<url-encoded LogsQL>
   ```

   The response `data` is newline-delimited JSON, one row per group. This path bypasses the guardrail, so keep `start` narrow and always aggregate.

`SEL` = the logs selector above:

```text
SEL level:=error
SEL level:=error | stats by (logger, file) count() n | sort by (n desc) | limit 10
SEL message:=Response status:>=500 | stats by (path, status) count() n | sort by (n desc)
SEL message:=Response | stats by (path) quantile(0.95, duration_ms) p95, count() n | sort by (p95 desc) | limit 10
SEL trace_id:=<32-hex-trace-id> | fields _time, level, message, file
SEL "duplicate key" | fields _time, message, trace_id | limit 20
SEL settings.git.sha:* | fields _time, k8s.pod.name, settings.git.sha | limit 5
```

Gotchas:

- `field:=value` is exact match; `field:value` is word match; `"phrase"` searches the message. Values are case-sensitive.
- Dotted field names are used as-is (`k8s.pod.name`).
- Cross-service: `{k8s.namespace.name="dataworkload"} trace_id:=<id>` returns every service's lines for one request. A dataapi→datamap call only shows up on the datamap side if datamap got far enough to log it (e.g. not for requests rejected in auth).

## Metrics (VictoriaMetrics / PromQL)

No app-level custom metrics. Two sources:

**Request RED (span metrics)**, only for traced services. Filter `service_name="$SVC"` and `span_kind="SPAN_KIND_SERVER"`; labels `http_route`, `http_method`, `http_status_code`, `status_code`.

- `traces_span_metrics_calls_total`
- `traces_span_metrics_duration_seconds_bucket` (seconds)

**Pod resources**, filter `k8s_deployment_name="$SVC"`; label `k8s_pod_name`. Metrics: `container_memory_working_set_bytes`, `container_cpu_usage`, `k8s_deployment_available`, `k8s_deployment_desired`, `k8s_pod_network_errors_total`.

```promql
sum by (http_route) (rate(traces_span_metrics_calls_total{service_name="datamap",deployment_environment_name="prod",span_kind="SPAN_KIND_SERVER"}[15m]))
sum by (http_route) (rate(traces_span_metrics_calls_total{service_name="datamap",deployment_environment_name="prod",span_kind="SPAN_KIND_SERVER",http_status_code=~"5.."}[1h]))
topk(10, histogram_quantile(0.95, sum by (le, http_route) (rate(traces_span_metrics_duration_seconds_bucket{service_name="datamap",deployment_environment_name="prod",span_kind="SPAN_KIND_SERVER"}[15m]))))
max by (k8s_pod_name) (container_memory_working_set_bytes{k8s_deployment_name="dataapi",deployment_environment_name="prod"})
```

For services without span metrics (dataapi), derive RED from Response logs via the proxy instead.

`query_prometheus` requires `endTime` even for instant queries (use `"now"`); range queries also need `startTime` and `stepSeconds`.

## Traces (VictoriaTraces / TraceQL)

- Lookup: `get_tempo_trace` with `trace_id`, plus `start`/`end` around the log timestamp. A "Not Found" means the service is not instrumented — fall back to the cross-service `trace_id` log query.
- Search: `search_tempo_traces`, e.g. `{resource.service.name="datamap" && status=error}` or `{resource.service.name="datamap" && duration > 5s}`. Default window 1h.
- Traced services: `list_tempo_attribute_values` with `name: "resource.service.name"`.
- Root span is usually the Istio waypoint (`waypoint.<namespace>`); app spans are its children.

## Alerts

`alerting_rules_read` with `operation: "list"` (filter via `label_selectors`, e.g. `{service="datamap"}`, `{environment="prod"}`, `{signal=~"dataapi-.*"}`). Rules for dataworkload services live in the **Datamap** folder:

- `datamap|dataapi requests over 30 seconds (prod|dev)`: group `dataworkload-slow-requests`, labels `service`, `signal="datamap-slow-request"`
- `DataAPI cannot reach Databricks`, `DataAPI event errors`, `DataAPI import batch warnings` (signals `dataapi-databricks`, `dataapi-event`, `dataapi-import`)
- `Kubernetes deployment unavailable replicas` (folder Kubernetes, `signal="rollout"`)

For an alert, fetch its definition (`operation: "get"`, `rule_uid`) and re-run its query. `alerting_silences_read` lists silences.

## Dashboards

Datamap folder: `datamap-slow-requests`, `datamap-events`, `datamap-imports`. Namespace views: `ns-logs`, `ns-overview`, `ns-traces`. Platform: `fleet-workload-resources`, `service-directory`. Use `get_dashboard_panel_queries` to reuse a panel's query and `generate_deeplink` to hand the user a link.

## Investigation Workflow

```text
Grafana investigation ($SVC, $ENV):
- [ ] Step 1: Check firing alerts and RED metrics (span metrics or Response-log stats)
- [ ] Step 2: Aggregate errors by logger/file and 4xx/5xx by path
- [ ] Step 3: Pull a few raw error lines, collect trace_ids
- [ ] Step 4: Follow one trace_id (trace, or cross-service log query)
- [ ] Step 5: Map file paths to source and explain the cause
- [ ] Step 6: Summarize
```

Container paths `/app/<x>` map to `src/<x>` in the service repo (`~/github/Dius-ai/<service>`). For pod crashes, OOMKilled, or rollout issues, hand off to the repo's `aks-debug` skill if present.

Present findings as **Status → Root Cause → Evidence (queries + counts + links) → Recommendation**, stating service, environment, and time range.

## Connection Failures

- `grafana.hub.internal.jarvis.sk` timeouts: check VPN.
- Server fails to start with "Keychain item grafana-datamap-mcp missing", or `401`/`403`: the token is missing or rotated. Do not run this yourself; ask the user to run it (one Touch ID prompt), then restart the MCP server:

  ```bash
  security add-generic-password -U -s grafana-datamap-mcp -a "$USER" -l "Grafana datamap MCP token" -w "$(op read 'op://Personal/Grafana/Grafana Service account/password')"
  ```
