# Failure experiments

A failure experiment breaks one thing on purpose, in the dev environment, to check a
written prediction against what really happens. Each one starts with a falsifiable
hypothesis (with numbers), runs a fixed method with owner approval, and ends with a
results write-up: confirmed or refuted, what we learned, and what to change. Success
criterion 4 in `docs/spec.md` requires five of them. (AWS equivalent: a game day, or an AWS
Fault Injection Service experiment template; on Azure the managed tool is Chaos Studio.
Here the fault is a single `kubectl` command, so no tool is needed yet; see D-035.)

## Rules
- Dev only. The owner approves each fault injection in the session where it runs.
- No IAM changes and no data deletion as part of an experiment unless that experiment's plan
  says so and the owner approves that step (experiment 2 removes a role assignment).
- Write `plan.md` and get it reviewed **before** the run. Do not edit the hypothesis after
  the run; record surprises in `results.md`.
- Evidence labels as everywhere else: **verified** (command output, CSV, run ID),
  **design-verified** or **untested**.
- Raw data goes in the experiment's `data/` folder. It must hold no keys and no image IDs
  (`/i/<id>` is a public capability URL).
- Script the per-run evidence capture (M3 retro P5): the plan's PromQL over each run window,
  `kubectl get events` (including `Killing`), and a dashboard screenshot, saved next to the CSV.
- For every pod involved in a fault, record `Killing` events and the pod condition times
  (`PodScheduled`, `Initialized`, `ContainersReady`, `Ready`) (M3 retro P6).
- Gate each next step on the **last** event of the previous one (e.g. the 8th upload row), not
  the first (M3 retro P8).
- Every wait in a run script has a timeout, and every undo step (unpause, restore, scale back)
  runs from an `EXIT` trap, so a stuck or killed script still undoes the fault. Before the
  run, check each wait condition against the real output of the tool it watches, from a
  sample run or the tool's own footer (M4 retro P1).
- Write results from the archived data, never from memory: every number and time comes from a
  command run against `data/`. Evidence that isn't archived is labelled "observed live, not
  archived" (M4 retro P2).
- Recompute time-dependent predictions (for example alert-fire windows from the actual load
  time before the fault) at the moment of the fault, and write them into the run log before
  reading the outcome (M4 retro P3).

## Template
Each experiment has its own folder `NN-short-name/` with:

`plan.md`
1. Hypothesis (falsifiable, numeric, derived from the config and code)
2. Steady state and how it is measured (client-side and dashboard, exact queries)
3. Blind spots of the measurement
4. Preconditions and pre-flight checks
5. Method (exact commands, in order)
6. Abort criteria and rollback
7. Blast radius, safety and cost
8. What to record

`results.md`
1. Run log (who approved, when, which commits and image digests)
2. Timeline
3. Client-side numbers
4. Dashboard and PromQL evidence
5. Recovery time
6. Verdict per hypothesis item (confirmed / refuted / inconclusive)
7. Lessons
8. Follow-ups (each with an owner and a trigger)

## Index

| # | Experiment | Milestone | Status |
|---|---|---|---|
| 1 | [Kill pod](01-kill-pod/plan.md): delete the api pod under load (1a); delete the worker pod mid-batch (1b) | M3 | **Done** 2026-11-29: [results](01-kill-pod/results.md) (api outage 2.5 s, Ready in about 13 s, no data loss; visibility-timeout retry verified) |
| 2 | [Break storage access](02-break-storage/plan.md): remove the api's blob role assignment under load; edge SLO alerts fire; restore through Terraform | M4 | **Done** 2026-12-11: [results](02-break-storage/results.md) (uploads 500 about 2 min after the delete, views unaffected, no data loss; experiment and ticket alerts fired, page did not (burn-rate dilution); Terraform restore (uploads back 40 s after the role write); keep-alive race found) |
| 3 | [Saturate the queue](03-saturate-queue/plan.md): pause KEDA and build an upload backlog (3a); one poison message fires the stuck-job alert (3b) | M4 | **Done** 2026-12-11: [results](03-saturate-queue/results.md) (KEDA 0→1→2 on an 8-job paused backlog, A1 observed once, not under live traffic; worker paused 10 h 45 min by an orchestrator script bug, one burst instead of two; poison retried 4×, dropped on the 5th; WorkerStuckJob fired at 4 min 20 s, resolved at 24 min) |
| 4 | [Bad deploy + rollback](04-bad-deploy/plan.md): merge an api image that doesn't exist, undo it with `git revert`, all through Argo CD; then self-heal | M6 | **Done except self-heal** 2026-12-17: [results](04-bad-deploy/results.md) (good merge live in 1 min 57 s; the bad version never got traffic, 927 of 927 page requests 200; revert live 5 min 23 s after its merge, 5 min 9 s of it waiting for Argo CD's sync timeout, as predicted; nobody alerted; self-heal step not run) |
| 5 | [Model endpoint down](05-model-down/plan.md): uploads and views still succeed, time-to-thumbnail against a baseline | M-AI | **Done** 2026-12-17: [results](05-model-down/results.md) (24 of 24 uploads, thumbnails and views fine, only the description missing; time-to-thumbnail p95 5.66 s against 6.75 s; the fault ended by itself after 8 min 12 s; $0.014 of tokens; covers a fast failure only, a slow or hanging model is untested) |

Numbers are the IDs from when each was planned, so 5 runs before 4.
