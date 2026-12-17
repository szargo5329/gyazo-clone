#!/usr/bin/env bash
# Experiment 4: bad deploy + rollback. See plan.md.
#
#   bash experiments/04-bad-deploy/run.sh check     # pre-flight only
#   GOOD_DIGEST=sha256:... OWNER_APPROVAL="<owner's words, UTC time>" \
#     bash experiments/04-bad-deploy/run.sh run     # observe the whole experiment
#   bash experiments/04-bad-deploy/run.sh gate      # right before merging the bad PR
#
# This script only watches. It reads the cluster, GitHub and the metrics, sends GET requests
# to the public site, and writes to data/. It never merges and never changes the cluster:
# people do that when the log says READY (plan.md section 5). So stopping it undoes nothing:
# the undo of the bad deploy is a git revert (plan.md section 6).
# shellcheck disable=SC2016  # $sha, $d ... in single quotes are jq variables
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

EXP=experiments/04-bad-deploy
HOST=https://gyazo-dev-px0x8.centralus.cloudapp.azure.com
REPO=szargo5329/gyazo-clone
CHART=deploy/helm/gyazo
BAD_DIGEST=sha256:0000000000000000000000000000000000000000000000000000000000000000
# From the live Argo CD config; the pre-flight stops if they no longer match (plan.md section 2).
SYNC_TIMEOUT=420 # controller.sync.timeout.seconds
REFS_CACHE=120   # timeout.reconciliation: also how long Argo CD remembers where main points
PICKUP_MAX=310   # longest wait for Argo CD to see a commit, when no sync is running
MERGE_WAIT=3600  # for a person to merge after READY
MAX_RUN=14400    # watchers stop by themselves after this, also if this script is killed
MIN_LEFT=3600    # no bad merge closer than this to the nightly stop
POLL=3 SETTLE_PAUSE=60

MODE=${1:-}
RUN=4-$(date -u +%Y%m%dT%H%M%SZ)
D=$EXP/data/$RUN
LOG=/dev/null
START=$(date +%s)
PIDS=() BAD_LIVE=0 MAIN_SHA='' SEEN_SHA=''

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$LOG"; }
die() { say "STOP: $*"; exit 1; }
k() { timeout 60 kubectl --request-timeout=30s "$@"; }
jqr() { jq -r "$@" | tr -d '\r'; } # jq on Windows writes CRLF
api() { timeout 30 gh api "$@" | tr -d '\r'; }
utc() { date -u -d "@$1" +%H:%M:%S; }
in_time() { [ "$(date +%s)" -lt $((START + MAX_RUN)) ]; }
time_left() { # seconds to the nightly stop
  local left=$(($(date -u -d 06:17 +%s) - $(date +%s)))
  [ "$left" -gt 0 ] || left=$((left + 86400))
  echo "$left"
}
phase() { echo "$1" >"$D/phase"; } # for the tripwire and the gate

wait_for() { # <seconds> <what> <command...>
  local end=$(($(date +%s) + $1)) what=$2
  shift 2
  until "$@"; do
    [ "$(date +%s)" -lt "$end" ] || { say "timed out waiting for: $what"; return 1; }
    sleep "$POLL"
  done
  say "ok: $what"
}

# --- one line of state: every gate and analyze.py read this, nothing else ---

snapshot() {
  local app objs
  app=$(k -n argocd get application gyazo -o json) || return 1
  objs=$(k -n gyazo get deploy,rs,pod,job -l 'app.kubernetes.io/name in (gyazo-api,gyazo-smoke)' -o json) || return 1
  # Via stdin: the objects are too long for a command line on Windows.
  printf '%s\n%s\n' "$app" "$objs" | jq -cs --argjson t "$(date +%s)" '
    def digest: .spec.template.spec.containers[0].image | split("@")[1];
    .[0] as $a | .[1].items as $o | $a.status.operationState as $op
    | {t: $t,
      app: {sync: $a.status.sync.status, health: $a.status.health.status, seen: $a.status.sync.revision,
        reconciled: $a.status.reconciledAt, conditions: [$a.status.conditions[]?.type]},
      op: {rev: ($op.syncResult.revision // $op.operation.sync.revision), phase: $op.phase,
        started: $op.startedAt, finished: $op.finishedAt, retries: ($op.retryCount // 0),
        partial: (($op.operation.sync.resources // []) | length > 0), message: $op.message},
      api: ($o[] | select(.kind == "Deployment" and .metadata.name == "api")
        | {digest: digest, generation: .metadata.generation, history_limit: .spec.revisionHistoryLimit,
          settled: (.metadata.generation == .status.observedGeneration and .status.replicas == .spec.replicas
            and .status.updatedReplicas == .spec.replicas and .status.availableReplicas == .spec.replicas)}),
      pods: [$o[] | select(.kind == "Pod" and .metadata.labels["app.kubernetes.io/name"] == "gyazo-api")
        | {name: .metadata.name, digest: (.spec.containers[0].image | split("@")[1]),
          created: .metadata.creationTimestamp, deleting: (.metadata.deletionTimestamp != null),
          ready: ([.status.conditions[]? | select(.type == "Ready")][0] | {ok: (.status == "True"), at: .lastTransitionTime}),
          conditions: ([.status.conditions[]? | {(.type): .lastTransitionTime}] | add),
          waiting: (.status.containerStatuses[0]?.state.waiting.reason
            // ([.status.conditions[]? | select(.type == "PodScheduled" and .status == "False")][0].reason)),
          restarts: (.status.containerStatuses[0]?.restartCount // 0)}],
      smoke: ([$o[] | select(.kind == "Job" and .metadata.name == "smoke-postsync")][0]
        | if . then {uid: .metadata.uid, created: .metadata.creationTimestamp,
            result: ([.status.conditions[]? | select(.status == "True" and (.type == "Complete" or .type == "Failed")) | .type][0])}
          else null end)}' | tr -d '\r'
}
watch_state() {
  local line
  while in_time; do
    if line=$(snapshot); then printf '%s\n' "$line" >>"$D/state.jsonl"; else echo "$(date -u +%H:%M:%S) snapshot failed"; fi
    sleep 2
  done
}
# An unknown image ID: the api has to ask Table storage before it can answer 404.
watch_lookup() {
  while in_time; do
    printf '%s,%s\n' "$(date +%s)" "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$HOST/i/AAAAAAAAAAAAAAAAAAAAAA" || true)" >>"$D/lookup.csv"
    sleep 5
  done
}

# The abort criterion (plan.md section 6). Only prints; people act. While it holds, the file
# "tripped" exists, and the script and the gate refuse the bad merge.
watch_abort() {
  local msg last='' at=0
  while in_time; do
    msg=$("$PY" "$EXP/analyze.py" tripwire "$D" "$(cat "$D/phase")" 2>>"$D/watch-errors.log" | tr -d '\r') ||
      msg="BLIND: the tripwire itself fails, see watch-errors.log"
    case $msg in ABORT* | POSSIBLE*) touch "$D/tripped" ;; *) rm -f "$D/tripped" ;; esac
    if [ "$msg" != "$last" ] || { [ -n "$msg" ] && [ $(($(date +%s) - at)) -ge 60 ]; }; then
      say "!! ${msg:-tripwire clear again}"
      last=$msg at=$(date +%s)
    fi
    sleep 5
  done
}

is() { # <jq condition> [jq args]: true for the newest state, if that is fresh
  local cond=$1
  shift
  tail -n 1 "$D/state.jsonl" 2>/dev/null | jq -e --argjson now "$(date +%s)" "$@" "(\$now - .t) < 45 and ($cond)" >/dev/null 2>&1
}
field() { tail -n 1 "$D/state.jsonl" | jqr "$1"; }

SERVING='.api.settled and .api.digest == $d and ([.pods[] | select(.deleting | not)]
  | length == 1 and all(.ready.ok and .digest == $d))'
SYNCED='.op.rev == $sha and .op.phase == "Succeeded" and .app.sync == "Synced" and .app.health == "Healthy"'
BLOCKED='any(.pods[]; .digest == $bad and (.waiting == "ErrImagePull" or .waiting == "ImagePullBackOff"))
  and any(.pods[]; .digest == $good and .ready.ok and (.deleting | not))'
serving() { is "$SERVING" --arg d "$1"; }
synced() { is "$SYNCED" --arg sha "$1"; }
op_for() { is '.op.rev == $sha' --arg sha "$1"; }
op_failed() { is '.op.rev == $sha and (.op.phase == "Failed" or .op.phase == "Error")' --arg sha "$1"; }
ended() { synced "$1" || op_failed "$1"; }
blocked() { is "$BLOCKED" --arg bad "$BAD_DIGEST" --arg good "$GOOD_DIGEST"; }
healed() { is '.op.partial and .op.phase == "Succeeded" and .op.started > $after and .api.history_limit == 3' --arg after "$1"; }

# --- git and GitHub, read-only ---

head_sha() { timeout 30 git ls-remote "https://github.com/$REPO.git" refs/heads/main | cut -f1; }
digest_at() { # <sha>: the api digest in the chart at that commit
  api -H 'Accept: application/vnd.github.raw' "repos/$REPO/contents/$CHART/values.yaml?ref=$1" |
    awk '/^[^ #]/ { top = $1 } top == "images:" && /^  [a-z]+:/ { image = $1 } top == "images:" && image == "api:" && $1 == "digest:" { print $2; exit }'
}
chart_tree() { api "repos/$REPO/contents/deploy/helm?ref=$1" --jq '.[] | select(.name == "gyazo") | .sha'; }
main_has() { # <digest>: main moved to a commit with this api digest; sets MAIN_SHA
  local sha digest
  sha=$(head_sha) || return 1
  [ -n "$sha" ] && [ "$sha" != "$SEEN_SHA" ] || return 1
  digest=$(digest_at "$sha") && [ -n "$digest" ] || return 1
  SEEN_SHA=$sha
  if [ "$digest" = "$1" ]; then MAIN_SHA=$sha; return 0; fi
  say "WARNING: unplanned commit ${sha:0:7} on main. The merge freeze is broken (plan.md section 4)"
  return 1
}
record_merge() { # <phase>: sets MERGED
  local row at
  for _ in 1 2 3 4 5; do # GitHub may need a moment to link the commit to its PR
    row=$(api "repos/$REPO/commits/$MAIN_SHA/pulls" --jq '.[0] | select(.merged_at) | [.number, (.created_at | fromdate), (.merged_at | fromdate)] | @csv') || row=''
    [ -z "$row" ] || break
    sleep "$POLL"
  done
  if [ -z "$row" ]; then
    at=$(api "repos/$REPO/commits/$MAIN_SHA" --jq '.commit.committer.date | fromdate') || at=''
    if [ -z "$at" ]; then
      at=$(date +%s)
      say "WARNING: GitHub gave no merge time for ${MAIN_SHA:0:7}; using now, which is too late by up to a few minutes"
    fi
    row=",,$at"
  fi
  echo "$1,$MAIN_SHA,$row" >>"$D/merges.csv"
  MERGED=${row##*,}
  say "$1 change is on main: ${MAIN_SHA:0:7}, PR ${row%%,*}, merged $(utc "$MERGED")"
}

# --- pre-flight, read-only ---

preflight() {
  local tool free edge skew left cm
  for tool in kubectl jq curl git gh az uv awk timeout; do
    command -v "$tool" >/dev/null || die "$tool not found"
  done
  [ "$(kubectl config current-context)" = aks-gyazo-dev ] || die "wrong kubectl context"
  cm=$(k -n argocd get cm argocd-cm argocd-cmd-params-cm -o json | jqr '[.items[].data] | add
    | [."controller.sync.timeout.seconds", ."timeout.reconciliation", ."timeout.reconciliation.jitter"] | join(" ")')
  [ "$cm" = "$SYNC_TIMEOUT ${REFS_CACHE}s 60s" ] || die "Argo CD timing is '$cm': redo the predictions in plan.md"
  k -n argocd get application gyazo -o json | jq -e '.spec.syncPolicy | .automated.enabled and .automated.selfHeal
    and (.automated.prune | not) and .retry.limit == 1' >/dev/null || die "the Application's sync policy changed"
  mkdir -p "$D"
  snapshot >"$D/state.jsonl" || die "cannot read the cluster"
  synced "$(field .op.rev)" || die "Argo CD is not Synced, Healthy and idle"
  serving "$(field .api.digest)" || die "api is not settled on one Ready pod"
  [ "$(field .api.history_limit)" = 3 ] || die "api revisionHistoryLimit is not 3 (leftover drift?)"
  SEEN_SHA=$(head_sha)
  [ "$(digest_at "$SEEN_SHA")" = "$(field .api.digest)" ] || die "main and the live api have different digests"
  free=$(k describe nodes | awk '
    function m(v) { return v ~ /m$/ ? v + 0 : v * 1000 }
    /^Allocatable:/ { a = 1 } a && $1 == "cpu:" { cap = m($2); a = 0 }
    /^Allocated resources:/ { r = 1 } r && $1 == "cpu" { f = cap - m($2); if (f > best) best = f; r = 0 }
    END { print best + 0 }')
  [ "$free" -ge 100 ] || die "only ${free}m CPU free, need 75m (second api pod 50m + smoke 25m)"
  edge=$(curl -sSI -m 10 "$HOST/" | tr -d '\r' | awk 'tolower($1) == "date:" { sub(/^[^ ]* /, ""); print }')
  [ -n "$edge" ] || die "the site does not answer"
  skew=$(($(date +%s) - $(date -d "$edge" +%s)))
  [ "${skew#-}" -le 5 ] || die "this machine's clock is ${skew}s off the cluster's"
  left=$(time_left)
  [ "$left" -ge 7200 ] || die "nightly stop (06:17 UTC) in $((left / 60)) min, need 120"
  PY=$(uv run --all-packages python -c 'import sys, httpx; print(sys.executable)' | tr -d '\r')
  [ -n "$PY" ] || die "no Python with httpx"
  prom_endpoint >/dev/null || die "cannot find the Prometheus endpoint"
  say "pre-flight ok: main ${SEEN_SHA:0:7}, synced $(field '.op.rev[0:7]'), api $(field '.api.digest[0:15]'), ${free}m CPU free, clock skew ${skew}s, $((left / 60)) min to the nightly stop"
}

# --- evidence at the end ---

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
capture() {
  local since
  since=$(date -u -d "@$START" +%Y-%m-%dT%H:%M:%SZ)
  # Argo CD's own account of events. Only these messages, cut short: no manifests, no values.
  k -n argocd logs statefulset/argocd-application-controller --since-time="$since" |
    grep -E 'msg="?(Initiated automated sync|Refreshing app status|Terminating in-progress|Updating operation state|Retrying operation|Skipping retrying|Skipping auto-sync: (already|failed)|Requesting app refresh caused by object update.* kind=Deployment name=api )' |
    grep -viE 'instrumentationkey|connectionstring' | cut -c1-400 >"$D/argocd-controller.log" || say "no controller log"
  k -n gyazo get events --sort-by=.lastTimestamp -o json | jqr --arg since "$since" '.items[]
    | select((.lastTimestamp // .eventTime) >= $since)
    | [.lastTimestamp, .count // 1, .reason, .involvedObject.kind + "/" + .involvedObject.name, .message[0:200]] | @tsv' \
    >"$D/events-gyazo.tsv" || say "no events"
  capture_alerts "$since" || { rm -f "$D/alerts.tsv"; say "alert history not captured"; }
  EP=$(prom_endpoint) || { say "no Prometheus endpoint, metrics not captured"; return 0; }
  promq edge-by-class 'sum by (envoy_response_code_class) (increase(envoy_http_downstream_rq_xx{envoy_http_conn_manager_prefix="https-10443"}[1m]))'
  promq api-available 'max(kube_deployment_status_replicas_available{namespace="gyazo",deployment="api"})'
  promq overviews 'sum by (pod, result) (worker_overview_requests_total)'
  promq cost 'sum by (pod) (worker_overview_cost_usd_total)'
}
capture_alerts() { # Azure's alert history (as in experiment 3), only what started during the run
  local sub since=$1
  sub=$(timeout 60 az account show --query id -o tsv | tr -d '\r') || return 1
  MSYS_NO_PATHCONV=1 timeout 90 az rest --method get \
    --url "https://management.azure.com/subscriptions/$sub/providers/Microsoft.AlertsManagement/alerts?api-version=2019-03-01&timeRange=1d" |
    jqr --arg since "$since" '.value[].properties.essentials | select(.startDateTime >= $since)
      | [(.alertRule | split("/") | last), .severity, .monitorCondition, .startDateTime] | @tsv' >"$D/alerts.tsv"
}
# shellcheck disable=SC2329  # called by the EXIT trap
finish() {
  local code=$? pid
  trap - EXIT
  trap '' INT TERM HUP
  set +e
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null; done
  capture
  rm -f "$D/phase" "$D/tripped"
  "$PY" "$EXP/analyze.py" "$D" | tr -d '\r' | tee "$D/summary.txt" || say "analyze.py failed, run it again on $D"
  if [ "$BAD_LIVE" = 1 ]; then
    say "!! main MAY STILL HOLD THE BAD DIGEST. Merge the revert PR now (plan.md section 6). The old pod should still be serving."
  fi
  say "finished with exit code $code; data in $D"
  exit "$code"
}

# --- the experiment ---

predict_revert() { # <sync start, 0 = not seen> <merge time>: written down before the outcome is known
  local stop=$(($1 + SYNC_TIMEOUT)) from to why
  if [ "$1" = 0 ]; then say "no prediction: bad sync not seen"; return 0; fi
  if [ "$2" -le $((stop - REFS_CACHE)) ]; then
    from=$stop to=$((stop + 15)) why="merged early enough: waits for the sync timeout only"
  elif [ "$2" -le "$stop" ]; then
    from=$stop to=$((stop + PICKUP_MAX)) why="merged in the last ${REFS_CACHE}s before the timeout: Argo CD may miss it once"
  else
    from=$2 to=$(($2 + PICKUP_MAX)) why="merged after the timeout: normal pick-up"
  fi
  say "PREDICTION: revert sync starts between $(utc "$from") and $(utc "$to"), finished by $(utc $((to + 60))) ($why)"
  echo "$1,$2,$from,$to,$((to + 60))" >"$D/prediction.csv"
}

too_late() { [ "$(time_left)" -lt "$MIN_LEFT" ]; }
bad_decided() { main_has "$BAD_DIGEST" || too_late || [ -e "$D/tripped" ]; }
why_not() { # why the bad PR must not be merged now, empty if nothing speaks against it
  if too_late; then
    echo "under $((MIN_LEFT / 60)) min to the nightly stop"
  elif [ -e "$D/tripped" ]; then
    echo "the abort criterion is met"
  fi
}
gate() { # exit 0 only if the bad PR may be merged now; needs the running watcher
  local why
  D=$(printf '%s\n' "$EXP"/data/4-*/ | tail -n 1)
  D=${D%/}
  [ "$(cat "$D/phase" 2>/dev/null)" = ready2 ] || die "GATE CLOSED: no watcher at READY 2"
  why=$(why_not)
  [ -z "$why" ] || die "GATE CLOSED: $why"
  synced "$(field .op.rev)" || die "GATE CLOSED: Argo CD is not steady, or the watcher's data is old"
  serving "$(field .api.digest)" || die "GATE CLOSED: the api is not steady"
  say "gate open: $(($(time_left) / 60)) min to the nightly stop, api steady. Merge now, if the owner approved it"
}

run() {
  [ -n "${OWNER_APPROVAL:-}" ] || die "set OWNER_APPROVAL to the owner's approval of plan.md section 7"
  [[ ${GOOD_DIGEST:-} =~ ^sha256:[a-f0-9]{64}$ ]] || die "set GOOD_DIGEST to the digest in the good PR"
  [ -z "$(git status --porcelain -- "$EXP" ":!$EXP/data")" ] || die "$EXP has uncommitted changes"
  preflight
  [ "$GOOD_DIGEST" != "$(field .api.digest)" ] || die "GOOD_DIGEST is already live, the good change would do nothing"
  LOG=$D/run.log
  trap finish EXIT
  trap 'exit 130' INT TERM HUP
  say "run $RUN at commit $(git rev-parse HEAD); good digest $GOOD_DIGEST; approval: $OWNER_APPROVAL"
  phase before
  watch_state 2>"$D/watch-errors.log" >&2 &
  PIDS+=($!)
  watch_lookup &
  PIDS+=($!)
  "$PY" scripts/load.py "$HOST" --target index --get-rps 1 --upload-interval 0 --duration "$MAX_RUN" >"$D/load.csv" 2>"$D/load-errors.log" &
  PIDS+=($!)
  watch_abort &
  PIDS+=($!)
  local good_sha bad_sha started before why
  sleep "$SETTLE_PAUSE"

  say "READY 1: merge the GOOD PR now"
  wait_for "$MERGE_WAIT" "good change on main" main_has "$GOOD_DIGEST"
  good_sha=$MAIN_SHA
  record_merge good
  wait_for $((PICKUP_MAX + 60)) "Argo CD started syncing it" op_for "$good_sha"
  wait_for $((SYNC_TIMEOUT + 60)) "that sync ended" ended "$good_sha"
  wait_for 60 "the good version is live, smoke test passed" synced "$good_sha" || die "the GOOD deploy failed: don't merge the bad one"
  wait_for 60 "one Ready api pod on the good digest" serving "$GOOD_DIGEST"
  sleep "$SETTLE_PAUSE"

  why=$(why_not)
  [ -z "$why" ] || die "do NOT merge the bad PR: $why"
  say "READY 2: open the BAD PR. When CI is green and it is reviewed, run 'run.sh gate', then merge it"
  phase ready2
  BAD_LIVE=1 # from here until the revert is live
  if ! wait_for "$MERGE_WAIT" "bad change on main, or a reason to stop" bad_decided || [ "$MAIN_SHA" = "$good_sha" ]; then
    [ "$(digest_at "$(head_sha)")" != "$GOOD_DIGEST" ] || BAD_LIVE=0
    why=$(why_not)
    die "do NOT merge the bad PR: ${why:-it took too long}"
  fi
  phase bad
  bad_sha=$MAIN_SHA
  record_merge bad
  started=0
  if wait_for $((PICKUP_MAX + 60)) "Argo CD started syncing it" op_for "$bad_sha"; then
    started=$(date -d "$(field .op.started)" +%s)
    say "bad sync started $(utc "$started"); Argo CD should stop it at $(utc $((started + SYNC_TIMEOUT)))"
    say "best case for the revert: merged by $(utc $((started + SYNC_TIMEOUT - REFS_CACHE)))"
    wait_for 90 "new pod can't pull its image, old pod still Ready" blocked || say "not the expected failure: go on with the revert"
  fi

  say "READY 3: open the REVERT PR, merge it when CI is green and reviewed"
  wait_for "$MERGE_WAIT" "revert on main" main_has "$GOOD_DIGEST"
  phase revert
  record_merge revert
  predict_revert "$started" "$MERGED"
  if [ "$(chart_tree "$MAIN_SHA")" = "$(chart_tree "$good_sha")" ]; then say "chart is identical to the good commit"; else say "WARNING: chart differs from the good commit"; fi
  wait_for $((SYNC_TIMEOUT + 2 * PICKUP_MAX)) "Argo CD started syncing the revert" op_for "$MAIN_SHA"
  wait_for $((SYNC_TIMEOUT + 60)) "that sync ended" ended "$MAIN_SHA"
  wait_for 60 "the revert is live, smoke test passed" synced "$MAIN_SHA"
  wait_for 60 "one Ready api pod on the good digest" serving "$GOOD_DIGEST"
  BAD_LIVE=0
  phase after
  sleep "$SETTLE_PAUSE"

  if [ "${DRIFT:-1}" = 1 ]; then
    before=$(field .op.started)
    say "READY 4: run the approved drift command (plan.md section 5, step 7)"
    wait_for 1800 "self-heal put the field back" healed "$before" || die "no repair seen: run the undo in plan.md section 6"
    sleep "$SETTLE_PAUSE" # would show a late smoke test or a pod restart
  fi
  say "done: the merge freeze can end"
}

# Can be sourced, to test single functions. Only acts when executed.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  case $MODE in
    check) D=$(mktemp -d); trap 'rm -f "$D/state.jsonl"; rmdir "$D"' EXIT; preflight ;;
    run) run ;;
    gate) gate ;;
    *) echo "usage: run.sh check | run | gate"; exit 2 ;;
  esac
fi
