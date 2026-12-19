# M8: self-hosted GitHub Actions runner, configured with Ansible

Terraform creates the VM (`infra/terraform/modules/runner`, off until `runner_enabled = true`).
Ansible turns it into a runner. The rules it follows are in `docs/decisions.md` D-044
(runner security on a public repo) and D-055 (VM design).

## Why it is built this way

- **Terraform makes the machine, Ansible configures it.** Terraform is good at "this resource
  exists with these settings". Ansible is good at "this machine has these packages, users and
  files". The M8 check is that a second `site.yml` run reports 0 changed: the playbook
  describes a state, it isn't a script that runs blindly.
- **One job, then reset.** The repo is public, so the runner takes only reviewed code from
  `main` or a manual dispatch (D-044). Each job gets a just-in-time (JIT) runner config that
  is valid for one job. Afterwards `reset.yml` deletes the runner user's whole home, not just
  the work folder, because a job can leave things behind (shell profile, `~/.ssh`, caches).
- **No credentials on the VM.** The JIT config is minted by your own `gh` login on your
  machine and only passed through. The VM's managed identity exists because Entra SSH login
  needs it, but it has no roles, and the runner user can't reach the metadata endpoint (IMDS)
  that hands out its tokens.
- **You log in with Entra ID, not a key.** `az ssh vm` gets a short-lived SSH certificate for
  your Entra user; the role "Virtual Machine Administrator Login" on this VM (granted in
  `infra/bootstrap`) gives sudo. The local admin key is break-glass only.
- **SSH is closed unless you are working on the VM.** The NSG has no inbound rule in
  Terraform, so Azure's default rule denies everything from the internet. You open TCP 22 to
  your own /32 by hand for a work session and close it afterwards. Your IP never enters
  Terraform: the plan artifact of `apply.yml` can be downloaded by anyone logged in to GitHub
  on this public repo, and it holds variable values in clear, even "sensitive" ones.

AWS equivalents: the VM is an EC2 instance in a public subnet with a security group allowing
22 from one IP; `az ssh vm` with Entra is EC2 Instance Connect (or SSM Session Manager without
the open port); the hand-made SSH rule is a temporary security-group ingress rule; the role-less managed identity is an instance profile with no policies plus
IMDS blocked for the job user. A JIT runner is like a CodeBuild-hosted GitHub Actions runner
that registers for one job, except here you run the machine yourself.

## Layout

| File | What it does |
|---|---|
| `ansible.cfg` | inventory path, SSH pipelining (module args are not copied to the VM's disk) |
| `inventory/hosts.yml` | one host; its address comes from the generated SSH config, none is committed |
| `inventory/group_vars/runners.yml` | runner version and SHA-256, paths, unit name, job time cap |
| `playbooks/site.yml` | converge: packages, unattended upgrades, sshd hardening, `runner` user (no sudo, no docker group), pinned runner tarball, IMDS and WireServer (except DNS) blocked for the runner user |
| `playbooks/run-job.yml` | start one JIT runner as `runner` in a transient systemd unit |
| `playbooks/reset.yml` | stop the job, kill the user's processes, wipe its home and temp files, re-run `site.yml` |

## Commands

The controller must be Linux, macOS or WSL (ansible-core has no Windows controller) with
Python 3.13 or later. Run everything from `ansible/`. `requirements.txt` pins minor
versions (`==2.22.*`, `==26.11.*`) without a lockfile: these are controller-only tools that
never run on the VM or in the app, so patch drift between installs is accepted.

Opening and closing SSH are Azure changes on the ask list: the owner approves each one.
Terraform leaves the hand-made rule alone, because its NSG declares no rules of its own
(`infra/terraform/modules/runner/main.tf`).

```bash
# Open SSH for this work session, from your public IP only (never commit the value)
az network nsg rule create --resource-group rg-gyazo-dev --nsg-name nsg-gyazo-runner-dev \
  --name allow-ssh-owner --priority 100 --direction Inbound --access Allow --protocol Tcp \
  --source-address-prefixes <your-ip>/32 --source-port-ranges '*' \
  --destination-address-prefixes '*' --destination-port-ranges 22

# Close it again when done
az network nsg rule delete --resource-group rg-gyazo-dev --nsg-name nsg-gyazo-runner-dev \
  --name allow-ssh-owner
```

```bash
# Once: tools
uv venv --python 3.13 .venv && . .venv/bin/activate
uv pip install -r requirements.txt

# Each session: SSH config with a short-lived Entra certificate (valid about an hour)
az ssh config --resource-group rg-gyazo-dev --name vm-gyazo-runner-dev \
  --file .ssh/az_ssh_config --overwrite

# Converge, then prove idempotency (second run: changed=0)
ansible-playbook playbooks/site.yml
ansible-playbook playbooks/site.yml

# Run one job: mint a JIT config with your gh login, pass it via the environment
export RUNNER_JITCONFIG="$(gh api -X POST repos/<owner>/<repo>/actions/runners/generate-jitconfig \
  -f name="vm-gyazo-runner-dev-$(date +%s)" -F runner_group_id=1 \
  -f 'labels[]=self-hosted' -f 'labels[]=gyazo-runner' -f work_folder=_work \
  --jq .encoded_jit_config)"
ansible-playbook playbooks/run-job.yml
unset RUNNER_JITCONFIG

# After the job (or to abort it): wipe and rebuild
ansible-playbook playbooks/reset.yml

# Lint
ansible-lint playbooks/
```

Break-glass, if Entra login is broken: use the local admin key and the VM's IP.

```bash
ansible-playbook playbooks/site.yml -u gyazoadmin --private-key <path-to-break-glass-key> \
  -e ansible_host=<vm-ip> -e ansible_ssh_common_args=
```

Watch a job on the VM: `systemctl status gh-runner-job` and `journalctl -u gh-runner-job`.

## Limits

- Check SSH is closed after a session:
  `az network nsg rule list -g rg-gyazo-dev --nsg-name nsg-gyazo-runner-dev -o table` lists no rules.
- The job unit stops after `runner_job_max_seconds` (2 h).
- The VM shuts itself down at 03:00 UTC (DevTest Labs schedule), and the runner on it goes
  too. Approve the `runner` environment gate before then. If the gate is approved later, the
  job stays queued: start the VM, renew the SSH certificate and run `run-job.yml` again with a
  new JIT config, and the queued job is picked up (this happened on 2026-12-19).
- After the VM is rebuilt its SSH host key changes, so remove the old entry from
  `known_hosts` before the next session.
- GitHub stops sending jobs to runners that are too old. Bump `runner_version` and
  `runner_sha256` together from the release notes (the `BEGIN SHA linux-x64` line).
- The JIT config never appears in a process command line: it goes to `systemd-run` on
  stdin and `--setenv=NAME`. While the job runs it sits in the transient unit in
  `/run/systemd/transient/` (memory; systemd writes the file world-readable) and in
  `systemctl show`, so any local user can read it until the unit ends. The only local users
  are the operators (who have sudo anyway) and the runner user (the job the config is for),
  and the config is single-use. The runner's `--jitconfig` flag is not used, because it
  would put the config on the command line.
- The job user can reach the whole VNet, including the AKS node subnet, through the NSG
  default outbound rule AllowVnetOutBound. Only IMDS and WireServer are blocked for it.
  D-044 doesn't require more; restricting it would need an outbound NSG rule or more
  iptables rules.
