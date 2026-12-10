# ADR 013: Cloud Object Storage, SSE-KMS, SHA-256 Integrity & Identity-Document Encryption

Status: Decided (Builds on ADR 002, ADR 006, and ADR 008)
Date: 2026-12-10

## Context

Prior to Sprint 2 Prompt 2.4 (`P2-31`), document persistence in Agentic HR Core had five production risks:

1. **Single-node local disk assumptions:** `StorageHelper` wrote uploaded documents to `.local_storage/` on the local filesystem, making API servers and Temporal workers on separate containers unable to share files.
2. **Unencrypted identity documents at rest:** Employee CNIC scans were written as plaintext bytes on disk without application-layer encryption.
3. **Google Drive routing of employee PII:** `EmployeeDocumentService.upload_document` and `PolicyService._resolve_storage_provider` (`"auto"`) routed documents to Google Drive whenever a `drive.file` credential was connected, leaking sensitive HR identity records outside platform-controlled encrypted storage.
4. **No cryptographic integrity verification:** `employee_documents` and `policy_documents` stored no plaintext `content_sha256`, allowing silent bit-rot or storage tampering to be served as `200 OK`.
5. **Event-loop-blocking storage I/O and premature delete:** Local disk reads/writes executed synchronously on the asyncio event loop thread, and `EmployeeDocumentService.delete_document` deleted local files before DB transaction commit.

---

## Decision

### 1. Multi-Provider Async `ObjectStorageProvider` (`app/services/object_storage.py`)

- All blocking filesystem and cloud SDK calls are offloaded via `asyncio.to_thread`:
  - **`LocalDiskStorage`**: Development/test backend with atomic sibling temp-file + `os.fsync` + `os.replace` and POSIX `0o700` / `0o600` permissions. Emits canonical `tenants/{tenant_id}/...` keys on `put` while retaining `get`/`head`/`delete` compatibility for legacy `{tenant_id}/...` paths.
  - **`S3ObjectStorage`**: AWS S3 / MinIO backend with `Config(connect_timeout=5, read_timeout=30, retries={"max_attempts": 3, "mode": "standard"})`, `ServerSideEncryption="aws:kms"` + `SSEKMSKeyId`, base64-encoded `ChecksumAlgorithm="SHA256"` (`ChecksumSHA256`) on `put_object`, and `ChecksumMode="ENABLED"` on `get_object` / `head_object`.
  - **`GcsObjectStorage`**: Google Cloud Storage backend with CMEK `kms_key_name`, `if_generation_match=0` (refusing silent overwrites), `timeout=30`, and `sha256` blob metadata.
  - **`InMemoryObjectStorage`**: Thread-safe test store restricted strictly to `ENVIRONMENT == "test"`.
- Every provider enforces strict tenant-prefix isolation (`tenants/{tenant_id}/...` or `{prefix}/tenants/{tenant_id}/...`) and blocks traversal (`..`, NUL, backslashes, leading `/`) with `PermissionError`.
- Outside `development` and `test` (`ENVIRONMENT in ("staging", "production")`), `Settings` fails closed unless `STORAGE_BACKEND in ("s3", "gcs")` with non-empty `STORAGE_BUCKET` and `STORAGE_KMS_KEY_ID`.

### 2. Wire vs. Plaintext SHA-256 Split & App-Layer Identity Encryption

- `app/core/encryption.py` extends the existing AES-256-GCM `KeyProvider` + `EncryptionContext` AAD envelope (`EncryptedFieldPayload` `v1`) with `encrypt_bytes` / `decrypt_bytes` using zero new cryptographic primitives.
- Identity documents (`document_type == "cnic"` when `STORAGE_ENCRYPT_IDENTITY_DOCS=True`, or all employee documents when `STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS=True`) are encrypted before upload using `EncryptionContext(tenant_id=str(tenant_id), entity_type="employee_document", record_id=storage_key, field_name="content")`.
- **Checksum Split:**
  - `content_sha256` (stored in PostgreSQL) is the lowercase hex SHA-256 of the **plaintext** bytes.
  - `wire_sha256_hex` (passed to S3 `ChecksumSHA256` in base64 and GCS `blob.metadata["sha256"]`) is the SHA-256 of the **exact wire bytes** sent to the object store (ciphertext when app-encrypted, plaintext otherwise).
- `StorageHelper.read_file` decrypts (when `storage_encryption == "app_aes256gcm"`), verifies `hmac.compare_digest(sha256(plaintext), expected_sha256)`, and maps any decryption/AAD or checksum failure to `StorageIntegrityError` -> HTTP `502 Bad Gateway` (`STORAGE_INTEGRITY_FAILURE`) with ID-only logging. Legacy rows with `content_sha256 IS NULL` remain readable (emitting a single ID-only warning) and are backfilled via `apps/api/scripts/backfill_storage_checksums.py`.

### 3. Google Drive Decoupling & Transaction-Safe I/O Ordering

- `EmployeeDocumentService.upload_document` stores strictly to `settings.STORAGE_BACKEND` and never routes employee documents to Google Drive.
- `PolicyService._resolve_storage_provider` resolves `"auto"` strictly to `settings.STORAGE_BACKEND` while keeping explicit `"google_drive"` opt-in and legacy `google_drive` reads intact.
- **Upload ordering:** External `ObjectStorageProvider.put` runs before any uncommitted DB writes; on DB flush/commit failure, the session rolls back and `StorageHelper.delete_file` removes the uploaded object across all object backends.
- **Delete ordering:** `EmployeeDocumentService.delete_document` commits DB deletion and audit persistence first via `commit_and_reset_tenant`, then performs best-effort `StorageHelper.delete_file` (logging an ID-only orphan warning on failure).

---

## Consequences

- Shared multi-instance API and worker nodes read and write the same encrypted object store without single-node disk coupling.
- Employee identity scans are protected by both cloud SSE-KMS and application-layer tenant-AAD AES-256-GCM encryption.
- Silent storage corruption and cross-tenant key tampering fail closed with `502 STORAGE_INTEGRITY_FAILURE` instead of serving corrupted bytes.
