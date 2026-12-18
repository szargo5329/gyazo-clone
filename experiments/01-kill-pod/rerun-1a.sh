#!/usr/bin/env bash
# Experiment 1a re-run after D-049: delete the api pod under steady load, once.
# Plan: plan.md, section "Re-run after D-049 (2026-12-18)". Method: plan.md section 5.1.
#
#   bash experiments/01-kill-pod/rerun-1a.sh check     # pre-flight only, read-only
#   OWNER_APPROVAL="<owner's words, UTC time>" bash experiments/01-kill-pod/rerun-1a.sh run
#
# The repo's "ask" permission rules match single kubectl commands, not a script that contains
# them, so `run` must only be started after the owner approved the run in chat.
#
# Cluster changes made by `run` (nothing else):
#   1. kubectl create job load-steady-<epoch> --from=cronjob/load-steady   (the load)
#   2. kubectl delete pod <the one api pod> --wait=false                  (the fault)
#   3. EXIT trap: kubectl delete job load-steady-<epoch>, only if it is still running.
# The fault needs no undo: the ReplicaSet replaces the pod by itself. The load templates
# (deploy/manifests/experiments) must already be applied; this script never applies or
# deletes them.
#
# Data: experiments/01-kill-pod/data/<run>.csv (load.py output) and data/<run>/ (everything
# else). No keys, no image IDs: load.py never prints either, api and Envoy logs are filtered
# before they reach data/, and worker logs are not read at all. Raw api logs stay in
# $SCRATCH (outside the repo).
# shellcheck disable=SC2016  # $old, $since, $t ... in single quotes are jq variables
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

EXP=experiments/01-kill-pod
HOST=https://gyazo-dev-px0x8.centralus.cloudapp.azure.com
API=app.kubernetes.io/name=gyazo-api
WORKER=app.kubernetes.io/name=gyazo-worker
ENVOY=app.kubernetes.io/name=envoy,app.kubernetes.io/component=proxy,gateway.envoyproxy.io/owning-gateway-name=public
VALUES=deploy/helm/gyazo/values.yaml
GATE_T=185        # baseline gate: 180 s of load + the 5 s client timeout, so every request sent
#                   before t=180 has a row (load.py writes a row when the request ends)
MAX_SKEW_MS=1000  # |local - site clock|: the predictions have 1.5 s edges
MIN_FREE_CPU=75   # m: 25m load Job + 50m replacement api pod (plan section 4)
MIN_LEFT=3600     # s before the 06:17 UTC nightly stop (Logic App, D-052)
OUTAGE_ABORT=120  # s of continuous client failures (plan section 6)
SCRAPE_GAP=45     # Prometheus scrapes every 30 s; let it see the end of the run
WATCH_MAX=1500    # s: upper bound for every background kubectl stream
POLL=2

MODE=${1:-}
RUN=1a-$(date -u +%Y%m%dT%H%M%SZ)
CSV=$EXP/data/$RUN.csv
D=$EXP/data/$RUN
LOG=/dev/null
JOB='' JOB_CREATED=0 KILLED=0 OLD='' NEW='' LIVE='' STREAM_PID='' SCR='' START=$(date +%s)
T_KILL_ISO='' T_KILL_MS=0 T_DONE_MS=0 SKEW_MS=0 JOB_T0=0 FAILS=0
PIDS=() PIDFILES=()

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$LOG"; }
die() { say "STOP: $*"; exit 1; }
k() { timeout 60 kubectl -n gyazo --request-timeout=30s "$@"; }
jqr() { jq -r "$@" | tr -d '\r'; } # jq on Windows writes CRLF
iso_ms() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }
at() { date -u -d "@$(($1 / 1000))" +%H:%M:%S; } # epoch ms -> HH:MM:SS

wait_for() { # <seconds> <what> <command...>
  local end=$(($(date +%s) + $1)) what=$2
  shift 2
  until "$@"; do
    [ "$(date +%s)" -lt "$end" ] || { say "timed out waiting for: $what"; return 1; }
    sleep "$POLL"
  done
  say "ok: $what"
}

# --- CSV checks (columns from scripts/load.py CSV_FIELDS:
#     ts,t,kind,seq,status,error,latency_ms,ok,detail; "# " lines are not rows) ---

rows() { awk -F, '!/^#/ && $1 != "ts" && NF >= 8' "${1:-$LIVE}"; }
csv_max_t() { rows | awk -F, '$2 + 0 > m { m = $2 + 0 } END { printf "%d", m }'; }
baseline() { # prints the counts; succeeds only if the baseline is clean
  local f=${1:-$LIVE}
  rows "$f" | awk -F, -v aborted="$(grep -c '^# aborted' "$f" || true)" '
    { n++ } $8 == "0" { bad++ } $5 == "429" { r++ } $3 == "view" { v++ }
    END { printf "rows=%d views=%d failed=%d 429s=%d aborted=%d\n", n, v, bad, r, aborted
          exit !(bad == 0 && r == 0 && aborted == 0 && v >= 340) }'
}
# Seconds the current failure run has lasted: from the first failed row after the last
# successful one to the newest row. 0 when the newest rows succeed.
open_outage_s() {
  rows | awk -F, '$3 == "view" || $3 == "upload" {
      t = $2 + 0; if (t > max) max = t
      if ($8 == "1" && t > lastok) lastok = t
      if ($8 == "0") fail[NR] = t }
    END { first = -1
          for (i in fail) if (fail[i] > lastok && (first < 0 || fail[i] < first)) first = fail[i]
          printf "%d", first < 0 ? 0 : max - first }'
}
any_429() { rows | awk -F, '$5 == "429" { f = 1 } END { exit !f }'; }

# --- state checks (field names checked against the live objects, 2026-12-18) ---

job_ended() { # Complete or Failed (SuccessCriteriaMet/FailureTarget come earlier)
  k get job "$JOB" -o json | jq -e 'any(.status.conditions[]?;
    (.type == "Complete" or .type == "Failed") and .status == "True")' >/dev/null
}
load_pod_started() {
  k get pods -l job-name="$JOB" -o json |
    jq -e 'any(.items[]; .status.phase == "Running" or .status.phase == "Succeeded" or .status.phase == "Failed")' >/dev/null
}
api_pods() { k get pods -l "$API" -o json | jqr '[.items[] | select(.metadata.deletionTimestamp == null) | .metadata.name] | join(" ")'; }
restarts() { k get pods -l "$1" -o json | jqr '[.items[].status.containerStatuses[]?.restartCount] | add // 0'; }
unschedulable() {
  timeout 60 kubectl --request-timeout=30s get pods -A --field-selector=status.phase=Pending -o json |
    jqr '[.items[] | select(any(.status.conditions[]?; .type == "PodScheduled" and .status == "False"))
      | .metadata.namespace + "/" + .metadata.name + ": " + ([.status.conditions[]? | .message // empty] | join(";"))] | join(", ")'
}
free_cpu() { # scheduler view: allocatable minus requests, per node (D-033 correction)
  timeout 60 kubectl describe nodes | awk '
    function m(v) { return v ~ /m$/ ? v + 0 : v * 1000 }
    /^Allocatable:/ { a = 1 } a && $1 == "cpu:" { cap = m($2); a = 0 }
    /^Allocated resources:/ { r = 1 } r && $1 == "cpu" { f = cap - m($2); if (f > best) best = f; r = 0 }
    END { print best + 0 }'
}

# Abort criteria while the fault runs (plan section 6). die -> EXIT trap stops the load.
abort_checks() {
  local u o
  ensure_stream
  u=$(unschedulable) || u=''
  [ -z "$u" ] || die "pod can't be scheduled ($u); the autoscaler may add a node (cost): tell the owner"
  o=$(open_outage_s)
  [ "$o" -le "$OUTAGE_ABORT" ] || die "public endpoint failing for ${o}s (> ${OUTAGE_ABORT}s)"
  if any_429; then die "429 in the CSV: the rate-limit arithmetic is wrong"; fi
}
new_ready() {
  abort_checks
  NEW=$(k get pods -l "$API" -o json | jqr --arg old "$OLD" '[.items[]
    | select(.metadata.name != $old and .metadata.deletionTimestamp == null
      and any(.status.conditions[]?; .type == "Ready" and .status == "True"))
    | .metadata.name] | first // empty') || return 1
  [ -n "$NEW" ]
}
old_gone() {
  local out
  abort_checks
  out=$(k get pod "$OLD" --ignore-not-found -o name) || return 1
  [ -z "$out" ]
}
job_ended_checked() { abort_checks; job_ended; }
gate_reached() { ensure_stream; [ "$(csv_max_t)" -ge "$GATE_T" ] || job_ended; }

# --- background streams (each bounded by timeout; killed in finish) ---

ensure_stream() { # (re)attach `kubectl logs -f`: it replays the whole log, so LIVE stays complete
  [ "$JOB_CREATED" = 1 ] || return 0
  if [ -n "$STREAM_PID" ] && kill -0 "$STREAM_PID" 2>/dev/null; then return 0; fi
  if [ -n "$LIVE" ] && job_ended; then return 0; fi
  LIVE=$SCR/load-stream-$(date +%s).csv
  timeout "$WATCH_MAX" kubectl -n gyazo logs -f "job/$JOB" >"$LIVE" 2>/dev/null &
  STREAM_PID=$!
  PIDS+=("$STREAM_PID")
}
watch_to() { # <outfile> <jq filter> <kubectl args...>: kubectl's PID goes to a file so finish can stop it
  local out=$1 filter=$2 pidf
  shift 2
  pidf=$(mktemp "$SCR/watch.XXXXXX")
  PIDFILES+=("$pidf")
  { timeout "$WATCH_MAX" kubectl -n gyazo "$@" 2>/dev/null & echo "$!" >"$pidf"; wait; } |
    jq -c --unbuffered "$filter" >"$out" &
  PIDS+=("$!")
}
start_watches() { # receive time (ms) + API-server state; the 1 s condition times alone are too coarse
  watch_to "$D/pods-watch.jsonl" '{rx: (now * 1000 | floor), ev: .type, name: .object.metadata.name,
      ip: .object.status.podIP, created: .object.metadata.creationTimestamp,
      deleting: .object.metadata.deletionTimestamp, phase: .object.status.phase,
      cond: ([.object.status.conditions[]? | {(.type): (.status + "@" + (.lastTransitionTime // ""))}] | add),
      c: (.object.status.containerStatuses[0]? | {ready, started, restarts: .restartCount, state})}' \
    get pods -l "$API" -w --output-watch-events -o json
  watch_to "$D/endpointslice-watch.jsonl" '{rx: (now * 1000 | floor), ev: .type, slice: .object.metadata.name,
      eps: [.object.endpoints[]? | {ip: .addresses[0], pod: .targetRef.name,
        ready: .conditions.ready, serving: .conditions.serving, terminating: .conditions.terminating}]}' \
    get endpointslices -l kubernetes.io/service-name=api -w --output-watch-events -o json
}

# Local clock minus the site's clock in ms (the site's Date header comes from the Envoy
# pod, on the node whose clock also stamps the CSV). The header has 1 s resolution, so poll
# until its second ticks over: the tick lies between the midpoints of the two requests.
# Prints "<skew_ms> <error_ms>".
skew_ms() {
  local b a d s prev='' prevmid=0 mid
  for _ in $(seq 1 60); do
    b=$(date +%s%3N)
    d=$(curl -sSI -m 5 "${HOST/https:/http:}/" |  # Envoy's own port-80 redirect: uvicorn's Date lags by up to 1 s
     tr -d '\r' | awk 'tolower($1) == "date:" { sub(/^[^ ]* /, ""); print }') || return 1
    a=$(date +%s%3N)
    [ -n "$d" ] || return 1
    s=$(date -d "$d" +%s)
    mid=$(((a + b) / 2))
    if [ -n "$prev" ] && [ "$s" -eq $((prev + 1)) ]; then
      echo "$(((mid + prevmid) / 2 - s * 1000)) $(((mid - prevmid + 1) / 2))"
      return 0
    fi
    prev=$s prevmid=$mid
  done
  return 1
}

# --- pre-flight, read-only (plan section 4) ---

fail() { say "FAIL: $*"; FAILS=$((FAILS + 1)); }
preflight() {
  local tool ctx free skew left want img last0617 sched argo live
  for tool in kubectl jq curl az gh timeout awk; do
    command -v "$tool" >/dev/null || die "$tool not found"
  done
  ctx=$(kubectl config current-context)
  [ "$ctx" = aks-gyazo-dev ] || die "kubectl context is $ctx"

  k get deploy,pods -o wide | tee -a "$LOG"
  k get deploy api -o json | jq -e '.spec.replicas == 1 and .status.readyReplicas == 1 and .status.updatedReplicas == 1' >/dev/null || fail "api is not 1/1"
  k get deploy worker -o json | jq -e '.status.readyReplicas >= 1' >/dev/null || fail "worker is not ready"
  [ "$(api_pods | wc -w)" = 1 ] || fail "expected exactly one api pod, found: $(api_pods)"
  [ -z "$(unschedulable)" ] || fail "unschedulable pods: $(unschedulable)"

  # The run measures D-049: the live api must carry the chart's restart settings.
  want=$(awk '/^api:/ { a = 1 } a && /preStopSleepSeconds:/ { print $2; exit }' "$VALUES")
  live=$(k get deploy api -o json | jqr '.spec.template.spec | [.containers[0].lifecycle.preStop.sleep.seconds,
    .terminationGracePeriodSeconds, .containers[0].startupProbe.periodSeconds,
    .containers[0].readinessProbe.periodSeconds] | map(tostring) | join(" ")')
  say "api preStop/grace/startup period/readiness period: $live (chart preStopSleepSeconds=$want)"
  [ "$live" = "$want $((want + 30)) 1 10" ] || fail "live api restart settings differ from the chart (D-049)"

  free=$(free_cpu)
  timeout 60 kubectl describe nodes | grep -A8 "Allocated resources" | tee -a "$LOG" >/dev/null
  say "cpu free (allocatable - requests): ${free}m"
  [ "$free" -ge "$MIN_FREE_CPU" ] || fail "only ${free}m CPU free, need ${MIN_FREE_CPU}m"

  timeout 60 kubectl -n edge --request-timeout=30s get certificate gyazo-tls -o json |
    jq -e 'any(.status.conditions[]?; .type == "Ready" and .status == "True")' >/dev/null || fail "certificate gyazo-tls not Ready"

  # Load template: present, suspended, same smoke image as the chart (values.yaml images.smoke).
  want=$(awk '/^images:/ { i = 1 } i && /^  smoke:/ { s = 1 } s && /digest:/ { print $2; exit }' "$VALUES")
  img=$(k get cronjob load-steady -o json 2>/dev/null |
    jqr 'select(.spec.suspend == true) | .spec.jobTemplate.spec.template.spec.containers[0].image') || img=''
  if [ -n "$img" ]; then
    say "cronjob/load-steady image: $img"
    [ "${img##*@}" = "$want" ] || fail "load-steady image is not the chart's smoke digest ($want)"
  else
    fail "cronjob/load-steady missing or not suspended (apply deploy/manifests/experiments first, D-038 class 3)"
  fi
  k get netpol load -o name >/dev/null 2>&1 || fail "NetworkPolicy load missing (deploy/manifests/experiments)"
  k get sa smoke -o name >/dev/null || fail "service account smoke missing"
  k get secretproviderclass smoke-owner-api-key -o name >/dev/null || fail "SecretProviderClass smoke-owner-api-key missing"
  k get jobs -o json | jq -e '[.items[] | select((.status.active // 0) > 0)] | length == 0' >/dev/null || fail "another Job is running in gyazo"

  argo=$(timeout 60 kubectl -n argocd --request-timeout=30s get application gyazo -o json |
    jqr '[.status.sync.status, .status.health.status, (.status.operationState.phase // "none")] | join("/")') || argo=unknown
  say "Argo CD gyazo: $argo"
  [[ $argo == Synced/Healthy/* && $argo != */Running ]] || fail "Argo CD app is not Synced/Healthy or is syncing"

  say "restarts before: api $(restarts "$API"), worker $(restarts "$WORKER")"

  if skew=$(skew_ms); then
    SKEW_MS=${skew% *}
    say "clock skew, local minus site (node clock): ${SKEW_MS} ms, measurement error +-${skew#* } ms"
    [ "${SKEW_MS#-}" -le "$MAX_SKEW_MS" ] || fail "this machine's clock is ${SKEW_MS} ms off the node's (limit ${MAX_SKEW_MS} ms)"
  else
    fail "clock skew not measured (the site does not answer, or its Date header never ticked)"
  fi

  left=$(($(date -u -d 06:17 +%s) - $(date +%s)))
  [ "$left" -gt 0 ] || left=$((left + 86400))
  say "$((left / 60)) min to the 06:17 UTC nightly stop (Logic App, D-052)"
  [ "$left" -ge "$MIN_LEFT" ] || fail "nightly stop in $((left / 60)) min, need $((MIN_LEFT / 60))"
  # The aks-power GitHub cron is still a late backup (D-052) and has run 6.6-20 h late: make
  # sure the run for the latest 06:17 has already happened, or it may stop the cluster mid-run.
  last0617=$(date -u -d 06:17 +%s)
  [ "$(date +%s)" -ge "$last0617" ] || last0617=$((last0617 - 86400))
  sched=$(timeout 60 gh run list --workflow aks-power.yml --event schedule --limit 1 --json createdAt -q '.[0].createdAt' | tr -d '\r') || sched=''
  say "last scheduled aks-power run: ${sched:-unknown}"
  [ -n "$sched" ] && [ "$(date -d "$sched" +%s)" -ge "$last0617" ] ||
    fail "the aks-power cron for $(date -u -d "@$last0617" +%F) has not run yet; it could stop the cluster mid-run"

  prom_endpoint >/dev/null || fail "cannot find the Prometheus endpoint"
  [ "$FAILS" = 0 ] || die "$FAILS pre-flight check(s) failed"
  say "pre-flight ok"
}

# --- evidence ---

prom_endpoint() {
  MSYS_NO_PATHCONV=1 timeout 90 az resource show -g rg-gyazo-dev -n amw-gyazo-dev \
    --resource-type Microsoft.Monitor/accounts \
    --query properties.metrics.prometheusQueryEndpoint -o tsv | tr -d '\r'
}
promq() { # <name> <PromQL>: range over the whole run, 30 s step (the scrape interval)
  local q
  q=$(jq -rn --arg q "$2" '$q|@uri' | tr -d '\r')
  MSYS_NO_PATHCONV=1 timeout 90 az rest --method post --url "$EP/api/v1/query_range" \
    --resource https://prometheus.monitor.azure.com \
    --headers Content-Type=application/x-www-form-urlencoded \
    --body "query=$q&start=$((START - 60))&end=$(date +%s)&step=30s" >"$D/promql-$1.json" ||
    say "PromQL capture failed: $1"
}
promi() { # <name> <PromQL>: one instant value at the end of the run (totals; range sums double-count)
  local q
  q=$(jq -rn --arg q "$2" '$q|@uri' | tr -d '\r')
  MSYS_NO_PATHCONV=1 timeout 90 az rest --method post --url "$EP/api/v1/query" \
    --resource https://prometheus.monitor.azure.com \
    --headers Content-Type=application/x-www-form-urlencoded \
    --body "query=$q&time=$(date +%s)" >"$D/promql-total-$1.json" ||
    say "PromQL capture failed: total-$1"
}
capture_metrics() { # plan section 2, plus the edge counter that exists since M4
  local w
  EP=$(prom_endpoint) || { say "no Prometheus endpoint, metrics not captured"; return 0; }
  # Totals over the run: from the Job's creation (plus one scrape interval) to now.
  w=$(($(date +%s) - JOB_T0 + 30))
  say "PromQL totals over the last ${w}s"
  promi edge-by-class "sum by (envoy_response_code_class) (increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix=\"https-10443\"}[${w}s]))"
  promi api-by-class "sum by (status_class) (increase(http_requests_total{namespace=\"gyazo\"}[${w}s]))"
  promi worker-jobs "sum by (result) (increase(worker_jobs_total[${w}s]))"
  # Shapes over time (each point is a 1 min increase at a 30 s step: do not sum the points).
  promq edge-by-class 'sum by (envoy_response_code_class) (increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1m]))'
  promq api-by-class 'sum by (status_class) (increase(http_requests_total{namespace="gyazo"}[1m]))'
  promq api-5xx-ratio 'sum(rate(http_requests_total{namespace="gyazo",status_class="5xx"}[2m])) / sum(rate(http_requests_total{namespace="gyazo"}[2m]))'
  promq api-p95-by-route 'histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket{namespace="gyazo"}[2m])))'
  promq worker-jobs 'sum by (result) (increase(worker_jobs_total[15m]))'
  promq queue-depth 'max(worker_queue_depth)'
  promq process-start 'process_start_time_seconds{namespace="gyazo"}'
  promq up 'up{namespace="gyazo"}'
  promq api-available 'min_over_time(kube_deployment_status_replicas_available{namespace="gyazo",deployment="api"}[1m])'
  promq api-pod-ready 'kube_pod_status_ready{namespace="gyazo",condition="true",pod=~"api-.*"}'
}
capture_events() {
  local since
  since=$(date -u -d "@$START" +%Y-%m-%dT%H:%M:%SZ)
  k get events -o json | jqr --arg since "$since" '.items[]
    | select((.lastTimestamp // .eventTime // .firstTimestamp // "") >= $since)
    | [(.firstTimestamp // .eventTime), .lastTimestamp, .count // 1, .type, .reason,
       .involvedObject.kind + "/" + .involvedObject.name, (.message // "")[0:200]] | @tsv' \
    | sort >"$D/events-gyazo.tsv" || say "events not captured"
}
# uvicorn lifecycle and probe lines only: no request paths, so no image IDs.
LIFE='Started server process|Application startup complete|Uvicorn running|Shutting down|Waiting for (application shutdown|connections to close|background tasks)|Application shutdown complete|Finished server process|metrics server listening'
capture_api_lifecycle() {
  [ -z "$NEW" ] || k logs --timestamps "$NEW" >"$SCR/api-new.log" 2>/dev/null || true
  {
    echo "# old pod $OLD (log streamed from before the delete)"
    grep -E "$LIFE" "$SCR/api-old.log" 2>/dev/null || true
    grep -E '"GET /(healthz|readyz) ' "$SCR/api-old.log" 2>/dev/null | tail -n 4 || true
    echo "# new pod ${NEW:-none}"
    grep -E "$LIFE" "$SCR/api-new.log" 2>/dev/null || true
    grep -E '"GET /(healthz|readyz) ' "$SCR/api-new.log" 2>/dev/null | head -n 12 || true
  } >"$D/api-lifecycle.txt"
}
capture_envoy() { # access log around the kill, paths redacted (/i/<id> is a capability URL)
  local from to since
  [ "$T_KILL_MS" -gt 0 ] || return 0
  since=$(date -u -d "@$START" +%Y-%m-%dT%H:%M:%SZ)
  from=$(date -u -d "@$(((T_KILL_MS - SKEW_MS) / 1000 - 10))" +%Y-%m-%dT%H:%M:%S) # Envoy: node clock
  to=$(date -u -d "@$(((T_KILL_MS - SKEW_MS) / 1000 + 40))" +%Y-%m-%dT%H:%M:%S)
  timeout 90 kubectl -n envoy-gateway-system --request-timeout=60s logs -l "$ENVOY" -c envoy \
    --tail=-1 --since-time="$since" 2>/dev/null |
    jq -c -R --arg from "$from" --arg to "$to" 'fromjson? | select(type == "object" and .start_time != null)
      | select(.start_time >= $from and .start_time <= $to)
      | {start_time, method,
         path: ((.["x-envoy-origin-path"] // .path // "") | sub("\\?.*$"; "") | gsub("[A-Za-z0-9_-]{16,}"; "<ID>")),
         response_code, response_flags, response_code_details, upstream_host,
         upstream_transport_failure_reason, duration}' \
    | tr -d '\r' >"$D/envoy-access-window.jsonl" || say "Envoy access log not captured"
  jq -r '[.response_code, .response_flags, .upstream_host] | @tsv' "$D/envoy-access-window.jsonl" | tr -d '\r' |
    sort | uniq -c >"$D/envoy-access-window-counts.txt" || true
}
timeline() { # key moments relative to T_kill, from the archived files
  say "--- timeline (T = $T_KILL_ISO, local clock; watch times are receive times)"
  jqr -s --arg old "$OLD" --argjson t "$T_KILL_MS" '
      def rel: if . == null then "n/a" else "T+" + (((. - $t) / 1000 * 10 | round / 10) | tostring) + " s" end;
      ([.[] | select(.name == $old and .deleting != null)][0].rx | rel) as $del
      | ([.[] | select(.name == $old and .ev == "DELETED")][0].rx | rel) as $gone
      | ([.[] | select(.name != $old)][0] // {}) as $n
      | ([.[] | select(.name != $old and ((.cond.Ready // "") | startswith("True")))][0].rx | rel) as $ready
      | "old pod: deletionTimestamp seen \($del); DELETED \($gone)",
        "new pod \($n.name // "?"): first seen \($n.rx | rel); first Ready=True \($ready)"' \
    "$D/pods-watch.jsonl" 2>/dev/null | tee -a "$LOG" || true
  jqr -s --argjson t "$T_KILL_MS" '.[] | "T\(if .rx >= $t then "+" else "" end)\(((.rx - $t) / 1000 * 10 | round / 10)) s \(.ev) " +
      ([.eps[] | "\(.pod // .ip) r=\(.ready) s=\(.serving) t=\(.terminating)"] | join(" | "))' \
    "$D/endpointslice-watch.jsonl" 2>/dev/null | tee -a "$LOG" || true
  say "--- cluster-side T: old pod deletionTimestamp minus 45 s grace (API server clock, 1 s) and Killing events"
  jqr -s --arg old "$OLD" '[.[] | select(.name == $old and .deleting != null)][0].deleting // "n/a"' "$D/pods-watch.jsonl" 2>/dev/null |
    while read -r dts; do [ "$dts" = n/a ] && echo "deletionTimestamp n/a" || echo "deletionTimestamp $dts -> delete at $(date -u -d "@$(($(date -d "$dts" +%s) - 45))" +%H:%M:%S) (local T $(at "$T_KILL_MS"), node-clock T $(at $((T_KILL_MS - SKEW_MS))))"; done | tee -a "$LOG"
  awk -F'\t' '$5 == "Killing" { print $1, $2, $6, $7 }' "$D/events-gyazo.tsv" 2>/dev/null | tee -a "$LOG" || true
  say "--- failed rows (T+ is the send time on the node clock, minus T on the node clock = local T - skew)"
  rows "$CSV" | awk -F, '$8 == "0" { print $1, $3, $4, ($5 == "" ? "-" : $5), ($6 == "" ? "-" : $6) }' |
    while read -r ts kind seq status err; do
      awk -v ms="$(($(date -d "$ts" +%s%3N) - T_KILL_MS + SKEW_MS))" -v r="$kind $seq $status $err" \
        'BEGIN { printf "T%+.3f s %s\n", ms / 1000, r }'
    done | tee -a "$LOG"
}
hygiene() { # plan section 8: no key, no SAS, no image-ID-like tokens in data/
  local f n
  for f in "$CSV" "$D"/*; do
    [ -f "$f" ] || continue
    if grep -qE 'X-API-Key|sig=|/i/[A-Za-z0-9_-]{8,}' "$f"; then say "HYGIENE: check $f before committing"; fi
  done
  # Image IDs are 22 base62 characters (app/api/gyazo_api/images.py). Count standalone runs
  # of exactly 22 with an upper-case letter (digests and k8s words don't match); never print them.
  for f in "$CSV" "$D"/*; do
    [ -f "$f" ] || continue
    n=$(grep -oE '[0-9A-Za-z]+' "$f" | awk 'length == 22 && /[A-Z]/' | wc -l)
    [ "$n" = 0 ] || say "HYGIENE: $n image-ID-like token(s) in $f"
  done
  say "hygiene check done; still run gitleaks on the staged diff before committing"
}

# shellcheck disable=SC2329  # called by the EXIT trap
finish() { # each step runs even if the one before it failed
  local code=$? pid state
  trap - EXIT
  trap '' INT TERM HUP
  set +e
  for pid in "${PIDFILES[@]}"; do kill "$(cat "$pid" 2>/dev/null)" 2>/dev/null; done # the watch kubectls
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null; done
  if [ "$JOB_CREATED" = 1 ]; then
    # The CSV is the Job's full log, fetched before any delete (the stream may have been
    # re-attached or cut). Fallback: the last stream file.
    if k logs "job/$JOB" >"$CSV.tmp" 2>/dev/null && [ -s "$CSV.tmp" ]; then
      mv "$CSV.tmp" "$CSV"
    elif [ -n "$LIVE" ] && [ -s "$LIVE" ]; then
      cp "$LIVE" "$CSV"
    fi
    rm -f "$CSV.tmp"
    if job_ended; then
      state=$(k get job "$JOB" -o json | jqr '[.status.conditions[]? | select(.status == "True") | .type] | join(",")')
      say "load Job $JOB ended: $state; exit code $(k get pods -l job-name="$JOB" -o json | jqr '.items[0].status.containerStatuses[0].state.terminated.exitCode // "?"')"
    else
      say "undo: deleting the load Job $JOB (still running)"
      k delete job "$JOB" --ignore-not-found --timeout=45s || { say "load Job NOT deleted: kubectl -n gyazo delete job $JOB"; code=1; }
    fi
  fi
  {
    echo "# end state $(date -u +%FT%TZ)"
    k get deploy api worker -o wide
    k get pods -o wide
    k get jobs
    echo "restarts after: api $(restarts "$API"), worker $(restarts "$WORKER")"
  } >"$D/end-state.txt" 2>&1
  if [ "$JOB_CREATED" = 1 ]; then
    capture_events
    capture_api_lifecycle
    capture_envoy
    [ "$KILLED" = 0 ] || sleep "$SCRAPE_GAP"
    capture_metrics
    [ "$KILLED" = 0 ] || timeline
    say "clock skew at the end: $(skew_ms || echo 'not measured') (ms, error ms; at the start: $SKEW_MS)"
    say "--- load.py summary ($CSV)"
    grep '^# ' "$CSV" | tee -a "$LOG"
    hygiene
  fi
  say "finished with exit code $code; data in $CSV and $D. Take the dashboard screenshots now (README rule P5)."
  exit "$code"
}

run() {
  local gate_end
  [ -n "${OWNER_APPROVAL:-}" ] || die "set OWNER_APPROVAL to the owner's approval of the re-run"
  [ -z "$(git status --porcelain -- "$EXP" ":!$EXP/data")" ] || die "$EXP has uncommitted changes"
  SCR=${SCRATCH:-$(mktemp -d)}
  [ -d "$SCR" ] || die "SCRATCH=$SCR is not a directory"
  case "$(cd "$SCR" && pwd -P)/" in "$(pwd -P)"/*) die "SCRATCH must be outside the repo" ;; esac
  mkdir -p "$D"
  LOG=$D/run.log # the pre-flight output is evidence too (restarts before, skew, CPU)
  preflight
  OLD=$(api_pods)
  trap finish EXIT
  trap 'exit 130' INT TERM HUP
  say "run $RUN at commit $(git rev-parse HEAD); approval: $OWNER_APPROVAL"
  say "images: api $(k get deploy api -o json | jqr '.spec.template.spec.containers[0].image | split("@")[1][0:19]'), worker $(k get deploy worker -o json | jqr '.spec.template.spec.containers[0].image | split("@")[1][0:19]')"
  say "raw api logs (not for the repo): $SCR"
  start_watches

  JOB=load-steady-$(date -u +%s)
  JOB_T0=$(date +%s)
  JOB_CREATED=1 # before the create: the trap deletes it even if the answer is lost
  say "creating load Job $JOB"
  k create job "$JOB" --from=cronjob/load-steady
  wait_for 120 "load pod started" load_pod_started
  ensure_stream
  timeout "$WATCH_MAX" kubectl -n gyazo logs -f --timestamps "$OLD" >"$SCR/api-old.log" 2>&1 &
  PIDS+=("$!")

  # Gate on the last event of the baseline: a row with t >= GATE_T.
  gate_end=$((GATE_T + 120))
  wait_for "$gate_end" "baseline t >= ${GATE_T}s" gate_reached || die "no baseline: the CSV did not reach t=${GATE_T}s"
  ! job_ended || die "the load Job ended before the fault"
  baseline | tee -a "$LOG" || die "baseline not clean (plan section 6): nothing was broken"
  [ "$(api_pods)" = "$OLD" ] || die "api pod changed during the baseline ($(api_pods))"

  KILLED=1
  T_KILL_MS=$(date +%s%3N) # immediately before the DELETE; T_DONE_MS when kubectl returns
  k delete pod "$OLD" --wait=false
  T_DONE_MS=$(date +%s%3N)
  T_KILL_ISO=$(date -u -d "@$((T_KILL_MS / 1000))" +%Y-%m-%dT%H:%M:%S).$(printf '%03d' $((T_KILL_MS % 1000)))Z
  # README rule P3: the time-dependent predictions, from T alone, before reading the outcome.
  # Node clock = local - skew; the CSV and Envoy use the node clock.
  say "T_kill $T_KILL_ISO local (delete returned after $((T_DONE_MS - T_KILL_MS)) ms; skew ${SKEW_MS} ms, so T on the node clock is $(at $((T_KILL_MS - SKEW_MS)))). Predicted, node clock: failures (if any) sent $(at $((T_KILL_MS - SKEW_MS + 1500)))-$(at $((T_KILL_MS - SKEW_MS + 6000))) only; new pod Ready by $(at $((T_KILL_MS - SKEW_MS + 9000))); old pod SIGTERM ~$(at $((T_KILL_MS - SKEW_MS + 15000))), gone by $(at $((T_KILL_MS - SKEW_MS + 20000)))"
  wait_for 300 "replacement api pod Ready" new_ready ||
    die "replacement not Ready 5 min after the delete (plan section 6: describe pod, events, logs; a rollout restart needs approval)"
  say "new api pod $NEW Ready"
  wait_for 120 "old api pod $OLD gone" old_gone || say "old pod still exists 120 s after the delete (grace is 45 s): record it"
  k get pods -l "$API" -o jsonpath='{range .items[*]}{.metadata.name} created={.metadata.creationTimestamp} {range .status.conditions[*]}{.type}={.lastTransitionTime} {end} restarts={.status.containerStatuses[0].restartCount} node={.spec.nodeName}{"\n"}{end}' |
    tee "$D/api-pod-conditions.txt" | tee -a "$LOG"
  say "worker restarts now: $(restarts "$WORKER")"

  # 480 s of load from the Job start, then the verify phase (up to 180 s); activeDeadline 900 s.
  wait_for 780 "load Job ended" job_ended_checked || die "load Job did not end in time"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  case $MODE in
    check) preflight ;;
    run) run ;;
    *) echo "usage: rerun-1a.sh check | run"; exit 2 ;;
  esac
fi
