# Staging Branch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** All work merges into a new `staging` branch that staging deploys from, and `main` only moves when Eddie promotes with `make promote`.

**Architecture:** `staging` becomes the default branch and replaces `main` everywhere the pipeline means "where work lands". `main` keeps only its prod meaning: the GCP prod gate, *Deploy prod*, and the promote command that fast-forwards it. A shared script lists what a promotion would take, for both the release email and `make promote`.

**Tech Stack:** GitHub Actions, bash, `gh`, git, Terraform (bootstrap, applied by hand).

**Spec:** `docs/superpowers/specs/2026-11-28-follow-up-lane-design.md`, "Part 1: a `staging` branch".

## Global Constraints

- Branch names are exactly `staging` (integration, default branch) and `main` (prod).
- The GCP prod gate is unchanged: `workflow_dispatch` on `refs/heads/main` by the owner.
- Promotion is a fast-forward only. Never a merge, rebase or force-push of `main`.
- Agents still can't push `.github/workflows` or `infra/bootstrap`; this branch is pushed by the human side.
- Commits follow CLAUDE.md "Writing > Commits": title ≤ 72 chars, 1–2 short paragraphs on why, no fixup commits left unfolded.
- Every edited shell script passes `bash -n` and `shellcheck -S warning`.

## Review Focus

1. **A stray `main` that should be `staging`** (or the reverse) silently sends a dispatch, rebase base or deploy lookup to the wrong branch. Task 1 ends with a grep whose expected output lists every remaining `main` and why it stays.
2. **`main` not an ancestor of the staging commit** (someone committed to `main`): `make promote` must stop before pushing, with a clear message. Pinned in Task 2's test.
3. **No successful staging deploy, or the promoted commit already on `main`:** promote stops with a message, and pushes or dispatches nothing. Pinned in Task 2's test.
4. **Deploy prod started from the Actions page on a `main` head that never deployed to staging** (no image to promote): it must fail before touching prod. Pinned in Task 2.
5. **The switch-over order:** if the default branch changes before the bootstrap binding moves, staging deploys fail auth. Task 4's runbook orders it, and checks a staging deploy succeeds before unpausing.

---

### Task 1: Land work on `staging` instead of `main`

**Files:**
- Modify: `.github/workflows/orchestrator.yml:44` (checkout `ref: staging`)
- Modify: `.github/workflows/agent.yml:10,63,65-67,79-80,181` (checkout, control-files comment, `CHECKOUT` comparisons, hand-back `--ref staging`)
- Modify: `.github/workflows/deploy-staging.yml:3-7,67` (`push: branches: [staging]`, header comment, wake `--ref staging`)
- Modify: `.github/workflows/ci.yml:23,43,52,54,104` (`origin/staging` in the history job; skip the history job and terraform plan on both `refs/heads/staging` and `refs/heads/main`)
- Modify: `.github/workflows/scripts/changed-areas.sh:11-14` (use `BEFORE` on `refs/heads/staging` and `refs/heads/main`; otherwise merge-base with `origin/staging`)
- Modify: `.github/workflows/scripts/orchestrate.sh:11,58,59,123,148,154,261` (`--ref staging`, `?ref=staging`, `--branch staging`, wording)
- Modify: `.github/workflows/scripts/orchestrate-loop.sh:17` (`--ref staging`)
- Modify: `.github/workflows/scripts/agent-context.sh:5,20,62-78,109-110` (`checkout staging`, `origin/staging` merge-bases, verify's `branch`/`checkout` and its `--branch staging` lookup)
- Modify: `.github/workflows/scripts/agent-report.sh:98,138` (`--base staging`, "rebased onto staging")
- Modify: `.github/workflows/scripts/digest-facts.sh:35` (heading says `staging`)
- Modify: `.github/workflows/prompts/{build,common,arbitrate,rebase,review}.md` (every `origin/main` → `origin/staging`; "never push to `main`" becomes "never push to `staging` or `main`")
- Modify: `CLAUDE.md:35-36,126,136` (and a new line in "How work flows" naming `staging` and `main`, see step 3)

**Interfaces:**
- Produces: every pipeline dispatch uses `--ref staging`; agent branches are cut from and rebased onto `origin/staging`; PRs target `staging`.

- [ ] **Step 1: Replace the integration-branch uses of `main`**, file by file, as listed above. Leave alone: `deploy-prod.yml`, `infra/bootstrap`, and Python `main()` functions.

- [ ] **Step 2: Check what's left**

Run: `grep -rnwE 'main' .github/workflows CLAUDE.md | grep -vE '__main__|def main|main\(|main\.tf'`
Expected: only `deploy-prod.yml` lines, the `ci.yml`/`changed-areas.sh` guards that name both branches, and CLAUDE.md's prod lines. Each remaining line means prod.

- [ ] **Step 3: CLAUDE.md**

In "How work flows", add after the diagram: "Work lands on `staging`, the default branch, and staging deploys from it. `main` is what's in prod. It only moves when Eddie runs `make promote`, which fast-forwards it to the last commit that deployed to staging." Change "Conflicts" to say `staging`, the autosquash recipe to `origin/staging`, and "Never rewrite `main`" to "Never rewrite `staging`, `main` or anything already merged."

- [ ] **Step 4: Lint**

Run: `for f in .github/workflows/scripts/*.sh; do bash -n "$f"; done && shellcheck -S warning .github/workflows/scripts/*.sh`
Expected: no output.

- [ ] **Step 5: Commit** — "Land work on a staging branch instead of main"

### Task 2: Promote by fast-forwarding `main`

**Files:**
- Create: `.github/workflows/scripts/release-contents.sh`
- Create: `.github/workflows/scripts/promote.sh`
- Create: `tests/pipeline/__init__.py`, `tests/pipeline/test_promote.py` (pytest, so `make check` and CI run it)
- Modify: `Makefile` (`promote` target; add to `.PHONY`)
- Modify: `.github/workflows/deploy-prod.yml` (drop the `sha` input; deploy `main`'s head after checking it deployed to staging)

**Interfaces:**
- Produces: `release-contents.sh <sha>` prints one markdown line per PR merged into `staging` in `main..<sha>`: `- #<pr> <title> (issue #<n>: verified | verifying | open)`. It uses `gh api repos/$R/compare/main...<sha>`, takes merge commits whose subject ends `(#N)`, and reads each PR's `claude/issue-N` branch to find the issue and its state (closed = verified, `verifying` label = verifying, else open). No issue → no parenthesis. Env: `GITHUB_REPOSITORY` (or derives it from `gh repo view`).
- Produces: `promote.sh` with env `DRY_RUN=true` to print without pushing or dispatching.

- [ ] **Step 1: Write the failing test** `tests/pipeline/test_promote.py`

A pytest module with no network, running `promote.sh` through `subprocess`. A fixture builds a throwaway bare repo plus clone in `mktemp -d`, puts a fake `gh` first on `PATH` that answers `run list ... deploy-staging.yml` from `$FAKE_DEPLOYED_SHA` and logs `workflow run` calls to a file, and runs `promote.sh` with `PROMOTE_YES=1` (skip the prompt). Tests `test_fast_forwards_and_dispatches`, `test_refuses_when_main_has_diverged`, `test_nothing_new_to_promote`, `test_no_staging_deploy`, each asserting the exit code, the message and the state of `main` on the bare repo:
- `ff`: staging is 2 commits ahead of main, and the deployed SHA is the staging head. Exit 0, the bare repo's `main` equals the SHA, and the fake `gh` logged `workflow run deploy-prod.yml --ref main`.
- `not-ancestor`: main has a commit staging lacks. Exit 1, the message contains `can't fast-forward`, `main` is unchanged, and nothing is dispatched.
- `nothing-new`: the deployed SHA is already `main`. Exit 0, the message contains `already in prod`, nothing is dispatched.
- `no-deploy`: empty deployed SHA. Exit 1, the message contains `no successful staging deploy`.

- [ ] **Step 2: Run it to see it fail**

Run: `uv run pytest tests/pipeline/test_promote.py -v`
Expected: 4 FAIL, `promote.sh` missing.

- [ ] **Step 3: Implement `release-contents.sh` and `promote.sh`**

`promote.sh` steps: resolve the last successful `deploy-staging.yml` run on `staging` (`gh run list --workflow deploy-staging.yml --branch staging --status success --limit 1 --json headSha`); `git fetch origin main staging`; check the four cases above with `git merge-base --is-ancestor origin/main <sha>`; print `release-contents.sh <sha>`; ask `Promote these to prod? [y/N]` unless `PROMOTE_YES=1`; `git push origin <sha>:refs/heads/main` (a plain push, so git itself refuses a non-fast-forward); `gh workflow run deploy-prod.yml --ref main`; print the run's URL. Makefile: `promote: ## fast-forward main to the last staging deploy and deploy prod` → `.github/workflows/scripts/promote.sh`.

- [ ] **Step 4: Run the test to see it pass**

Run: `uv run pytest tests/pipeline/test_promote.py -v`
Expected: 4 passed. Then `make check` passes.

- [ ] **Step 5: Deploy prod deploys `main`'s head**

In `deploy-prod.yml`: remove the `sha` input. "Resolve commit" uses `github.sha`, and fails with `::error::<sha> never deployed successfully to staging, so there's no tested image. Run make promote.` unless `gh run list --workflow deploy-staging.yml --branch staging --status success --commit <sha>` finds a run. Update the header comment: "Eddie starts this through `make promote`, which fast-forwards `main` first. Started by hand, it redeploys `main`'s head."

- [ ] **Step 6: Lint**, as in Task 1 step 4.

- [ ] **Step 7: Commit** — "Promote to prod by fast-forwarding main"

### Task 3: Release email points at `make promote` and lists both lanes

**Files:**
- Modify: `.github/workflows/scripts/orchestrate.sh` step 6 (release issue body)

**Interfaces:**
- Consumes: `release-contents.sh <sha>` from Task 2.

- [ ] **Step 1: Change the body.** Keep the milestone's chunk list under **What's in it**. Add **Everything a promotion would take right now**, the output of `"$HERE/release-contents.sh" "$last_staging_sha"` (the last successful staging deploy, which step 4 already has in `$last`). Replace the Deploy line with: "**Deploy:** run `make promote` in the repo. It shows exactly what goes, asks you to confirm, fast-forwards `main` and starts *Deploy prod*."

- [ ] **Step 2: Dry run against live state**

Run: `GITHUB_REPOSITORY=eduardanghel/spending DRY_RUN=true .github/workflows/scripts/orchestrate.sh` (with a `gh` login).
Expected: completes, exit 0 or 10, no errors. Step 6 only creates an issue when a milestone has just finished, so also run `release-contents.sh <last staging sha>` by hand. Expected: a list of the PRs merged since `main`.

- [ ] **Step 3: Commit** — "Tell Eddie to promote with make promote"

### Task 4: Move the staging deployer to `staging`, and switch over

**Files:**
- Modify: `infra/bootstrap/main.tf:31-35` (staging `deployer_member` on `refs/heads/staging`; the comment says "any workflow run on staging")

- [ ] **Step 1: Edit and format.** Run `terraform fmt -recursive infra`. Commit — "Let staging deploy from the staging branch".

- [ ] **Step 2: Independent review** of the whole branch by a fresh agent, before any PR (Eddie's standing rule). Fold its fixes into their commits.

- [ ] **Step 3: Switch over, in this order** (human side, with Eddie for the apply):
  1. `gh variable set AGENTS_PAUSED --body true`, and wait for running agent runs to finish.
  2. `git push origin main:refs/heads/staging` (create `staging` at `main`'s head). Nothing deploys yet, because the `deploy-staging.yml` on `main` still triggers on `main`.
  3. Rebase this branch onto `origin/main`, push it, then open the PR into `main`. Get CI green and merge with a merge commit (the last PR into `main`).
  4. Right after the merge, Eddie runs the bootstrap apply for the staging env. `terraform plan` shows the staging deployer's IAM member replaced (1 to add, 1 to destroy) and nothing else; then apply. To roll back, revert the binding to `refs/heads/main` and apply again.
  5. `git push origin main:refs/heads/staging` again (fast-forward `staging` to it). This push starts a staging deploy.
  6. `gh repo edit --default-branch staging`. Retarget open PRs: `gh pr edit <n> --base staging` for each. In each local clone, run `git remote set-head origin -a`.
  7. Watch the push-triggered staging deploy from step 5 (auth, migrate, health, acceptance). Dispatch `gh workflow run deploy-staging.yml --ref staging` only if it failed or didn't start. It must be green before you unpause.
  8. `gh variable set AGENTS_PAUSED --body false` and `gh workflow run orchestrator.yml --ref staging`. Watch one pass log sensibly.

- [ ] **Step 4: Tell Eddie** that release issue #85 now uses `make promote`. Edit #85's body to replace the old Deploy line with the `make promote` one, and post a comment saying so. If prod is behind `main` (no successful prod deploy of `main`'s head yet), `make promote` now offers to redeploy `main`.
