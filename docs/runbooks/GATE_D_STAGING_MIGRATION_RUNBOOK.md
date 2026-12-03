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

> **Kompatibilitas PostgreSQL 16/17 Non-Superuser `CREATEROLE`:** Pada Supabase PG 17, principal migrasi `postgres` bersifat non-superuser (`rolsuper = false`, `rolcreaterole = true`). Oleh karena itu Migration `041` **tidak** mengeksekusi `ALTER ROLE ... NOSUPERUSER/NOBYPASSRLS` terhadap `bt_app_runtime` eksisting, melainkan memvalidasi `rolsuper = false AND rolbypassrls = false` secara fail-closed lalu menjalankan `ALTER ROLE bt_app_runtime NOLOGIN NOCREATEDB NOCREATEROLE;`, dan seluruh statement `REVOKE` mengecek `pg_auth_members` secara fail-closed bila menghadapi `insufficient_privilege`. Pastikan principal migrasi memegang `ADMIN OPTION` (atau pemilik) terhadap `bt_app_runtime`, `service_role`, `<BT_DB_RUNTIME_LOGIN_ROLE>`, dan `<BT_DB_WORKER_LOGIN_ROLE>`.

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

---

## Lampiran B — Inbox / Staging: Hardening `public.process_payment_match` (`REVIEW ONLY — NOT EXECUTED`)

> **Scope Terpisah (Non-Core):** Berlaku **eksklusif** untuk database **Inbox / Staging** (`${INBOX_STAGING_MIGRATION_DATABASE_URL}`) dengan artefak migrasi `supabase/migrations/20261202_issue36_harden_process_payment_match.sql` pada repositori Inbox.  
> **Isolasi Ketat:** Prosedur ini berdiri sendiri dan **DILARANG** diarahkan ke database **Core / Shared Staging** maupun **Production**. Tetap berstatus `REVIEW ONLY — NOT EXECUTED` sampai seluruh backup, preflight, dan otorisasi Gate D Tahap 1 terverifikasi.

### B.1 Backup Wajib Inbox Staging (Sebelum Preflight Mutasi / DDL Apa Pun)

Pastikan menggunakan `INBOX_STAGING_MIGRATION_DATABASE_URL` (direct session endpoint Inbox Staging non-production, **bukan** `STAGING_MIGRATION_DATABASE_URL` milik Core/Shared dan **bukan** transaction pooler):

```bash
# Guard fail-closed agar INBOX_STAGING_MIGRATION_DATABASE_URL tidak pernah kosong atau sama dengan Core/Prod
test -n "${INBOX_STAGING_MIGRATION_DATABASE_URL:-}"
if [ "${INBOX_STAGING_MIGRATION_DATABASE_URL}" = "${STAGING_MIGRATION_DATABASE_URL:-}" ]; then
  echo "STOP — NO CONTINUE: INBOX_STAGING_MIGRATION_DATABASE_URL tidak boleh sama dengan Core STAGING_MIGRATION_DATABASE_URL." >&2
  exit 1
fi

export BACKUP_TS="$(date -u +%Y%m%dT%H%M%SZ)"
export INBOX_BACKUP_DIR="./backups/gate_d_inbox_staging_${BACKUP_TS}"
mkdir -p "${INBOX_BACKUP_DIR}"

# 1. Full custom dump Inbox Staging
pg_dump "${INBOX_STAGING_MIGRATION_DATABASE_URL}" \
  --format=custom \
  --no-owner \
  --no-acl \
  --file="${INBOX_BACKUP_DIR}/inbox_staging_full_${BACKUP_TS}.dump"

# 2. Schema-only SQL backup (schema public)
pg_dump "${INBOX_STAGING_MIGRATION_DATABASE_URL}" \
  --schema-only \
  --no-owner \
  --no-acl \
  --schema=public \
  --file="${INBOX_BACKUP_DIR}/inbox_staging_public_schema_${BACKUP_TS}.sql"

# 3. Roles & grants global backup
pg_dumpall --roles-only -d "${INBOX_STAGING_MIGRATION_DATABASE_URL}" \
  --file="${INBOX_BACKUP_DIR}/inbox_staging_roles_${BACKUP_TS}.sql"

# 4. Validasi integritas backup (non-empty + pg_restore TOC + SHA-256)
test -s "${INBOX_BACKUP_DIR}/inbox_staging_full_${BACKUP_TS}.dump"
test -s "${INBOX_BACKUP_DIR}/inbox_staging_public_schema_${BACKUP_TS}.sql"
test -s "${INBOX_BACKUP_DIR}/inbox_staging_roles_${BACKUP_TS}.sql"
pg_restore --list "${INBOX_BACKUP_DIR}/inbox_staging_full_${BACKUP_TS}.dump" | head -n 40
sha256sum "${INBOX_BACKUP_DIR}"/* > "${INBOX_BACKUP_DIR}/SHA256SUMS"
cat "${INBOX_BACKUP_DIR}/SHA256SUMS"
```

### B.2 Preflight Inbox Staging (Read-Only)

Jalankan seluruh query read-only berikut pada `${INBOX_STAGING_MIGRATION_DATABASE_URL}` dan simpan outputnya sebagai baseline sebelum eksekusi DDL:

```sql
-- 1. Verifikasi target non-production & identitas session
SELECT current_database() AS db_name,
       current_user AS migration_principal,
       inet_server_addr()::text AS server_addr,
       version() AS pg_version;

-- 2. Verifikasi TEPAT 1 signature public.process_payment_match(TEXT, NUMERIC, TEXT, TIMESTAMPTZ, TEXT)
--    dan NOL overload lain pada schema public
SELECT p.oid,
       n.nspname AS schema_name,
       p.proname AS function_name,
       pg_get_function_identity_arguments(p.oid) AS identity_args,
       p.prosecdef AS security_definer,
       p.proconfig AS function_proconfig,
       p.proacl AS preflight_proacl
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.proname = 'process_payment_match'
ORDER BY p.oid;

-- Wajib bernilai total_count = 1 dan exact_target_count = 1:
SELECT COUNT(*) AS total_count,
       COUNT(*) FILTER (
         WHERE pg_get_function_identity_arguments(p.oid) = 'text, numeric, text, timestamp with time zone, text'
       ) AS exact_target_count,
       COUNT(*) FILTER (
         WHERE pg_get_function_identity_arguments(p.oid) <> 'text, numeric, text, timestamp with time zone, text'
       ) AS unexpected_overload_count
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.proname = 'process_payment_match';

-- 3. Verifikasi role service_role tersedia serta status privilege saat ini
SELECT rolname, rolcanlogin, rolsuper, rolbypassrls
FROM pg_roles
WHERE rolname IN ('service_role', 'anon', 'authenticated')
ORDER BY rolname;

SELECT
  has_function_privilege('service_role', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS svc_exec_before,
  has_function_privilege('anon', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS anon_exec_before,
  has_function_privilege('authenticated', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS auth_exec_before;

-- 4. Audit caller aktif di database (wajib 0 caller anon/authenticated; cek pg_stat_statements bila terpasang)
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements') THEN
    RAISE NOTICE 'pg_stat_statements active — jalankan query caller check manual di bawah.';
  END IF;
END $$;

-- (Opsional jika pg_stat_statements tersedia; wajib 0 baris untuk usename IN ('anon', 'authenticated'))
SELECT a.rolname AS caller_role,
       s.calls,
       left(s.query, 160) AS query_sample
FROM pg_stat_statements s
JOIN pg_roles a ON a.oid = s.userid
WHERE s.query ILIKE '%process_payment_match%'
  AND a.rolname IN ('anon', 'authenticated');

-- 5. Snapshot baseline Studio tenant_entitlements & legacy tenants (bila tabel ada di Inbox Staging)
SELECT COUNT(*) AS studio_row_count,
       md5(COALESCE(string_agg(row_to_json(te)::text, '|' ORDER BY te.tenant_id), '')) AS studio_digest
FROM public.tenant_entitlements te;

SELECT id::text, slug, is_active, updated_at
FROM public.tenants
WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm')
ORDER BY slug;
```

Selain pemeriksaan SQL di atas, audit kode aplikasi/edge function Inbox sebelum eksekusi harus memastikan **0 caller `anon`/`authenticated`** yang memanggil RPC `process_payment_match` secara langsung (seluruh pemanggil sah berjalan via `service_role`).

### B.3 Eksekusi Terotorisasi & Verifikasi Pasca-Migrasi Inbox Staging

> **Prasyarat:** Backup B.1 lulus 100%, Preflight B.2 mencatat `total_count = 1`, `exact_target_count = 1`, `unexpected_overload_count = 0`, `0` caller `anon`/`authenticated`, `service_role` tersedia, dan persetujuan CCC Gate D Tahap 1 telah diterbitkan.

```bash
# Jalankan dari root repositori Inbox yang memiliki file migrasi target:
psql "${INBOX_STAGING_MIGRATION_DATABASE_URL}" -v ON_ERROR_STOP=1 \
  -f supabase/migrations/20261202_issue36_harden_process_payment_match.sql
```

Verifikasi pasca-migrasi read-only (wajib lulus seluruhnya):

```sql
-- 1. Pastikan pg_proc.proconfig memuat search_path=public, pg_temp dan ACL tepat
SELECT p.proname,
       pg_get_function_identity_arguments(p.oid) AS identity_args,
       p.prosecdef AS security_definer,
       p.proconfig,
       p.proacl
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.proname = 'process_payment_match';

-- Wajib mengandung 'search_path=public, pg_temp' di proconfig dan TIDAK ada grant PUBLIC ('=X/...') di proacl:
SELECT EXISTS (
         SELECT 1
         FROM pg_proc p
         JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public'
           AND p.proname = 'process_payment_match'
           AND pg_get_function_identity_arguments(p.oid) = 'text, numeric, text, timestamp with time zone, text'
           AND 'search_path=public, pg_temp' = ANY(COALESCE(p.proconfig, ARRAY[]::text[]))
       ) AS has_hardened_search_path,
       has_function_privilege('service_role', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS service_role_can_execute,
       has_function_privilege('public', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS public_can_execute,
       has_function_privilege('anon', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS anon_can_execute,
       has_function_privilege('authenticated', 'public.process_payment_match(text, numeric, text, timestamp with time zone, text)', 'EXECUTE') AS authenticated_can_execute;
-- Kontrak wajib pasca-migrasi:
--   has_hardened_search_path   = true
--   service_role_can_execute   = true
--   public_can_execute         = false
--   anon_can_execute           = false
--   authenticated_can_execute  = false

-- 2. Pastikan Studio tenant_entitlements & legacy tenants tidak berubah
SELECT COUNT(*) AS studio_row_count,
       md5(COALESCE(string_agg(row_to_json(te)::text, '|' ORDER BY te.tenant_id), '')) AS studio_digest
FROM public.tenant_entitlements te;

SELECT id::text, slug, is_active, updated_at
FROM public.tenants
WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm')
ORDER BY slug;
```

### B.4 Kriteria Abort (`STOP — NO CONTINUE`) & Prosedur Rollback Terpisah Inbox Staging

**Kriteria Abort (`STOP — NO CONTINUE` — Hentikan Segera Sebelum/Sesudah Eksekusi):**
1. `INBOX_STAGING_MIGRATION_DATABASE_URL` kosong, mengarah ke host/database Production, atau mengarah ke database Core/Shared Staging.
2. Salah satu artefak backup (`inbox_staging_full_*.dump`, `inbox_staging_public_schema_*.sql`, `inbox_staging_roles_*.sql`) gagal dibuat, berukuran `0` byte, gagal verifikasi `pg_restore --list`, atau gagal validasi `sha256sum`.
3. Preflight `pg_proc` tidak tepat menghasilkan `1` fungsi `public.process_payment_match(text, numeric, text, timestamp with time zone, text)` (`total_count <> 1`, `exact_target_count <> 1`, atau `unexpected_overload_count > 0`).
4. Role `service_role` tidak ditemukan atau audit menemukan caller `anon`/`authenticated` aktif.
5. `psql -v ON_ERROR_STOP=1` keluar dengan error, atau verifikasi pasca-migrasi mendeteksi `has_hardened_search_path <> true`, `service_role_can_execute <> true`, salah satu dari `public`/`anon`/`authenticated` bernilai `true`, atau ada perubahan pada `public.tenant_entitlements` / legacy tenants.

**Prosedur Rollback Terpisah Inbox Staging (Zero Touch terhadap Core/Shared Staging):**

1. **Rollback Granular Fungsi & ACL (mengembalikan `proconfig` dan ACL dari snapshot preflight B.2 tanpa menyentuh Core/Shared):**
```sql
BEGIN;

-- Reset search_path hardening pada signature target
ALTER FUNCTION public.process_payment_match(TEXT, NUMERIC, TEXT, TIMESTAMPTZ, TEXT)
  RESET search_path;

-- Pulihkan ACL sesuai catatan snapshot preflight `preflight_proacl` (B.2).
-- Contoh bila sebelum migrasi fungsi masih terbuka ke PUBLIC/authenticated:
-- REVOKE ALL ON FUNCTION public.process_payment_match(TEXT, NUMERIC, TEXT, TIMESTAMPTZ, TEXT) FROM PUBLIC;
-- GRANT EXECUTE ON FUNCTION public.process_payment_match(TEXT, NUMERIC, TEXT, TIMESTAMPTZ, TEXT) TO service_role;
-- (Tambahkan hanya role dari `preflight_proacl` bila memang disetujui untuk emergency rollback sementara.)

COMMIT;
```

2. **Full Restore Terisolasi Inbox Staging (jika terjadi kerusakan di luar perubahan ACL/search_path):**
```bash
# Verifikasi ulang target adalah Inbox Staging dan bukan Core/Shared
test -n "${INBOX_STAGING_MIGRATION_DATABASE_URL:-}"
sha256sum -c "${INBOX_BACKUP_DIR}/SHA256SUMS"

pg_restore \
  --clean \
  --if-exists \
  --no-owner \
  --no-acl \
  -d "${INBOX_STAGING_MIGRATION_DATABASE_URL}" \
  "${INBOX_BACKUP_DIR}/inbox_staging_full_${BACKUP_TS}.dump"
```
