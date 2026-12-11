import pathlib
import json
import uuid
import httpx
import pytest

from app.services.whatsapp import transaction_dispatcher as dispatcher

TENANT_ID = "11111111-1111-4111-8111-111111111111"
PRODUCT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _single_invoice(provider="SELLER_NATIVE_QRIS"):
    return {
        "external_id": "INV-TOKO-A-ABC123",
        "amount": 900,
        "base_amount": 1000,
        "unique_code": 100,
        "provider": provider,
        "status": "PENDING",
        "product_id": PRODUCT_ID,
    }


def test_order_uuid_is_deterministic_uuid5_from_tenant_and_invoice_reference():
    first = dispatcher.derive_canonical_order_uuid(TENANT_ID, "INV-TOKO-A-ABC123")
    second = dispatcher.derive_canonical_order_uuid(TENANT_ID, "INV-TOKO-A-ABC123")
    other_tenant = dispatcher.derive_canonical_order_uuid("22222222-2222-4222-8222-222222222222", "INV-TOKO-A-ABC123")
    assert first == second
    assert first != other_tenant
    assert uuid.UUID(first).version == 5


def test_canonical_native_qris_payload_has_payment_adjustment_inputs_and_no_gross_amount():
    payload = dispatcher.build_canonical_inbox_order_payload(
        tenant_slug="toko-a",
        tenant_uuid=TENANT_ID,
        invoice=_single_invoice(),
        buyer_name="Pembeli Uji",
        buyer_phone="628123456789",
        gateway_channel="unofficial_evolution",
    )
    assert payload["schema_version"] == "1"
    assert payload["tenant_id"] == TENANT_ID
    assert uuid.UUID(payload["order_id"]).version == 5
    assert payload["product_id"] == PRODUCT_ID
    assert payload["payment"] == {
        "provider": "native_qris",
        "channel": "unofficial_evolution",
        "currency": "IDR",
        "invoice_amount": 900,
        "unique_code": 100,
        "invoice_reference": "INV-TOKO-A-ABC123",
        "status": "PENDING",
    }
    assert "gross_amount" not in payload
    assert "base_amount" not in payload


def test_canonical_cart_payload_uses_items_and_exactly_one_product_shape():
    invoice = _single_invoice()
    invoice.pop("product_id")
    invoice["items"] = [{"product_id": PRODUCT_ID, "quantity": 2}]
    payload = dispatcher.build_canonical_inbox_order_payload(
        "toko-a", TENANT_ID, invoice, "Pembeli Uji", "628123456789", "official_meta_waba"
    )
    assert "product_id" not in payload
    assert payload["items"] == [{"product_id": PRODUCT_ID, "quantity": 2}]


def test_dana_bisnis_is_fail_closed():
    with pytest.raises(ValueError, match="DANA_BISNIS"):
        dispatcher.build_canonical_inbox_order_payload(
            "toko-a", TENANT_ID, _single_invoice("DANA_BISNIS"), "Pembeli Uji", "628123456789", "unofficial_evolution"
        )


@pytest.mark.asyncio
async def test_retry_uses_same_raw_bytes_and_idempotency_but_new_request_id(monkeypatch):
    payload = dispatcher.build_canonical_inbox_order_payload(
        "toko-a", TENANT_ID, _single_invoice(), "Pembeli Uji", "628123456789", "unofficial_evolution"
    )
    calls = []
    signed_calls = []

    def fake_signer(authenticated_tenant_id, body, request_id):
        signed_calls.append((authenticated_tenant_id, body, request_id))
        return {
            "X-Boontrack-Signature": f"sig-{request_id}",
            "X-Boontrack-Timestamp": "1760000000",
            "X-Boontrack-Tenant-Id": authenticated_tenant_id,
            "X-Boontrack-Request-Id": request_id,
            "Content-Type": "application/json",
        }

    import app.core.security.inter_service_auth as auth_module
    monkeypatch.setattr(auth_module, "create_inter_service_signed_headers", fake_signer)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers, content):
            calls.append((url, dict(headers), content))
            if len(calls) == 1:
                raise httpx.ConnectError("simulated timeout", request=httpx.Request("POST", url))
            return httpx.Response(
                201,
                json={"success": True, "status": "PENDING", "tenant_id": TENANT_ID, "order_id": payload["order_id"]},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(dispatcher.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setenv("BOONTRACK_INBOX_INTERNAL_URL", "https://inbox.test")

    result = await dispatcher.forward_canonical_order_to_inbox(
        "toko-a", TENANT_ID, payload, "INV-TOKO-A-ABC123"
    )

    assert result["order_id"] == payload["order_id"]
    assert len(calls) == 2
    assert calls[0][2] == calls[1][2]
    assert isinstance(calls[0][2], bytes)
    assert calls[0][1]["Idempotency-Key"] == calls[1][1]["Idempotency-Key"]
    assert calls[0][1]["X-Boontrack-Request-Id"] != calls[1][1]["X-Boontrack-Request-Id"]
    assert signed_calls[0][1] == signed_calls[1][1] == calls[0][2]
    assert json.loads(calls[0][2].decode("utf-8")) == payload


@pytest.mark.asyncio
async def test_non_2xx_response_is_a_dispatch_failure(monkeypatch):
    payload = dispatcher.build_canonical_inbox_order_payload(
        "toko-a", TENANT_ID, _single_invoice(), "Pembeli Uji", "628123456789", "unofficial_evolution"
    )
    import app.core.security.inter_service_auth as auth_module
    monkeypatch.setattr(auth_module, "create_inter_service_signed_headers", lambda **kwargs: {
        "X-Boontrack-Request-Id": kwargs["request_id"],
        "Content-Type": "application/json",
    })

    class FakeAsyncClient:
        calls = 0
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, headers, content):
            self.calls += 1
            return httpx.Response(400, text="bad payload", request=httpx.Request("POST", url))

    monkeypatch.setattr(dispatcher.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setenv("BOONTRACK_INBOX_INTERNAL_URL", "https://inbox.test")
    with pytest.raises(RuntimeError, match="INBOX_DISPATCH_HTTP_400"):
        await dispatcher.forward_canonical_order_to_inbox("toko-a", TENANT_ID, payload, "INV-TOKO-A-ABC123")


@pytest.mark.asyncio
async def test_500_after_retry_is_a_dispatch_failure(monkeypatch):
    payload = dispatcher.build_canonical_inbox_order_payload(
        "toko-a", TENANT_ID, _single_invoice(), "Pembeli Uji", "628123456789", "unofficial_evolution"
    )
    import app.core.security.inter_service_auth as auth_module
    monkeypatch.setattr(auth_module, "create_inter_service_signed_headers", lambda **kwargs: {
        "X-Boontrack-Request-Id": kwargs["request_id"],
        "Content-Type": "application/json",
    })

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, headers, content):
            return httpx.Response(503, text="unavailable", request=httpx.Request("POST", url))

    monkeypatch.setattr(dispatcher.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setenv("BOONTRACK_INBOX_INTERNAL_URL", "https://inbox.test")
    with pytest.raises(RuntimeError, match="INBOX_DISPATCH_HTTP_503"):
        await dispatcher.forward_canonical_order_to_inbox("toko-a", TENANT_ID, payload, "INV-TOKO-A-ABC123")
@pytest.mark.asyncio
async def test_outbox_persists_and_recovers_after_worker_restart_on_timeout_and_500(monkeypatch, tmp_path):
    """B01-R1: Timeout / HTTP 500 persists in SQLite WAL outbox and succeeds after worker restart."""
    import json
    import httpx

    db_file = str(tmp_path / "order_outbox.sqlite3")
    attempts = []

    import app.core.security.inter_service_auth as auth_module
    import app.services.whatsapp.evolution_security as evo_sec

    monkeypatch.setattr(
        evo_sec,
        "resolve_canonical_tenant_record",
        lambda slug: {"id": TENANT_ID, "slug": "toko-a"},
    )
    monkeypatch.setattr(
        auth_module,
        "create_inter_service_signed_headers",
        lambda **kwargs: {
            "X-Boontrack-Request-Id": kwargs["request_id"],
            "Content-Type": "application/json",
        },
    )

    class FlakyInboxClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers, content):
            attempts.append((dict(headers), content))
            idx = len(attempts)
            if idx <= 2:
                raise httpx.ReadTimeout("simulated timeout", request=httpx.Request("POST", url))
            if idx <= 4:
                return httpx.Response(500, text="internal error", request=httpx.Request("POST", url))
            body = json.loads(content.decode("utf-8"))
            return httpx.Response(
                201,
                json={
                    "success": True,
                    "tenant_id": TENANT_ID,
                    "order_id": body["order_id"],
                    "status": "PENDING",
                    "idempotent": False,
                },
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(dispatcher.httpx, "AsyncClient", FlakyInboxClient)
    monkeypatch.setenv("BOONTRACK_INBOX_INTERNAL_URL", "https://inbox.test")

    # 1. Initial call fails with timeout -> NOT acknowledged, durably queued in SQLite
    first = await dispatcher.dispatch_order_durable(
        tenant_slug="toko-a",
        invoice=_single_invoice(),
        buyer_name="Pembeli Uji",
        buyer_phone="628123456789",
        gateway_channel="unofficial_evolution",
        db_path=db_file,
        retry_backoff_seconds=0.0,
    )
    assert first["acknowledged"] is False
    assert first["queued"] is True

    # 2. Simulate worker restart hitting HTTP 500 -> stays PENDING
    cycle1 = await dispatcher.process_order_outbox_once(db_path=db_file, retry_backoff_seconds=0.0)
    assert cycle1["claimed"] == 1
    assert cycle1["delivered"] == 0
    assert cycle1["retried"] == 1

    # 3. Second worker restart cycle succeeds -> DELIVERED
    cycle2 = await dispatcher.process_order_outbox_once(db_path=db_file, retry_backoff_seconds=0.0)
    assert cycle2["claimed"] == 1
    assert cycle2["delivered"] == 1

    # 4. Duplicate delivery returns acknowledged=True from outbox without extra HTTP call
    count_before_dup = len(attempts)
    dup = await dispatcher.dispatch_order_durable(
        tenant_slug="toko-a",
        invoice=_single_invoice(),
        buyer_name="Pembeli Uji",
        buyer_phone="628123456789",
        gateway_channel="unofficial_evolution",
        db_path=db_file,
    )
    assert dup["acknowledged"] is True
    assert len(attempts) == count_before_dup
    assert len({a[1] for a in attempts}) == 1
    assert len({a[0]["Idempotency-Key"] for a in attempts}) == 1
    assert len({a[0]["X-Boontrack-Request-Id"] for a in attempts}) == len(attempts)


@pytest.mark.asyncio
async def test_dana_bisnis_rejected_before_qr_generation(monkeypatch):
    """B01-R1: Unsupported provider DANA_BISNIS must fail closed BEFORE generating QR."""
    from app.services.whatsapp import commerce

    monkeypatch.setattr(
        commerce,
        "get_tenant_products_from_db",
        lambda slug: ("Toko A", [{"id": PRODUCT_ID, "slug": "produk-a", "title": "Produk A", "price": 50000}]),
    )
    with pytest.raises(ValueError, match="DANA_BISNIS"):
        await commerce.generate_fast_track_checkout_response(
            tenant_slug="toko-a",
            from_phone="628123456789",
            contact_name="Budi",
            product_key="produk-a",
            gateway="dana_bisnis",
        )


@pytest.mark.asyncio
async def test_cpm_24jam_does_not_fabricate_synthetic_product(monkeypatch):
    """B01-R1: Missing cpm-24jam in tenant catalog must NOT fabricate a synthetic product dict."""
    from app.services.whatsapp import commerce

    monkeypatch.setattr(commerce, "get_tenant_products_from_db", lambda slug: ("Toko Kosong", []))
    caption, invoice, qr_bytes = await commerce.generate_fast_track_checkout_response(
        tenant_slug="toko-kosong",
        from_phone="628123456789",
        contact_name="Budi",
        product_key="cpm-24jam",
    )
    assert invoice == {}
    assert qr_bytes == b""
    assert "katalog produk" in caption.lower()
@pytest.mark.asyncio
async def test_b01_r1_malformed_2xx_ack_rejected_and_not_marked_delivered(monkeypatch, tmp_path):
    # B01-R1: 2xx response with success=false or status!=PENDING MUST NOT be marked DELIVERED or allow QR.
    db_file = str(tmp_path / "malformed_ack_outbox.sqlite3")

    import app.core.security.inter_service_auth as auth_module
    import app.services.whatsapp.evolution_security as evo_sec

    monkeypatch.setattr(
        evo_sec,
        "resolve_canonical_tenant_record",
        lambda slug: {"id": TENANT_ID, "slug": "toko-a"},
    )
    monkeypatch.setattr(
        auth_module,
        "create_inter_service_signed_headers",
        lambda **kwargs: {
            "X-Boontrack-Request-Id": kwargs["request_id"],
            "Content-Type": "application/json",
        },
    )
    monkeypatch.setenv("BOONTRACK_INBOX_INTERNAL_URL", "https://inbox.test")

    responses_to_return = [
        lambda body: {"success": False, "status": "PENDING", "tenant_id": TENANT_ID, "order_id": body["order_id"]},
        lambda body: {"success": True, "status": "FAILED", "tenant_id": TENANT_ID, "order_id": body["order_id"]},
    ]
    call_idx = {"n": 0}

    class Malformed2xxClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers, content):
            body = json.loads(content.decode("utf-8"))
            idx = min(call_idx["n"], len(responses_to_return) - 1)
            call_idx["n"] += 1
            return httpx.Response(200, json=responses_to_return[idx](body), request=httpx.Request("POST", url))

    monkeypatch.setattr(dispatcher.httpx, "AsyncClient", Malformed2xxClient)

    res1 = await dispatcher.dispatch_order_durable(
        tenant_slug="toko-a",
        invoice=_single_invoice(),
        buyer_name="Pembeli Uji",
        buyer_phone="628123456789",
        gateway_channel="unofficial_evolution",
        db_path=db_file,
        retry_backoff_seconds=0.0,
    )
    assert res1["acknowledged"] is False
    assert "INBOX_DISPATCH_INVALID_ACK_CONTRACT" in str(res1.get("error") or "")

    outbox = dispatcher.OrderDispatchOutbox(db_path=db_file)
    entry = outbox.get(res1["idempotency_key"])
    assert entry is not None
    assert entry["status"] == "PENDING"

    cycle = await dispatcher.process_order_outbox_once(db_path=db_file, retry_backoff_seconds=0.0)
    assert cycle["delivered"] == 0
    assert cycle["retried"] == 1
    entry_after = outbox.get(res1["idempotency_key"])
    assert entry_after["status"] == "PENDING"


@pytest.mark.asyncio
async def test_b01_r1_durability_config_fails_closed_on_ephemeral_and_survives_persistent_restart(monkeypatch, tmp_path):
    # B01-R1: Non-test persistent validation rejects unset, :memory:, and /tmp paths, and survives restart on persistent path.
    monkeypatch.delenv("BOONTRACK_ORDER_OUTBOX_DB", raising=False)
    with pytest.raises(RuntimeError, match="ORDER_OUTBOX_PERSISTENT_STORAGE_REQUIRED"):
        dispatcher.validate_order_outbox_durability_config(require_persistent=True)

    with pytest.raises(RuntimeError, match="ORDER_OUTBOX_PERSISTENT_STORAGE_REQUIRED"):
        dispatcher.validate_order_outbox_durability_config("/tmp/ephemeral_outbox.sqlite3", require_persistent=True)

    with pytest.raises(RuntimeError, match="ORDER_OUTBOX_PERSISTENT_STORAGE_REQUIRED"):
        dispatcher.validate_order_outbox_durability_config(":memory:", require_persistent=True)

    persistent_dir = pathlib.Path.cwd() / ".pytest_persistent_outbox_test"
    persistent_db = persistent_dir / f"outbox_{uuid.uuid4().hex[:8]}.sqlite3"
    try:
        validated = dispatcher.validate_order_outbox_durability_config(str(persistent_db), require_persistent=True)
        assert validated == str(persistent_db)

        ob1 = dispatcher.OrderDispatchOutbox(db_path=validated)
        payload = dispatcher.build_canonical_inbox_order_payload(
            "toko-a", TENANT_ID, _single_invoice(), "Pembeli Uji", "628123456789", "unofficial_evolution"
        )
        enq = ob1.enqueue(
            tenant_slug="toko-a",
            tenant_uuid=TENANT_ID,
            payload=payload,
            invoice_reference="INV-TOKO-A-ABC123",
        )
        del ob1

        ob2 = dispatcher.OrderDispatchOutbox(db_path=validated)
        reloaded = ob2.get(enq["idempotency_key"])
        assert reloaded is not None
        assert reloaded["status"] == "PENDING"
        assert reloaded["order_id"] == payload["order_id"]
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = pathlib.Path(str(persistent_db) + suffix)
            if p.exists():
                p.unlink()
        if persistent_dir.exists():
            try:
                persistent_dir.rmdir()
            except OSError:
                pass
