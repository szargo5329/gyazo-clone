# Experiment 4: bad deploy and rollback (M6)

Status: **planned; not run.** Success criterion 4 and the M6 acceptance in `docs/spec.md` ("Git commit →
synced deploy; rollback documented"). Written 2026-12-17 UTC at main `79f7daf`, before any run.

Since 2026-12-17 a merge to `main` is a deploy: Argo CD applies it. This experiment merges a good
version, then a bad one, undoes the bad one with `git revert`, and measures each step. At the end it
changes one harmless setting by hand, to see Argo CD put it back. (AWS equivalent: a CodeDeploy
deployment that never gets healthy, undone by redeploying the previous revision.)

**The fault:** the api's image digest in `deploy/helm/gyazo/values.yaml` becomes `sha256:` plus 64 zeros.
No such image exists, so the new pod can't start, and the old pod should keep serving.

Files: `run.sh` (watches and measures, changes nothing), `analyze.py` (timeline and verdicts).

## 1. Hypotheses

"Pick-up" is the time from a merge until Argo CD starts to sync it. Section 2 derives the numbers.

| ID | Prediction | Refuted if |
|---|---|---|
| H4.1 | **A good merge is deployed.** Pick-up takes at most 310 s. The sync, smoke test included, succeeds within 90 s | Slower, or not `Succeeded` |
| H4.2 | **Nobody notices the good deploy.** Every `GET /` returns 200 and every lookup of an unknown image returns 404, through the pod swap | Any other answer (section 3 covers a network fault on our side) |
| H4.3 | **The bad merge does no harm.** The new pod waits in `ErrImagePull`/`ImagePullBackOff` and never gets Ready. The old pod stays Ready, and all answers are as in H4.2 until the revert is live | The new pod gets Ready, the old one doesn't stay Ready, or any other answer |
| H4.4 | **Argo CD gives up after 420–435 s,** without a retry and without a smoke test | Any other time, a retry, or a smoke Job |
| H4.5 | **The revert has to wait for that.** With S = start of the bad sync and R = merge of the revert, the revert's sync starts in the window below and finishes within 60 s after it | Outside the window that applies |
| H4.6 | **The rollback needs no new pod.** The pod from the good deploy serves from start to end, with 0 restarts | Another pod, or a restart |
| H4.7 | **Nobody is alerted.** No Azure alert starts during the run | Any alert |
| H4.8 | **Self-heal repairs a manual change within 10 s,** without a smoke test or a pod restart | Slower, not repaired, a new smoke Job, or another pod |
| H4.9 | **It costs almost nothing.** Exactly two smoke Jobs (good and revert), and at most $0.002 of model tokens | More Jobs or a higher cost |

**H4.5, the window for the start of the revert's sync:**

| Revert merged | Its sync starts | Why |
|---|---|---|
| R ≤ S + 300 s | S + 420 to S + 435 s | Argo CD knows the new commit by the time the bad sync stops |
| S + 300 < R ≤ S + 420 s | S + 420 to S + 730 s | It may still use a remembered, older `main`, and look again one pick-up later |
| R > S + 420 s | R to R + 310 s | Normal pick-up |

Example: revert merged 240 s after the bad sync started. It goes live 180–255 s after the merge, although
applying it takes seconds. `run.sh` writes the window for the real S and R to its log **before** the
outcome is known.

H4.7 is a gap we expect to confirm: a stuck deploy is silent today.

## 2. Where the numbers come from

| Number | Source | Label |
|---|---|---|
| 120 s + up to 60 s random | `timeout.reconciliation` and `.jitter`, live ConfigMap `argocd-cm` | verified |
| **Pick-up at most about 300 s** (310 used) | Argo CD looks at git on a 120 s tick plus the random delay, and skips a tick if its last look is under 120 s old (`needRefreshAppStatus`, `controller/appcontroller.go`, v3.6.6). The sum can reach 300 s | design-verified |
| Pick-up in practice | Gaps between looks on 2026-12-17: 259, 212, 133, 204, 123 and 158 s (controller log) | verified |
| 420 s | `controller.sync.timeout.seconds`, live ConfigMap `argocd-cmd-params-cm` | verified |
| No retry after a timeout | `processRequestedAppOperation`: a terminated sync is never retried. The one retry is for syncs that fail by themselves, such as a failed smoke test | design-verified |
| The bad sync can't fail earlier | Argo CD waits while a rollout is "Progressing". Kubernetes gives up on a rollout after `progressDeadlineSeconds` = 600 s, later than 420 s | 600 s verified live, the rest design-verified |
| The 300 s limit in H4.5 | When a sync ends, Argo CD may use a remembered position of `main` that is up to 120 s old: 420 − 120 = 300 | design-verified |
| Sync time, 90 s | The first sync took 17 s, smoke test included, with the image already on the node. A pull adds about 10 s (Argo CD's 221 MB image took 9 s). The rest is margin | 17 s and 9 s verified |
| No downtime | `maxUnavailable: 0`, `maxSurge: 1` and a 15 s `preStop` sleep in `templates/api.yaml` | design-verified |
| Repair within 10 s | Argo CD watches the Deployment and starts the first repair without a delay (`selfHealRemainingBackoff`) | design-verified |

**Two times per change, kept apart:** *merge to live* (Argo CD and Kubernetes) and *PR opened to live*,
which adds review and CI. CI is the slowest required workflow: `pr`, median 92 s, range 75–200 s over the
last 25 successful PR runs (verified, `gh run list`).

## 3. Which fault, and what it doesn't prove

| Candidate | What happens | User impact | Does not prove |
|---|---|---|---|
| **A. Image digest that doesn't exist (recommended)** | The new pod never starts. The sync hangs until 420 s | None expected | That the probes catch a broken app: no new code ever runs |
| B. Readiness that always fails (a wrong probe path) | The new pod runs but gets no traffic. Same 420 s wait | None expected | Anything more about Argo CD. It runs a second api copy and needs a template edit |
| C. Passes the probes, fails the smoke test | The new version **goes live**. The sync fails after one retry, and self-heal stays off until the next commit | **Yes**, until the revert is live | The 420 s trap |

**Why A:** a wrong digest is a likely mistake, because digests are pinned by hand. It is a one-line change
in the file every deploy edits. It can't reach users, data, AI, IAM, secrets, network rules or scaling.
It also runs into the most interesting trap: the fix has to wait for the failed sync.

**Case C is optional, not part of this run, and needs its own approval.** Example: `publicBaseUrl` set to
`https://bad.invalid`. The smoke test fails at once, without an upload or AI cost. Until the revert is
live, every new upload returns a link that doesn't work; existing links keep working. Expect 5–15 minutes
of that. Use only a `.invalid` name: the smoke test sends the owner key to this address. It is worth
having later, because it is the only case where a bad version reaches users.

**Blind spots of the measurement**
- Uploads aren't tested during the bad phase. Each one needs the owner key and may call the model. The
  unknown-image lookup does reach the api and Table storage.
- Requests are sent from one computer: `GET /` once a second and a lookup every 5 s. A shorter gap can be
  missed, and a local network fault looks like an outage. A failure counts against H4.2 or H4.3 if it is an
  HTTP status; a connection error is checked against the gateway's own 5xx count first.
- The cluster is read every 2–3 s. The end of the bad sync can be gone before the next read, so H4.4 uses
  Argo CD's log.
- One run per case. The pick-up time is partly random, so one value is a sample, not an average.

## 4. Steady state, preconditions and merge freeze

**Steady state:** Argo CD `Synced`, `Healthy` and idle; one Ready api pod; `main` and the cluster on the
same digest; the site answers 200.

`run.sh check` tests this (read-only), and that Argo CD's timing is still what section 2 assumes, at
least 100m CPU is free, the clock is within 5 s, and the nightly stop (06:17 UTC) is at least 2 hours away.

Before the run:
1. This plan is reviewed and merged. PR #88 is merged or parked: it edits the same `values.yaml`.
2. **Merge freeze: no other merge to `main` until `run.sh` says so.** An unrelated commit, even docs only,
   makes Argo CD try the bad version again, which starts **another 420 s wait**. It also forces the open PR
   to be updated and its CI to run again, because branch protection requires up-to-date branches.
3. The **good PR** is open, green and reviewed. It changes only the api digest, to the newest image that
   `build` pushed from `main`. Candidate: `sha256:b7b8a6da416f60a9e42f3bf225f69e9690dc99fb7d949d4792e2f9c3516b82ca`,
   run 49963984771, commit `79f7daf` (verified in the run's log). `app/` hasn't changed since the live image
   was built, so it should behave the same. The PR names the run, and the reviewer checks it.

**Required checks.** Nothing is bypassed: no `--admin` merge, no change to branch protection.

| Would it catch the bad digest? | |
|---|---|
| The chart's schema | No. It checks the format, and 64 zeros fit. `helm lint --strict` passes and only the image line of the render differs (verified) |
| checkov, kubeconform, gitleaks | Expected to pass: format and policy only (untested for this PR) |
| `e2e`, image builds | No. They build from source and never read the digest |
| `evals` | Skipped, so no cost. After #88 it still skips digest changes |
| **The reviewer** | **Yes.** D-050 requires checking the digest against a build run. This PR knowingly fails that, so its title and text say it is deliberate |

So today only a person stops this mistake. A CI check that the digest exists is the obvious follow-up.

## 5. Method

Start the watcher as a background task and follow its log. It prints `READY n` when a person should act.

```bash
bash experiments/04-bad-deploy/run.sh check
GOOD_DIGEST=sha256:... OWNER_APPROVAL="<owner's words, UTC time>" \
  bash experiments/04-bad-deploy/run.sh run
```

| Step | Who | What |
|---|---|---|
| 1 | script | Pre-flight, then 60 s of steady state |
| 2 | **merge** | `READY 1`: merge the good PR. The script waits for the sync, the smoke test and one Ready pod on the new digest. **If this deploy fails, stop here** and revert it |
| 3 | orchestrator | `READY 2`: open the bad PR from the new `main` (below). Wait for CI and the review |
| 4 | **merge** | Merge the bad PR |
| 5 | orchestrator | `READY 3`, once the new pod is stuck: open the revert PR (below). Wait for CI and the review |
| 6 | **merge** | Merge the revert, whatever the clock says: don't wait to land in a nicer window. The script logs the prediction, then waits for the good state |
| 7 | **kubectl** | `READY 4`: make the harmless change (below). Argo CD should undo it |
| 8 | script | Saves evidence and prints the verdicts. The freeze ends |

The bad PR can't be prepared earlier: it changes the same line as the good one.

```bash
# Step 3: the bad PR
git fetch origin && git switch -c exp/bad-digest origin/main
# in deploy/helm/gyazo/values.yaml, set images.api.digest to sha256: + 64 zeros
git commit -am "exp(04): DELIBERATELY BAD api digest, reverted right after"

# Step 5: the undo
git fetch origin && git switch -c exp/revert-bad-digest origin/main
git revert --no-edit <merge commit of the bad PR>

# Each PR: gh pr create, CI green, review, then
gh pr merge <number> --squash

# Step 7: keep 4 old ReplicaSets instead of 3. Restarts nothing.
kubectl -n gyazo patch deployment api --type=merge -p '{"spec":{"revisionHistoryLimit":4}}'
```

**Why this change in step 7:** git sets the field, so Argo CD must repair it. It only decides how many old,
empty ReplicaSets are kept, so no pod restarts and nobody is affected. It comes last because self-heal is off
while the last sync has failed, and because a repair after `main` has moved on would be a full sync with
a smoke test. `DRIFT=0` skips it.

Every wait has a timeout. The script waits at most 60 minutes for each merge.

## 6. Abort and undo

**The undo is the revert PR, not a script.** `run.sh` changes nothing, so if it dies, only measurements are
lost. What guarantees the undo:

1. **The bad state is safe to leave for a while.** The old pod keeps serving. If it were restarted, even by the
   nightly stop, Kubernetes would start the good version again, because the rollout isn't allowed to
   remove it (design-verified).
2. **The owner approves the bad merge and its revert together.** The bad PR isn't merged without both.
   The revert is not covered by the standing approval, because the bad merge isn't either.
3. **Anyone with merge rights can do it without this computer.** On the merged bad PR on GitHub, press
   **Revert**, wait for CI, then merge.
4. **If the session dies:** the owner does step 3 if there is no "revert is live" message 45 minutes after
   the bad merge. On exit, the script warns if the bad digest may still be on `main`.

**Abort if** the site returns errors for more than 30 s, or the old pod isn't Ready. Before the bad merge,
aborting means not merging. After it, merge the revert at once.

**Emergency, only if users see errors and the revert can't wait. Each command needs the owner's approval.**
The order matters: with auto-sync on, Argo CD could undo the manual fix.

```bash
# 1. Stop Argo CD from starting new syncs
kubectl -n argocd patch application gyazo --type merge -p '{"spec":{"syncPolicy":{"automated":{"enabled":false}}}}'
# 2. End the running sync. Skip this if none is running
kubectl -n argocd patch application gyazo --type merge -p '{"status":{"operationState":{"phase":"Terminating"}}}'
# 3. Put the good image back
kubectl -n gyazo set image deployment/api api=acrgyazodevpx0x8.azurecr.io/gyazo-api@<good digest>
# 4. Merge the revert, then switch auto-sync back on
kubectl apply -f deploy/argocd/application.yaml
```

Step 2 sets the same field as Argo CD's own "terminate" button, which our read-only UI doesn't offer
(design-verified). All four are untested. Never use `helm rollback`, `upgrade` or `uninstall`.

**If self-heal doesn't repair step 7 within 2 minutes:** run the same patch with `3`.

## 7. What the owner approves

The standing approval (D-038, class 4) is not used for any step: the owner says yes to each one. All can be
approved together beforehand.

| # | Action | Effect | User impact |
|---|---|---|---|
| 1 | Merge the good PR | Argo CD replaces the api pod and runs the smoke test (1 test image) | None expected |
| 2 | Merge the **bad** PR. **This is the fault** | One api pod that can't start, next to the working one. For about 7–15 minutes no other deploy is possible, and self-heal is off from the timeout until the revert is synced | None expected |
| 3 | Merge the revert PR | The stuck pod is removed, and the smoke test runs (1 test image) | None |
| 4 | `kubectl patch` of `revisionHistoryLimit`, 3 → 4. Also the same patch back to 3, only if self-heal fails | Argo CD sets it back | None |
| 5 | No other merges to `main` during the run | Other work waits | None |

Not in this list, so ask again: the emergency commands in section 6, and case C.

**If a prediction is wrong:** the worst realistic case is that the api is down until the revert or the
emergency path is done. Stored images aren't touched.

**Duration:** 35–50 minutes expected, mostly waiting for CI, reviews and Argo CD. Reserve 2 hours.

**Cost**
- **Model:** $0 expected. The smoke test always uploads the same image, and the worker reuses the saved
  description: the smoke test after the first Argo CD sync was a cache hit (verified, worker metrics). A real
  call costs about $0.0006. Upper limit: 2 syncs, each retried once, with 2 calls of $0.0016 each, is
  **$0.013**, against the $2 M-AI budget.
- **Compute:** no new node. It needs 75m CPU; 1388m was free (verified, 2026-12-17). The cluster has to run
  during the experiment, as usual.
- **CI:** free for a public repo. Each merge also pushes three images to the registry, as every merge does.

**Not touched:** IAM, secrets, network rules, scaling, the worker, Terraform, Argo CD's own settings.

## 8. What to record

`run.sh` writes to `data/<RUN>/`:

| File | Content |
|---|---|
| `run.log` | Approval, commits, every gate, and the H4.5 prediction |
| `merges.csv` | Per change: commit, PR, time opened, time merged (from GitHub) |
| `state.jsonl` | Every 2–3 s: Argo CD status, api pods with condition times, smoke Job |
| `load.csv`, `lookup.csv` | Every request and its answer |
| `argocd-controller.log` | When Argo CD looked at git, started, stopped and repaired. Selected messages only |
| `events-gyazo.tsv`, `alerts.tsv`, `promql-*.json` | Kubernetes events, Azure alerts, gateway responses, api availability, AI calls and cost |
| `summary.txt` | Times per change, and a verdict per hypothesis |

No image IDs, keys or connection strings are collected: smoke test and app logs are never read. Before
committing, still search `data/` for `InstrumentationKey`, `sig=`, `X-API-Key` and `/i/`.

**Deviation from `experiments/README.md`:** metrics are saved as data instead of a dashboard screenshot, as in
experiment 5. A screenshot of the Argo CD page during the stuck sync is worth taking by hand.

`results.md` must report merge to live **and** PR opened to live, and say that A proves nothing about a bad
version that does start.

**What has been checked**
- **Verified (2026-12-17 UTC):** `run.sh check` passes on the live cluster. The evidence step ran on the live
  cluster for the time of the first sync. shellcheck and ruff are clean.
- **Verified in a simulation:** the full run and an interrupted one. Argo CD and cluster answers were live
  objects with changed fields, and times were shortened. The site requests were real.
- **Untested:** every merge and `kubectl` change here, and how the script reads a real failed sync.
