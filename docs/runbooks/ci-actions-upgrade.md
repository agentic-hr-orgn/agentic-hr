# GitHub Actions Upgrade & SHA-Pinning Runbook

## 1. Supply-Chain Policy (`P3-32`)

All workflow files under `.github/workflows/*.yml` are enforced by `apps/api/tests/test_workflow_security_hygiene.py`:

1. **Immutable 40-Hex Commit SHA Pinning:** Every `uses:` reference must pin to a full 40-character lowercase hex commit SHA followed by an inline version tag comment `# vX.Y.Z`. Floating tags (`@v4`, `@v7`, `@main`) are prohibited.
2. **Node.js 24 Action Runtime:** Select the latest stable release whose `action.yml` specifies `runs.using: node24` so workflows run cleanly on current GitHub-hosted runners without deprecation warnings.
3. **Least-Privilege Permissions:** Declare workflow-level `permissions: contents: read` (only `read` or `none` scopes unless a workflow has an explicitly documented write need).
4. **Explicit Job Timeouts:** Every job must define a positive integer `timeout-minutes` budget (1–120) to prevent hung CI runs from stalling queues or consuming runner minutes.
5. **Loud Artifact Checks:** Nightly evaluation artifact uploads (`nightly-real-eval.yml`) must keep `if: always()` together with `if-no-files-found: error` so missing `eval-real.md` reports fail loudly while exit codes `3` / `4` still upload the diagnostic report and fail the job visibly.

## 2. Step-by-Step Upgrade Procedure

Run the commands below in Windows PowerShell to verify each candidate tag live from GitHub before updating a workflow file.

### Step 2.1 — Query Release Tags & Dereference Annotated Tags

Always check for a `refs/tags/<tag>^{}` line first (annotated tags point to a tag object, not the commit SHA):

```powershell
# Replace <owner>/<repo> and tag prefix as needed
git ls-remote --tags https://github.com/actions/checkout refs/tags/v7*
git ls-remote --tags https://github.com/pnpm/action-setup refs/tags/v6*
```

- If `refs/tags/vX.Y.Z^{}` is present, use **that** 40-hex commit SHA (for example, `pnpm/action-setup` `v6.1.1` has tag object `9bbca1e9...` and dereferenced commit SHA `73e46992e05b19abd31f2f3c20e0e7370d762115`).
- If only `refs/tags/vX.Y.Z` is present, the tag is lightweight and that SHA is already the commit SHA.

### Step 2.2 — Inspect `action.yml` at the Candidate Commit SHA

Download `action.yml` at the exact pinned commit SHA and verify `runs.using: node24` plus any renamed, added, or removed inputs/defaults:

```powershell
curl.exe -fsSL -o action-check.yml https://raw.githubusercontent.com/<owner>/<repo>/<40-hex-sha>/action.yml
Select-String -Path action-check.yml -Pattern "using:"
Remove-Item action-check.yml
```

Review the repository's GitHub Releases notes across every skipped major version for default changes (such as cache defaults, auth token handling, or artifact archiving flags).

### Step 2.3 — Update Workflow Files & Run Hygiene Tests

Update every matching `uses:` line across `.github/workflows/*.yml`, keeping the trailing `# vX.Y.Z` comment synchronized with the pinned SHA, then run:

```powershell
uv run --package agentic-hr-api pytest apps/api/tests/test_workflow_security_hygiene.py apps/api/tests/test_no_hardcoded_credentials.py -q
pnpm exec prettier --check --end-of-line auto .github/workflows/*.yml docs/runbooks/ci-actions-upgrade.md
```

## 3. Current Pinned Action Inventory

Verified live on `2026-12-25` via `git ls-remote --tags` and `action.yml` inspection:

| Action Repository         | Old Tag | Pinned Tag | Dereferenced 40-Hex Commit SHA             | Tag Type           | Runtime  | Key Breaking-Change Notes                                                                                                       |
| :------------------------ | :------ | :--------- | :----------------------------------------- | :----------------- | :------- | :------------------------------------------------------------------------------------------------------------------------------ |
| `actions/checkout`        | `@v4`   | `v7.0.1`   | `3d3c42e5aac5ba805825da76410c181273ba90b1` | Lightweight        | `node24` | `v6+` isolates persisted credentials under `$RUNNER_TEMP`; `v7` migrated to ESM and blocks unsafe fork PR checkouts by default. |
| `actions/setup-node`      | `@v4`   | `v7.2.0`   | `8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce` | Lightweight        | `node24` | `v5` moved to `node24`; `v6` narrowed auto-caching to `npm` and removed `always-auth`; `v7` removed dummy `NODE_AUTH_TOKEN`.    |
| `pnpm/action-setup`       | `@v3`   | `v6.1.1`   | `73e46992e05b19abd31f2f3c20e0e7370d762115` | Annotated (`^{}`)  | `node24` | Runs on `node24` and supports `pnpm` v12's native executable (`version: 12` retained).                                          |
| `actions/setup-python`    | `@v5`   | `v7.1.0`   | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` | Lightweight        | `node24` | `v6` moved to `node24`; `v7` migrated to ESM and removed unused `pip-install` input.                                            |
| `astral-sh/setup-uv`      | `@v3`   | `v10.4.2`  | `36300bab3f61b84e19f32b6bd26b7897f3c7e951` | Lightweight        | `node24` | `v8+` retired floating tags; `v9` defaulted `prune-cache: false`; `v10` defaults `enable-cache: auto` / `save-cache: auto`.     |
| `actions/upload-artifact` | `@v4`   | `v7.0.2`   | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` | Lightweight        | `node24` | `v6` moved to `node24`; `v7` added `archive: true` default; `v7.0.2` improved HTTP 429 `Retry-After` retries.                   |

## 4. Job Timeout Budgets & Verification

| Workflow                | Job                       | `timeout-minutes` | Permissions      |
| :---------------------- | :------------------------ | :---------------- | :--------------- |
| `ci.yml`                | `validate-and-test`       | `45`              | `contents: read` |
| `ci.yml`                | `stage7-eval-model-nodes` | `15`              | `contents: read` |
| `nightly-real-eval.yml` | `nightly-real-eval`       | `30`              | `contents: read` |
| `security-scan.yml`     | `gitleaks-secret-scan`    | `15`              | `contents: read` |

> **Note:** Never alter or duplicate `.github/workflows/ci.yml`'s single allowlisted `POSTGRES_PASSWORD: postgres` CI service line (enforced by `apps/api/tests/test_no_hardcoded_credentials.py`).
