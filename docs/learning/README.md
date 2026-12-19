# docs/learning: explainers for the project owner

This folder is for understanding the project, not for operating it. Each file explains what was built and why, in plain language, anchored in this repo's real files, decisions (D-0xx), runs and numbers, with the AWS equivalent of every Azure or platform concept. The goal is that you can explain every part of the system in an interview.

The operational sources of truth stay where they are: `docs/spec.md` (scope, milestone status, known gaps), `docs/decisions.md` (every non-trivial choice), `docs/retro/` (what went well and badly), `experiments/` (failure experiments). The explainers link to those rather than copy them. If an explainer and those files disagree, the source files win, and the explainer should say so under "Gaps noticed".

## How to ask for an explanation

In a Claude Code session in this repo, ask for the `tutor` agent by name, for example:

- "Ask the tutor to explain D-028 (the edge)."
- "Tutor: what am I looking at on the gyazo-red dashboard?"
- "Have the tutor explain why experiment 1's outage was 2.5 s and not 15 s."
- "Tutor: explain this error" (paste the error text, never a key or a `/i/<id>` link).

Short answers come back in chat. Longer ones, and each milestone explainer, are written here. The tutor is read-only on the rest of the repo: it writes only under `docs/learning/`, never runs commands that touch the cloud, and never reads `.env`, `*.sxcu` or other secrets.

Every explanation ends with "Check yourself" (questions, answers below a line) and "Interview angle" (a one or two sentence answer and a likely follow-up). Claims carry the project's labels: **verified** (evidence in the repo), **design-verified** (code or docs read only) or **untested**.

## Explainers

| File | Covers |
|---|---|
| [m3.md](m3.md) | M3, the first vertical slice on AKS: a ShareX upload's journey from your PC through DNS, the Azure load balancer, Envoy Gateway, the api, the queue and the worker to the Grafana dashboard; the RED dashboard panel by panel; experiment 1 (kill pod); M3 decisions D-024 to D-035 and known gaps. |
| [m4.md](m4.md) | M4, scale, see, alert, break: the milestone explainer. It points to the two interim files below for detail. |
| [m4-observability-so-far.md](m4-observability-so-far.md) | M4 interim: the observability picture part-way through the milestone (what is measured, where it is shown, what was not yet proven). |
| [m4-experiments-2-3.md](m4-experiments-2-3.md) | M4 interim: failure experiments 2 (break storage) and 3 (saturate the queue), with results and what they teach. |
| [m-ai.md](m-ai.md) | M-AI, the AI screenshot overview: where an upload meets the model (worker behind a queue, Azure OpenAI), what is sent and returned, prompt injection and secret removal (D-046), failure, cache and cost, keyless access, what evals are and why the pass bar is 80%, and the experiment 5 model-down result. |
| [m5.md](m5.md) | M5, Helm: chart, values, release and revision next to CloudFormation; how the live app moved to Helm without being recreated; how Helm and Argo CD divide the work, what Argo CD watches and why nobody runs `helm upgrade` now; what is untested. |
| [m6.md](m6.md) | M6 and M6b, GitOps with Argo CD: Helm versus Argo CD, what a merge sets off, self-heal and prune, rollback by `git revert`, experiment 4 (good deploy 117 s, missing image never got traffic, revert 323 s, no alert), the history and delete rollout order (worker before api), and what is still missing. |
| [m8.md](m8.md) | M8, a self-hosted CI runner on a public repo: why a runner you own is dangerous, the locks on one job (guard, main-only, approval environment, single-use JIT runner, no sudo or metadata access), what Ansible is and the idempotence bug it caught, Entra SSH sign-in, VM size, cost and the 03:00 shutdown. |
| [m9.md](m9.md) | M9, README, write-ups and teardown: why the README is written for a cold reader, the cost of "switched off" (~$20 a month), the teardown order and why (grants, guard test, local destroy plan, purge, state backend last), AWS equivalents, what survives. Teardown is the plan only until it runs. |
