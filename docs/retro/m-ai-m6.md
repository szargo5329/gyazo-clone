# M-AI, M5, M6 and M6b retro (2026-12-18)

Status: **draft, none of the four milestones signed off.** Every proposal below is
**proposed — owner approves**; the owner edits CLAUDE.md and `.claude/settings.json` himself.

Evidence is in `docs/spec.md` → "Milestone status" (M-AI, M5, M6, M6b), `docs/m-ai-plan.md`,
D-041 to D-054 and experiments [4](../../experiments/04-bad-deploy/results.md) and
[5](../../experiments/05-model-down/results.md). Labels follow CLAUDE.md; **orchestrator-reported**
means the orchestrator saw it in the session but no repo artifact shows it.

## What went well

- **Evals caught a real leak before it could stay.** Prompts 1 and 2 failed the CI suite by
  repeating secrets; prompt v3 passed at 86.7 % (runs 49935178167, 49935292769). A deliberately bad
  prompt scored 3.3 % and was blocked (#79, run 49953166778). Verified.
- **The AI failure path held.** Experiment 5: 8 min of model outage, 24/24 uploads and 226/226 views
  fine, thumbnail p95 within limit. It also found what review missed: no alert (now D-054, #109) and
  no retry (now #111). Verified.
- **GitOps delivery proven by experiment, not assumed.** Experiment 4: a good deploy live 117 s after
  merge, a bad digest never got traffic, `git revert` live in 323 s, 927/927 requests 200, self-heal
  in 0.68 s. Verified.
- **Each finding became a guard the same week:** render-diff and image check (#102, D-051), failed-sync
  alert (D-053), Logic App stop replacing the late cron (D-052, closes M4 P8).
- **Zero-downtime cutovers**, kustomize → Helm → Argo CD, with probes showing 141/141 and 96/96
  requests 200 (D-049, D-050). Verified at the sampling rate stated.
- **M4 proposals P1–P6 held.** Experiment 5's fault ended by itself, scripts had timeouts and traps,
  and results were written from archived data.

## What didn't go well

1. **An agent waited ~20 h on a permission prompt** while the owner was away (orchestrator-reported).
   Nothing else moved meanwhile.
2. **Re-asking approved work.** The owner was frustrated at being asked "when" for work already
   approved; it is now a memory note ("act once approved"), not a project rule (orchestrator-reported).
3. **A deploy ran before a required local check.** The M6b browser check was planned before the api
   deploy and ran right after (it passed; D-048 build addendum; M6b known gaps).
4. **A merge was attempted while checks were pending** (orchestrator-reported).
5. **Auto-sync was switched on despite an unlisted diff item** (`checkov.io/skip1` removal), against
   the README and the promise to the owner; the list was amended afterwards (D-050, evidence).
6. **A no-op `kubectl exec deploy/api -- true`** ran outside the approved classes (D-050, evidence).
7. **Alert rules written against `Synced`/`Failed`** while Argo CD exports lowercase values. The state
   rule would have fired on a healthy app. Caught before apply (#107, D-053 "Label case").
8. **The D-052 heading paraphrased the owner** instead of quoting (orchestrator-reported).
9. **`/security-review` on #70 and #75 ran through a subagent**, because the built-in command diffs
   the main checkout, not the worktree (acknowledged by the owner 2026-12-18; `docs/m-ai-plan.md`).
10. **Repeated "BEHIND" re-runs**: branch protection requires up-to-date branches, so each merge in a
    sequence (#104–#113 on 2026-12-18) restarted CI on the rest (orchestrator-reported).
11. **checkov crashes on Windows on the kustomize framework**, so the local suite step was unreliable
    (orchestrator-reported).
12. **GitHub cron ran 6.6–20 h late**, leaving the cluster on most days until D-052 (verified, D-052
    context).
13. **Owner-only checks pile up at close:** B1 web UI, live cache hit, live history/delete with the
    key, Cost Management actual. All are open known gaps.

## Planned vs actual

| Milestone | Estimate | Started | Live | Signed off | Note |
|---|---|---|---|---|---|
| M-AI | 2–3 d | 2026-12-12 | 2026-12-13 | open | ~6 days so far; evals, exp 5 and retry added work |
| M5 Helm | 1 d | 2026-12-16 | 2026-12-17 | open | built and installed in one day |
| M6 Argo CD + exp 4 | 1–2 d | 2026-12-17 | 2026-12-17 | open | on estimate; follow-ups (D-051, D-053) took 12-18 |
| M6b History + delete | 1 d | 2026-12-17 | 2026-12-17 | open | on estimate |

Four milestones are live but none is signed off three days before the 2026-12-21 goal, with M8 and
M9 not started. No hard stop (owner, 2026-12-16); nothing is cut.

## Earlier proposals

- M4 P1–P6: applied 2026-12-12 and followed.
- M4 P7 (`promtool rules test` required): **still open** (owner, branch protection).
- M4 P8 (nightly stop off GitHub cron): **done**, D-052.
- M3 P11 (`aks_power_check.py`): the hook exists but is **not registered** in `.claude/settings.json`.

## Proposals

| # | Proposal | Where | Prevents |
|---|---|---|---|
| P1 | Add a `Notification` hook that alerts the owner's phone or desktop when a prompt waits. Rule: before an unattended stretch, batch every expected ask into one message; while one is open, keep working on other items. | `.claude/settings.json` + CLAUDE.md orchestration rules | Item 1 |
| P2 | Promote the memory note to a rule: "Approved work is not re-asked. Pick the timing, do it, report after. Ask only for what is new or on the ask list." | CLAUDE.md orchestration rules | Item 2 |
| P3 | A check the plan places before a deploy is a gate: the deploy PR body links its evidence, and the reviewer rejects a deploy PR without it. | CLAUDE.md + `reviewer.md` | Item 3 |
| P4 | Merge only with `gh pr merge --auto` (or after `gh pr checks --watch` exits 0), never by hand while checks are pending. | CLAUDE.md conventions | Item 4 |
| P5 | Turn on GitHub's merge queue, keeping the same required checks, so sequential merges stop restarting CI. | branch protection (owner) | Item 10 |
| P6 | "If a diff shows anything not on the expected list, stop and ask, even if harmless. Amend the list only after the owner answers." | CLAUDE.md standing approval, `deploy/argocd/README.md` | Item 5 |
| P7 | Add `kubectl exec`, `cp` and `debug` to the `ask` list, and state that only `get`/`describe`/`logs`/`diff`/`top` are read-only. | `.claude/settings.json` + CLAUDE.md | Item 6 |
| P8 | Before writing rules or queries on a new metric, read the live label values (or the exporter source) and use them verbatim in the promtool test series. | CLAUDE.md M4-lessons block | Item 7 |
| P9 | Owner approvals are quoted word for word in quotation marks; a paraphrase is marked "(paraphrase)". The reviewer checks D-entry headings. | CLAUDE.md conventions + `reviewer.md` | Item 8 |
| P10 | Run the built-in `/security-review` with the PR branch checked out where the command looks (switch the session's working directory to the worktree). If impossible, ask the owner before substituting a subagent. | CLAUDE.md conventions | Item 9 |
| P11 | Record the Windows checkov workaround in Commands (exact flags to confirm, e.g. skipping the kustomize framework or running the CI container); the CI result is authoritative. | CLAUDE.md commands | Item 11 |
| P12 | Faults must end by themselves (a built-in timeout in the fault, not a later script step), as in experiment 5. | `experiments/README.md` rules | Exp 5 follow-up; the M4 10 h outage |
| P13 | Owner-only checks are listed at milestone start with a planned date, and asked in one batch as soon as the feature is live, not at close. | CLAUDE.md retro rules | Item 13 |
| P14 | Fix stale text: class 3 and the repo layout still name the removed kustomize folders (D-049 addendum); register `aks_power_check.py`; decide `promtool` and `render diff` as required checks (M4 P7, D-051). | CLAUDE.md, `.claude/settings.json`, branch protection (owner) | Rules that point at files that no longer exist |

All P1–P14: **proposed — owner approves.**
