import os
import hmac
import hashlib
from typing import Optional, Dict, Any
from aiohttp import web
from fastapi import APIRouter, Depends, HTTPException, Header, status, Request
from pydantic import BaseModel, EmailStr
from sqlalchemy import text
from sqlalchemy.orm import Session

router = APIRouter(prefix="/api/v1", tags=["Entitlement Policy Engine"])

# =====================================================================
# 1. SQL Schema Migration Definition (PostgreSQL / Supabase)
# =====================================================================
ENTITLEMENT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS plans (
    id VARCHAR(50) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    price NUMERIC(12, 2) NOT NULL,
    max_seats INT NOT NULL DEFAULT 1,
    ai_closing_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_slug VARCHAR(100) UNIQUE NOT NULL,
    plan_id VARCHAR(50) REFERENCES plans(id),
    status VARCHAR(50) NOT NULL DEFAULT 'PENDING_PAYMENT',
    current_period_start TIMESTAMP WITH TIME ZONE,
    current_period_end TIMESTAMP WITH TIME ZONE,
    xendit_invoice_id VARCHAR(255),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS tenant_entitlements (
    tenant_slug VARCHAR(100) PRIMARY KEY,
    plan_id VARCHAR(50) REFERENCES plans(id),
    max_seats INT NOT NULL DEFAULT 1,
    ai_closing_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS tenant_members (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_slug VARCHAR(100) NOT NULL,
    user_email VARCHAR(255) NOT NULL,
    role VARCHAR(50) NOT NULL DEFAULT 'AGENT', 
    status VARCHAR(50) NOT NULL DEFAULT 'INVITED',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    CONSTRAINT unique_tenant_member UNIQUE (tenant_slug, user_email)
);

CREATE TABLE IF NOT EXISTS webhook_idempotency (
    event_id VARCHAR(255) PRIMARY KEY,
    processed_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
"""

# =====================================================================
# 2. Pydantic Request Models
# =====================================================================
class InviteStaffRequest(BaseModel):
    email: EmailStr
    role: Optional[str] = "AGENT"

class AICloseRequest(BaseModel):
    customer_phone: str
    message: str

# =====================================================================
# 3. Centralized Entitlement Service Layer
# =====================================================================
_PRO_OR_HIGHER_PLANS = frozenset({"pro_scale", "ads_performance", "enterprise", "team_scale", "scale"})


def _normalize_plan_id(raw_plan: Optional[str]) -> str:
    clean = str(raw_plan or "starter").strip().lower().replace("-", "_").replace(" ", "_")
    if clean in ("pro_scale", "ads_performance", "growth_tracking", "proscale"):
        return "pro_scale"
    if clean in ("enterprise", "team_scale", "scale"):
        return "enterprise"
    if clean in ("checkout_lite", "checkoutlite", "lite"):
        return "checkout_lite"
    if clean in ("free", "free_forever"):
        return "free"
    return "starter"


def get_tenant_entitlement(db: Optional[Session], tenant_slug: str) -> Dict[str, Any]:
    clean_slug = str(tenant_slug or "").strip().lower()
    if db is not None and clean_slug:
        query = text("""
            SELECT tenant_slug, plan_id, max_seats, ai_closing_enabled
            FROM tenant_entitlements
            WHERE tenant_slug = :slug
        """)
        result = db.execute(query, {"slug": clean_slug}).mappings().first()
        if result:
            row_dict = dict(result)
            norm_plan = _normalize_plan_id(row_dict.get("plan_id"))
            row_dict["plan_id"] = norm_plan
            row_dict["omnichannel_enabled"] = norm_plan in _PRO_OR_HIGHER_PLANS
            return row_dict

    return {
        "tenant_slug": clean_slug,
        "plan_id": "starter",
        "max_seats": 1,
        "ai_closing_enabled": False,
        "omnichannel_enabled": False,
    }


def can_use(db: Optional[Session], tenant_slug: str, feature_key: str) -> bool:
    entitlement = get_tenant_entitlement(db, tenant_slug)
    if feature_key == "AI_CLOSING":
        return bool(entitlement.get("ai_closing_enabled", False))
    if feature_key in ("OMNICHANNEL", "CHATWOOT"):
        return bool(entitlement.get("omnichannel_enabled", False))
    return False


def get_limit(db: Optional[Session], tenant_slug: str, limit_key: str) -> int:
    entitlement = get_tenant_entitlement(db, tenant_slug)
    if limit_key == "SEATS":
        return int(entitlement.get("max_seats", 1))
    return 0


def count_occupied_seats(db: Optional[Session], tenant_slug: str) -> int:
    if db is None:
        return 1
    query = text("""
        SELECT COUNT(*) FROM tenant_members
        WHERE tenant_slug = :slug
          AND status IN ('ACTIVE', 'INVITED')
    """)
    return db.execute(query, {"slug": tenant_slug}).scalar() or 0


def _resolve_entitlement_response(tenant_slug: str) -> Dict[str, Any]:
    clean_slug = str(tenant_slug or "").strip().lower()
    plan_id = "starter"
    max_seats = 1
    occupied_seats = 1
    ai_closing_enabled = False
    omnichannel_enabled = False

    if _SessionFactory and clean_slug:
        db = _SessionFactory()
        try:
            ent = get_tenant_entitlement(db, clean_slug)
            plan_id = _normalize_plan_id(ent.get("plan_id"))
            max_seats = int(ent.get("max_seats", 1))
            ai_closing_enabled = bool(ent.get("ai_closing_enabled", False))
            omnichannel_enabled = bool(ent.get("omnichannel_enabled", False))
            occupied_seats = count_occupied_seats(db, clean_slug)
        except Exception:
            pass
        finally:
            db.close()
    elif clean_slug:
        try:
            from app.services.whatsapp_service import get_supabase
            supabase = get_supabase()
            if supabase:
                t_res = (
                    supabase.table("tenants")
                    .select("tier, status, metadata")
                    .eq("slug", clean_slug)
                    .limit(1)
                    .execute()
                )
                if t_res and t_res.data:
                    t_row = t_res.data[0]
                    meta = t_row.get("metadata") or {}
                    raw_tier = t_row.get("tier") or meta.get("plan_tier") or "starter"
                    plan_id = _normalize_plan_id(raw_tier)
                    if plan_id == "enterprise":
                        max_seats = 10
                        ai_closing_enabled = True
                        omnichannel_enabled = True
                    elif plan_id == "pro_scale":
                        max_seats = 5
                        ai_closing_enabled = True
                        omnichannel_enabled = True
        except Exception:
            pass

    if plan_id == "enterprise":
        plan_tier = "Enterprise"
        plan_name = "Team Scale (Enterprise)"
    elif plan_id == "pro_scale":
        plan_tier = "Pro Scale"
        plan_name = "Pro Scale (Multi-Agent & Omnichannel)"
    elif plan_id == "checkout_lite":
        plan_tier = "Checkout Lite"
        plan_name = "Checkout Lite"
    elif plan_id == "free":
        plan_tier = "Free"
        plan_name = "Free"
    else:
        plan_tier = "Starter"
        plan_name = "Starter (Solo)"

    is_multi_seat = plan_id in ("pro_scale", "enterprise") or max_seats > 1
    return {
        "success": True,
        "tenant_id": clean_slug,
        "plan_id": plan_id,
        "plan_tier": plan_tier,
        "plan_name": plan_name,
        "max_seats": max_seats,
        "occupied_seats": occupied_seats,
        "ai_closing_enabled": ai_closing_enabled,
        "custom_domain_enabled": True,
        "can_add_staff": is_multi_seat,
        "omnichannel_enabled": omnichannel_enabled,
        "chatwoot_active": omnichannel_enabled,
    }


# =====================================================================
# 4. FastAPI Endpoints
# =====================================================================
@router.get("/tenant/entitlements")
@router.get("/tenants/{tenant_slug}/entitlements")
def get_entitlements_endpoint(tenant_slug: str = ""):
    return _resolve_entitlement_response(tenant_slug)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

_db_url = os.getenv("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://").replace("postgres://", "postgresql://")
if _db_url:
    from app.core.security.test_isolation_guard import assert_disposable_postgres_target
    assert_disposable_postgres_target(dsn=_db_url, allow_if_unconfigured=False)
_sync_engine = create_engine(_db_url, pool_pre_ping=True) if _db_url else None
_SessionFactory = sessionmaker(bind=_sync_engine) if _sync_engine else None

def get_db():
    if not _SessionFactory:
        return None
    db = _SessionFactory()
    try:
        yield db
    finally:
        db.close()

@router.post("/tenants/{tenant_slug}/members/invite", status_code=status.HTTP_201_CREATED)
def invite_staff_member(
    tenant_slug: str,
    payload: InviteStaffRequest,
    db: Optional[Session] = Depends(get_db)
):
    try:
        db.begin_nested() if db.in_transaction() else db.begin()
        max_allowed_seats = get_limit(db, tenant_slug, "SEATS")

        lock_query = text("""
            SELECT id, status FROM tenant_members 
            WHERE tenant_slug = :slug 
            FOR UPDATE
        """)
        db.execute(lock_query, {"slug": tenant_slug})

        current_occupied = count_occupied_seats(db, tenant_slug)

        if current_occupied >= max_allowed_seats:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "success": False,
                    "code": "SEAT_LIMIT_REACHED",
                    "message": f"Kapasitas user penuh ({max_allowed_seats} seats). Upgrade plan untuk menambah kuota staff."
                }
            )

        existing_check = text("""
            SELECT id, status FROM tenant_members 
            WHERE tenant_slug = :slug AND user_email = :email
        """)
        existing = db.execute(existing_check, {"slug": tenant_slug, "email": payload.email}).mappings().first()

        if existing:
            if existing["status"] in ["ACTIVE", "INVITED"]:
                db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Staff dengan email ini sudah terdaftar atau memiliki undangan aktif."
                )
            else:
                update_query = text("""
                    UPDATE tenant_members 
                    SET status = 'INVITED', role = :role, created_at = NOW()
                    WHERE tenant_slug = :slug AND user_email = :email
                    RETURNING id, tenant_slug, user_email, role, status
                """)
                res = db.execute(update_query, {"slug": tenant_slug, "email": payload.email, "role": payload.role}).mappings().first()
                db.commit()
                return {"success": True, "data": dict(res)}

        insert_query = text("""
            INSERT INTO tenant_members (tenant_slug, user_email, role, status)
            VALUES (:slug, :email, :role, 'INVITED')
            RETURNING id, tenant_slug, user_email, role, status
        """)
        new_member = db.execute(insert_query, {
            "slug": tenant_slug, 
            "email": payload.email, 
            "role": payload.role
        }).mappings().first()

        db.commit()
        return {"success": True, "data": dict(new_member)}

    except HTTPException as he:
        raise he
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal error processing staff invite: {str(e)}"
        )

# =====================================================================
# 5. aiohttp Handlers & Registration (Runner Aktif Server Railway)
# =====================================================================
async def aiohttp_get_entitlements(request: web.Request):
    tenant_slug = request.query.get("tenant", request.query.get("tenant_slug", ""))
    return web.json_response(_resolve_entitlement_response(tenant_slug))

def register_entitlement_routes(app: web.Application):
    app.router.add_get("/tenant/entitlements", aiohttp_get_entitlements)
    app.router.add_get("/api/v1/tenant/entitlements", aiohttp_get_entitlements)
    app.router.add_get("/api/v1/tenants/{tenant_slug}/entitlements", aiohttp_get_entitlements)