"""Durable Core-owned SaaS quote, purchase, QRIS intent, and entitlement repository.

PostgreSQL-only for purchases, payment intents, and entitlements; zero mixing with
Studio's public.tenant_entitlements table and zero static tier mapping as primary authority.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import threading
from typing import Any, Callable, Mapping

import psycopg2

from app.core.database import (
    get_db_connection,
    get_worker_elevated_db_connection,
    managed_elevated_transaction,
    managed_tenant_transaction,
)
from app.schemas.saas_billing import SaaSProduct, SaaSQuote, SaaSQuoteLine, BillingCadence, BillingItemKind
from app.services.saas_billing_catalog import get_catalog_entry
from app.services.saas_billing_commission import calculate_saas_commission

_QUOTE_MEMORY_LOCK = threading.Lock()
_QUOTE_MEMORY_BY_ID: dict[str, dict[str, Any]] = {}
_QUOTE_MEMORY_BY_IDEM: dict[tuple[str, str, str], str] = {}


def clear_in_memory_quote_cache() -> None:
    """Test helper to reset fallback quote store when 039 quote table is unapplied."""
    with _QUOTE_MEMORY_LOCK:
        _QUOTE_MEMORY_BY_ID.clear()
        _QUOTE_MEMORY_BY_IDEM.clear()


class SaaSBillingRepositoryError(RuntimeError):
    def __init__(self, code: str, status_code: int = 422):
        self.code = code
        self.status_code = status_code
        super().__init__(code)


class SaaSBillingIdempotencyConflict(SaaSBillingRepositoryError):
    def __init__(self, code: str = "BILLING_IDEMPOTENCY_CONFLICT"):
        super().__init__(code, status_code=409)


class SaaSBillingRepository:
    """Authoritative repository for SaaS quotes, purchases, intents, and effective entitlements.

    Dual-Principal Connection Contract (Gate D / Issue #36):
    - Runtime path (`self._connection_factory`, default `get_db_connection` -> `DATABASE_URL` /
      `boontrack_runtime_login`) executes tenant-scoped queries strictly inside
      `managed_tenant_transaction` (`SET LOCAL ROLE bt_app_runtime;` + `app.current_tenant_id`).
      It MUST NEVER be used as a fallback for elevated (`SET LOCAL ROLE service_role;`) queries.
    - Worker/elevated path (`self._elevated_connection_factory`, default
      `get_worker_elevated_db_connection` -> `WORKER_DATABASE_URL` / `boontrack_worker_login`)
      is exclusively responsible for pre-auth or cross-tenant operations requiring
      `service_role` inside `managed_elevated_transaction`. When unavailable or misconfigured,
      elevated operations fail closed with `SaaSBillingRepositoryError(..., 503)`.
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any] | None = None,
        elevated_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._connection_factory = connection_factory or get_db_connection
        self._explicit_elevated_connection_factory = elevated_connection_factory
        if elevated_connection_factory is not None:
            self._elevated_connection_factory = elevated_connection_factory
        elif connection_factory is None or connection_factory is get_db_connection:
            self._elevated_connection_factory = get_worker_elevated_db_connection
        else:
            # Custom injected factory (e.g. offline unit-test mocks). Guarded at runtime by
            # `_elevated_transaction` so a real psycopg2 runtime connection cannot escalate.
            self._elevated_connection_factory = connection_factory

    @contextmanager
    def _elevated_transaction(self, operation_name: str):
        """Open a `service_role` transaction exclusively via `self._elevated_connection_factory`.

        Fail-closed: never falls back to runtime `get_db_connection()` or raw runtime psycopg2
        connections when an explicit elevated connection is absent or unavailable.
        """
        factory = self._elevated_connection_factory
        if (
            self._explicit_elevated_connection_factory is None
            and self._connection_factory is not get_db_connection
        ):
            probe_conn = factory() if callable(factory) else factory
            if probe_conn is None or getattr(probe_conn, "closed", False):
                raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
            if isinstance(probe_conn, psycopg2.extensions.connection):
                try:
                    probe_conn.close()
                except Exception:
                    pass
                raise SaaSBillingRepositoryError("BILLING_ELEVATED_CONNECTION_REQUIRED", 503)
            try:
                yield probe_conn
                probe_conn.commit()
            except Exception:
                if not getattr(probe_conn, "closed", False):
                    probe_conn.rollback()
                raise
            finally:
                if not getattr(probe_conn, "closed", False):
                    probe_conn.close()
            return

        try:
            with managed_elevated_transaction(operation_name, factory) as tx_conn:
                if tx_conn is None or getattr(tx_conn, "closed", False):
                    raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
                yield tx_conn
        except SaaSBillingRepositoryError:
            raise
        except Exception as exc:
            raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503) from exc

    @staticmethod
    def _fingerprint(
        *,
        product: SaaSProduct,
        quote: SaaSQuote,
        request_reference: str,
        tax_policy_id: str,
    ) -> str:
        payload = {
            "product": product.value,
            "request_reference": request_reference,
            "catalog_version": quote.catalog_version,
            "tax_policy_id": tax_policy_id,
            "currency": quote.currency,
            "subtotal_idr": quote.subtotal_idr,
            "tax_amount_idr": quote.tax_amount_idr,
            "total_idr": quote.total_idr,
            "lines": [
                {
                    "sku": line.sku,
                    "quantity": line.quantity,
                    "unit_amount_idr": line.unit_amount_idr,
                    "line_amount_idr": line.line_amount_idr,
                    "entitlement_key": line.entitlement_key,
                    "credit_units": line.credit_units,
                    "ai_session_quota": line.ai_session_quota,
                    "validity_days": line.entitlement_validity_days,
                    "validity_months": line.validity_months,
                }
                for line in quote.lines
            ],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _row_dict(row: Any, columns: tuple[str, ...]) -> dict[str, Any] | None:
        if row is None:
            return None
        if isinstance(row, Mapping):
            return {key: row.get(key) for key in columns}
        return {key: row[index] for index, key in enumerate(columns)}

    @staticmethod
    def _serialize_quote_lines(quote: SaaSQuote) -> list[dict[str, Any]]:
        serialized: list[dict[str, Any]] = []
        for line in quote.lines:
            commission = calculate_saas_commission(
                sku=line.sku,
                net_catalog_amount_idr=line.line_amount_idr,
                affiliate_id=quote.affiliate_id,
                am_id=quote.am_id,
            )
            serialized.append(
                {
                    "sku": line.sku,
                    "item_kind": line.item_kind.value,
                    "cadence": line.cadence.value,
                    "quantity": line.quantity,
                    "unit_amount_idr": line.unit_amount_idr,
                    "line_amount_idr": line.line_amount_idr,
                    "entitlement_key": line.entitlement_key,
                    "credit_units": line.credit_units,
                    "ai_session_quota": line.ai_session_quota,
                    "entitlement_validity_days": line.entitlement_validity_days,
                    "validity_months": line.validity_months,
                    "included_addon_skus": list(line.included_addon_skus),
                    "max_per_account": line.max_per_account,
                    "dependency_keys": (
                        ["META_FEES_PASS_THROUGH", "META_TEMPLATE_BROADCAST_MODULE"]
                        if line.sku == "SHOP-ADDON-WABA-BROADCAST-M30"
                        else []
                    ),
                    "commission_snapshot": commission.to_dict(),
                }
            )
        return serialized

    @staticmethod
    def _table_exists(cur: Any, qualified_name: str) -> bool:
        try:
            cur.execute("SELECT to_regclass(%s);", (qualified_name,))
            row = cur.fetchone()
            return bool(row and row[0])
        except Exception:
            return False

    @staticmethod
    def _column_exists(cur: Any, table_name: str, column_name: str) -> bool:
        try:
            cur.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
                LIMIT 1;
                """,
                (table_name, column_name),
            )
            return bool(cur.fetchone())
        except Exception:
            return False

    def save_quote(
        self,
        *,
        canonical_tenant_id: str,
        product: SaaSProduct,
        request_reference: str,
        idempotency_key: str,
        quote: SaaSQuote,
    ) -> dict[str, Any]:
        """Persist an immutable server-calculated quote snapshot with idempotency."""
        tenant_id = str(canonical_tenant_id or "").strip()
        reference = str(request_reference or "").strip()
        idem = str(idempotency_key or "").strip()
        if not tenant_id or not reference or not idem:
            raise ValueError("BILLING_QUOTE_CONTEXT_REQUIRED")

        policy_id = quote.tax_policy_id or quote.tax_status
        fingerprint = self._fingerprint(
            product=product,
            quote=quote,
            request_reference=reference,
            tax_policy_id=policy_id,
        )
        serialized_lines = self._serialize_quote_lines(quote)
        expires_at = quote.expires_at or datetime.now(timezone.utc).isoformat()
        record = {
            "quote_id": quote.quote_id,
            "canonical_tenant_id": tenant_id,
            "product": product.value,
            "request_reference": reference,
            "idempotency_key": idem,
            "catalog_version": quote.catalog_version,
            "request_fingerprint": fingerprint,
            "lines": serialized_lines,
            "subtotal_idr": quote.subtotal_idr,
            "tax_policy_id": quote.tax_policy_id,
            "tax_status": quote.tax_status,
            "tax_amount_idr": quote.tax_amount_idr,
            "total_idr": quote.total_idr,
            "currency": quote.currency,
            "quote_status": quote.quote_status,
            "payment_intent_allowed": quote.payment_intent_allowed,
            "affiliate_id": quote.affiliate_id,
            "am_id": quote.am_id,
            "expires_at": expires_at,
            "reused": False,
        }

        conn = None
        try:
            conn = self._connection_factory()
        except Exception:
            conn = None

        if conn is not None and not getattr(conn, "closed", False):
            with managed_tenant_transaction(tenant_id, lambda _c=conn: _c) as tx_conn:
                with tx_conn.cursor() as cur:
                    if self._table_exists(cur, "public.saas_billing_quotes"):
                        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s));", (f"quote:{tenant_id}:{idem}",))
                        cur.execute(
                            """
                            SELECT quote_id, request_fingerprint, request_reference, catalog_version,
                                   line_items, subtotal_idr, tax_policy_id, tax_amount_idr, total_idr,
                                   currency, quote_status, payment_intent_allowed, affiliate_id, am_id, expires_at
                            FROM public.saas_billing_quotes
                            WHERE canonical_tenant_id = %s AND product = %s AND idempotency_key = %s
                            FOR UPDATE;
                            """,
                            (tenant_id, product.value, idem),
                        )
                        existing = cur.fetchone()
                        if existing:
                            if str(existing[1]) != fingerprint or str(existing[2]) != reference:
                                raise SaaSBillingIdempotencyConflict("BILLING_IDEMPOTENCY_CONFLICT")
                            return {
                                "quote_id": str(existing[0]),
                                "canonical_tenant_id": tenant_id,
                                "product": product.value,
                                "request_reference": str(existing[2]),
                                "idempotency_key": idem,
                                "catalog_version": str(existing[3]),
                                "request_fingerprint": str(existing[1]),
                                "lines": existing[4] if isinstance(existing[4], list) else json.loads(existing[4]),
                                "subtotal_idr": int(existing[5]),
                                "tax_policy_id": existing[6],
                                "tax_status": "APPROVED" if existing[6] else "TAX_POLICY_PENDING",
                                "tax_amount_idr": existing[7],
                                "total_idr": existing[8],
                                "currency": str(existing[9]),
                                "quote_status": str(existing[10]),
                                "payment_intent_allowed": bool(existing[11]),
                                "affiliate_id": existing[12],
                                "am_id": existing[13],
                                "expires_at": existing[14].isoformat() if hasattr(existing[14], "isoformat") else str(existing[14]),
                                "reused": True,
                            }
                        cur.execute(
                            """
                            INSERT INTO public.saas_billing_quotes (
                                quote_id, canonical_tenant_id, product, request_reference,
                                idempotency_key, catalog_version, request_fingerprint,
                                line_items, subtotal_idr, tax_policy_id, tax_amount_idr,
                                total_idr, currency, quote_status, payment_intent_allowed,
                                affiliate_id, am_id, expires_at
                            ) VALUES (
                                %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                            );
                            """,
                            (
                                quote.quote_id,
                                tenant_id,
                                product.value,
                                reference,
                                idem,
                                quote.catalog_version,
                                fingerprint,
                                json.dumps(serialized_lines, separators=(",", ":")),
                                quote.subtotal_idr,
                                quote.tax_policy_id,
                                int(quote.tax_amount_idr or 0),
                                quote.total_idr,
                                quote.currency,
                                quote.quote_status,
                                quote.payment_intent_allowed,
                                quote.affiliate_id,
                                quote.am_id,
                                expires_at,
                            ),
                        )
                        return record

        # Fallback immutable quote snapshot store when Migration 039 quote table is unapplied
        with _QUOTE_MEMORY_LOCK:
            idem_key = (tenant_id, product.value, idem)
            existing_qid = _QUOTE_MEMORY_BY_IDEM.get(idem_key)
            if existing_qid and existing_qid in _QUOTE_MEMORY_BY_ID:
                existing_rec = _QUOTE_MEMORY_BY_ID[existing_qid]
                if existing_rec["request_fingerprint"] != fingerprint or existing_rec["request_reference"] != reference:
                    raise SaaSBillingIdempotencyConflict("BILLING_IDEMPOTENCY_CONFLICT")
                return {**existing_rec, "reused": True}
            _QUOTE_MEMORY_BY_IDEM[idem_key] = quote.quote_id
            _QUOTE_MEMORY_BY_ID[quote.quote_id] = dict(record)
            return record

    def get_quote_by_id(
        self,
        *,
        quote_id: str,
        canonical_tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Load an immutable quote snapshot using the strict dual-principal connection boundary.

        - With `canonical_tenant_id`: executes under `bt_app_runtime` via
          `self._connection_factory` (`managed_tenant_transaction`) and enforces tenant scoping.
        - Without `canonical_tenant_id` (pre-auth quote resolution): executes exclusively under
          `service_role` via `self._elevated_connection_factory` (`_elevated_transaction`),
          failing closed (503) without ever falling back to the runtime connection.
        """
        clean_id = str(quote_id or "").strip()
        if not clean_id:
            return None

        clean_tenant_id = str(canonical_tenant_id or "").strip()
        tx_ctx = (
            managed_tenant_transaction(clean_tenant_id, self._connection_factory)
            if clean_tenant_id
            else self._elevated_transaction("saas_billing_quote_lookup")
        )
        try:
            with tx_ctx as tx_conn:
                if tx_conn is None or getattr(tx_conn, "closed", False):
                    raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
                with tx_conn.cursor() as cur:
                    if self._table_exists(cur, "public.saas_billing_quotes"):
                        if clean_tenant_id:
                            cur.execute(
                                """
                                SELECT quote_id, canonical_tenant_id, product, request_reference,
                                       idempotency_key, catalog_version, request_fingerprint,
                                       line_items, subtotal_idr, tax_policy_id, tax_amount_idr,
                                       total_idr, currency, quote_status, payment_intent_allowed,
                                       affiliate_id, am_id, expires_at
                                FROM public.saas_billing_quotes
                                WHERE quote_id = %s AND canonical_tenant_id = %s;
                                """,
                                (clean_id, clean_tenant_id),
                            )
                        else:
                            cur.execute(
                                """
                                SELECT quote_id, canonical_tenant_id, product, request_reference,
                                       idempotency_key, catalog_version, request_fingerprint,
                                       line_items, subtotal_idr, tax_policy_id, tax_amount_idr,
                                       total_idr, currency, quote_status, payment_intent_allowed,
                                       affiliate_id, am_id, expires_at
                                FROM public.saas_billing_quotes
                                WHERE quote_id = %s;
                                """,
                                (clean_id,),
                            )
                        row = cur.fetchone()
                        if row:
                            return {
                                "quote_id": str(row[0]),
                                "canonical_tenant_id": str(row[1]),
                                "product": str(row[2]),
                                "request_reference": str(row[3]),
                                "idempotency_key": str(row[4]),
                                "catalog_version": str(row[5]),
                                "request_fingerprint": str(row[6]),
                                "lines": row[7] if isinstance(row[7], list) else json.loads(row[7]),
                                "subtotal_idr": int(row[8]),
                                "tax_policy_id": row[9],
                                "tax_status": "APPROVED" if row[9] else "TAX_POLICY_PENDING",
                                "tax_amount_idr": row[10],
                                "total_idr": row[11],
                                "currency": str(row[12]),
                                "quote_status": str(row[13]),
                                "payment_intent_allowed": bool(row[14]),
                                "affiliate_id": row[15],
                                "am_id": row[16],
                                "expires_at": row[17].isoformat() if hasattr(row[17], "isoformat") else str(row[17]),
                            }
                        return None
        except SaaSBillingRepositoryError:
            raise
        except Exception as exc:
            raise SaaSBillingRepositoryError("BILLING_DATABASE_OPERATION_FAILED", 503) from exc

        with _QUOTE_MEMORY_LOCK:
            cached = _QUOTE_MEMORY_BY_ID.get(clean_id)
            if not cached:
                return None
            if clean_tenant_id and str(cached.get("canonical_tenant_id") or "").strip() != clean_tenant_id:
                return None
            return dict(cached)

    @staticmethod
    def quote_from_record(record: Mapping[str, Any]) -> SaaSQuote:
        lines: list[SaaSQuoteLine] = []
        for raw in record.get("lines") or []:
            lines.append(
                SaaSQuoteLine(
                    sku=str(raw["sku"]),
                    item_kind=BillingItemKind(str(raw["item_kind"])),
                    cadence=BillingCadence(str(raw["cadence"])),
                    quantity=int(raw["quantity"]),
                    unit_amount_idr=int(raw["unit_amount_idr"]),
                    line_amount_idr=int(raw["line_amount_idr"]),
                    entitlement_key=str(raw["entitlement_key"]),
                    credit_units=int(raw.get("credit_units") or 0),
                    entitlement_validity_days=raw.get("entitlement_validity_days"),
                    ai_session_quota=int(raw.get("ai_session_quota") or 0),
                    validity_months=raw.get("validity_months"),
                    included_addon_skus=tuple(raw.get("included_addon_skus") or ()),
                    max_per_account=raw.get("max_per_account"),
                )
            )
        return SaaSQuote(
            quote_id=str(record["quote_id"]),
            product=SaaSProduct(str(record["product"])),
            catalog_version=str(record["catalog_version"]),
            currency=str(record["currency"]),
            lines=tuple(lines),
            subtotal_idr=int(record["subtotal_idr"]),
            tax_status=str(record.get("tax_status") or "APPROVED"),
            tax_amount_idr=record.get("tax_amount_idr"),
            total_idr=record.get("total_idr"),
            quote_status=str(record["quote_status"]),
            payment_intent_allowed=bool(record["payment_intent_allowed"]),
            tax_policy_id=record.get("tax_policy_id"),
            expires_at=record.get("expires_at"),
            affiliate_id=record.get("affiliate_id"),
            am_id=record.get("am_id"),
        )

    def create_purchase(
        self,
        *,
        canonical_tenant_id: str,
        product: SaaSProduct,
        request_reference: str,
        idempotency_key: str,
        quote: SaaSQuote,
        tax_policy_id: str,
        credential_profile_id: str,
    ) -> dict[str, Any]:
        """Atomically reserve Core payment_intents and the SaaS purchase row."""
        tenant_id = str(canonical_tenant_id or "").strip()
        reference = str(request_reference or "").strip()
        idem = str(idempotency_key or "").strip()
        policy_id = str(tax_policy_id or "").strip()
        profile_id = str(credential_profile_id or "").strip()
        if not all((tenant_id, reference, idem, policy_id, profile_id)):
            raise ValueError("BILLING_PURCHASE_CONTEXT_REQUIRED")
        if quote.product != product or quote.tax_status != "APPROVED":
            raise ValueError("BILLING_QUOTE_NOT_SETTLEMENT_READY")
        if not quote.payment_intent_allowed or quote.total_idr is None or quote.total_idr <= 0:
            raise ValueError("BILLING_TAX_POLICY_PENDING")

        fingerprint = self._fingerprint(
            product=product,
            quote=quote,
            request_reference=reference,
            tax_policy_id=policy_id,
        )
        line_items = self._serialize_quote_lines(quote)

        try:
            with managed_tenant_transaction(tenant_id, self._connection_factory) as conn:
                if conn is None or getattr(conn, "closed", False):
                    raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s));", (idem,))
                    cur.execute(
                        """
                        SELECT p.id, p.canonical_tenant_id, p.product, p.request_reference,
                               p.request_fingerprint, p.payment_intent_id, p.payment_status,
                               p.provider_invoice_id, p.expires_at, p.total_idr, p.currency,
                               pi.qr_string, pi.status
                        FROM public.saas_billing_purchases p
                        LEFT JOIN public.payment_intents pi ON pi.id = p.payment_intent_id
                        WHERE p.idempotency_key = %s
                        FOR UPDATE OF p;
                        """,
                        (idem,),
                    )
                    existing = self._row_dict(
                        cur.fetchone(),
                        (
                            "id",
                            "canonical_tenant_id",
                            "product",
                            "request_reference",
                            "request_fingerprint",
                            "payment_intent_id",
                            "payment_status",
                            "provider_invoice_id",
                            "expires_at",
                            "total_idr",
                            "currency",
                            "qr_string",
                            "intent_status",
                        ),
                    )
                    if existing:
                        if (
                            str(existing["canonical_tenant_id"]) != tenant_id
                            or existing["product"] != product.value
                            or existing["request_reference"] != reference
                            or existing["request_fingerprint"] != fingerprint
                        ):
                            raise SaaSBillingIdempotencyConflict("BILLING_IDEMPOTENCY_CONFLICT")
                        return {**existing, "reused": True}

                    cur.execute(
                        "SELECT id FROM public.tenants WHERE id = %s;",
                        (tenant_id,),
                    )
                    if not cur.fetchone():
                        raise SaaSBillingRepositoryError("BILLING_CANONICAL_TENANT_NOT_FOUND", 404)

                    # Enforce max_per_account (e.g. SHOP-ADDON-RESELLER-50-M30 max 1/account)
                    for line in quote.lines:
                        entry = get_catalog_entry(product, line.sku)
                        if entry.max_per_account is not None:
                            cur.execute(
                                """
                                SELECT COUNT(*)
                                FROM public.saas_billing_entitlement_events
                                WHERE canonical_tenant_id = %s
                                  AND product = %s
                                  AND sku = %s
                                  AND event_status = 'ACTIVATED'
                                  AND (valid_until IS NULL OR valid_until > NOW());
                                """,
                                (tenant_id, product.value, line.sku),
                            )
                            active_count = int((cur.fetchone() or [0])[0] or 0)
                            if active_count >= entry.max_per_account:
                                raise SaaSBillingRepositoryError("BILLING_SKU_MAX_PER_ACCOUNT_EXCEEDED", 409)

                    cur.execute(
                        """
                        INSERT INTO public.payment_intents (
                            tenant_id, order_id, amount, unique_code, total_amount,
                            status, idempotency_key, request_fingerprint, initiation_state
                        ) VALUES (%s, %s, %s, 0, %s, 'PENDING', %s, %s, 'INITIATING')
                        RETURNING id;
                        """,
                        (tenant_id, reference, quote.subtotal_idr, quote.total_idr, idem, fingerprint),
                    )
                    payment_row = cur.fetchone()
                    if not payment_row:
                        raise SaaSBillingRepositoryError("BILLING_PAYMENT_INTENT_CREATE_FAILED", 503)
                    payment_intent_id = str(payment_row[0])

                    cur.execute(
                        """
                        INSERT INTO public.saas_billing_purchases (
                            canonical_tenant_id, product, request_reference, quote_id,
                            catalog_version, request_fingerprint, idempotency_key,
                            line_items, subtotal_idr, tax_policy_id, tax_amount_idr,
                            total_idr, payment_status, payment_intent_id, provider,
                            provider_environment, credential_profile_id
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s,
                            %s, 'INITIATING', %s, 'XENDIT', 'sandbox', %s
                        )
                        RETURNING id, payment_status, created_at;
                        """,
                        (
                            tenant_id,
                            product.value,
                            reference,
                            quote.quote_id,
                            quote.catalog_version,
                            fingerprint,
                            idem,
                            json.dumps(line_items, separators=(",", ":")),
                            quote.subtotal_idr,
                            policy_id,
                            int(quote.tax_amount_idr or 0),
                            int(quote.total_idr),
                            payment_intent_id,
                            profile_id,
                        ),
                    )
                    purchase = cur.fetchone()
                    if not purchase:
                        raise SaaSBillingRepositoryError("BILLING_PURCHASE_CREATE_FAILED", 503)
                    purchase_id = str(purchase[0])
                    outbox_payload = {
                        "purchase_id": purchase_id,
                        "payment_intent_id": payment_intent_id,
                        "product": product.value,
                        "credential_profile_id": profile_id,
                        "provider_environment": "sandbox",
                        "payment_method": "DYNAMIC_QRIS",
                    }
                    cur.execute(
                        """
                        INSERT INTO public.payment_outbox_events (
                            event_id, aggregate_id, event_type, payload,
                            canonical_tenant_id, order_id, payment_intent_id,
                            provider, idempotency_key, status, delivery_status
                        ) VALUES (
                            %s, %s, 'SAAS_PAYMENT_INTENT_CREATE_REQUESTED', %s::jsonb,
                            %s, %s, %s, 'XENDIT', %s, 'PENDING', 'PENDING'
                        )
                        ON CONFLICT (idempotency_key) DO NOTHING;
                        """,
                        (
                            "saas-payment-intent:" + purchase_id,
                            purchase_id,
                            json.dumps(outbox_payload, separators=(",", ":")),
                            tenant_id,
                            reference,
                            payment_intent_id,
                            "saas-intent:" + idem,
                        ),
                    )
                    return {
                        "id": purchase_id,
                        "purchase_id": purchase_id,
                        "canonical_tenant_id": tenant_id,
                        "product": product.value,
                        "request_reference": reference,
                        "payment_intent_id": payment_intent_id,
                        "payment_status": purchase[1],
                        "total_idr": int(quote.total_idr),
                        "currency": quote.currency,
                        "created_at": purchase[2],
                        "reused": False,
                    }
        except SaaSBillingRepositoryError:
            raise
        except Exception as exc:
            raise SaaSBillingRepositoryError("BILLING_DATABASE_OPERATION_FAILED", 503) from exc

    def bind_dynamic_qris_result(
        self,
        *,
        purchase_id: str,
        payment_intent_id: str,
        credential_profile_id: str,
        provider_qr_id: str,
        qr_string: str,
        expires_at: str,
        canonical_tenant_id: str | None = None,
    ) -> None:
        """Persist Dynamic QRIS payload and expiry onto payment_intents and saas_billing_purchases."""
        clean_tenant_id = str(canonical_tenant_id or "").strip()
        tx_ctx = (
            managed_tenant_transaction(clean_tenant_id, self._connection_factory)
            if clean_tenant_id
            else self._elevated_transaction("saas_billing_bind_qris")
        )
        try:
            with tx_ctx as conn:
                if conn is None or getattr(conn, "closed", False):
                    raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
                with conn.cursor() as cur:
                    has_qr_col = self._column_exists(cur, "saas_billing_purchases", "qr_string")
                    if has_qr_col:
                        cur.execute(
                            """
                            UPDATE public.saas_billing_purchases
                            SET provider_invoice_id = %s,
                                qr_string = %s,
                                expires_at = %s,
                                payment_status = 'ACTIVE',
                                updated_at = NOW()
                            WHERE id = %s
                              AND provider_environment = 'sandbox'
                              AND credential_profile_id = %s
                              AND (provider_invoice_id IS NULL OR provider_invoice_id = %s);
                            """,
                            (provider_qr_id, qr_string, expires_at, purchase_id, credential_profile_id, provider_qr_id),
                        )
                    else:
                        cur.execute(
                            """
                            UPDATE public.saas_billing_purchases
                            SET provider_invoice_id = %s,
                                expires_at = %s,
                                payment_status = 'ACTIVE',
                                updated_at = NOW()
                            WHERE id = %s
                              AND provider_environment = 'sandbox'
                              AND credential_profile_id = %s
                              AND (provider_invoice_id IS NULL OR provider_invoice_id = %s);
                            """,
                            (provider_qr_id, expires_at, purchase_id, credential_profile_id, provider_qr_id),
                        )
                    if cur.rowcount != 1:
                        raise SaaSBillingRepositoryError("BILLING_PURCHASE_PROVIDER_BINDING_CONFLICT", 409)
                    cur.execute(
                        """
                        UPDATE public.payment_intents
                        SET qr_string = %s,
                            expires_at = %s,
                            status = 'PENDING',
                            initiation_state = 'ACTIVE',
                            updated_at = NOW()
                        WHERE id = %s;
                        """,
                        (qr_string, expires_at, payment_intent_id),
                    )
        except SaaSBillingRepositoryError:
            raise
        except Exception as exc:
            raise SaaSBillingRepositoryError("BILLING_DATABASE_OPERATION_FAILED", 503) from exc

    def get_payment_intent(
        self,
        *,
        payment_intent_id: str,
        canonical_tenant_id: str | None = None,
    ) -> dict[str, Any]:
        clean_id = str(payment_intent_id or "").strip()
        if not clean_id:
            raise ValueError("BILLING_PAYMENT_INTENT_ID_REQUIRED")
        clean_tenant_id = str(canonical_tenant_id or "").strip()
        tx_ctx = (
            managed_tenant_transaction(clean_tenant_id, self._connection_factory)
            if clean_tenant_id
            else self._elevated_transaction("saas_billing_payment_intent_lookup")
        )
        try:
            with tx_ctx as conn:
                if conn is None or getattr(conn, "closed", False):
                    raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT p.id, p.canonical_tenant_id, p.product, p.payment_intent_id,
                               p.payment_status, p.total_idr, p.currency, p.expires_at,
                               pi.qr_string, pi.status
                        FROM public.saas_billing_purchases p
                        JOIN public.payment_intents pi ON pi.id = p.payment_intent_id
                        WHERE p.payment_intent_id::text = %s;
                        """,
                        (clean_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        raise SaaSBillingRepositoryError("BILLING_PAYMENT_INTENT_NOT_FOUND", 404)
                    purchase_id = str(row[0])
                    row_tenant_id = str(row[1])
                    if canonical_tenant_id and row_tenant_id != str(canonical_tenant_id).strip():
                        raise SaaSBillingRepositoryError("BILLING_PAYMENT_INTENT_FORBIDDEN", 403)
                    purchase_status = str(row[4]).upper()
                    intent_status = str(row[9] or "PENDING").upper()
                    contract_status = (
                        "PAID"
                        if purchase_status == "PAID" or intent_status == "SETTLED"
                        else ("PENDING" if purchase_status in {"INITIATING", "ACTIVE"} else purchase_status)
                    )
                    exp = row[7]
                    expires_iso = exp.isoformat() if hasattr(exp, "isoformat") else (str(exp) if exp else None)
                    return {
                        "purchase_id": purchase_id,
                        "payment_intent_id": str(row[3]),
                        "canonical_tenant_id": row_tenant_id,
                        "product": str(row[2]),
                        "status": contract_status,
                        "amount_idr": int(row[5]),
                        "currency": str(row[6]),
                        "qr_string": row[8],
                        "expires_at": expires_iso,
                        "reused": False,
                    }
        except SaaSBillingRepositoryError:
            raise
        except Exception as exc:
            raise SaaSBillingRepositoryError("BILLING_DATABASE_OPERATION_FAILED", 503) from exc

    def get_effective_tenant_entitlements(
        self,
        *,
        canonical_tenant_id: str,
        product: SaaSProduct,
    ) -> dict[str, Any]:
        """Read authoritative ACTIVATED Core grants and shop_subscriptions cycle state.

        Never queries or writes Studio's public.tenant_entitlements table and never uses
        static tier mapping as primary authority. Legacy shop_subscriptions rows are read-only.
        """
        tenant_id = str(canonical_tenant_id or "").strip()
        if not tenant_id:
            raise ValueError("BILLING_CANONICAL_TENANT_REQUIRED")
        try:
            with managed_tenant_transaction(tenant_id, self._connection_factory) as conn:
                if conn is None or getattr(conn, "closed", False):
                    raise SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE", 503)
                result: dict[str, Any] = {
                    "canonical_tenant_id": tenant_id,
                    "product": product.value,
                    "legacy_plan_id": None,
                    "legacy_plan_status": None,
                    "legacy_period_end": None,
                    "legacy_feature_keys": [],
                    "active_entitlement_keys": [],
                    "activated_entitlements": [],
                }
                with conn.cursor() as cur:
                    cur.execute("SELECT slug FROM public.tenants WHERE id = %s;", (tenant_id,))
                    tenant_row = cur.fetchone()
                    if not tenant_row:
                        raise SaaSBillingRepositoryError("BILLING_CANONICAL_TENANT_NOT_FOUND", 404)
                    tenant_slug = str(tenant_row[0]).strip().lower()

                    if product == SaaSProduct.SHOP and self._table_exists(cur, "public.shop_subscriptions"):
                        cur.execute(
                            """
                            SELECT plan_tier, status, current_period_end
                            FROM public.shop_subscriptions
                            WHERE lower(tenant_slug) = %s
                              AND status::text = 'ACTIVE'
                              AND (current_period_end IS NULL OR current_period_end > NOW())
                            ORDER BY created_at DESC
                            LIMIT 1;
                            """,
                            (tenant_slug,),
                        )
                        sub = cur.fetchone()
                        if sub:
                            raw_tier = str(sub[0] or "").strip().lower().replace("-", "_").replace(" ", "_")
                            if raw_tier in {"team_scale", "team", "enterprise", "scale", "shop_tier_team_scale_m30", "shop_tier_team_scale_a12"}:
                                result["legacy_plan_id"] = "ENTERPRISE"
                            elif raw_tier in {"ads_performance", "pro_scale", "proscale", "shop_tier_ads_performance_m30", "shop_tier_ads_performance_a12"}:
                                result["legacy_plan_id"] = "PRO_SCALE"
                            elif raw_tier in {"starter", "solo", "growth", "shop_tier_starter_m30", "shop_tier_starter_a12"}:
                                result["legacy_plan_id"] = "STARTER"
                            else:
                                result["legacy_plan_id"] = raw_tier.upper() or None
                            result["legacy_plan_status"] = str(sub[1])
                            result["legacy_period_end"] = sub[2]

                            if result["legacy_plan_id"] == "ENTERPRISE":
                                result["active_entitlement_keys"].extend(
                                    ["ENTERPRISE", "SHOP_DYNAMIC_QRIS", "SHOP_SMARTCHATBOX_MULTI_CS"]
                                )

                    cur.execute(
                        """
                        SELECT sku, entitlement_key, valid_from, valid_until
                        FROM public.saas_billing_entitlement_events
                        WHERE canonical_tenant_id = %s
                          AND product = %s
                          AND event_status = 'ACTIVATED'
                          AND (valid_from IS NULL OR valid_from <= NOW())
                          AND (valid_until IS NULL OR valid_until > NOW())
                        ORDER BY entitlement_key;
                        """,
                        (tenant_id, product.value),
                    )
                    for row in cur.fetchall():
                        sku_val = str(row[0])
                        key_val = str(row[1])
                        result["active_entitlement_keys"].append(key_val)
                        result["activated_entitlements"].append(
                            {
                                "sku": sku_val,
                                "entitlement_key": key_val,
                                "valid_from": row[2].isoformat() if hasattr(row[2], "isoformat") else row[2],
                                "valid_until": row[3].isoformat() if hasattr(row[3], "isoformat") else row[3],
                            }
                        )
                result["active_entitlement_keys"] = sorted(set(result["active_entitlement_keys"]))
                return result
        except Exception as exc:
            if isinstance(exc, SaaSBillingRepositoryError):
                raise
            raise SaaSBillingRepositoryError("BILLING_ENTITLEMENT_LOOKUP_FAILED", 503) from exc

    def has_effective_entitlement(
        self,
        *,
        canonical_tenant_id: str,
        product: SaaSProduct,
        entitlement_key: str,
    ) -> bool:
        state = self.get_effective_tenant_entitlements(
            canonical_tenant_id=canonical_tenant_id,
            product=product,
        )
        return str(entitlement_key).strip() in state["active_entitlement_keys"]
