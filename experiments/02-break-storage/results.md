# Experiment 2: break storage access — results

Status: **run 2026-12-11 (UTC), written up.** Plan: [plan.md](plan.md). Method: D-035.

Every claim is labelled **verified** (command output, CSV, run ID), **design-verified** or
**untested**. The raw data is in [`data/2-20261211T024137Z/`](data/2-20261211T024137Z/) and
the load CSV is [`data/2-20261211T024137Z.csv`](data/2-20261211T024137Z.csv). Neither holds
keys or image IDs (checked with grep for 20+ character IDs: none). The api and worker logs
contain image IDs, so they stay outside the repo; only counts and times appear here.

## Summary

The owner removed the api identity's **Storage Blob Data Contributor** role while sparse
load was running.

- Uploads started failing **2 min 12 s** later.
- **Every** upload then failed with HTTP **500**, at normal latency.
- Image views went on returning 302 throughout: they use the table and a cached
  user-delegation key, not the removed role.
- No data was lost: every upload that got a 201 reached `ready` (verified). Failed uploads
  left no record or job, because the blob is written first (design-verified, H2.4).
- `EdgeErrorRatioExperiment` fired **2 min 48 s** after the first failure, and the
  production **ticket** burn-rate alert fired 54 s after that.
- The production **page** alert did **not** fire. The load had been running for 29.5 min
  before the first failure (the delete came at 27 min, and enforcement took about 2 min
  more). Those successful requests diluted the 1-hour window below the page threshold. (The plan assumed 3 min.) This is a real property of
  multi-window burn-rate alerts, not a defect (section 3, H2.7).
- Restoring the role with Terraform (`apply.yml`) brought uploads back about **5 s** after
  the apply finished. The upload outage lasted about 6 min 10 s in total.
- Unplanned finding: two views returned **503** *before* the fault. Both were Envoy
  upstream connection resets: a keep-alive race between Envoy and uvicorn (section 4).

## 1. Run log

All steps ran against the dev cluster at commit **main `7abf135`**. The images were the
digest-pinned api `sha256:279907a7…` and worker `sha256:788a5ec9…` (PR #54), plus the
load image from `deploy/manifests/experiments`.

Owner approvals are quoted from the chat on 2026-12-10/11 (UTC):

- "Yes, run all three": experiment 2, plus the 3a and 3b variants of experiment 3.
- "yes, approve it": the orchestrator approves the restore gate.

| Step | Time (UTC) | Who | Evidence |
|---|---|---|---|
| Load templates installed (5.0) | 02:40 | orchestrator, D-038 class 3 at `7abf135`; `kubectl diff` showed only 3 new suspended CronJobs and NetworkPolicy `load` | verified (apply output) |
| Pre-flight (4.2) | 02:40 | orchestrator | verified (below) |
| Load Job `load-sparse-1796956897` started | 02:41:42 | orchestrator | verified |
| Baseline gate (t ≥ 180 s) | 02:44:45 | orchestrator: 1 seed 201, 18 uploads 201, 37 views 302, no 429 | verified (CSV) |
| **Role delete** (`az role assignment delete --ids <assignment ID>`) | **03:09:01** (activity log: Started 03:09:02.75, Succeeded 03:09:04.80) | **owner**, in their own terminal (the orchestrator's permission settings deny `az role assignment delete`) | verified ([activity-role-assignments.tsv](data/2-20261211T024137Z/activity-role-assignments.tsv)) |
| First upload 500 (**F**) | 03:11:13 | — | verified (CSV) |
| `EdgeErrorRatioExperiment` Fired | 03:14:01 | Azure Monitor | verified ([alerts.tsv](data/2-20261211T024137Z/alerts.tsv)) |
| Restore apply started | 03:14:52 | orchestrator: `gh workflow run apply.yml --ref main`, run [48704333074](https://github.com/szargo5329/gyazo-clone/actions/runs/48704333074) | verified |
| `EdgeAvailabilityBurnRateHigh` Fired | 03:14:55 | Azure Monitor | verified |
| Restore plan read (local, at `7abf135`) | 03:15 | orchestrator: `module.identity.azurerm_role_assignment.api["blob_contributor"]` will be created; **1 to add, 0 to change, 0 to destroy** | verified |
| Gate approved | 03:16:32 | orchestrator, on the owner's in-session "yes, approve it" | verified |
| Role write (activity log) | 03:16:51 to 03:16:53 | `apply.yml` | verified |
| Last upload 500 (**R**) | 03:17:23 | — | verified (CSV) |
| First upload 201 after the fault | 03:17:33 | — | verified (CSV) |
| Apply run finished (success) | 03:17:28 | — | verified |
| Recovery gate: 30 consecutive 201s | 03:22:26 | orchestrator | verified |
| `EdgeErrorRatioExperiment` Resolved | 03:29:57 | Azure Monitor | verified |
| Load Job complete (`SuccessCriteriaMet`) | 03:31:47 | — | verified |
| `EdgeAvailabilityBurnRateHigh` Resolved | 03:42:58 | Azure Monitor | verified |
| Experiment rule disabled (5.6.4) | 03:46:09 gate approval | PR #58 (fresh reviewer, auditor), re-plan at merged `d5ae757`: **0 add, 1 change, 0 destroy** (`edge-availability` group, `enabled` true → false); D-038 class 1. Run [48708123793](https://github.com/szargo5329/gyazo-clone/actions/runs/48708123793) succeeded. Read-back: `EdgeErrorRatioExperiment False`, both burn-rate rules `True` | verified |

**Pre-flight (verified):**
- api 1/1 and worker 1/1, 0 restarts, no Pending pods.
- Node CPU requests 2212m of 3860m (57 %).
- `gyazo-tls` Ready, and no `apply.yml` run pending.
- The api identity had 6 role assignments (`az role assignment list --assignee <api principal ID> --all -o table`), and exactly 1 Storage Blob Data Contributor
  (scope: container `images`).
- All 3 edge rules enabled.
- Edge background traffic on `https-10443`: **0** requests over 30 m, 1 h and 6 h.
- Action group `ag-gyazo-dev` had **0** email receivers.

**Deviation: the role was removed after 27 min of load, not 3.** The owner was asked to run
the delete after the 3-minute baseline. It came at 03:09:01, 27 min 19 s into the load.
Following the reviewer's note, B (load before F) is recomputed from the actual start:
**B = 1,771 s**, not the planned 180 s. This changes the H2.7 prediction (section 3).

Timing resolution: the owner's command printed 03:09:01, and the activity log shows the delete
Succeeded at 03:09:04.80. Uploads were sent every 10 s, so the true onset lies between the
last 201 (03:11:03) and F (03:11:13). Time to effect is therefore 1 min 58 s to 2 min 12 s,
rounded to "about 2 min" here.

## 2. Load summary (verified, `load.py` footer)

```
view:   total=600 ok=598 [302=598 503=2]  p50=13.2 ms p95=32.7 ms
upload: total=299 ok=261 [201=261 500=38] p50=44.7 ms p95=76.7 ms max=1908.6 ms
verify_status: total=262 ok=262   verify_view: total=262 ok=262
data check: PASS (failed verify rows=0)
```

The 2 view 503s came at 03:02:23 and 03:04:03, before the delete (section 4). All 38
upload 500s fall between F (03:11:13) and R (03:17:23), and no upload in that window got a
201: the change from all-201 to all-500 was a clean switch, with no mixed period (H2.1).

## 3. Hypotheses

| # | Result | Evidence |
|---|---|---|
| H2.1 time to effect ≤ 10 min | **Confirmed.** F − delete = **2 min 12 s**. There was no mixed period: the last 201 came at 03:11:03, and every upload from 03:11:13 to 03:17:23 (38 of 38) returned 500. | verified (CSV, activity log) |
| H2.2 failure mode: every upload 500, normal latency | **Confirmed.** All failed uploads in the fault returned 500. The upload p95 for the whole run was 76.7 ms; the one slow request, 1.9 s max, was a 201. No 503s and no timeouts on uploads. | verified (CSV) |
| H2.3 views and api unaffected | **Confirmed for the fault.** Every view from the delete to the end of the run returned 302, and the api had 0 restarts, `available` min 1, and stayed Ready since 02:26:00. The 2 view 503s came **before** the delete and have a separate cause (section 4), so they don't refute the hypothesis. They are recorded as a finding. | verified (CSV, `promql-api-restarts`, `promql-api-available`, `api-pod-conditions.txt`) |
| H2.4 no partial writes, no data loss | **No data loss: confirmed (verified).** Data check PASS: 262 of 262 accepted uploads (1 seed + 261) reached `ready` and viewed 302, and worker `error`, `invalid`, `malformed` and `poison` all stayed at 0. **No orphan record or job from the 38 failed uploads: design-verified, not measured.** `app/api/gyazo_api/storage.py:129-159` writes the blob first and only then creates the table entity and queue message, so a 403 on the blob stops before either. No table or queue count was taken. | CSV footer, `promql-worker-results.json`; code read |
| H2.5 SLI ratio 0.30–0.34 at full failure; api-side agrees | **Confirmed.** Edge 2m peak **0.333** (03:17:07); api-side 2m peak **0.333** (03:17:37). Both ratios hold a 0.333 plateau from about 03:13 to 03:17. Request counts from the CSV: 40 edge 5xx (38 upload 500s plus the 2 pre-fault view 503s, which the api never saw) against 38 api-side 500s. The `increase()` range sums in `promql-edge-by-class` and `promql-api-by-route-class` are overlapping 1-minute buckets, not request counts, so they aren't compared here. | verified (`promql-edge-ratio-2m`, `promql-api-5xx-ratio`, `promql-edge-by-class`, `promql-api-by-route-class`) |
| H2.6 experiment rule Fired ≤ 6 min after F | **Confirmed.** Fired at F + **2 min 48 s**, inside the derived window of 2.2–3.1 min. | verified (`alerts.tsv`) |
| H2.7 critical **and** high rules Fired ≤ 6 min after F | **Partly refuted.** The high (ticket) rule fired at F + 3 min 42 s. The critical (page) rule **never fired**. Recomputed with the actual B = 1,771 s: the 1h ratio is 0.1·t / (0.3·(B + t)), which passes 0.072 only after **t > 488 s (8.1 min)**. The fault lasted t = 370 s, so the 1h ratio peaked near 0.058 (formula; measured 1h peak **0.0618**, which also counts the 2 pre-fault 503s). The high rule's 30m window (peak 0.074) and 6h window (peak 0.062) both passed its lower threshold of 0.03. The 6h window was not filled, because there was 50 min of load and no background, so its value equals the 1h value. The plan's prediction assumed B = 180 s. | verified (measured ratios, `alerts.tsv`); prediction design-verified |
| H2.8 recovery ≤ 10 min after the restore apply, no restart | **Confirmed.** First 201 at 03:17:33, **5 s** after the apply run finished (the role write succeeded at 03:16:53, so effectively 40 s after the write). 30 consecutive 201s by 03:22:26, with no api restart. | verified (CSV, apply run, activity log) |
| H2.9 alerts resolve: experiment and critical ≤ 15 min after R, high ≤ 50 min after R | **Confirmed.** Experiment rule Resolved at R + **12 min 34 s**; high rule Resolved at R + **25 min 35 s**. The critical rule never fired, so it had nothing to resolve. | verified (`alerts.tsv`) |
| H2.10 notification | **Untested.** The action group has 0 email receivers (pre-flight), so the alerts were visible only in Azure Monitor. M4 known gap: the owner adds an email receiver. | verified (receiver count); delivery untested |

**What H2.7 teaches.** A multi-window burn-rate alert pages on how much of the *budget* a
fault burns, not on how bad it looks right now. A 33 % error rate is a 66.7× burn rate. For 6 min that is about 6.9 h of budget at the
sustainable rate, or about 1 % of a 30-day budget. It is fast, but the 1h window's average
stays under 14.4× unless the fault lasts about 8 min at this traffic. So it raises a ticket rather than paging. That is the intended trade-off,
which keeps short incidents on low-traffic services from waking anyone. The fast,
short-window experiment rule exists to catch the fault quickly regardless. This is
design-verified against the rule expressions in `observability/rules/slo.yml:46-85`.

## 4. Finding: Envoy to uvicorn keep-alive race (pre-fault 503s)

**What happened (verified).** Two views returned 503, at 03:02:23.593 and 03:04:03.592,
about 6.6 and 5 min before the delete. The Envoy access log lines for both, and for the
requests around them, are archived (paths redacted) in
[`envoy-access-0302-0304.jsonl`](data/2-20261211T024137Z/envoy-access-0302-0304.jsonl). For
both 503s:

```
response_code=503 response_flags=UC duration=0
response_code_details=upstream_reset_before_response_started{connection_termination}
```

In each case the upload in the same load tick started 9–12 ms earlier and succeeded on a
different upstream connection. The failed view went out on another pooled upstream
connection, one that the view loop had reused every 5 s. Its last request before the
failure was 5.011 s earlier (03:02:18.593 → 03:02:23.604) and 5.013 s earlier
(03:03:58.593 → 03:04:03.606). That is just past uvicorn's 5.0 s keep-alive timeout, so
uvicorn had begun closing each connection when Envoy reused it. This is verified from
[`envoy-upstream-conn-reuse.jsonl`](data/2-20261211T024137Z/envoy-upstream-conn-reuse.jsonl),
which holds every request on those two upstream connections around each failure. The api log has no line for either request, so the api never received them.

**Why (timing verified; mechanism design-verified).**
- uvicorn closes idle keep-alive connections after **5 s** by default (`--timeout-keep-alive`),
  and `app/api/Dockerfile` doesn't override it.
- Envoy keeps upstream connections in its pool for much longer, and doesn't know that
  uvicorn is about to close one.
- `load-sparse` sends a view every 5 s. So a connection is sometimes reused at the same
  moment uvicorn closes it, and Envoy gets a reset before any response (`UC`).
- At experiment 1's 2 req/s, connections never sat idle for 5 s, which is why that run never
  showed this.

This is the same failure as the AWS ALB 502 that appears when a target's keep-alive timeout
is shorter than the ALB's idle timeout.

**Impact.** 2 of 600 views (0.33 %), at a rate of one request every 5 s. Real users see this
at low and sporadic traffic, which describes this service.

**Fix options (follow-up, not done here).**
1. Give uvicorn a keep-alive longer than Envoy's upstream idle timeout, for example
   `--timeout-keep-alive 75`. This is a one-line change in the Dockerfile.
2. Have Envoy retry idempotent requests on connect-failure or reset: an Envoy Gateway
   `BackendTrafficPolicy` retry on `reset` for GETs.

Option 1 removes the cause; option 2 only hides it. The recommendation is option 1, and
option 2 can be added later. Tracked as an M4 known gap. The fix is verified only once a
`load-sparse` run shows 0 `UC` resets.

## 5. Notes and follow-ups

- **Changes from the written plan:**
  - The alerts list API version `2023-07-12-preview` doesn't exist. The capture script
    used `2019-05-05-preview`.
  - `az role assignment list --role … --all` crashes in the Azure CLI ("No value for given
    attribute"), so the assignment ID was resolved with a JMESPath filter instead, and the
    owner deleted it by `--ids`. The effect is the same, exactly one assignment, and this is
    more precise than delete-by-role.
  - Approving the restore gate was planned as the owner's step. The owner told the
    orchestrator to approve it ("yes, approve it").
- **The fresh reviewer's LOWs on the plan, as applied:**
  - B was recomputed (above).
  - The owner accepted that real page and ticket notifications could go out (there were no
    receivers).
  - `kubectl wait` used both `Complete` and `Failed`.
  - The HPA milli-unit note applies to experiment 3.
- **Not captured:** the dashboard screenshot of the API row (5.5). The PromQL range files
  stand in for it.
- **Load templates** stay installed for experiment 3, then are removed (ask).
