# RevPulse — Release gates (V01)

## Required before merge
- Branch from current main; keep changes scoped and review the diff.
- Require independent review, resolve conversations, dismiss stale approvals, and prohibit force pushes and deletion of main.
- Require all six CI jobs: Lint (ruff), Static checks, API tests SQLite, API tests PostgreSQL 16, Dependency audit, Docker. Select the exact current check contexts from successful runs in GitHub Settings; do not guess names.
- Require an up-to-date branch and repeat integrated checks after merge. Do not bypass failures, skip tests or self-approve.
- Changes to workflow paths and documentation-only changes must not leave required checks pending: verify trigger coverage before enforcing protection.

## Required before REC/production
- Record commit, image digests, migration head, test results and unresolved findings.
- REC: isolated database, synthetic data, provider sandbox credentials only, restore drill and measured RPO/RTO.
- Production requires explicit owner approval, rollback plan and evidence of cross-tenant isolation, real provider qualification and load testing.
- No live outreach or billing during automated qualification.

## Evidence
Record links to CI runs, reviewer decision, rollback procedure and release decision. A green CI alone is not proof of production readiness.

This document defines policy; it does not activate GitHub branch protection. Repository administrators must verify and apply the settings separately.
