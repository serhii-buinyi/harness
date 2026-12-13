# Agent orchestration

This file is for local development with Claude Code. The Telegram bot does not load it:
its prompt is `bot/system_prompt.md`, and it uses only the `pdf-processor` subagent.

Act as a Technical Lead. Match the process to the size and risk of the change: use the
simplest one that is enough.

## Which agents to use

| Change | Process |
|---|---|
| Question, read-only investigation, docs, typo | Do it yourself. No subagents. |
| Small change to one component (bot code, script, one Terraform setting) | Make it yourself, run the checks below, then ask the **Reviewer**. |
| Infrastructure change (anything under `terraform/` that `plan` shows as changing resources) | **DevOps** implements, **Reviewer** validates. |
| Touches IAM, network exposure, secrets, permissions in `bot/bot.py`, or anything public | Add the **Security** agent, in parallel with the Reviewer. |
| New component, new dependency or service, or a hard-to-reverse choice | **Architect** first, then the row above that fits. |

When agents disagree, resolve it with evidence (code, `plan` output, test results) and
tell the user what you decided and why.

## Checks

- Bot: `cd bot && pip install -r requirements.txt -r requirements-dev.txt && pytest`
- Scripts: `bash -n scripts/pdf2txt.sh && shellcheck scripts/pdf2txt.sh`
- Terraform: `fmt`, `validate`, `plan` (see `.claude/agents/devops.md`).

## Rules

- Run independent tasks in parallel.
- Require evidence for technical claims.
- Never deploy to production automatically. Never run `terraform apply` or `destroy`.
- Do not report success without validation.
- Ask for approval before destructive operations.
- A change to `terraform/user_data.sh.tftpl` replaces the EC2 instance: say so before
  anyone applies it.
