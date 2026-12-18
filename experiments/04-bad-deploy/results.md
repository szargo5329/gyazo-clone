# Experiment 4: bad deploy and rollback — results

Status: **run 2026-12-17 06:19–06:35 UTC, written up.** The self-heal step was run later that day, at 19:47 UTC (section 9). Plan:
[plan.md](plan.md). Data: [`data/4-20261217T061902Z/`](data/4-20261217T061902Z/).

Labels: **verified** (a data file or command output), **design-verified** (read in the code only),
**untested**. All times are UTC.

## Summary

We merged a good version, then one whose api image doesn't exist, then undid the bad one with `git revert`.
Argo CD did every deploy by itself.

- **A merge deploys.** The good version was live 1 min 57 s after its merge, smoke test included. **Verified.**
- **No request failed.** The old pod kept serving while the new one was stuck: all 927 page requests
  returned 200 and all 175 lookups of an unknown image returned 404, over the whole run. **Verified.**
- **The rollback worked, but it had to wait.** The revert was live 5 min 23 s after its merge. 5 min 9 s of that
  was Argo CD waiting for the bad sync to time out. Applying it took 14 s. **Verified.**
- **Nobody would have known.** No alert started, although the deploy was stuck for 7 minutes. **Verified.**
- **A manual change was undone in 0.7 s,** in a separate run at 19:47 UTC (section 9). **Verified.**
- All nine hypotheses held.

**What this does not show:** what happens when a bad version *does* start. This one never ran any code, which
is the easy case. A version that passes its probes but fails the smoke test would go live (section 6).

## 1. Run log

- **Approval:** the owner, in chat ("Yes, run it"; "yes, go"; orchestrator-reported, `run.log`).
- **Script:** `run.sh` at commit `4c1a3f2`, with `DRIFT=0` (orchestrator-reported).
- **Reviews:** each of the three PRs was approved by a fresh reviewer and had green CI before its merge
  (orchestrator-reported; CI is visible on the PRs). The bad one was merged only after `run.sh gate` said "gate open" (06:25:53; orchestrator-reported, the gate prints to the
  terminal only).

| Change | PR | Commit on `main` | api digest |
|---|---|---|---|
| Good | #91 | `bed3cfb` | `sha256:b7b8a6da…`, build run 49963984771 |
| Bad | #94 | `d48e160` | `sha256:` + 64 zeros |
| Revert | #95 | `c734631` | same as good; the chart is identical (`run.log`) |

**Deviations:** no dashboard screenshot was taken; the metrics are saved as data. Step 7 of the plan, the manual change that Argo CD should undo, was skipped. It needs a command
that asks the owner for permission, and the owner was asleep. It was run at 19:47 UTC the same day (section 9).

## 2. Timeline (verified: `merges.csv`, `argocd-controller.log`, `events-gyazo.tsv`, `state.jsonl`)

| Time | Event |
|---|---|
| 06:20:44 | Good PR merged |
| 06:22:18 | Argo CD starts to sync it |
| 06:22:26 | New api pod Ready, old one told to stop |
| 06:22:41 | Smoke test done, sync succeeded |
| 06:25:56 | **Bad PR merged** |
| 06:26:21 | Argo CD starts to sync it |
| 06:26:23 | First read with the new pod in `ErrImagePull`. The old pod stays Ready |
| 06:26:42 | Revert PR opened |
| 06:28:12 | **Revert merged** |
| 06:29:39 | First read that shows `OutOfSync`: Argo CD has seen the revert, but the bad sync is still running |
| 06:33:21 | The bad sync is stopped after exactly 420 s. The revert's sync starts in the same second |
| 06:33:22 | The stuck pod is deleted |
| 06:33:35 | Smoke test done, revert live |

## 3. Times per change (verified: `summary.txt`, `merges.csv`)

| | Pick-up | Sync | Merge to live | PR opened to live |
|---|---|---|---|---|
| Good | 94 s | 23 s | **117 s** | Not meaningful: the PR was opened 2 h 19 min before its merge and waited for the run |
| Bad | 25 s | stopped after 420 s | never | never |
| Revert | 309 s | 14 s | **323 s** | 413 s (6 min 53 s), CI and review included |

From the bad merge to the good state again: **7 min 39 s**.

## 4. Measurements

**From outside** (verified, `load.csv`, `lookup.csv`; one computer, through the public address):

| | Requests | Result | Slowest |
|---|---|---|---|
| `GET /`, once a second | 927 | 927 × 200, no connection error | 245 ms (the first one); p95 59 ms |
| Lookup of an unknown image, every 5 s | 175 | 175 × 404 | not recorded |

Page requests were never more than 1.02 s apart, so a gap of up to about a second could have been missed.

**From the gateway and the cluster** (verified, `promql-*.json`, 30 s steps): no 5xx response, and never fewer than
1 available api replica.

**AI:** both smoke tests reused the saved description (2 cache hits). No model call, $0.

## 5. Recovery

The undo was `git revert` through the normal path: PR, CI, review, merge. Nothing was bypassed and no one touched
the cluster.

| Where the 7 min 39 s went | |
|---|---|
| Argo CD picks up the bad merge | 25 s |
| Open the revert PR | 21 s |
| CI, review and merge of the revert | 90 s |
| **Wait for the bad sync to time out** | **309 s** |
| Apply the revert, smoke test included | 14 s |

The revert was prepared and expected here. In a real incident, someone first has to notice and find the cause.

## 6. Verdicts

| ID | Verdict | Evidence |
|---|---|---|
| H4.1 good merge is deployed | **Confirmed** | Picked up after 94 s (limit 310), synced in 23 s (limit 90) |
| H4.2 nobody notices the good deploy | **Confirmed** | 78 × 200 and 15 × 404, from 10 s before that sync started to 45 s after it ended |
| H4.3 the bad merge does no harm | **Confirmed** | New pod only ever in `ErrImagePull` or `ImagePullBackOff`, old pod always Ready; 459 × 200 and 87 × 404 |
| H4.4 Argo CD gives up after 420–435 s | **Confirmed** | 420 s, no retry, no smoke Job |
| H4.5 the revert waits for that | **Confirmed** | Predicted 06:33:21–06:33:36 in `run.log` at 06:28:21, five minutes before. Started 06:33:21, finished 14 s later |
| H4.6 no new pod for the rollback | **Confirmed** | The same pod from start to end of the bad phase, 0 restarts |
| H4.7 nobody is alerted | **Confirmed** | No alert started during the run. Read once, right after the end, so one that came later would be missed |
| H4.8 self-heal within 10 s | **Confirmed** (19:47 UTC, section 9) | Set back after 0.68 s by a partial sync. Same pod, 0 restarts, no smoke Job seen |
| H4.9 almost no cost | **Confirmed** | 2 smoke Jobs, $0 of model tokens |

One run per case. The pick-up times (94 s and 25 s) are samples, not averages. Only the first of three windows
in H4.5 was tested: a revert merged less than 300 s after the bad sync started.

## 7. Lessons

1. **Kubernetes protected the users, not Argo CD.** `maxUnavailable: 0` keeps the old pod until the new one is
   Ready (design-verified; the data shows that the old pod stayed). Argo CD only noticed that the rollout didn't finish.
2. **A fast fix can still land slowly.** Argo CD saw the revert, but finishes or times out the running sync first.
   Reverting faster would not have helped here. The setting that decides this is the 420 s timeout, and lowering
   it risks stopping slow but healthy deploys. Ending the sync by hand is the emergency path (plan.md section 6,
   untested).
3. **A stuck deploy is silent.** With one pod still serving, no user-facing alert can fire. It needs its own alert.
4. **No automated check caught it.** Every required check on #94 passed with 64 zeros as the digest. Outside an
   experiment, the reviewer has to notice.

5. **The time to the nightly stop is not predictable.** `run.sh` assumes 06:17 UTC, the workflow's schedule. GitHub
   starts it late: the last eight scheduled runs came between 6 h 38 min and 19 h 58 min after 06:17 (`gh run list`,
   read after the run; not archived). The one for this day came at 12:55. A late stop could have hit the run.

## 8. Follow-ups

| Follow-up | Owner | Trigger |
|---|---|---|
| ~~Alert when a sync fails or is stuck~~ Done 2026-12-18 (D-053); not yet seen firing | orchestrator | Closed |
| ~~CI check that a pinned image digest exists in the registry~~ Done 2026-12-17 (#102, D-051). It checks that our build pushed the image, not that the registry still has it | orchestrator | Closed |
| ~~Run the self-heal step (H4.8)~~ Done 2026-12-17 19:47 UTC (section 9) | orchestrator | Closed |
| ~~A nightly stop that comes on time~~ Done 2026-12-18 (D-052, Logic App at 06:17 UTC); a manual run worked, the first scheduled run not yet seen | orchestrator | Closed |
| Case C: a version that starts but fails the smoke test | owner decides, needs its own approval | M9 known gaps |

## 9. Self-heal (H4.8), run separately at 19:47 UTC

Data: [`data/4b-20261217T194714Z/`](data/4b-20261217T194714Z/). Before it, the app was Synced and Healthy at `main` 34c2e2c. One command, as in
plan.md section 5:

`kubectl -n gyazo patch deployment api --type=merge -p '{"spec":{"revisionHistoryLimit":4}}'`

| Time (`watch.log`, the observer's clock) | Event |
|---|---|
| 19:47:32.060 | First read with the manual value, 4 |
| 19:47:32.738 | **Back to 3**, git's value: **0.68 s later** |

The patch time itself wasn't logged, so 0.68 s is how long the manual value was seen, not the exact time from the command to the repair. Both events fall in the same second as Argo CD's OutOfSync and its sync start.

- **How:** Argo CD marked the app OutOfSync and ran a *partial* sync of this one Deployment, done at 19:47:33
  (`controller.log`). **Verified.**
- **No side effects:** the same api pod with 0 restarts, and no smoke Job in the list or the events afterwards
  (`after.txt`, `events-gyazo.txt`). **Verified.**
- **Deviation:** this step ran without `run.sh`. A separate watch recorded the Deployment, so there is no request
  log for it.
- **Not shown:** one run, one harmless field, and `main` hadn't moved since the last sync. If it has, a repair is
  expected to be a full sync with the smoke test (design-verified). Self-heal doesn't remove objects that someone
  adds by hand.
- **Unrelated:** the api and worker pods were 14 minutes old. Azure had replaced the node (node image upgrade
  started 19:22:58, new node 19:31:55; activity log and node list, read by the orchestrator, not archived).
