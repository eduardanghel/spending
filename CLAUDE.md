# CLAUDE.md

Personal finance aggregator: Django on Cloud Run (GCP, europe-west2), with an iOS app later.
`docs/spec.md` says what to build. This file says how to work. It overrides any skill's
defaults.

Most runs are unattended agents dispatched by `.github/workflows/orchestrator.yml`.
Eddie (the owner) isn't watching. He reads the daily summary email and answers questions
you raise in issues.

## How work flows

```
Plan M<n> issue ──► plan PR (milestone spec + plan + rewritten issues) ──► review ──► merge
                                                                                         │
       ┌─────────────── one issue per plan chunk, created or updated from the plan ◄─────┘
       ▼
build PR ──► CI ──► independent review ──► merge ──► staging deploy + acceptance tests ──► verify ──► closed
   ▲          │            │                                   │                              │
   └── fix ◄──┴────────────┘                                   └──────── bug issue ◄──────────┘ (on failure)
```

Work lands on `staging`, the default branch, and staging deploys from it. `main` is what's in prod. It only moves when Eddie runs `make promote`, which fast-forwards it to the last commit that deployed to staging.

- **Plan** (superpowers:brainstorming → writing-plans). It starts once the previous milestone
  is finished. You may research and amend `docs/spec.md`, and you must rewrite the
  milestone's existing issues from what you learn.
- **Build** (superpowers:subagent-driven-development + TDD). One plan chunk per PR.
- **Review.** A separate agent with fresh context and no access to your reasoning. Only
  *blocking* findings stop a merge (correctness, money, security, invariants, architecture
  rules, acceptance criteria, hollow tests). Everything else is a follow-up. Re-reviews are
  scoped: they check the previous findings and the fix diff, and don't widen the target. In
  a fix run you may dispute a finding with evidence.
- **Arbiter.** After 3 fix rounds, an arbiter rules on whatever is still open. It either
  parks it as a Ruling (plus a follow-up issue if it's worth doing) and merges, or orders
  one final fix. Eddie is asked only if that fails.
- **Conflicts.** If `staging` moves under an open PR and they conflict, a rebase run rebases the
  branch onto `staging`, keeping each commit's intent. The re-review then checks the result.
- **Follow-ups** go on the `Follow-ups` tracker. While fewer follow-up issues are waiting or
  being built than there are ordinary run slots, a triage run turns more of them into issues,
  which are built like any chunk.
- **Verify.** After the staging deploy, a separate agent checks every acceptance criterion
  against evidence from staging. **An issue is done only when it's verified, not when it's
  merged.**
- **Prod.** Eddie deploys prod by hand, about once per milestone, from a release-note email.
  GCP refuses the prod deployer to anything but his own manual run. Don't try to work around this.
- **Many things at once:** up to 10 agent runs, any number of open PRs. Merges and staging deploys are
  one at a time, a PR merges only on top of the current `staging`, and at most 10 merged PRs wait
  for a deploy.

## When to ask Eddie, and when not to

Decide everything yourself and record it as a **Ruling** (`decision - why - cost if wrong`)
in your PR summary, or in `docs/decisions.md` if it outlives the PR. A reversible wrong call
costs some rework. A run parked on a question costs a day.

Eddie can steer at any time. Everything he says on a PR has to be done before it merges. An issue he opens is built, and one he marks `priority` goes first, with other open PRs held until it lands. Then they're brought in line with it.

**Ask only for these** (return `needs_approval` with a self-contained question). The
workflow tags `@eduardanghel` in the issue, which emails him, and he replies there:
1. Spending money, or a new paid service or plan.
2. Dropping or shrinking something that's in v1 scope in `docs/spec.md`.
3. Weakening the security model: scopes, auth, data exposure, who can reach what.
4. Anything touching prod or real financial data.
5. Irreversible operations: deleting data, rotating credentials, destroying infrastructure.
6. Edits to this file's "Rules", "Domain invariants" or "Writing" sections, to
   `infra/bootstrap/`, or anything under `.github/workflows/` (workflow YAML and the scripts that guard the security model). You can't push workflow
   files, so put the exact diff in the question.

Return `blocked` (also tagged) only for things only Eddie can physically do, such as
creating an account or pasting a key.

## Rules

- **Scope:** do your issue. Note anything else under "Follow-ups" in the PR summary.
- **Tests first** for domain logic. Transfer matching and money totals need adversarial
  tests, because they decide whether every number in the app is right.
- **Never weaken a test to get green.** If a test is wrong, say why in the commit.
- **No network in unit tests.** Connectors are tested against fixtures in
  `tests/fixtures/<connector>/`. Fixtures are synthetic: never real names, IBANs,
  account numbers or transactions.
- **Acceptance tests** (`tests/acceptance/`, own config in `tests/acceptance/pytest.ini`)
  run as the `acceptance` Cloud Run job on staging after every deploy, against the staging
  API (`API_URL`), database and provider sandboxes. Each issue's acceptance criteria need
  tests here, or a stated reason why a criterion can't be checked on staging.
- **Architecture:** `docs/architecture.md` (written in the M1 plan) is binding. To change
  it, add a decision record in `docs/decisions.md` in the same PR. The reviewer holds every
  PR to it.
- **Spec changes:** edit `docs/spec.md` freely when the evidence supports it, outside the
  approval categories. Log each change in its "Amendments" section with date, what, why and source.

## Domain invariants (non-negotiable)

- Money is `int` minor units + ISO 4217 currency. Never `float`. FX rates are `Decimal`.
  Round once, converting to GBP, with ROUND_HALF_EVEN.
- Read-only everywhere: never wire payment, transfer or order endpoints, and never request write scopes.
- The LLM categoriser sends only merchant, amount, currency, country and MCC.
- Don't log transaction contents (merchant, amount, description) at INFO or above.
- Provider secrets live in Secret Manager. The DB holds only `secret_ref`.

## Writing

Everything you write is read by a busy human: commits, PR descriptions, issues, comments,
specs and summaries.
- **Sound like a person.** Plain sentences. No stacked jargon, no symbol soup, no
  "leveraging robust synergies", no wall of bullets where two sentences would do.
- If a sentence needs reading twice, rewrite it.

**Commits**
- Make them **atomic, but not tiny.** One commit is one coherent, working step: a feature
  slice with its tests, a refactor, a fix. Don't commit after every file. Don't mix
  unrelated changes. A reviewer should be able to read the history as the story of the change.
- Format: a **title** (imperative, 72 characters at most, no trailing period), a blank line,
  then **1-2 paragraphs of 2-3 sentences at most**. The body explains **why** the change is
  being made, not how. The diff shows how.
- `.githooks/commit-msg` enforces the format (agent runs enable it). Locally, run `make hooks` once.

  ```
  Match card repayments before generic transfers

  A card repayment looks like any other transfer between own accounts, so the
  generic matcher was pairing it with the wrong leg about once a month. That
  double-counted the repayment as spend.
  ```
- **No fixup commits.** A branch's history is the finished story of the change, not a log
  of how you got there. A commit is a fixup if an earlier commit on your branch was wrong
  or incomplete for its own stated purpose without it: a review finding, a failing test, a
  missed file, a plan checkbox. Building on an earlier commit as the plan's next step is
  fine and gets its own commit. Fixups go into the commit they fix:
  1. `git commit --fixup=<sha>` for each fix while you work (don't amend or rebase
     mid-run, because review tools diff from earlier SHAs). Autosquash matches on the
     title, so keep titles on a branch unique;
  2. once the work is done, run `git update-ref refs/pre-fold HEAD` (a local ref, so it
     survives between shell calls and is never pushed), then
     `git rebase --autosquash "$(git merge-base HEAD origin/staging)"`. That keeps the base
     where it is, and `git diff refs/pre-fold HEAD` must then be empty, which proves
     nothing was lost;
  3. `git push --force-with-lease origin HEAD:<branch>`. In agent runs the workflow does
     this push when the run ends, so agents only commit.

  Each commit should still make sense and build on its own after the fold.

**PR descriptions** open with a short paragraph on why the PR exists. Then come the
sections your mode asks for, written in prose where you can. **History is kept**: PRs merge
with a merge commit, never squashed, so each commit has to stand on its own. Rewriting is
only for your own unmerged branch. Never rewrite `staging`, `main` or anything already merged.

## Commands

```bash
uv sync                      # install (Python 3.13, uv-managed)
make db                      # local Postgres 16 (agent runs: already on localhost:5432)
make check                   # ruff + format check + mypy --strict + pytest, must pass before push
make fmt                     # autofix lint + format
make hooks                   # enable the commit-msg hook
uv run python manage.py makemigrations   # CI fails if models and migrations drift
```

## Infrastructure

- `infra/app/`: everything the app needs. CI applies it on every staging deploy, and on
  Eddie's prod deploys. Secret *containers* go in Terraform. Secret *values* never do:
  return `blocked` with the exact `gcloud secrets versions add` command.
- **New Google APIs** go in `infra/app/apis.tf`, with a `depends_on` from the resource that
  needs them. No approval needed.
- `infra/bootstrap/`: WIF, CI identities, the prod gate, the registry and the budget.
  Human-only (approval category 6).
- **A PR that needs a manual step around the next prod deploy** (a `prod.tfvars` line, a
  secret value, a URL that changes) adds an entry under Pending in `docs/prod-notes.md`,
  naming the PR. The release issue shows Eddie the pending entries before he promotes.
- The image is the Terraform variable `image`, so code and config roll out together.
  Deploy order: build, then `terraform apply -var image=…`, then the `migrate` job, then
  `/health` smoke, then the `acceptance` job (staging only). Plan by hand with the live
  image (see `ci.yml`).
- **New code is live about a minute before its migrations finish**, and prod lags staging.
  `/health` never touches the DB. Migrations are backwards-compatible: expand first,
  contract in a later PR.
- Cloud Run reserves paths ending in `z` (`/healthz`), so don't use them.
- `terraform fmt -recursive infra` before pushing. To plan against staging (agent runs
  have read-only credentials):
  `cd infra/app && terraform init -backend-config=bucket=$GCP_STAGING_STATE_BUCKET -backend-config=prefix=app && terraform plan -lock=false -var-file=../envs/staging.tfvars`
- Debug staging with `gcloud logging read 'resource.type="cloud_run_revision"' --project $GCP_STAGING_PROJECT --freshness 1h`
  and `gcloud run jobs executions list --project $GCP_STAGING_PROJECT --region europe-west2`.
- Staging uses provider **sandboxes**. Real bank data exists only in prod.

## Layout

```
spending/            Django project (settings from env; see .env.example)
<app>/               connections, ledger, insights, notify
tests/               unit tests; fixtures/<connector>/; acceptance/ (runs on staging)
infra/               Terraform (see above)
docs/spec.md         what to build (with Amendments)    docs/architecture.md  how it's built
docs/specs/          milestone design specs             docs/plans/           implementation plans + issue sets
docs/research/       research notes with sources        docs/decisions.md     decision records
pipeline/            orchestrator scripts and agent prompts (agents change these through PRs; pipeline bugs go first)
.github/workflows/   workflow YAML and security-guarding scripts (human-only)
```
