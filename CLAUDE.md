# CLAUDE.md

Personal finance aggregator: Django on Cloud Run (GCP, europe-west2), iOS app later.
**`docs/spec.md` is the source of truth for what to build.** This file is how to work.

Most runs here are unattended agents dispatched from GitHub issues by
`.github/workflows/orchestrator.yml`. Nobody reads your output until something
breaks, so leave the repo better documented than you found it.

## How a task flows

1. The orchestrator picks the next open issue labelled `ready` (bugs first, then
   by milestone, skipping issues whose `Depends on: #n` aren't closed) and runs
   `agent.yml` on branch `claude/issue-<n>`.
2. You implement it, `make check` passes, you commit and `git push origin <branch>`.
3. The workflow opens the PR. CI runs. Green CI → the orchestrator squash-merges
   and deploys to **staging**. Red CI → you get up to 3 fix runs, then `needs-human`.
4. A failed staging deploy becomes a `bug` issue that is picked up next.
5. **Prod is deployed only by the human** ("Deploy prod" workflow). GCP refuses
   the prod deployer identity to anything else. Don't try to work around this.

## Rules

- **Scope:** do exactly the issue. Found something else? Note it in the PR body
  under "Follow-ups". Don't fix it in passing.
- **Decide, don't stall.** When the spec is silent and the choice is reversible,
  pick the simplest sensible option and add a line to `docs/decisions.md`
  (date, issue, decision, why). Return `blocked` only for things only the human
  can do: accounts, credentials, payments, irreversible choices, or edits under
  `.github/workflows/` (the agent's GitHub App can't push workflow changes; put
  the exact diff in `blocked_reason`).
- **Tests first** for domain logic (ingest, FX, transfer matching, refunds,
  subscriptions, trips, budgets). Write the failing test, then the code.
  Transfer matching and money totals need thorough, adversarial tests: they decide
  whether every number in the app is right.
- **Never weaken a test to get green.** If a test is wrong, say why in the commit.
- **No network in tests.** Connectors are tested against recorded fixtures in
  `tests/fixtures/<connector>/`. Build fixtures from the provider's documented
  response shapes or sandbox output. Fixtures must be synthetic: never real names,
  IBANs, account numbers or real transactions.

## Domain invariants (non-negotiable)

- Money is `int` minor units + ISO 4217 currency code. Never `float`. FX rates are
  `Decimal`. Rounding happens once, when you convert to GBP, with ROUND_HALF_EVEN.
- Read-only everywhere: never wire payment, transfer or order endpoints, and never
  request write scopes.
- The LLM categoriser sends only merchant, amount, currency, country and MCC. Never
  account identifiers, names or descriptions that might contain them.
- Don't log transaction contents (merchant, amount, description) at INFO or above.
  Logs go to Cloud Logging, which the CI reader identity can see.
- Provider secrets live in Secret Manager. The DB holds only `secret_ref`.

## Commands

```bash
uv sync                      # install (Python 3.13, uv-managed)
make db                      # local Postgres 16 via docker compose (agents: already running in CI)
make check                   # ruff + format check + mypy --strict + pytest   ← must pass before push
make fmt                     # autofix lint + format
uv add <pkg> / uv add --dev <pkg>
uv run python manage.py makemigrations   # CI fails if models and migrations drift
```

In agent runs, Postgres is already on `localhost:5432` (`DATABASE_URL` is set).

## Infrastructure

- `infra/app/`: everything the app needs. CI applies it, on every merge to staging
  and on human-run deploys to prod. Add resources here. Secret *containers* go in
  Terraform; secret *values* never do (they'd land in state). If a new secret needs
  a value, return `blocked` and say exactly what to `gcloud secrets versions add`.
- `infra/bootstrap/`: WIF, CI service accounts, Artifact Registry, APIs. **Human-only.**
  Don't edit it. If you need a new API enabled or role granted, ask via `blocked`.
- `infra/envs/{staging,prod}.tfvars`: per-environment values.
- The image is the Terraform variable `image`, so code and config roll out together
  in one revision. Deploy order: build → `terraform apply -var image=…` → run the
  `migrate` job → smoke test `/health`. When planning by hand, pass the live image
  (see `.github/workflows/ci.yml`), or the plan will show it reverting to a placeholder.
- **New code is live about a minute before its migrations finish**, and prod lags
  staging. `/health` must never touch the DB. Write backwards-compatible migrations:
  expand first, contract in a later PR.
- Cloud Run reserves URL paths ending in `z` (`/healthz`), so don't use them.
- `terraform fmt -recursive infra` before pushing. To plan against staging in an
  agent run (read-only credentials are active):
  `cd infra/app && terraform init -backend-config=bucket=$GCP_STAGING_STATE_BUCKET -backend-config=prefix=app && terraform plan -lock=false -var-file=../envs/staging.tfvars`
- Debug staging: `gcloud logging read 'resource.type="cloud_run_revision"' --project $GCP_STAGING_PROJECT --limit 50 --freshness 1h`
  and `gcloud run jobs executions list --project $GCP_STAGING_PROJECT --region europe-west2`.
- Staging uses provider **sandboxes** (e.g. Enable Banking's mock ASPSP). Real bank
  data exists only in prod.

## Layout

```
spending/        Django project (settings from env vars; see .env.example)
<app>/           Django apps: connections, ledger, insights, notify (per spec)
tests/           pytest; fixtures/<connector>/ for recorded payloads
infra/           Terraform (see above)
docs/spec.md     what to build          docs/decisions.md   choices made along the way
.github/         CI, deploy, agent, orchestrator (human-edited only)
```

## Commits and PRs

- Small, focused commits with imperative subjects. One issue, one PR.
- PR summary (your `summary` output): what changed, how you tested it, risks,
  follow-ups, and any `docs/decisions.md` entries you added.
