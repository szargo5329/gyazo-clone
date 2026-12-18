# AI-augmented workflow

How this repo is built with agents, and why each piece exists.

| Piece | What | Why |
|---|---|---|
| `CLAUDE.md` | Rules, layout, commands every session reads | Consistent behaviour without re-explaining |
| Subagents (`.claude/agents/`) | researcher (read-only), infra-writer, reviewer (read-only, checks code), auditor (read-only, checks the orchestrator's process) | Narrow tools = narrow blast radius; fresh context per job |
| Permissions (`.claude/settings.json`) | allow: read/test/validate/plan · ask: `az`, `kubectl`, `init`, `apply`, push · deny: `destroy`, force-push, reading state | Agents move fast on safe things; anything touching cloud/IAM stops for a human |
| Hooks | PreToolUse blocks secret files; PostToolUse runs `terraform fmt`+`validate` after `.tf` edits | Mechanical guardrails beat instructions |
| CI (`.github/workflows/pr.yml`) | fmt/validate/tflint, plan via OIDC, ruff/pytest, web build, gitleaks | Same checks whether a human or an agent wrote the code |
| Worktrees | `git worktree add ../gyazo-clone-<task> -b <type>/<task>` | Parallel agent sessions on separate branches, no file collisions |
| Review | reviewer subagent before every PR; optional Claude GitHub App review on PRs | Findings fixed before the human looks |
| Retro | After each milestone: what went wrong → proposed edits to CLAUDE.md/hooks/skills | The system learns; mistakes don't repeat |

## Task loop
spec + acceptance check → researcher (if a decision) → build on a branch → hooks/tests prove it → reviewer → PR + CI → **human gate** → (cloud change: **human approves apply**) → retro at milestone end.

### Approving a CI apply (owner)
Actions → the `apply` run → **Review deployments** → tick **apply** → **Approve and deploy**. Ticking the box alone does nothing; check that the apply job leaves "Waiting". Read the plan job's run summary first: approve only if it matches what you expect (normally **No changes** or the reviewed plan).

**If the plan changes `azurerm_kubernetes_cluster`, start the cluster first.** AKS accepts configuration changes only while the cluster is Running; the nightly `aks-power` stop makes such an apply fail partway with `400 OperationNotAllowed` ("not in the Running power state"), leaving everything before the cluster step applied. Run `aks-power` with the start action (owner-approved), wait for it to finish, then merge or approve the apply (D-032 amendment; first seen in apply run 46194847561).

**Nightly stop (D-052):** the Logic App `logic-gyazo-dev` stops `aks-gyazo-dev` at 06:17 UTC (GET first; no-op if already Stopped). Run history: portal → `logic-gyazo-dev` → Run history, or `az rest --method get --url "https://management.azure.com/subscriptions/<sub>/resourceGroups/rg-gyazo-dev/providers/Microsoft.Logic/workflows/logic-gyazo-dev/runs?api-version=2019-05-01"`. To pause it, set `enabled = false` on `module.autostop` (reviewed PR + apply). `aks-power` start/stop/status still works and its own 06:17 cron stays as a late backup.

Optional guardrail (M3 retro P11): `.claude/hooks/aks_power_check.py` asks for confirmation
when a Claude Code session runs `terraform apply` or `gh workflow run apply.yml` while
`aks-gyazo-dev` is Stopped. It doesn't see `gh pr merge` (which also triggers `apply.yml` for
infra PRs) or applies wrapped in scripts, so starting the cluster first stays the rule. To
enable it, the owner adds this entry to `hooks.PreToolUse` in `.claude/settings.json`:

```json
{
  "matcher": "Bash",
  "hooks": [
    {
      "type": "command",
      "command": "python \"$CLAUDE_PROJECT_DIR/.claude/hooks/aks_power_check.py\"",
      "timeout": 20
    }
  ]
}
```

The hook timeout (20 s) is below the script's own `az` timeout, so a hung `az` call is
abandoned by Claude Code rather than blocking the session; when the state can't be read, the
hook stays silent. If `python` isn't on your PATH, use `py` (Windows launcher) or `uv run python` in the command.

## MCP servers (proposed, least privilege)
- **GitHub** — PRs/issues/CI. Needs a fine-grained PAT scoped to this repo only (or reuse `gh` CLI, which already works — preferred, no new credential).
- **Microsoft Learn docs MCP** — `https://learn.microsoft.com/api/mcp`, read-only, no credentials. Best value.
- **Azure MCP** — reads resources via your `az login`; add after M1 and keep to Reader on the RG.
- **Grafana MCP** — query dashboards/Prometheus during experiments; service account token with Viewer role. M3+.

## Candidate skills (write when the procedure repeats)
add-terraform-module · add-grafana-dashboard · add-alert-rule/SLO · run-failure-experiment (template + write-up) · aks-start-stop (cost) · teardown-and-verify.
