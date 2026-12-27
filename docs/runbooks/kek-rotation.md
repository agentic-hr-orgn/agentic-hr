# Key Encryption Key (KEK) Rotation Runbook (`P2-50`)

This runbook documents zero-downtime rotation of the AES-256-GCM envelope Key Encryption Key (KEK) protecting sensitive HR fields and app-layer encrypted employee documents in **Agentic HR Core**.

## 1. Scope — Encrypted Inventory

| Surface | Table / Store & Column | Canonical 4-Field AAD (`tenant_id`, `entity_type`, `record_id`, `field_name`) | Tool Coverage |
| :--- | :--- | :--- | :--- |
| PostgreSQL (`TEXT`) | `public.employees.cnic_encrypted` | `(tenant_id, "employee", employee.id, "cnic")` | Always |
| PostgreSQL (`TEXT`) | `public.employees.bank_account_encrypted` | `(tenant_id, "employee", employee.id, "bank_account")` | Always |
| PostgreSQL (`TEXT`) | `public.connector_credentials.encrypted_access_token` | `(tenant_id, "connector_credential", cred.id, "access_token")` | Always |
| PostgreSQL (`TEXT`) | `public.connector_credentials.encrypted_refresh_token` | `(tenant_id, "connector_credential", cred.id, "refresh_token")` | Always |
| Object Storage | `public.employee_documents` wire bytes (`storage_encryption = 'app_aes256gcm'`) | `(tenant_id, "employee_document", doc.storage_key, "content")` | Opt-in `--include-documents` |
| Redis (ephemeral) | Employee import staging rows | `(tenant_id, "employee_import", "<import_id>:<row>", "cnic" \| "bank_account")` | Covered by retaining old KEK past staging TTL |

> **Note:** `public.policy_documents` stores unencrypted corpus bytes (`storage_encryption = 'none'`).

## 2. Cryptographic & Registry Rules

- Every KEK must decode to exactly **32 bytes (256 bits)** via strict Base64 (44 chars) or Hex (64 chars).
- Key IDs must match `^[A-Za-z0-9._-]{1,64}$`.
- `FIELD_ENCRYPTION_KEY_ID` must never be `dev-kek-v1` in `staging` or `production`.
- `FIELD_ENCRYPTION_SECONDARY_KEYS` (canonical) must be a JSON object mapping historical key IDs to 32-byte Base64 strings (`FIELD_ENCRYPTION_PREVIOUS_KEYS` is supported as a validated alias; setting both with differing values fails startup).
- Historical key IDs must never collide with `FIELD_ENCRYPTION_KEY_ID`, duplicate each other, or share identical 32-byte key material with any other key ID.
- Re-wrapping unwraps and re-wraps **only the ephemeral DEK** with a fresh 96-bit wrapping nonce; data `nonce_data` and `ciphertext` remain untouched, and round-trip plaintext SHA-256 equality is verified before writing.

## 3. Step-by-Step Rotation Procedure

### Step 1 — Generate a New 256-Bit KEK

Generate the new key out-of-band (never commit keys to git, logs, or shell history):

```powershell
python -c "import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())"
```

Assign a new identifier (for example, `prod-kek-2027-01`).

### Step 2 — Deploy Dual-Key Configuration

Update your secret manager / runtime environment for both `api` and `worker`:

```dotenv
FIELD_ENCRYPTION_KEY_ID=prod-kek-2027-01
FIELD_ENCRYPTION_KEY=<NEW_BASE64_32_BYTE_KEK>
FIELD_ENCRYPTION_SECONDARY_KEYS={"prod-kek-2026-01":"<OLD_BASE64_32_BYTE_KEK>"}
```

Restart `api` and `worker` with `PREFLIGHT=true`. Verify `python -m app.core.preflight` reports `"kek_registry": {"active_key_id": "prod-kek-2027-01", "key_count": 2, "ok": true}`. New writes now wrap under `prod-kek-2027-01`, while reads seamlessly unwrap legacy envelopes under `prod-kek-2026-01`.

### Step 3 — Run Dry-Run Verification Report

Run against the runtime application role (`DATABASE_URL`, Forced RLS enforced — never a superuser or migrator role):

```powershell
uv run --package agentic-hr-api python apps/api/scripts/rewrap_encrypted_fields.py --dry-run --include-documents --report
```

Confirm:

- Exit code is `0` and `"total_verification_failures": 0`.
- `key_ids_before` lists only expected active/historical key IDs.

### Step 4 — Apply Batched Re-Wrap

Execute the re-wrap in bounded batches (add `--max-rows` to stage large datasets across windows, or `--tenant-id <UUID>` to pilot a single tenant first):

```powershell
uv run --package agentic-hr-api python apps/api/scripts/rewrap_encrypted_fields.py --apply --batch-size 200 --from-key-id prod-kek-2026-01 --include-documents --report
```

Operational notes:

- Database column updates use optimistic `WHERE col = :old_serialized`; concurrent application writes are skipped safely (`skipped_concurrent`) without clobbering.
- GCS object overwrites pass `if_generation_match=int(meta.version_id)`.
- One `encryption.rewrap_batch` audit log row is written per applied batch containing integer counts only.
- On any verification failure, the batch rolls back, logs IDs + error class only, and exits `1`.

### Step 5 — Zero-Remaining Proof

Re-run dry-run reporting (without `--from-key-id`) and verify that **zero** envelopes remain under the old key ID across all tables and encrypted documents:

```powershell
uv run --package agentic-hr-api python apps/api/scripts/rewrap_encrypted_fields.py --dry-run --include-documents --report
```

Expected output: every table's `key_ids_before` contains only `prod-kek-2027-01` (or `{}` when empty).

### Step 6 — Retire Historical KEK After Ephemeral TTL

1. Wait at least **24 hours** (or longer than your longest active Redis employee-import staging TTL) after Step 5 confirms zero DB/document envelopes on `prod-kek-2026-01`.
2. Remove `prod-kek-2026-01` from `FIELD_ENCRYPTION_SECONDARY_KEYS` (leave unset/blank).
3. Rolling-restart `api` and `worker` with `PREFLIGHT=true` and confirm `"key_count": 1`.
4. Archive the old key only according to your organization's backup-restore retention policy (backups created before Step 4 still require the old KEK to decrypt).

## 4. Rollback Procedure

- **During Step 2 (before Step 4 writes):** Restore the old `FIELD_ENCRYPTION_KEY` and `FIELD_ENCRYPTION_KEY_ID`, keeping the new key temporarily in `FIELD_ENCRYPTION_SECONDARY_KEYS` if any writes landed under it.
- **During or after Step 4:** Because `rewrap_encrypted_fields.py` preserves both keys in the registry, **never** remove the new active key until a reverse re-wrap (`--from-key-id prod-kek-2027-01`) completes and Step 5 proves zero envelopes remain on `prod-kek-2027-01`.
- **On `skipped_concurrent > 0`:** Re-run Step 4; concurrent writes produced envelopes under the active key (or the pre-rotation key if an older pod was still running) and will converge cleanly on the next pass.

## 5. Future Cloud KMS Migration Notes

`EncryptedFieldPayload` already carries `wrapping_provider` (`"local"`, `"aws_kms"`, `"gcp_kms"`), `wrapping_algorithm`, `wrapping_key_id`, `wrap_metadata`, and nullable `nonce_wrap`. When migrating to AWS KMS or GCP Cloud KMS:

1. Implement a `KeyProvider` subclass (`wrap_dek` / `unwrap_dek`) using IAM workload identity.
2. During cutover, support reading `"local"` envelopes from `FIELD_ENCRYPTION_SECONDARY_KEYS` while wrapping new/re-wrapped DEKs under KMS.
3. Run the batched re-wrap pass across all tenants and documents, verify zero `"local"` envelopes remain, and retire local KEKs.
