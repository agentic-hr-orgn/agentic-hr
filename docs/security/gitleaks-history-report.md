# Gitleaks Full-History Secret Audit & Option (B) Baseline Report

- **Audit Date:** 2026-12-29 (Sprint 6 — Prompt 6.5)
- **Scanner Version:** `gitleaks v8.30.1`
- **Windows Archive SHA-256 Verified:** `d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e` (`gitleaks_8.30.1_windows_x64.zip`)
- **Linux CI Archive SHA-256 Verified:** `551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb` (`gitleaks_8.30.1_linux_x64.tar.gz`)
- **Coverage:** 90 commits (~12.90 MB) scanned across `--log-opts="--all"`
- **Owner Decision:** **Option (B)** — preserve git history, baseline strictly the 45 verified historical non-secret fingerprints in `.gitleaksignore`, keep `.gitleaks.toml` minimal (`[extend]\nuseDefault = true`), and enforce PR-diff + weekly full-history CI scanning in `.github/workflows/security-scan.yml`.

## Executive Summary & Rotation Attestation

- **Pre-baseline result:** `exit 1` — `64` raw hits across **`45` unique `<commit>:<file>:<rule-id>:<line>` fingerprints** (`generic-api-key` emits two identical-fingerprint match records on 19 `FIELD_ENCRYPTION_KEY` lines).
- **Live / unrotated secrets found:** **`0`**.
- **Historical `P0-01` DB credentials attestation:** Early development SQL password literals in Migration `0003` and `scripts/init-db.sql` (not matched by `gitleaks` regexes) were removed in Sprint 1, rotated via `scripts/provision_db_roles.py` per [db-credential-rotation.md](../runbooks/db-credential-rotation.md), and remain continuously blocked by `apps/api/tests/test_no_hardcoded_credentials.py`.
- **Enforcement command (local & CI):**
  ```bash
  gitleaks git --redact --ignore-gitleaks-allow --gitleaks-ignore-path .gitleaksignore --config .gitleaks.toml --log-opts="--all"
  ```
- **Post-baseline result:** Verified `exit 0` (`0` unbaselined leaks) on both full history (`--log-opts="--all"`) and current branch changes.

## Complete Classified Historical Fingerprints (45 Unique / 64 Raw Hits)

| Rule ID | Commit | File & Line | Exact Fingerprint | Classification | Rotated / Safe? |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `generic-api-key` | `d917bc2c` | `apps/web/e2e/support/console-guard.ts:143` | `d917bc2ce31113d7185ad9d2a09688b7e37e25de:apps/web/e2e/support/console-guard.ts:generic-api-key:143` | False positive (identifier / prose) | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `d917bc2c` | `apps/web/scripts/e2e-api.mjs:20` | `d917bc2ce31113d7185ad9d2a09688b7e37e25de:apps/web/scripts/e2e-api.mjs:generic-api-key:20` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `d917bc2c` | `.github/workflows/ci.yml:230` | `d917bc2ce31113d7185ad9d2a09688b7e37e25de:.github/workflows/ci.yml:generic-api-key:230` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `689b71b4` | `.github/workflows/ci.yml:331` | `689b71b4f80568d69b7bc36f4cab741f14c13923:.github/workflows/ci.yml:generic-api-key:331` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `d917bc2c` | `apps/api/scripts/e2e_prepare_db.py:52` | `d917bc2ce31113d7185ad9d2a09688b7e37e25de:apps/api/scripts/e2e_prepare_db.py:generic-api-key:52` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `d1540c28` | `apps/api/tests/test_clerk_jwt_leeway.py:52` | `d1540c28dd04f9e33b182cda54ad15d0b81822b3:apps/api/tests/test_clerk_jwt_leeway.py:generic-api-key:52` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `d1540c28` | `apps/api/tests/test_clerk_jwt_leeway.py:53` | `d1540c28dd04f9e33b182cda54ad15d0b81822b3:apps/api/tests/test_clerk_jwt_leeway.py:generic-api-key:53` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `208e5336` | `apps/api/tests/test_kek_registry_hardening.py:54` | `208e5336fcc7955f61a64114c2f3ea0f2c59a997:apps/api/tests/test_kek_registry_hardening.py:generic-api-key:54` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `d1540c28` | `apps/api/tests/test_seed_dotenv_and_names.py:40` | `d1540c28dd04f9e33b182cda54ad15d0b81822b3:apps/api/tests/test_seed_dotenv_and_names.py:generic-api-key:40` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `208e5336` | `.github/workflows/ci.yml:530` | `208e5336fcc7955f61a64114c2f3ea0f2c59a997:.github/workflows/ci.yml:generic-api-key:530` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `208e5336` | `apps/api/tests/test_preflight.py:126` | `208e5336fcc7955f61a64114c2f3ea0f2c59a997:apps/api/tests/test_preflight.py:generic-api-key:126` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `208e5336` | `apps/api/app/core/encryption.py:343` | `208e5336fcc7955f61a64114c2f3ea0f2c59a997:apps/api/app/core/encryption.py:generic-api-key:343` | False positive (identifier / prose) | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `208e5336` | `apps/api/tests/test_model_gateway_failover.py:63` | `208e5336fcc7955f61a64114c2f3ea0f2c59a997:apps/api/tests/test_model_gateway_failover.py:generic-api-key:63` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `689b71b4` | `apps/api/scripts/ephemeral_db.py:81` | `689b71b4f80568d69b7bc36f4cab741f14c13923:apps/api/scripts/ephemeral_db.py:generic-api-key:81` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `93cd37cf` | `apps/web/src/lib/theme.ts:7` | `93cd37cf8db30706a7df8f6c50f636246bcfa70d:apps/web/src/lib/theme.ts:generic-api-key:7` | Dev Clerk publishable key (pk_test_) | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `65c15d87` | `.github/workflows/ci.yml:209` | `65c15d8704623034be861bd82569ea4075121eba:.github/workflows/ci.yml:generic-api-key:209` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `65c15d87` | `.github/workflows/nightly-real-eval.yml:66` | `65c15d8704623034be861bd82569ea4075121eba:.github/workflows/nightly-real-eval.yml:generic-api-key:66` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `65c15d87` | `apps/api/tests/test_stage7_eval_assertions.py:461` | `65c15d8704623034be861bd82569ea4075121eba:apps/api/tests/test_stage7_eval_assertions.py:generic-api-key:461` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `65c15d87` | `apps/api/tests/test_stage7_eval_assertions.py:462` | `65c15d8704623034be861bd82569ea4075121eba:apps/api/tests/test_stage7_eval_assertions.py:generic-api-key:462` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `c44bf375` | `apps/api/tests/test_policy_parse_limits.py:447` | `c44bf37561680d381a81bb87d4a98be30ed762cc:apps/api/tests/test_policy_parse_limits.py:generic-api-key:447` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `c44bf375` | `apps/api/tests/test_policy_parse_limits.py:448` | `c44bf37561680d381a81bb87d4a98be30ed762cc:apps/api/tests/test_policy_parse_limits.py:generic-api-key:448` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `6087f356` | `apps/api/tests/test_storage_settings_guards.py:30` | `6087f35680c78b63b34b5eb08d18897199effd41:apps/api/tests/test_storage_settings_guards.py:generic-api-key:30` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `6087f356` | `apps/api/tests/test_storage_settings_guards.py:31` | `6087f35680c78b63b34b5eb08d18897199effd41:apps/api/tests/test_storage_settings_guards.py:generic-api-key:31` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `1bb9a10f` | `apps/api/tests/test_calendar_idempotency.py:56` | `1bb9a10f9966d2627670794d62a57b5b6ae597c0:apps/api/tests/test_calendar_idempotency.py:generic-api-key:56` | Mock OAuth bearer token literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `164af80c` | `apps/api/tests/test_email_activity_retry.py:99` | `164af80c085ec4d5a3eaf7c3d87d79c9ee225ac0:apps/api/tests/test_email_activity_retry.py:generic-api-key:99` | Mock OAuth bearer token literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `ec7fbcf0` | `apps/web/next.config.mjs:5` | `ec7fbcf03f7a3c915611087e5ae2b9a8f675d39d:apps/web/next.config.mjs:generic-api-key:5` | Dev Clerk publishable key (pk_test_) | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `7d39506b` | `apps/api/tests/test_reconcile_disabled_guard.py:155` | `7d39506bc47794458c9fc7f69b204da7a5ab1852:apps/api/tests/test_reconcile_disabled_guard.py:generic-api-key:155` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `7d39506b` | `apps/api/tests/test_reconcile_disabled_guard.py:156` | `7d39506bc47794458c9fc7f69b204da7a5ab1852:apps/api/tests/test_reconcile_disabled_guard.py:generic-api-key:156` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `ec7fbcf0` | `apps/web/src/test/security-headers.test.ts:16` | `ec7fbcf03f7a3c915611087e5ae2b9a8f675d39d:apps/web/src/test/security-headers.test.ts:generic-api-key:16` | Dev Clerk publishable key (pk_test_) | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `ec7fbcf0` | `apps/web/src/test/security-headers.test.ts:33` | `ec7fbcf03f7a3c915611087e5ae2b9a8f675d39d:apps/web/src/test/security-headers.test.ts:generic-api-key:33` | Dev Clerk publishable key (pk_test_) | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `b44e09ea` | `apps/api/tests/test_security_hardening.py:253` | `b44e09eac9d696dc43622c1616f956159be90bc3:apps/api/tests/test_security_hardening.py:generic-api-key:253` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `b44e09ea` | `apps/api/tests/test_security_hardening.py:254` | `b44e09eac9d696dc43622c1616f956159be90bc3:apps/api/tests/test_security_hardening.py:generic-api-key:254` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `b44e09ea` | `apps/api/tests/test_startup_config_guards.py:56` | `b44e09eac9d696dc43622c1616f956159be90bc3:apps/api/tests/test_startup_config_guards.py:generic-api-key:56` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `b44e09ea` | `apps/api/tests/test_startup_config_guards.py:57` | `b44e09eac9d696dc43622c1616f956159be90bc3:apps/api/tests/test_startup_config_guards.py:generic-api-key:57` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `e4cfe17a` | `apps/api/tests/test_security_hardening.py:249` | `e4cfe17aed72a3a92436d00615098bae9e40c4b3:apps/api/tests/test_security_hardening.py:generic-api-key:249` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `e4cfe17a` | `apps/api/tests/test_security_hardening.py:250` | `e4cfe17aed72a3a92436d00615098bae9e40c4b3:apps/api/tests/test_security_hardening.py:generic-api-key:250` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `e4cfe17a` | `apps/api/tests/test_pre_stage5_security_hardening.py:56` | `e4cfe17aed72a3a92436d00615098bae9e40c4b3:apps/api/tests/test_pre_stage5_security_hardening.py:generic-api-key:56` | Synthetic unit-test SECRET_KEY literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `e4cfe17a` | `apps/api/tests/test_pre_stage5_security_hardening.py:57` | `e4cfe17aed72a3a92436d00615098bae9e40c4b3:apps/api/tests/test_pre_stage5_security_hardening.py:generic-api-key:57` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `b5ae384e` | `.github/workflows/ci.yml:48` | `b5ae384e26c6d265e2a069f24fa985a9f654c6dc:.github/workflows/ci.yml:generic-api-key:48` | Synthetic 32B test KEK | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `413ac9f0` | `apps/api/tests/test_drive_and_calendar_connectors.py:524` | `413ac9f0a2ba1578f900e8df835c545109db40af:apps/api/tests/test_drive_and_calendar_connectors.py:generic-api-key:524` | Mock OAuth bearer token literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `413ac9f0` | `apps/api/tests/test_connectors.py:362` | `413ac9f0a2ba1578f900e8df835c545109db40af:apps/api/tests/test_connectors.py:generic-api-key:362` | Mock OAuth bearer token literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `2b38eb81` | `apps/api/tests/test_field_encryption.py:496` | `2b38eb817366dc95ab0cf40ae1aca6786bb75720:apps/api/tests/test_field_encryption.py:generic-api-key:496` | Synthetic unit-test fixture literal | Yes / N/A (Owner Option B baseline) |
| `generic-api-key` | `2b38eb81` | `apps/api/tests/test_model_gateway.py:138` | `2b38eb817366dc95ab0cf40ae1aca6786bb75720:apps/api/tests/test_model_gateway.py:generic-api-key:138` | Synthetic unit-test fixture literal | Yes / N/A (Owner Option B baseline) |
| `stripe-access-token` | `1e921d65` | `apps/api/tests/test_audit_logging.py:389` | `1e921d65447219a18370b542d83602cfc8eda93d:apps/api/tests/test_audit_logging.py:stripe-access-token:389` | Dummy Stripe redaction canary | Yes / N/A (Owner Option B baseline) |
| `stripe-access-token` | `1e921d65` | `apps/api/tests/test_audit_logging.py:440` | `1e921d65447219a18370b542d83602cfc8eda93d:apps/api/tests/test_audit_logging.py:stripe-access-token:440` | Dummy Stripe redaction canary | Yes / N/A (Owner Option B baseline) |

## Ongoing Policy

- `.gitleaks.toml` contains **zero** path-wide, file-wide, or rule-wide allowlists.
- Future PRs may **not** add blanket ignores or new synthetic strings that trigger `gitleaks`; generate test secrets dynamically (`secrets.token_bytes(32)`, `secrets.token_urlsafe(...)`).
- `.github/workflows/security-scan.yml` runs on every PR (base..head range) and weekly on full history (`fetch-depth: 0`).

## Addendum — 2026-12-31 (Stage 8 Prompt 8.3)

- **Scope:** Follow-up `gitleaks v8.30.1` finding on commit `8920f560` (`feat(recruitment): implement bulk CV intake, DocuVerify subprocess pipeline, dedup, failure queue, and 500-CV benchmark`).
- **Findings:** `3` raw hits across **`2` unique fingerprints** (`generic-api-key` emits two identical-fingerprint records on the base64-decoded `FIELD_ENCRYPTION_KEY` line).
- **Live / unrotated secrets found:** **`0`**. Both values are synthetic unit-test literals (`SECRET_KEY` and the standard 32B test KEK placeholder) inside `apps/api/tests/test_stage8_cv_intake_docuverify.py`.
- **Owner Decision (Option B):** Pinned strictly the 2 exact fingerprints below in `.gitleaksignore` with zero path-wide, file-wide, or rule-wide ignores (`.gitleaks.toml` unchanged).

| Rule ID | Commit | File & Line | Exact Fingerprint | Classification | Remediation |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `generic-api-key` | `8920f560` | `apps/api/tests/test_stage8_cv_intake_docuverify.py:209` | `8920f5609dd02639b7840e34e0547635d83185f9:apps/api/tests/test_stage8_cv_intake_docuverify.py:generic-api-key:209` | Synthetic unit-test SECRET_KEY literal | Replaced in `HEAD` with `secrets.token_urlsafe(32)` |
| `generic-api-key` | `8920f560` | `apps/api/tests/test_stage8_cv_intake_docuverify.py:210` | `8920f5609dd02639b7840e34e0547635d83185f9:apps/api/tests/test_stage8_cv_intake_docuverify.py:generic-api-key:210` | Synthetic 32B test KEK placeholder | Replaced in `HEAD` with `base64.b64encode(secrets.token_bytes(32)).decode("ascii")` |

- **CI Guard Fix:** Expanded `.github/workflows/security-scan.yml` `on.push.branches` from `["main"]` to `["main", "feat/**", "fix/**"]` so `gitleaks` executes on every feature and fix branch push before merging into `main`.
