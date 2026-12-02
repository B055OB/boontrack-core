# Gate D Staging Pre-Migration, Backup & Recovery Runbook (NON-EXECUTED / REVIEW ONLY)

> **Status:** `REVIEW ONLY — NOT EXECUTED`  
> **Target Migration Order:** `038 -> 039 -> 040 -> 041`  
> **Scope:** Core SaaS Billing Contract (`038`/`039`) + Security RLS & `bt_app_runtime` Hardening (`040`/`041`).  
> **Hard Boundaries:** Do NOT execute against Staging or Production until explicit CCC approval is recorded. Never modify Studio `public.tenant_entitlements` or legacy tenants (`shabu-ajhi`, `littlebitefeeding`, `buzzerukm`).

---

## (a) Verifikasi Pra-Migrasi Dual-Principal DB Staging (`BT_DB_RUNTIME_LOGIN_ROLE`, `BT_DB_WORKER_LOGIN_ROLE` vs Migration Owner)

### Audit Read-Only Konfigurasi Dual-Principal
Berdasarkan arsitektur pemisahan principal pada `app/core/config.py`, `app/core/database.py`, `.env.example`, `.github/workflows/cto-security-audit.yml`, dan `.github/workflows/saas-billing-p0.yml`:
1. **Runtime Tenant Principal (`DATABASE_URL` / `POSTGRES_*` -> `BT_DB_RUNTIME_LOGIN_ROLE`):** Digunakan secara eksklusif oleh jalur tenant-scoped (`get_tenant_db_connection()`, `tenant_transaction()`, `managed_tenant_transaction()`, `get_worker_db_connection(..., elevated=False)`) yang mengeksekusi `SET LOCAL ROLE bt_app_runtime;`. **Tidak boleh** memiliki membership `service_role` maupun `bt_replay_cleanup`.
2. **Dedicated Worker Elevated Principal (`WORKER_DATABASE_URL` / `WORKER_POSTGRES_*` -> `BT_DB_WORKER_LOGIN_ROLE`):** Digunakan secara eksklusif oleh jalur lintas-tenant (`get_worker_elevated_db_connection()`, `worker_elevated_transaction()`, `managed_elevated_transaction()`, `get_worker_db_connection(..., elevated=True)`, `get_elevated_db_connection_factory()`, `open_elevated_db_connection()`) yang mengeksekusi `SET LOCAL ROLE service_role;`. **Dilarang** fallback ke `DATABASE_URL`, dan fail-closed jika `WORKER_DATABASE_URL` kosong (`WORKER_DATABASE_URL_REQUIRED`) atau memakai username identik dengan `DATABASE_URL` (`WORKER_AND_RUNTIME_DB_PRINCIPALS_MUST_DIFFER`).
3. **Migration Principal (`STAGING_MIGRATION_DATABASE_URL` -> `BT_DB_MIGRATION_PRINCIPAL`, mis. `postgres` / `bt_migration_owner`):** **Migration `041` melarang keras `ALTER ROLE CURRENT_USER NOINHERIT`** dan mewajibkan dua parameter sesi terpisah yang berbeda satu sama lain: `app.bt_runtime_login_role` dan `app.bt_worker_login_role`.

### Checklist Env & Pra-Migrasi (Read-Only Queries)
Pastikan seluruh env Deployment/Staging terkonfigurasi terpisah sebelum eksekusi:
- `BT_DB_RUNTIME_LOGIN_ROLE` (`DATABASE_URL` / `POSTGRES_USER`) != `BT_DB_WORKER_LOGIN_ROLE` (`WORKER_DATABASE_URL` / `WORKER_POSTGRES_USER`)
- Keduanya != `BT_DB_MIGRATION_PRINCIPAL` (`postgres`, `postgres.*`, `supabase_admin`, `bt_migration_owner`)

```sql
-- 1. Pastikan dedicated runtime & worker login roles ada dan bersifat LOGIN, NOSUPERUSER, NOBYPASSRLS
SELECT rolname, rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolinherit
FROM pg_roles
WHERE rolname IN (
  '<BT_DB_RUNTIME_LOGIN_ROLE>',
  '<BT_DB_WORKER_LOGIN_ROLE>',
  'postgres',
  'bt_migration_owner',
  'bt_app_runtime',
  'service_role',
  'bt_replay_cleanup',
  'anon',
  'authenticated'
)
ORDER BY rolname;

-- 2. Pastikan principal runtime/worker BUKAN superuser/forbidden dan audit membership awal pg_auth_members
SELECT r.rolname AS granted_role, m.rolname AS member_role
FROM pg_auth_members am
JOIN pg_roles r ON r.oid = am.roleid
JOIN pg_roles m ON m.oid = am.member
WHERE r.rolname IN ('bt_app_runtime', 'service_role', 'bt_replay_cleanup')
   OR m.rolname IN ('<BT_DB_RUNTIME_LOGIN_ROLE>', '<BT_DB_WORKER_LOGIN_ROLE>', 'anon', 'authenticated')
ORDER BY r.rolname, m.rolname;
```

### Snapshot Pra-Migrasi (Studio `tenant_entitlements` & Legacy Tenants)
Catat output query berikut sebelum menjalankan migrasi apa pun (wajib identik 100% pasca-migrasi):
```sql
SELECT COUNT(*) AS studio_row_count,
       md5(COALESCE(string_agg(row_to_json(te)::text, '|' ORDER BY te.tenant_id), '')) AS studio_digest
FROM public.tenant_entitlements te;

SELECT id::text, slug, is_active, updated_at
FROM public.tenants
WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm')
ORDER BY slug;
```

---

## (b) Perintah Wajib Backup (`pg_dump`) Sebelum Migrasi `038 -> 039 -> 040 -> 041`

Jalankan dari bastion/CI terotorisasi memakai `STAGING_MIGRATION_DATABASE_URL` (sesuai `BT_DB_MIGRATION_PRINCIPAL`, direct port `5432` bukan transaction pooler) sebelum eksekusi DDL apa pun:

```bash
export BACKUP_TS="$(date -u +%Y%m%dT%H%M%SZ)"
export BACKUP_DIR="./backups/gate_d_staging_${BACKUP_TS}"
mkdir -p "${BACKUP_DIR}"

# 1. Full database dump (custom format untuk pg_restore selektif/full)
pg_dump "${STAGING_MIGRATION_DATABASE_URL}" \
  --format=custom \
  --no-owner \
  --no-acl \
  --file="${BACKUP_DIR}/staging_full_${BACKUP_TS}.dump"

# 2. Schema-only SQL backup (public + auth metadata + roles/policies reference)
pg_dump "${STAGING_MIGRATION_DATABASE_URL}" \
  --schema-only \
  --no-owner \
  --no-acl \
  --schema=public \
  --file="${BACKUP_DIR}/staging_public_schema_${BACKUP_TS}.sql"

# 3. Roles & grants global backup (pg_dumpall --roles-only jika tersedia hak baca)
pg_dumpall --roles-only -d "${STAGING_MIGRATION_DATABASE_URL}" \
  --file="${BACKUP_DIR}/staging_roles_${BACKUP_TS}.sql"

# 4. Validasi integritas backup (non-empty + pg_restore TOC check + SHA-256)
pg_restore --list "${BACKUP_DIR}/staging_full_${BACKUP_TS}.dump" | head -n 40
sha256sum "${BACKUP_DIR}"/* > "${BACKUP_DIR}/SHA256SUMS"
```

---

## (c) Urutan Eksekusi Terotorisasi, Kriteria Abort & Prosedur Rollback Terurut

### Urutan Eksekusi Terotorisasi (Saat CCC Memberi Lampu Hijau)
```bash
psql "${STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -f migrations/038_core_saas_billing_contract_v1.sql \
  -f migrations/039_saas_billing_qris_quotes_commission_review_only.sql \
  -f migrations/040_issue36_security_rls_and_privilege_hardening.sql

psql "${STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -c "SET app.bt_runtime_login_role = '${BT_DB_RUNTIME_LOGIN_ROLE}';" \
  -c "SET app.bt_worker_login_role = '${BT_DB_WORKER_LOGIN_ROLE}';" \
  -f migrations/041_issue36_bt_app_runtime_membership.sql
```

### Kriteria Abort (Fail-Closed — Hentikan Segera & Jalankan Rollback)
1. Salah satu file (`038`, `039`, `040`, `041`) keluar dengan non-zero exit code / `ON_ERROR_STOP`.
2. `041` menolak `app.bt_runtime_login_role` atau `app.bt_worker_login_role` (kosong, tidak ada, `rolcanlogin = false`, `rolsuper = true`, `rolbypassrls = true`, identik satu sama lain, atau masuk daftar terlarang).
3. Verifikasi pasca-migrasi mendeteksi perubahan apa pun pada `public.tenant_entitlements` atau tenant legacy (`shabu-ajhi`, `littlebitefeeding`, `buzzerukm`).
4. Principal administratif/migrasi ikut berubah menjadi `NOINHERIT`.
5. `BT_DB_RUNTIME_LOGIN_ROLE` masih dapat mengeksekusi `SET LOCAL ROLE service_role;` (kebocoran elevasi) atau gagal `SET LOCAL ROLE bt_app_runtime;`.
6. `BT_DB_WORKER_LOGIN_ROLE` dapat mengeksekusi `SET LOCAL ROLE bt_app_runtime;` atau gagal `SET LOCAL ROLE service_role;`.

### Prosedur Rollback Terurut (Urutan Terbalik `041 -> 040 -> 039 -> 038`)
Setiap script rollback bersifat non-destruktif terhadap data eksisting (kecuali restore full dump bila terjadi kerusakan infrastruktur di luar transaksi DDL):

```bash
# 1. Rollback 041 (mencabut membership bt_app_runtime, service_role, & bt_replay_cleanup dari kedua login principal)
psql "${STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -c "SET app.bt_runtime_login_role = '${BT_DB_RUNTIME_LOGIN_ROLE}';" \
  -c "SET app.bt_worker_login_role = '${BT_DB_WORKER_LOGIN_ROLE}';" \
  -f migrations/041_issue36_bt_app_runtime_membership_rollback.sql

# 2. Rollback 040
psql "${STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -f migrations/040_issue36_security_rls_and_privilege_hardening_rollback.sql

# 3. Rollback 039
psql "${STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -f migrations/039_saas_billing_qris_quotes_commission_review_only_rollback.sql

# 4. Rollback 038
psql "${STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -f migrations/038_core_saas_billing_contract_v1_rollback.sql
```

Jika diperlukan pemulihan penuh ke kondisi pra-migrasi:
```bash
pg_restore --clean --if-exists --no-owner --no-acl -d "${STAGING_MIGRATION_DATABASE_URL}" "${BACKUP_DIR}/staging_full_${BACKUP_TS}.dump"
```

---

## (d) Query Verifikasi Pasca-Migrasi (Read-Only)

```sql
-- 1. Pastikan Studio tenant_entitlements dan legacy tenants TIDAK berubah 1 baris pun
SELECT COUNT(*) AS studio_row_count,
       md5(COALESCE(string_agg(row_to_json(te)::text, '|' ORDER BY te.tenant_id), '')) AS studio_digest
FROM public.tenant_entitlements te;

SELECT id::text, slug, is_active, updated_at
FROM public.tenants
WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm')
ORDER BY slug;

-- 2. Pastikan kedua login role NOINHERIT, membership mutually exclusive, dan principal migrasi TIDAK berubah menjadi NOINHERIT
SELECT r.rolname,
       r.rolinherit,
       r.rolsuper,
       r.rolbypassrls,
       r.rolcanlogin
FROM pg_roles r
WHERE r.rolname IN (
  '<BT_DB_RUNTIME_LOGIN_ROLE>',
  '<BT_DB_WORKER_LOGIN_ROLE>',
  'postgres',
  'bt_migration_owner',
  'bt_app_runtime',
  'service_role',
  'bt_replay_cleanup',
  'anon',
  'authenticated'
)
ORDER BY r.rolname;

-- 3. Verifikasi pg_auth_members dual-principal (WAJIB:
--    - runtime ONLY punya bt_app_runtime, 0 service_role, 0 bt_replay_cleanup
--    - worker ONLY punya service_role, 0 bt_app_runtime, 0 bt_replay_cleanup
--    - anon & authenticated punya 0 baris di ketiga role target)
SELECT m.rolname AS member_role, r.rolname AS granted_role
FROM pg_auth_members am
JOIN pg_roles r ON r.oid = am.roleid
JOIN pg_roles m ON m.oid = am.member
WHERE m.rolname IN ('<BT_DB_RUNTIME_LOGIN_ROLE>', '<BT_DB_WORKER_LOGIN_ROLE>', 'anon', 'authenticated')
   OR r.rolname IN ('bt_app_runtime', 'service_role', 'bt_replay_cleanup')
ORDER BY m.rolname, r.rolname;

-- 4. Pastikan ENABLE + FORCE RLS aktif di semua tabel saas_billing_*, financial_ledger, replay, payment_intents, payment_outbox_events
SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relname IN (
    'saas_billing_purchases',
    'saas_billing_webhook_events',
    'saas_billing_ledger_entries',
    'saas_billing_entitlement_events',
    'saas_billing_quotes',
    'saas_billing_commissions',
    'financial_ledger',
    'payment_hmac_replay_nonces',
    'payment_hmac_replay_cleanup_audit_log',
    'payment_intents',
    'payment_outbox_events'
  )
ORDER BY c.relname;
```
