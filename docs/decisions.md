# Decisions

Choices made where `docs/spec.md` was silent. Newest last. Agents append here.

| Date | Issue | Decision | Why |
| --- | --- | --- | --- |
| 2026-11-27 | setup | Two GCP projects (staging, prod). Agents auto-merge on green CI, and merges auto-deploy staging. Prod deploys are human-only. | Unsupervised agents, real bank data only in prod. |
| 2026-11-27 | setup | The prod gate is enforced in GCP Workload Identity (owner + `workflow_dispatch` + main), not GitHub environments. | GitHub Free has no required reviewers or branch protection on private repos. |
| 2026-11-27 | setup | The CI deployer has `roles/owner` in its own project. | Agents need to add infrastructure freely. The blast radius is one project, and prod is human-gated. |
| 2026-11-27 | setup | Python 3.13, uv, Django 6.1, mypy strict. | Current stable versions. |
| 2026-11-27 | setup | Health endpoints are `/health` and `/ready`, not `/healthz` or `/readyz`. | Cloud Run's front end reserves paths ending in `z` and returns 404 for them. |
