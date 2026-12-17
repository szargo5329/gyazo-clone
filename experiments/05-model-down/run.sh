#!/usr/bin/env bash
# Experiment 5: model endpoint down. See plan.md; section 7 lists every object this changes.
#
#   bash experiments/05-model-down/run.sh check      # pre-flight only, read-only
#   OWNER_APPROVAL="<owner's words, UTC time>" bash experiments/05-model-down/run.sh run
#
# The repo's "ask" permission rules match single kubectl commands, not a script that contains
# them. So `run` must only be started after the owner approved plan.md section 7 in chat.
# The fault expires by itself (fault.sh), also if this script is killed.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

EXP=experiments/05-model-down
HOST=https://gyazo-dev-px0x8.centralus.cloudapp.azure.com
FAULT_SECONDS=495     # + at most 45 s to kill a stuck worker = the approved 9 min
FAULT_PHASE_NEEDS=350 # 200 s of bursts + 120 s tracking + Job start
SCRAPE_GAP=45         # Prometheus scrapes every 30 s; let it see a pod's last values
UPLOAD_GAP=75         # 60 s rate-limit window + clock skew
POLL=3 UNDO_PAUSE=10 WATCH_PAUSE=10 # seconds between checks, undo attempts, snapshots
PROBE=app.kubernetes.io/name=gyazo-model-probe
WORKER=app.kubernetes.io/name=gyazo-worker

MODE=${1:-}
RUN=5-$(date -u +%Y%m%dT%H%M%SZ)
D=$EXP/data/$RUN
LOG=/dev/null
FAULT_SET=0 PROBE_SET=0 WATCH_PID='' START=$(date +%s)

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$LOG"; }
die() { say "STOP: $*"; exit 1; }
k() { timeout 60 kubectl -n gyazo --request-timeout=30s "$@"; }
jqr() { jq -r "$@" | tr -d '\r'; } # jq on Windows writes CRLF
mark() { echo "$1,${2:-$(date +%s)}" >>"$D/epochs.csv"; } # times analyze.py needs for H5.5

wait_for() { # <seconds> <what> <command...>
  local end=$(($(date +%s) + $1)) what=$2
  shift 2
  until "$@"; do
    [ "$(date +%s)" -lt "$end" ] || { say "timed out waiting for: $what"; return 1; }
    sleep "$POLL"
  done
  say "ok: $what"
}

# --- state checks (field names checked against the live objects, plan.md section 4) ---

worker_command() { k get deploy worker -o json | jqr '.spec.template.spec.containers[0].command // [] | length'; }

# The rollout is finished and only its pods are left: none terminating, all Ready.
worker_settled() {
  local deploy pods
  deploy=$(k get deploy worker -o json) || return 1
  pods=$(k get pods -l "$WORKER" -o json) || return 1
  jq -en --argjson d "$deploy" --argjson p "$pods" '
    ($d.spec.replicas) as $n
    | $n >= 1 and $d.metadata.generation == $d.status.observedGeneration
    and $d.status.replicas == $n and $d.status.updatedReplicas == $n
    and $d.status.availableReplicas == $n
    and ($p.items | length) == $n
    and all($p.items[]; .metadata.deletionTimestamp == null
        and any(.status.conditions[]; .type == "Ready" and .status == "True"))' >/dev/null
}

# Every worker pod's current container printed this line of fault.sh.
workers_logged() { # <text>
  local pods p out
  pods=$(k get pods -l "$WORKER" -o json | jqr '.items[].metadata.name') || return 1
  [ -n "$pods" ] || return 1
  for p in $pods; do
    out=$(k logs "$p") || return 1
    [[ $out == *"$1"* ]] || return 1
  done
}
healed() { worker_settled && workers_logged "exp5: fault expired, starting normally"; }

job_ended() { # <job>: Complete or Failed (SuccessCriteriaMet/FailureTarget come earlier)
  k get job "$1" -o json | jq -e 'any(.status.conditions[]?;
    (.type == "Complete" or .type == "Failed") and .status == "True")' >/dev/null
}

live_replicaset() {
  k get rs -l "$WORKER" -o json | jqr '[.items[] | select(.spec.replicas > 0) | .metadata.name] | join(",")'
}

# --- pre-flight, read-only ---

preflight() {
  local tool ctx free skew edge left
  for tool in kubectl jq curl az python timeout; do
    command -v "$tool" >/dev/null || die "$tool not found"
  done
  ctx=$(kubectl config current-context)
  [ "$ctx" = aks-gyazo-dev ] || die "kubectl context is $ctx"
  worker_settled || die "worker is not settled"
  [ "$(worker_command)" = 0 ] || die "worker has a command override (leftover fault?)"
  say "worker ReplicaSet $(live_replicaset), image $(k get deploy worker -o json | jqr '.spec.template.spec.containers[0].image')"
  k get hpa keda-hpa-worker -o json | jq -e '.status.desiredReplicas == 1' >/dev/null || die "HPA wants more than 1 worker"
  k get scaledobject worker -o json | jq -e 'any(.status.conditions[]; .type == "Paused" and .status == "True") | not' >/dev/null || die "KEDA is paused"
  k get sa smoke -o name >/dev/null || die "service account smoke missing"
  k get secretproviderclass smoke-owner-api-key -o name >/dev/null || die "SecretProviderClass missing"
  [ -z "$(k get cronjob,job,netpol,cm -l "$PROBE" -o name)" ] || die "probe objects already exist"
  free=$(timeout 60 kubectl describe nodes | awk '
    function m(v) { return v ~ /m$/ ? v + 0 : v * 1000 }
    /^Allocatable:/ { a = 1 } a && $1 == "cpu:" { cap = m($2); a = 0 }
    /^Allocated resources:/ { r = 1 } r && $1 == "cpu" { f = cap - m($2); if (f > best) best = f; r = 0 }
    END { print best + 0 }')
  [ "$free" -ge 100 ] || die "only ${free}m CPU free, need 75m (surge worker 50m + probe 25m)"
  edge=$(curl -sSI -m 10 "$HOST/" | tr -d '\r' | awk 'tolower($1) == "date:" { sub(/^[^ ]* /, ""); print }')
  [ -n "$edge" ] || die "the site does not answer"
  skew=$(($(date +%s) - $(date -d "$edge" +%s)))
  [ "${skew#-}" -le 15 ] || die "this machine's clock is ${skew}s off the cluster's"
  left=$(($(date -u -d 06:17 +%s) - $(date +%s)))
  [ "$left" -gt 0 ] || left=$((left + 86400))
  [ "$left" -ge 2700 ] || die "nightly stop (06:17 UTC) in $((left / 60)) min, need 45"
  prom_endpoint >/dev/null || die "cannot find the Prometheus endpoint"
  say "pre-flight ok: ${free}m CPU free, clock skew ${skew}s, $((left / 60)) min to the nightly stop"
}

# --- evidence (no keys, no image IDs: worker logs are filtered before they touch disk) ---

prom_endpoint() {
  MSYS_NO_PATHCONV=1 timeout 90 az resource show -g rg-gyazo-dev -n amw-gyazo-dev \
    --resource-type Microsoft.Monitor/accounts \
    --query properties.metrics.prometheusQueryEndpoint -o tsv | tr -d '\r'
}
promq() { # <name> <PromQL>
  local q
  q=$(jq -rn --arg q "$2" '$q|@uri' | tr -d '\r')
  MSYS_NO_PATHCONV=1 timeout 90 az rest --method post --url "$EP/api/v1/query_range" \
    --resource https://prometheus.monitor.azure.com \
    --headers Content-Type=application/x-www-form-urlencoded \
    --body "query=$q&start=$START&end=$(date +%s)&step=30s" >"$D/promql-$1.json" ||
    say "PromQL capture failed: $1"
}
capture_metrics() {
  EP=$(prom_endpoint) || { say "no Prometheus endpoint, metrics not captured"; return 0; }
  promq max-dequeue 'max(worker_max_dequeue_count)'
  promq queue-depth 'max(worker_queue_depth)'
  promq jobs 'sum by (pod, result) (worker_jobs_total)'
  promq overviews 'sum by (pod, result) (worker_overview_requests_total)'
  promq tokens 'sum by (pod, kind) (worker_overview_tokens_total)'
  promq cost 'sum by (pod) (worker_overview_cost_usd_total)'
  promq hpa-desired 'max(kube_horizontalpodautoscaler_status_desired_replicas{namespace="gyazo",horizontalpodautoscaler="keda-hpa-worker"})'
  promq worker-available 'max(kube_deployment_status_replicas_available{namespace="gyazo",deployment="worker"})'
  promq edge-by-class 'sum by (envoy_response_code_class) (increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1m]))'
}
worker_log() { # <name> [--previous]: counts and ID-free lines only
  local raw
  raw=$(k logs -l "$WORKER" --prefix --timestamps --tail=-1 "${@:2}" 2>/dev/null) || return 0
  {
    grep -E 'overview failed|exp5:|shutdown requested|metrics server listening' <<<"$raw" || true
    echo "# processed jobs: $(grep -c 'processed id=' <<<"$raw" || true)"
    echo "# transient failures: $(grep -c 'transient failure' <<<"$raw" || true)"
  } >"$D/worker-log-$1.txt"
}
watch_workers() { # pod conditions and replica counts every 10 s (README rule P6)
  while :; do
    echo "# $(date -u +%H:%M:%S)"
    k get deploy worker --no-headers || true
    k get hpa keda-hpa-worker --no-headers || true
    k get pods -l "$WORKER" -o json | jq -c '.items[] | {name: .metadata.name, created: .metadata.creationTimestamp,
      deleting: .metadata.deletionTimestamp, restarts: .status.containerStatuses[0].restartCount,
      started: .status.containerStatuses[0].state.running.startedAt,
      last: .status.containerStatuses[0].lastState.terminated.exitCode,
      conditions: [.status.conditions[] | {(.type): .lastTransitionTime}] | add}' || true
    sleep "$WATCH_PAUSE"
  done
}

# --- phases ---

probe_job() { # <phase> <bursts>: CronJob JSON on stdin, Job JSON on stdout
  jq --arg host "$HOST" --arg phase "$1" --arg run "$RUN" --arg bursts "$2" '{
      apiVersion: "batch/v1", kind: "Job",
      metadata: {name: ("model-probe-" + $phase), namespace: "gyazo", labels: .spec.jobTemplate.metadata.labels},
      spec: (.spec.jobTemplate.spec | .template.spec.containers[0].args =
        [$host, "--phase=" + $phase, "--run=" + $run, "--bursts=" + $bursts])
    }'
}
save_probe() { # <phase>
  local csv
  csv=$(k logs "job/model-probe-$1" 2>/dev/null) || return 0
  printf '%s\n' "$csv" >"$D/$1.csv"
}
probe() { # <phase> <bursts>
  say "probe $1: $(($2 * 4)) uploads"
  k get cronjob model-probe -o json | probe_job "$@" | k create -f -
  # The Job ends after its last upload is tracked, so this waits for the last event.
  wait_for 450 "probe $1 ended" job_ended "model-probe-$1"
  save_probe "$1"
}
upload_gap() { # <phase>: the next phase must not share a rate-limit window with this one
  local last wait
  last=$(awk -F, '$1 == "upload" && $4 > m { m = $4 } END { print int(m) }' "$D/$1.csv")
  wait=$((last + UPLOAD_GAP - $(date +%s)))
  if [ "$wait" -gt 0 ]; then sleep "$((wait < UPLOAD_GAP ? wait : UPLOAD_GAP))"; fi
}

fault_patch() { # <epoch when the fault ends>
  jq -n --rawfile s "$EXP/fault.sh" --arg until "$1" '{spec: {template: {spec: {containers:
    [{name: "worker", command: ["sh", "-c", ($s | gsub("\r"; "") | sub("__FAULT_UNTIL__"; $until))]}]}}}}'
}
break_model() {
  local patch
  FAULT_UNTIL=$(($(date +%s) + FAULT_SECONDS))
  patch=$(fault_patch "$FAULT_UNTIL")
  FAULT_SET=1 # before the patch: undo even if the answer gets lost
  say "FAULT: patching the worker, expires by itself at $(date -u -d "@$FAULT_UNTIL" +%H:%M:%S)"
  k patch deploy worker --type=strategic -p "$patch"
}
undo_fault() {
  [ "$FAULT_SET" = 1 ] || return 0
  local i
  mark undo_started || true
  for i in 1 2 3 4 5; do
    if k patch deploy worker --type=strategic \
      -p '{"spec":{"template":{"spec":{"containers":[{"name":"worker","command":null}]}}}}' &&
      [ "$(worker_command)" = 0 ]; then
      FAULT_SET=0
      say "undo: worker command override removed"
      return 0
    fi
    say "undo attempt $i failed"
    sleep "$UNDO_PAUSE"
  done
  say "UNDO FAILED. The fault still expires by itself at $(date -u -d "@$FAULT_UNTIL" +%H:%M:%S) UTC; remove the override later (plan.md section 6)."
  return 1
}
remove_probe() {
  [ "$PROBE_SET" = 1 ] || return 0
  k delete job -l "$PROBE" --ignore-not-found --timeout=45s || return 1
  k delete -k "$EXP/manifests" --ignore-not-found --timeout=45s || return 1
  PROBE_SET=0
  say "undo: probe objects removed"
}
# shellcheck disable=SC2329  # called by the EXIT trap
finish() { # each step runs even if the one before it failed
  local code=$? p
  trap - EXIT
  trap '' INT TERM HUP
  set +e
  undo_fault || code=1
  wait_for 150 "worker settled" worker_settled || code=1
  for p in baseline fault recovery; do
    if [ "$PROBE_SET" = 1 ] && [ ! -s "$D/$p.csv" ]; then save_probe "$p"; fi
  done
  k get events --sort-by=.lastTimestamp -o wide >"$D/events-gyazo.txt"
  remove_probe || { say "probe objects NOT removed, see plan.md section 6"; code=1; }
  [ -z "$WATCH_PID" ] || kill "$WATCH_PID" 2>/dev/null
  capture_metrics
  python "$EXP/analyze.py" report "$D" | tr -d '\r' | tee "$D/summary.txt"
  say "finished with exit code $code; data in $D"
  exit "$code"
}

run() {
  [ -n "${OWNER_APPROVAL:-}" ] || die "set OWNER_APPROVAL to the owner's approval of plan.md section 7"
  [ -z "$(git status --porcelain -- "$EXP" ":!$EXP/data")" ] || die "$EXP has uncommitted changes"
  preflight
  local before
  before=$(live_replicaset)
  mkdir -p "$D"
  LOG=$D/run.log
  trap finish EXIT
  trap 'exit 130' INT TERM HUP
  say "run $RUN at commit $(git rev-parse HEAD); approval: $OWNER_APPROVAL"
  watch_workers >"$D/workers.log" 2>&1 &
  WATCH_PID=$!
  PROBE_SET=1
  k apply -k "$EXP/manifests"

  probe baseline 6
  python "$EXP/analyze.py" gate "$D/baseline.csv" --expect ready --min 22 || die "baseline is not healthy, nothing was broken"
  worker_log baseline
  sleep "$SCRAPE_GAP"

  break_model
  wait_for 150 "fault rolled out" worker_settled
  wait_for 30 "fault active in every worker" workers_logged "exp5: model endpoint overridden"
  mark fault_active
  mark fault_until "$FAULT_UNTIL"
  upload_gap baseline
  [ $((FAULT_UNTIL - $(date +%s))) -ge "$FAULT_PHASE_NEEDS" ] || die "not enough fault time left for the probe"
  probe fault 6
  mark fault_probe_end
  worker_log fault
  python "$EXP/analyze.py" gate "$D/fault.csv" --expect failed --min 24 || say "fault phase differs from the prediction, see the summary"

  # Nobody restores anything here: the fault has to end by itself.
  say "waiting for the fault to expire at $(date -u -d "@$FAULT_UNTIL" +%H:%M:%S)"
  wait_for $((FAULT_UNTIL - $(date +%s) + 120)) "fault expired by itself, worker healthy" healed
  say "worker container started at $(k get pods -l "$WORKER" -o json | jqr '[.items[].status.containerStatuses[0].state.running.startedAt] | join(",")')"
  worker_log fault-until-expiry --previous
  upload_gap fault
  probe recovery 2
  python "$EXP/analyze.py" gate "$D/recovery.csv" --expect ready --min 7 || say "recovery differs from the prediction, see the summary"
  worker_log recovery
  sleep "$SCRAPE_GAP"

  undo_fault
  wait_for 150 "worker back on its normal template" worker_settled
  [ "$(live_replicaset)" = "$before" ] || die "worker ReplicaSet is $(live_replicaset), expected $before"
  say "worker template is the same as before the run ($before)"
  sleep "$SCRAPE_GAP"
}

# scripts/tests/test_exp05_model_down.py sources this file and runs run() and single functions
# against a stub kubectl, with the pauses above set to about 0. Only act when executed.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  case $MODE in
    check) preflight ;;
    run) run ;;
    *) echo "usage: run.sh check | run"; exit 2 ;;
  esac
fi
