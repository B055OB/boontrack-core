"""Security Issue #36 Remediation Tests.

Covers:
1. Static AST & source guard ensuring zero f-string or dynamic SQL interpolation
   for `SET LOCAL app.current_tenant_id` across `app/`.
2. Behavioral tests proving `ctwa_fulfillment_service.py` and
   `telegram_commerce_service.py` use parameterized
   `SELECT set_config('app.current_tenant_id', %s, true);`, resist SQLi payloads,
   fail closed on empty `tenant_id`, and close DB connections cleanly.
3. Structural verification of forward-only Migration 040 and its rollback script
   (REVIEW ONLY — NOT EXECUTED).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.ctwa_fulfillment_service import fulfill_onlineboost_ctwa_order
from app.services.telegram_commerce_service import (
    _apply_tenant_guc,
    handle_chat_member_joined,
    handle_telegram_link_baru,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
MIGRATION_040_PATH = REPO_ROOT / "migrations" / "040_issue36_security_rls_and_privilege_hardening.sql"
MIGRATION_040_ROLLBACK_PATH = REPO_ROOT / "migrations" / "040_issue36_security_rls_and_privilege_hardening_rollback.sql"


def _extract_constant_str_parts(node: ast.AST) -> str:
    """Collect constant string fragments from JoinedStr / BinOp / Call AST nodes."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_extract_constant_str_parts(v) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _extract_constant_str_parts(node.left) + _extract_constant_str_parts(node.right)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _extract_constant_str_parts(node.func.value)
    return ""


def _is_dynamic_guc_sql(node: ast.AST) -> bool:
    if not isinstance(node, (ast.JoinedStr, ast.BinOp, ast.Call)):
        return False
    if isinstance(node, ast.Call):
        if not (isinstance(node.func, ast.Attribute) and node.func.attr == "format"):
            return False
    combined = _extract_constant_str_parts(node).lower()
    return "set local" in combined and "app.current_tenant_id" in combined


# =============================================================================
# 1. Static Guard: Zero f-string / dynamic `SET LOCAL app.current_tenant_id` in app/
# =============================================================================

def test_static_guard_no_fstring_set_local_app_current_tenant_id_in_app():
    """Every Python file under app/ must be free of f-string or interpolated SET LOCAL app.current_tenant_id."""
    py_files = sorted(APP_DIR.rglob("*.py"))
    assert py_files, "Expected Python files under app/"

    violations: list[str] = []
    raw_fstring_pattern = re.compile(
        r"""f["'][^"']*SET\s+LOCAL\s+app\.current_tenant_id""",
        re.IGNORECASE,
    )

    for py_path in py_files:
        source = py_path.read_text(encoding="utf-8")
        rel = py_path.relative_to(REPO_ROOT).as_posix()

        for match in raw_fstring_pattern.finditer(source):
            line_no = source[: match.start()].count("\n") + 1
            violations.append(f"{rel}:{line_no} matched raw f-string SET LOCAL app.current_tenant_id")

        tree = ast.parse(source, filename=rel)
        for node in ast.walk(tree):
            if _is_dynamic_guc_sql(node):
                violations.append(f"{rel}:{getattr(node, 'lineno', '?')} dynamic AST node constructing SET LOCAL app.current_tenant_id")

    assert not violations, "Forbidden dynamic GUC SQL detected:\n" + "\n".join(violations)


def test_target_services_use_parameterized_set_config():
    """Confirm target service files call parameterized set_config('app.current_tenant_id', %s, true)."""
    ctwa_src = (APP_DIR / "services" / "ctwa_fulfillment_service.py").read_text(encoding="utf-8")
    tg_src = (APP_DIR / "services" / "telegram_commerce_service.py").read_text(encoding="utf-8")

    assert "SELECT set_config('app.current_tenant_id', %s, true);" in ctwa_src
    assert "SELECT set_config('app.current_tenant_id', %s, true);" in tg_src
    assert "SET LOCAL app.current_tenant_id" not in ctwa_src
    assert "SET LOCAL app.current_tenant_id" not in tg_src


# =============================================================================
# 2. Behavioral Parameterization & Fail-Closed Tests
# =============================================================================

def test_apply_tenant_guc_fail_closed_and_parameterized():
    cur = MagicMock()
    with pytest.raises(ValueError, match="tenant_id is mandatory"):
        _apply_tenant_guc(cur, "")
    with pytest.raises(ValueError, match="tenant_id is mandatory"):
        _apply_tenant_guc(cur, "   ")
    cur.execute.assert_not_called()

    sqli_tenant = "evil'; DROP TABLE orders; --"
    cleaned = _apply_tenant_guc(cur, f"  {sqli_tenant}  ")
    assert cleaned == sqli_tenant
    cur.execute.assert_called_once_with(
        "SELECT set_config('app.current_tenant_id', %s, true);",
        (sqli_tenant,),
    )


def _make_mock_conn(fetchone_value=None, rowcount=1):
    cur = MagicMock()
    cur.fetchone.return_value = fetchone_value
    cur.rowcount = rowcount
    cursor_cm = MagicMock()
    cursor_cm.__enter__.return_value = cur
    cursor_cm.__exit__.return_value = False
    conn = MagicMock()
    conn.cursor.return_value = cursor_cm
    return conn, cur


@pytest.mark.asyncio
async def test_ctwa_fulfillment_parameterizes_tenant_guc_and_closes_conn():
    sqli_tenant = "onlineboost'; DROP TABLE orders; --"
    conn, cur = _make_mock_conn()

    with patch("app.core.database.get_db_connection", return_value=conn), \
         patch("app.services.ctwa_fulfillment_service.get_supabase", return_value=None), \
         patch("app.services.ctwa_fulfillment_service.create_telegram_single_use_invite_link", new_callable=AsyncMock, return_value="https://t.me/+test_link"), \
         patch("app.services.whatsapp.cloud_api.send_whatsapp_text", new_callable=AsyncMock, return_value={"ok": True}), \
         patch("app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase", new_callable=AsyncMock, return_value={"ok": True}):
        res = await fulfill_onlineboost_ctwa_order(
            order_id="ORD-SEC-036-1",
            buyer_name="Tester",
            buyer_phone="628123456789",
            amount=249000,
            tenant_id=sqli_tenant,
        )

    assert res["status"] == "SUCCESS"
    set_config_calls = [
        call for call in cur.execute.call_args_list
        if call.args and "set_config('app.current_tenant_id'" in call.args[0]
    ]
    assert len(set_config_calls) == 1
    assert set_config_calls[0].args == (
        "SELECT set_config('app.current_tenant_id', %s, true);",
        (sqli_tenant,),
    )
    conn.commit.assert_called()
    conn.close.assert_called()


@pytest.mark.asyncio
async def test_telegram_chat_member_joined_parameterizes_tenant_guc():
    sqli_tenant = "onlineboost'; SELECT pg_sleep(5); --"
    conn, cur = _make_mock_conn(rowcount=1)

    with patch("app.core.database.get_db_connection", return_value=conn):
        res = await handle_chat_member_joined(
            joined_link="https://t.me/+join_abc",
            user_id=123456,
            user_name="Tester",
            chat_id="-10012345",
            tenant_id=sqli_tenant,
        )

    assert res["claimed"] is True
    assert cur.execute.call_args_list[0].args == (
        "SELECT set_config('app.current_tenant_id', %s, true);",
        (sqli_tenant,),
    )
    conn.commit.assert_called_once()
    conn.close.assert_called_once()


@pytest.mark.asyncio
async def test_telegram_link_baru_parameterizes_tenant_guc_on_both_queries():
    sqli_tenant = "onlineboost' OR '1'='1"
    conn_read, cur_read = _make_mock_conn(fetchone_value=("tok_ORD1", "ORD1", "https://t.me/+old", False, None))
    conn_write, cur_write = _make_mock_conn()

    with patch("app.core.database.get_db_connection", side_effect=[conn_read, conn_write]), \
         patch("app.services.ctwa_fulfillment_service.create_telegram_single_use_invite_link", new_callable=AsyncMock, return_value="https://t.me/+new_link"):
        reply = await handle_telegram_link_baru(
            user_id=777,
            user_name="Budi",
            tenant_id=sqli_tenant,
        )

    assert "https://t.me/+new_link" in reply
    assert cur_read.execute.call_args_list[0].args == (
        "SELECT set_config('app.current_tenant_id', %s, true);",
        (sqli_tenant,),
    )
    assert cur_write.execute.call_args_list[0].args == (
        "SELECT set_config('app.current_tenant_id', %s, true);",
        (sqli_tenant,),
    )
    conn_read.close.assert_called_once()
    conn_write.commit.assert_called_once()
    conn_write.close.assert_called_once()


# =============================================================================
# 3. Migration 040 & Rollback Structural Verification (Review Only)
# =============================================================================

def test_migration_040_and_rollback_structure_and_guards():
    assert MIGRATION_040_PATH.exists(), "Migration 040 file must exist"
    assert MIGRATION_040_ROLLBACK_PATH.exists(), "Migration 040 rollback file must exist"

    fwd = MIGRATION_040_PATH.read_text(encoding="utf-8")
    rb = MIGRATION_040_ROLLBACK_PATH.read_text(encoding="utf-8")

    # Review-only boundary markers and transaction wrappers
    for sql in (fwd, rb):
        assert "REVIEW-ONLY ARTIFACT" in sql
        assert "BEGIN;" in sql
        assert "COMMIT;" in sql
        assert sql.count("$$") % 2 == 0, "Unbalanced $$ dollar quoting"

    # 1. Required tables hardened with ENABLE + FORCE RLS & PUBLIC/anon/authenticated revoke
    for tbl in (
        "financial_ledger",
        "payment_hmac_replay_nonces",
        "payment_hmac_replay_cleanup_audit_log",
    ):
        assert tbl in fwd
    assert "ENABLE ROW LEVEL SECURITY" in fwd
    assert "FORCE ROW LEVEL SECURITY" in fwd
    assert "REVOKE ALL PRIVILEGES ON TABLE public.%I FROM PUBLIC" in fwd
    assert "REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon" in fwd
    assert "REVOKE ALL PRIVILEGES ON TABLE public.%I FROM authenticated" in fwd

    # 2. All 6 saas_billing_* tables covered, authenticated/anon/PUBLIC revoked, GUC policies dropped, bt_app_runtime granted & policied
    for sb_tbl in (
        "saas_billing_purchases",
        "saas_billing_webhook_events",
        "saas_billing_ledger_entries",
        "saas_billing_entitlement_events",
        "saas_billing_quotes",
        "saas_billing_commissions",
    ):
        assert sb_tbl in fwd
        assert sb_tbl in rb

    assert "REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM authenticated" in fwd
    assert "REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM anon" in fwd
    assert "REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM PUBLIC" in fwd
    assert "app.current_tenant_id" in fwd
    assert "bt_app_runtime" in fwd
    assert "service_role" in fwd
    assert "bt_app_runtime_select_saas_billing_ledger_entries" in fwd
    assert "bt_app_runtime_insert_saas_billing_ledger_entries" in fwd

    # 3. Helper function EXECUTE locks
    assert "REVOKE EXECUTE ON FUNCTION public.current_app_tenant_uuid() FROM anon" in fwd
    assert "REVOKE EXECUTE ON FUNCTION public.current_app_tenant_uuid() FROM authenticated" in fwd
    assert "REVOKE EXECUTE ON FUNCTION public.try_cast_uuid(text) FROM anon" in fwd
    assert "REVOKE EXECUTE ON FUNCTION public.try_cast_uuid(text) FROM authenticated" in fwd

    # 4. Rollback safety: never drops tables or mutates data
    rb_upper = rb.upper()
    assert "DROP TABLE" not in rb_upper
    assert "TRUNCATE " not in rb_upper
    assert "DELETE FROM" not in rb_upper
