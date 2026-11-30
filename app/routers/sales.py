"""AppointHive Sales OS API routes."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from app.db import SessionLocal
from app.models import (
    Activity,
    AppSetting,
    Business,
    CompliancePack,
    Contact,
    DemoNote,
    DiscoveryNote,
    Invoice,
    Payment,
    Plan,
    PlanFeature,
    PlanPrice,
    Proposal,
    SavedView,
    Suppression,
    Task,
    User,
)
from app.services.billing.service import (
    confirm_manual_payment,
    create_invoice_from_proposal,
    create_proposal,
    provider_status,
    void_invoice,
)
from app.schemas.settings import EmailSignatureBody
from app.services.metrics import dashboard_bundle
from app.services.pipeline import backfill_prospect_stages, list_stages, move_stage, stage_dict
from app.services.scoring import apply_score, score_payload

router = APIRouter(prefix="/api/sales")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# require_login injected from main to avoid circular import at module load
_require_login = None


def bind_auth(require_login_fn):
    global _require_login
    _require_login = require_login_fn


def require_user(request: Request) -> str:
    if not _require_login:
        raise HTTPException(500, "Auth not bound")
    return _require_login(request)


def _iso(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def prospect_sales_dict(b: Business, stage=None, db=None) -> dict:
    from app.services.already_connected import already_connected_payload
    from app.services.automation import follow_up_badge, ig_warm_payload
    from app.services.cannot_contact import cannot_contact_payload

    try:
        criteria = json.loads(b.score_criteria_json or "{}")
    except Exception:
        criteria = {}
    try:
        attachments = json.loads(b.attachment_links_json or "[]")
    except Exception:
        attachments = []
    kind = (getattr(b, "follow_up_kind", None) or "").strip()
    out = {
        "id": b.id,
        "name": b.name,
        "country": b.country,
        "city": b.city,
        "state": getattr(b, "state", "") or "",
        "postcode": getattr(b, "postcode", "") or "",
        "product_line": getattr(b, "product_line", None) or "STANDALONE",
        "pipeline_stage_id": b.pipeline_stage_id,
        "stage": stage_dict(stage) if stage else None,
        "owner_id": b.owner_id,
        "deal_value": b.deal_value,
        "currency": b.currency or "USD",
        "next_action": b.next_action or "",
        "lead_source": b.lead_source or "",
        "qualification_score": b.qualification_score,
        "score_override": b.score_override,
        "score_band": score_payload(b).get("band") if b.qualification_score is not None or b.score_override is not None else None,
        "opt_out": bool(b.opt_out),
        "lost_reason": b.lost_reason or "",
        "linked_prospect_id": b.linked_prospect_id,
        "plan_id": b.plan_id,
        "attachment_links": attachments,
        "main_pain": b.main_pain or "",
        "objections": b.objections or "",
        "estimated_close_date": _iso(b.estimated_close_date),
        "score_criteria": criteria,
        "be_installation_id": getattr(b, "be_installation_id", "") or "",
        "be_customer_ref": getattr(b, "be_customer_ref", "") or "",
        "current_booking_software": getattr(b, "current_booking_software", "") or "",
        "has_booking": bool((getattr(b, "current_booking_software", None) or "").strip()),
        "google_maps_url": getattr(b, "google_maps_url", "") or "",
        "email": getattr(b, "email", "") or "",
        "website": getattr(b, "website", "") or "",
        "phone": getattr(b, "phone", "") or "",
        "international_phone": getattr(b, "international_phone", "") or "",
        "contacted": bool(getattr(b, "contacted", False)),
        "email_sent": bool(getattr(b, "email_sent", False)),
        "whatsapp_sent": bool(getattr(b, "whatsapp_sent", False)),
        "instagram_sent": bool(getattr(b, "instagram_sent", False)),
        "marked_for_contact": bool(getattr(b, "marked_for_contact", False)),
        "ready_for_contact": bool(getattr(b, "ready_for_contact", False)),
        "outreach_channel": (getattr(b, "outreach_channel", None) or "").strip(),
        "ig_awaiting_follow_back": bool(getattr(b, "ig_awaiting_follow_back", False)),
        "ig_ready_at": _iso(getattr(b, "ig_ready_at", None)),
        "last_contacted_at": _iso(getattr(b, "last_contacted_at", None)),
        "next_follow_up_at": _iso(getattr(b, "next_follow_up_at", None)),
        "follow_up_kind": kind,
        "follow_up_3_sent": bool(getattr(b, "follow_up_3_sent", False)),
        "follow_up_7_sent": bool(getattr(b, "follow_up_7_sent", False)),
        "follow_up_badge": follow_up_badge(b),
        "ladder_complete": kind == "ladder_complete",
        "engaged": bool(stage and getattr(stage, "slug", "") == "engaged"),
        "not_engaged": bool(
            (stage and getattr(stage, "slug", "") == "not_engaged")
            or kind == "not_engaged"
        ),
        "customer_response": (getattr(b, "customer_response", None) or "").strip(),
        **ig_warm_payload(b),
        **cannot_contact_payload(b),
        **already_connected_payload(b),
    }
    if db is not None:
        from app.services.automation import lined_up_payload, messaging_gate_payload

        gate = messaging_gate_payload(db, b)
        out["can_message"] = bool(gate.get("can_message"))
        out["can_message_reason"] = gate.get("can_message_reason") or ""
        out["ig_ready_wait"] = gate.get("ig_ready_wait") or {}
        lined = lined_up_payload(db, b, stage=stage, wait=out["ig_ready_wait"], gate=gate)
        out["lined_up"] = lined["lined_up"]
        out["queue_tab"] = lined["queue_tab"]
    return out


class StageMoveBody(BaseModel):
    stage_id: int
    note: str = ""
    lost_reason: str = ""
    force: bool = False


class ScoreBody(BaseModel):
    business_fit: int = Field(ge=0, le=2)
    operational_pain: int = Field(ge=0, le=2)
    buying_urgency: int = Field(ge=0, le=2)
    decision_maker_access: int = Field(ge=0, le=2)
    product_fit: int = Field(ge=0, le=2)
    override: Optional[int] = Field(default=None, ge=0, le=10)
    override_reason: str = ""


class TaskBody(BaseModel):
    business_id: Optional[int] = None
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    priority: str = "normal"
    due_at: Optional[str] = None


class ActivityBody(BaseModel):
    business_id: int
    activity_type: str
    summary: str = ""
    outcome: str = ""
    next_action: str = ""
    channel: str = ""
    contact_id: Optional[int] = None


class ProspectPatch(BaseModel):
    product_line: Optional[str] = None
    deal_value: Optional[float] = None
    currency: Optional[str] = None
    next_action: Optional[str] = None
    lead_source: Optional[str] = None
    state: Optional[str] = None
    postcode: Optional[str] = None
    main_pain: Optional[str] = None
    buying_trigger: Optional[str] = None
    objections: Optional[str] = None
    lost_reason: Optional[str] = None
    opt_out: Optional[bool] = None
    opt_out_channels: Optional[str] = None
    owner_id: Optional[int] = None
    plan_id: Optional[int] = None
    linked_prospect_id: Optional[int] = None
    estimated_staff: Optional[int] = None
    locations_count: Optional[int] = None
    current_booking_software: Optional[str] = None
    attachment_links: Optional[list[str]] = None
    tax_id: Optional[str] = None
    billing_entity_name: Optional[str] = None
    billing_address: Optional[str] = None
    mrr: Optional[float] = None
    trial_starts_at: Optional[str] = None
    trial_ends_at: Optional[str] = None
    saas_plan_code: Optional[str] = None


class ProposalBody(BaseModel):
    business_id: int
    title: str = ""
    currency: str = "USD"
    plan_id: Optional[int] = None
    line_items: list[dict[str, Any]] = Field(default_factory=list)
    discount_amount: float = 0
    discount_reason: str = ""
    tax_rate: float = 0
    tax_label: str = ""
    terms_url: str = ""
    expires_days: int = 30


class InvoiceBody(BaseModel):
    proposal_id: int
    provider: str = "manual"


class ConfirmPayBody(BaseModel):
    provider_ref: str = ""


def _parse_dt(value: Optional[str]):
    if not value:
        return None
    try:
        if len(value) == 10:
            d = datetime.fromisoformat(value)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(422, f"Invalid datetime: {e}") from e


@router.get("/dashboard", tags=["pipeline"])
def sales_dashboard(
    product_line: str = "STANDALONE",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    country: Optional[str] = None,
    city: Optional[str] = None,
    package: Optional[str] = None,
    sales_stage: Optional[str] = None,
    payment_status: Optional[str] = None,
    delivery_status: Optional[str] = None,
    owner_id: Optional[int] = None,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    return dashboard_bundle(
        db,
        product_line.upper(),
        filters={
            "date_from": date_from,
            "date_to": date_to,
            "country": country,
            "city": city,
            "package": package,
            "sales_stage": sales_stage,
            "payment_status": payment_status,
            "delivery_status": delivery_status,
            "owner_id": owner_id,
        },
    )


@router.get("/dashboard/queues", tags=["pipeline"])
def sales_dashboard_queues(
    product_line: str = "STANDALONE",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Light notification/bell counts — no pipeline/monitor/payment scans."""
    from app.services.metrics import notification_queues_bundle
    from app.services.read_cache import TTL_QUEUES_S, get_or_set

    pl = product_line.upper()
    return get_or_set(
        f"queues:{pl}",
        TTL_QUEUES_S,
        lambda: notification_queues_bundle(db, product_line=pl),
    )


@router.get("/providers", tags=["money"])
def sales_providers(_user: str = Depends(require_user)):
    return provider_status()


@router.get("/stages", tags=["pipeline"])
def sales_stages(product_line: str = "STANDALONE", _user: str = Depends(require_user), db=Depends(get_db)):
    return {"stages": [stage_dict(s) for s in list_stages(db, product_line.upper())]}


@router.post("/backfill", tags=["pipeline"])
def sales_backfill(_user: str = Depends(require_user), db=Depends(get_db)):
    return backfill_prospect_stages(db)


@router.get("/pipeline", tags=["pipeline"])
def sales_pipeline(
    product_line: str = "STANDALONE",
    country: str = "",
    city: str = "",
    category: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    from app.config import PIPELINE_BOARD_HIDDEN_SLUGS
    from app.services.authz import can_view_business, get_user_by_email
    from app.services.automation import follow_up_badge
    from app.services.pipeline import board_column_slug
    from app.services.seed import seed_stages

    # Self-heal catalog when deploy landed UI before stages were reseeded
    # (missing follow_up_3, or legacy "Identified" label for to_contact).
    stages = list_stages(db, product_line.upper())
    to_contact = next((s for s in stages if s.slug == "to_contact"), None)
    needs_seed = (
        (not any(s.slug == "follow_up_3" for s in stages))
        or (not any(s.slug == "not_engaged" for s in stages))
        or (to_contact is not None and (to_contact.name or "") == "Identified")
    )
    if needs_seed:
        try:
            seed_stages(db)
            db.commit()
        except Exception:
            db.rollback()
        stages = list_stages(db, product_line.upper())

    # Due follow-up promotions run via cron / startup — not on every board GET.
    actor = get_user_by_email(db, _user)
    all_prospects = [
        p
        for p in db.scalars(
            select(Business).where(
                Business.product_line == product_line.upper(),
                or_(Business.archived.is_(False), Business.archived.is_(None)),
            )
        ).all()
        if can_view_business(actor, p)
    ]
    # Facets from unscoped set so filters never collapse their own menus.
    loc_map: dict[str, set[str]] = {}
    categories: set[str] = set()
    for p in all_prospects:
        ctry = (p.country or "").strip() or "—"
        cty = (p.city or "").strip()
        loc_map.setdefault(ctry, set())
        if cty:
            loc_map[ctry].add(cty)
        cat = (p.category or "").strip()
        if cat:
            categories.add(cat)
    locations = {
        ctry: sorted(cities, key=lambda x: x.lower())
        for ctry, cities in sorted(loc_map.items(), key=lambda kv: kv[0].lower())
    }
    country_f = (country or "").strip()
    city_f = (city or "").strip()
    category_f = (category or "").strip()
    prospects = [
        p
        for p in all_prospects
        if (not country_f or (p.country or "").strip().lower() == country_f.lower())
        and (not city_f or (p.city or "").strip().lower() == city_f.lower())
        and (not category_f or (p.category or "").strip().lower() == category_f.lower())
    ]
    from app.services.booking_engine.status import commercial_status_map

    be_status = commercial_status_map(db, [p.id for p in prospects])
    stages_by_id = {s.id: s for s in stages}
    available_slugs = {s.slug for s in stages}
    # Bucket by Contact Queue flags for early columns (stale pipeline_stage_id was wrong).
    by_slug: dict[str, list] = {s.slug: [] for s in stages}
    for p in prospects:
        st = stages_by_id.get(p.pipeline_stage_id) if p.pipeline_stage_id else None
        slug = board_column_slug(p, st, available_slugs=available_slugs)
        if slug in by_slug:
            by_slug[slug].append(p)
        elif st and st.slug in by_slug:
            by_slug[st.slug].append(p)
    columns = []
    for s in stages:
        if s.slug in PIPELINE_BOARD_HIDDEN_SLUGS:
            continue
        items = by_slug.get(s.slug) or []
        value = {}
        for p in items:
            cur = (p.currency or "USD").upper()
            value[cur] = value.get(cur, 0.0) + float(p.deal_value or 0)
        columns.append(
            {
                "stage": stage_dict(s),
                "count": len(items),
                "value_by_currency": value,
                "cq_tab": {
                    "to_contact": "selected",
                    "ready_to_contact": "ready",
                    "contacted": "contacted",
                }.get(s.slug),
                "prospects": [
                    {
                        # No db= here — avoid N× messaging_gate/settings hits on board load.
                        **prospect_sales_dict(p, s),
                        "category": (p.category or "").strip(),
                        "country": (p.country or "").strip(),
                        "city": (p.city or "").strip(),
                        "board_slug": s.slug,
                        "follow_up_kind": (getattr(p, "follow_up_kind", None) or "").strip(),
                        "follow_up_badge": follow_up_badge(p),
                        "next_follow_up_at": _iso(getattr(p, "next_follow_up_at", None)),
                        "be_commercial": be_status.get(p.id) or {},
                        "financial_status": (be_status.get(p.id) or {}).get("financial_status") or "",
                        "delivery_status": (be_status.get(p.id) or {}).get("delivery_status") or "",
                    }
                    for p in items
                ],
            }
        )
    unstaged = [p for p in prospects if not p.pipeline_stage_id]
    return {
        "product_line": product_line.upper(),
        "country": country_f,
        "city": city_f,
        "category": category_f,
        "locations": locations,
        "categories": sorted(categories, key=lambda x: x.lower()),
        "columns": columns,
        "unstaged": [prospect_sales_dict(p) for p in unstaged],
    }


@router.post("/prospects/{business_id}/stage", tags=["pipeline"])
def sales_move_stage(business_id: int, body: StageMoveBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.models import PipelineStage

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    target = db.get(PipelineStage, body.stage_id)
    if target and (target.is_won or target.is_lost or (target.slug or "").lower() in ("won", "lost", "subscribed", "churned")):
        if not (body.note or "").strip() and not (body.lost_reason or "").strip():
            raise HTTPException(
                422,
                detail={
                    "error": "Won/Lost stage changes require a reason note for audit history.",
                    "code": "STAGE_REASON_REQUIRED",
                },
            )
    owner = db.scalar(select(User).where(User.email == _user.lower()))
    move_stage(
        db,
        b,
        body.stage_id,
        actor_id=owner.id if owner else None,
        note=body.note,
        lost_reason=body.lost_reason,
        force=body.force,
    )
    stage = db.get(PipelineStage, b.pipeline_stage_id)
    return prospect_sales_dict(b, stage)


@router.post("/prospects/{business_id}/undo-stage", tags=["pipeline"])
def sales_undo_stage(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    """Revert to previous pipeline stage using StageHistory (auto or manual)."""
    from app.models import PipelineStage, StageHistory

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    last = db.scalar(
        select(StageHistory)
        .where(StageHistory.business_id == business_id)
        .order_by(StageHistory.id.desc())
        .limit(1)
    )
    if not last or not last.from_stage_id:
        raise HTTPException(422, "No previous stage to undo")
    actor = db.scalar(select(User).where(User.email == _user.lower()))
    move_stage(
        db,
        b,
        last.from_stage_id,
        actor_id=actor.id if actor else None,
        note="Undo last stage move",
        force=True,
    )
    stage = db.get(PipelineStage, b.pipeline_stage_id)
    return {"ok": True, "prospect": prospect_sales_dict(b, stage)}


@router.post("/prospects/{business_id}/revert-to-contact", tags=["pipeline"])
def sales_revert_to_contact(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    """Move a Contacted prospect back onto Ready to contact (keeps channel + warm)."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import revert_to_to_contact

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    result = revert_to_to_contact(
        db,
        b,
        actor_id=actor.id if actor else None,
        note="Manual revert to Ready to contact",
    )
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {"ok": True, **result, "prospect": prospect_sales_dict(b, stage)}


@router.post("/prospects/{business_id}/promote-ready", tags=["pipeline"])
def sales_promote_ready(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    """To contact → Lined up (warming) or Ready (sendable) when channel (+ IG warm) gates pass."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import promote_to_ready

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    try:
        result = promote_to_ready(db, b, actor_id=actor.id if actor else None)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    prospect = prospect_sales_dict(b, stage, db=db)
    return {
        "ok": True,
        **result,
        "prospect": prospect,
        "ready_for_contact": True,
        "outreach_channel": (b.outreach_channel or "").strip(),
        "lined_up": bool(result.get("lined_up")),
        "queue_tab": result.get("queue_tab") or prospect.get("queue_tab") or "ready",
    }


@router.get("/prospects/{business_id}/ready-status", tags=["pipeline"])
def sales_ready_status(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    """Mobile/web: Ready + Lined up + IG warm + Ready-wait + soft-DM quota for messaging gates."""
    from app.models import PipelineStage
    from app.services.already_connected import already_connected_payload
    from app.services.automation import (
        follow_up_badge,
        ig_outreach_quota,
        ig_ready_wait_payload,
        ig_warm_payload,
        lined_up_payload,
        messaging_gate_payload,
        normalize_outreach_channel,
    )
    from app.services.cannot_contact import cannot_contact_payload

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    ch = normalize_outreach_channel(getattr(b, "outreach_channel", ""))
    warm = ig_warm_payload(b)
    wait = ig_ready_wait_payload(db, b)
    quota = ig_outreach_quota(db)
    gate = messaging_gate_payload(db, b)
    ready = bool(getattr(b, "ready_for_contact", False))
    contacted = bool(
        getattr(b, "contacted", False)
        or getattr(b, "email_sent", False)
        or getattr(b, "whatsapp_sent", False)
        or getattr(b, "instagram_sent", False)
    )
    already_ig = bool(getattr(b, "instagram_sent", False))
    block_reason = gate.get("can_message_reason") or ""
    can_confirm = bool(gate.get("can_message"))
    if can_confirm and ch == "instagram":
        if not warm.get("ig_warm_complete"):
            can_confirm = False
            block_reason = (
                "IG warm incomplete: follow"
                if warm.get("ig_warm_follow_only")
                else "IG warm incomplete: follow + like or comment"
            )
        elif not already_ig and wait.get("applies") and not wait.get("unlocked"):
            can_confirm = False
            block_reason = wait.get("reason") or "IG Ready wait not elapsed"
        elif not already_ig and quota.get("remaining", 0) <= 0:
            can_confirm = False
            block_reason = (
                f"IG soft DM daily cap reached ({quota['used']}/{quota['cap']} in {quota['timezone']})"
            )
    elif not can_confirm and not block_reason:
        if not ready and not contacted:
            block_reason = "Move to Ready to contact first"
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    lined = lined_up_payload(db, b, stage=stage, wait=wait, gate=gate)
    # Cap can block confirm without moving Lined up → Ready
    queue_tab = lined["queue_tab"]
    if queue_tab == "ready" and not can_confirm and ready and not contacted:
        # still Ready tab (daily cap); lined_up stays false
        pass
    kind = (getattr(b, "follow_up_kind", None) or "").strip()
    return {
        "ok": True,
        "id": b.id,
        "name": b.name or "",
        "ready_for_contact": ready,
        "contacted": contacted,
        "outreach_channel": ch,
        "ig_ready_at": wait.get("ig_ready_at") or "",
        "ig_ready_wait": wait,
        "ig_warm": warm,
        "ig_outreach_quota": quota,
        "instagram_sent": already_ig,
        "ig_awaiting_follow_back": bool(getattr(b, "ig_awaiting_follow_back", False)),
        "follow_up_kind": kind,
        "follow_up_badge": follow_up_badge(b),
        "next_follow_up_at": _iso(getattr(b, "next_follow_up_at", None)),
        "last_contacted_at": _iso(getattr(b, "last_contacted_at", None)),
        "ladder_complete": kind == "ladder_complete",
        **cannot_contact_payload(b),
        **already_connected_payload(b),
        "lined_up": lined["lined_up"],
        "queue_tab": queue_tab,
        "can_message": can_confirm,
        "can_message_reason": block_reason,
        "can_confirm_sent": can_confirm,
        "can_open_message": can_confirm,
        "block_reason": block_reason,
    }


@router.post("/prospects/{business_id}/demote-to-contact", tags=["pipeline"])
def sales_demote_to_contact(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    """Ready → To contact prep (keeps channel + warm ticks)."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import demote_to_to_contact

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    result = demote_to_to_contact(db, b, actor_id=actor.id if actor else None)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {"ok": True, **result, "prospect": prospect_sales_dict(b, stage, db=db)}


class AlreadyConnectedBody(BaseModel):
    primary_id: int
    notes: str = ""


class IgAwaitingFollowBackBody(BaseModel):
    awaiting: bool = True


class MarkEngagedBody(BaseModel):
    note: str = ""
    customer_response: str = ""


class MarkLostBody(BaseModel):
    lost_reason: str = ""
    note: str = ""


class MarkForContactBody(BaseModel):
    marked: bool = True


class BulkMarkForContactBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    marked: bool = True


class ConfirmSentBody(BaseModel):
    channel: str
    next_follow_up_at: Optional[str] = None  # ignored — ladder dates are system-owned
    notes: Optional[str] = None
    outcome: Optional[str] = None
    message: Optional[str] = None
    allow_unready: bool = False


class CannotContactBody(BaseModel):
    via: str = "both"
    notes: str = ""


@router.get("/prospects/{business_id}/same-contact-siblings", tags=["pipeline"])
def sales_same_contact_siblings(
    business_id: int,
    limit: int = 25,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Suggest other locations sharing IG / phone / email (Already connected picker)."""
    from app.services.already_connected import find_same_contact_siblings

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    siblings = find_same_contact_siblings(db, b, limit=limit)
    return {"ok": True, "id": b.id, "count": len(siblings), "siblings": siblings}


@router.post("/prospects/{business_id}/already-connected", tags=["pipeline"])
def sales_mark_already_connected(
    business_id: int,
    body: AlreadyConnectedBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Park Ready lead as already connected (shared IG/WA/email other location)."""
    from app.models import Activity, PipelineStage
    from app.services.already_connected import apply_already_connected, already_connected_payload
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import clear_ig_ready_at

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    primary = db.get(Business, int(body.primary_id))
    if not primary or primary.archived:
        raise HTTPException(422, "primary_id not found")
    try:
        apply_already_connected(
            b, primary_id=int(body.primary_id), notes=body.notes or "", db=db
        )
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    clear_ig_ready_at(b)
    db.add(
        Activity(
            business_id=b.id,
            activity_type="already_connected",
            summary=f"Already connected → primary #{body.primary_id}",
            outcome=(body.notes or "")[:500],
            created_by=actor.id if actor else None,
        )
    )
    db.commit()
    db.refresh(b)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {
        "ok": True,
        **already_connected_payload(b),
        "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
        "next_follow_up_at": _iso(getattr(b, "next_follow_up_at", None)),
        "prospect": prospect_sales_dict(b, stage, db=db),
    }


@router.post("/prospects/{business_id}/cannot-contact", tags=["pipeline"])
def sales_mark_cannot_contact(
    business_id: int,
    body: CannotContactBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Park unreachable lead (WA / IG / both). Cancels open ladder follow-ups."""
    from app.models import Activity, PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.cannot_contact import (
        CANNOT_VIA,
        apply_cannot_contact,
        cannot_contact_payload,
        normalize_via,
    )

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    via = normalize_via(body.via) if (body.via or "").strip() else "both"
    if via not in CANNOT_VIA:
        raise HTTPException(422, "via must be whatsapp, instagram, or both")
    apply_cannot_contact(b, via=via, notes=body.notes or "", db=db)
    b.updated_at = datetime.now(timezone.utc)
    db.add(
        Activity(
            business_id=b.id,
            activity_type="cannot_contact",
            channel=via,
            summary=f"Can't contact · {via}",
            outcome=(body.notes or "")[:500],
            created_by=actor.id if actor else None,
        )
    )
    db.commit()
    db.refresh(b)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {
        "ok": True,
        **cannot_contact_payload(b),
        "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
        "next_follow_up_at": _iso(getattr(b, "next_follow_up_at", None)),
        "prospect": prospect_sales_dict(b, stage, db=db),
    }


@router.post("/prospects/{business_id}/clear-cannot-contact", tags=["pipeline"])
def sales_clear_cannot_contact(
    business_id: int,
    rematch: bool = True,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Clear can't-contact park; by default rematch to To contact."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.cannot_contact import clear_cannot_contact, cannot_contact_payload

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    clear_cannot_contact(b, rematch=rematch)
    b.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(b)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {
        "ok": True,
        **cannot_contact_payload(b),
        "prospect": prospect_sales_dict(b, stage, db=db),
    }


@router.post("/prospects/{business_id}/clear-already-connected", tags=["pipeline"])
def sales_clear_already_connected(
    business_id: int,
    rematch: bool = True,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Clear Already connected park; by default rematch to To contact."""
    from app.models import Activity, PipelineStage
    from app.services.already_connected import already_connected_payload, clear_already_connected
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import advance_at_least

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    clear_already_connected(b, rematch=rematch)
    if rematch:
        advance_at_least(
            db,
            b,
            "to_contact",
            actor_id=actor.id if actor else None,
            note="Cleared already connected → To contact",
        )
    db.add(
        Activity(
            business_id=b.id,
            activity_type="clear_already_connected",
            summary="Cleared already connected",
            outcome="rematch" if rematch else "",
            created_by=actor.id if actor else None,
        )
    )
    db.commit()
    db.refresh(b)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {"ok": True, **already_connected_payload(b), "prospect": prospect_sales_dict(b, stage)}


@router.post("/prospects/{business_id}/ig-awaiting-follow-back", tags=["pipeline"])
def sales_ig_awaiting_follow_back(
    business_id: int,
    body: IgAwaitingFollowBackBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Hold Ready IG lead until they follow back (not Cannot contact)."""
    from app.models import Activity, PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import messaging_gate_payload, set_ig_awaiting_follow_back

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    set_ig_awaiting_follow_back(b, bool(body.awaiting))
    db.add(
        Activity(
            business_id=b.id,
            activity_type="ig_awaiting_follow_back",
            summary="IG awaiting follow-back" if body.awaiting else "Cleared IG follow-back hold",
            created_by=actor.id if actor else None,
        )
    )
    db.commit()
    db.refresh(b)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    gate = messaging_gate_payload(db, b)
    return {
        "ok": True,
        "ig_awaiting_follow_back": bool(b.ig_awaiting_follow_back),
        **gate,
        "prospect": prospect_sales_dict(b, stage),
    }


@router.post("/prospects/{business_id}/mark-for-contact", tags=["pipeline"])
def sales_mark_for_contact(
    business_id: int,
    body: MarkForContactBody = MarkForContactBody(),
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Discover / All → To contact (mobile-friendly sales prefix). Body: {marked: true|false}."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import mark_for_contact

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    result = mark_for_contact(
        db, b, actor_id=actor.id if actor else None, marked=bool(body.marked)
    )
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {
        "ok": True,
        **result,
        "prospect": prospect_sales_dict(b, stage, db=db),
    }


@router.post("/prospects/bulk-mark-for-contact", tags=["pipeline"])
def sales_bulk_mark_for_contact(
    body: BulkMarkForContactBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Bulk Discover / All → To contact (or unmark). Mobile + web Contact queue picks."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import mark_for_contact

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    ids = [int(i) for i in (body.ids or []) if i is not None]
    if not ids:
        raise HTTPException(422, "Select at least one lead.")
    from app.services.pipeline import stages_by_ids

    rows = db.scalars(select(Business).where(Business.id.in_(ids))).all()
    stages_by_id = stages_by_ids(db, [b.pipeline_stage_id for b in rows])
    results = []
    for b in rows:
        mark_for_contact(db, b, actor_id=actor.id if actor else None, marked=bool(body.marked))
        stage = stages_by_id.get(b.pipeline_stage_id) if b.pipeline_stage_id else None
        if b.pipeline_stage_id and stage is None:
            stage = db.get(PipelineStage, b.pipeline_stage_id)
            if stage:
                stages_by_id[stage.id] = stage
        results.append(prospect_sales_dict(b, stage, db=db))
    return {"ok": True, "updated": len(results), "marked": bool(body.marked), "prospects": results}


@router.post("/prospects/{business_id}/mark-lost", tags=["pipeline"])
def sales_mark_lost(
    business_id: int,
    body: MarkLostBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Mark Lost (Not engaged tab / manual) — requires lost_reason."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import mark_lost

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    try:
        result = mark_lost(
            db,
            b,
            actor_id=actor.id if actor else None,
            lost_reason=body.lost_reason or "",
            note=body.note or "",
        )
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {**result, "prospect": prospect_sales_dict(b, stage, db=db)}


@router.post("/prospects/{business_id}/mark-engaged", tags=["pipeline"])
def sales_mark_engaged(
    business_id: int,
    body: MarkEngagedBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Explicit Engaged — reply / human signal (not auto from discovery/score)."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import mark_engaged

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    try:
        result = mark_engaged(
            db,
            b,
            actor_id=actor.id if actor else None,
            note=body.note or "",
            customer_response=body.customer_response or "",
        )
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return {
        "ok": True,
        **result,
        "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
        "next_follow_up_at": _iso(getattr(b, "next_follow_up_at", None)),
        "prospect": prospect_sales_dict(b, stage, db=db),
    }


@router.post("/prospects/{business_id}/confirm-sent", tags=["pipeline"])
def sales_confirm_sent(
    business_id: int,
    body: ConfirmSentBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Sales alias of POST /api/businesses/{id}/confirm-sent (mobile-friendly prefix)."""
    from app.models import PipelineStage
    from app.services.authz import get_user_by_email
    from app.services.automation import (
        assert_confirm_sent_ready,
        assert_ig_soft_send_allowed,
        maybe_promote_follow_up,
        on_outreach_confirmed,
    )
    from app.services.cannot_contact import cannot_contact_payload, clear_cannot_contact

    channel = str(body.channel or "").strip().lower()
    if channel not in ("email", "whatsapp", "instagram"):
        raise HTTPException(422, "channel must be email, whatsapp, or instagram")
    field = f"{channel}_sent"
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    already_sent = bool(getattr(b, field, False))
    already_contacted = bool(
        getattr(b, "contacted", False)
        or getattr(b, "email_sent", False)
        or getattr(b, "whatsapp_sent", False)
        or getattr(b, "instagram_sent", False)
    )
    try:
        assert_confirm_sent_ready(b, allow_unready=bool(body.allow_unready))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if channel == "instagram":
        try:
            assert_ig_soft_send_allowed(db, b, skip_cap=already_sent)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    elif not already_contacted and not body.allow_unready:
        from app.services.automation import assert_ig_ready_wait_elapsed

        try:
            assert_ig_ready_wait_elapsed(db, b)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    now = datetime.now(timezone.utc)
    setattr(b, field, True)
    b.contacted = True
    b.last_contacted_at = now
    if getattr(b, "cannot_contact", False) or cannot_contact_payload(b).get("cannot_contact"):
        clear_cannot_contact(b, rematch=False)
    # Ladder dates are system-owned — ignore client next_follow_up_at on confirm-sent.
    if body.notes is not None and str(body.notes).strip():
        note = str(body.notes).strip()
        existing = (b.notes or "").strip()
        b.notes = (f"{note}\n{existing}" if existing else note)[:5000]
    if body.outcome is not None:
        b.outcome = str(body.outcome)[:80]
    b.updated_at = now
    actor = get_user_by_email(db, _user)
    ladder_result = on_outreach_confirmed(
        db,
        b,
        channel=channel,
        actor_id=actor.id if actor else None,
        follow_up_at=None,
        outcome=str(body.outcome or ""),
        notes=str(body.notes or ""),
        message=str(body.message or ""),
        record_send=not already_sent,
        already_contacted=already_contacted,
    )
    maybe_promote_follow_up(db, b, actor_id=actor.id if actor else None)
    db.commit()
    db.refresh(b)
    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    kind = (getattr(b, "follow_up_kind", None) or "").strip()
    from app.services.automation import follow_up_badge

    return {
        "ok": True,
        "id": b.id,
        "contacted": True,
        "channel": channel,
        f"{channel}_sent": True,
        "next_follow_up_at": _iso(getattr(b, "next_follow_up_at", None)),
        "last_contacted_at": _iso(getattr(b, "last_contacted_at", None)),
        "follow_up_kind": kind,
        "follow_up_step_sent": (ladder_result or {}).get("follow_up_step_sent") or "",
        "follow_up_3_sent": bool(getattr(b, "follow_up_3_sent", False)),
        "follow_up_7_sent": bool(getattr(b, "follow_up_7_sent", False)),
        "follow_up_badge": follow_up_badge(b),
        "ladder_complete": bool((ladder_result or {}).get("ladder_complete")) or kind == "ladder_complete",
        "prospect": prospect_sales_dict(b, stage, db=db),
    }


@router.post("/prospects/{business_id}/link", tags=["pipeline"])
def sales_link_prospect(business_id: int, payload: dict[str, Any], _user: str = Depends(require_user), db=Depends(get_db)):
    """Bidirectional STANDALONE ↔ SAAS (or any) prospect link."""
    other_id = int(payload.get("linked_prospect_id") or 0)
    if not other_id or other_id == business_id:
        raise HTTPException(422, "linked_prospect_id required")
    a = db.get(Business, business_id)
    other = db.get(Business, other_id)
    if not a or not other:
        raise HTTPException(404, "Prospect not found")
    a.linked_prospect_id = other.id
    other.linked_prospect_id = a.id
    db.commit()
    return {"ok": True, "a": a.id, "b": other.id}


@router.post("/duplicates/resolve", tags=["pipeline"])
def sales_resolve_duplicate(payload: dict[str, Any], _user: str = Depends(require_user), db=Depends(get_db)):
    """CSV soft-duplicate actions: merge | link | ignore."""
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    action = str(payload.get("action") or "").lower()
    primary_id = int(payload.get("primary_id") or 0)
    secondary_id = int(payload.get("secondary_id") or 0)
    if action not in ("merge", "link", "ignore") or not primary_id or not secondary_id:
        raise HTTPException(422, "action + primary_id + secondary_id required")
    primary = db.get(Business, primary_id)
    secondary = db.get(Business, secondary_id)
    if not primary or not secondary:
        raise HTTPException(404, "Prospect not found")
    if action == "ignore":
        db.add(
            Activity(
                business_id=primary_id,
                activity_type="duplicate_ignored",
                summary=f"Ignored duplicate #{secondary_id}",
                created_by=actor.id if actor else None,
            )
        )
        db.commit()
        return {"ok": True, "action": "ignore"}
    if action == "link":
        primary.linked_prospect_id = secondary.id
        secondary.linked_prospect_id = primary.id
        db.commit()
        return {"ok": True, "action": "link"}
    # merge: fill blanks on primary from secondary, archive secondary
    for field in (
        "email",
        "phone",
        "international_phone",
        "website",
        "address",
        "notes",
        "next_action",
    ):
        if not (getattr(primary, field) or "").strip() and (getattr(secondary, field) or "").strip():
            setattr(primary, field, getattr(secondary, field))
    if primary.deal_value is None and secondary.deal_value is not None:
        primary.deal_value = secondary.deal_value
    secondary.archived = True
    primary.linked_prospect_id = secondary.id
    secondary.linked_prospect_id = primary.id
    db.add(
        Activity(
            business_id=primary_id,
            activity_type="duplicate_merged",
            summary=f"Merged from #{secondary_id} (archived)",
            created_by=actor.id if actor else None,
        )
    )
    db.commit()
    return {"ok": True, "action": "merge", "primary_id": primary_id, "archived_secondary": secondary_id}


@router.get("/prospects/{business_id}", tags=["pipeline"])
def sales_get_prospect(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    from app.models import PipelineStage

    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return prospect_sales_dict(b, stage, db=db)


@router.patch("/prospects/{business_id}", tags=["pipeline"])
def sales_patch_prospect(business_id: int, body: ProspectPatch, _user: str = Depends(require_user), db=Depends(get_db)):
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    data = body.model_dump(exclude_unset=True)
    if "attachment_links" in data:
        b.attachment_links_json = json.dumps(data.pop("attachment_links") or [])
    if "product_line" in data and data["product_line"]:
        pl = data["product_line"].upper()
        if pl not in ("STANDALONE", "SAAS"):
            raise HTTPException(422, "product_line must be STANDALONE or SAAS")
        data["product_line"] = pl
    for dt_key in ("trial_starts_at", "trial_ends_at"):
        if dt_key in data:
            data[dt_key] = _parse_dt(data[dt_key])
    # Has booking leaves To contact / Ready prep queues.
    if "current_booking_software" in data:
        soft = str(data.get("current_booking_software") or "").strip()
        data["current_booking_software"] = soft
        if soft:
            b.marked_for_contact = False
            b.ready_for_contact = False
    opt_out_now = bool(data.get("opt_out")) if "opt_out" in data else None
    for k, v in data.items():
        setattr(b, k, v)
    if opt_out_now is True:
        from app.services.automation import cancel_open_follow_ups

        cancel_open_follow_ups(db, b, commit=False)
    b.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(b)
    from app.models import PipelineStage

    stage = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    return prospect_sales_dict(b, stage, db=db)


@router.post("/prospects/{business_id}/score", tags=["pipeline"])
def sales_score(business_id: int, body: ScoreBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.automation import on_score_saved
    from app.services.scoring import CRITERIA

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    payload = apply_score(
        b,
        body.model_dump(include=set(CRITERIA)),
        override=body.override,
        override_reason=body.override_reason,
    )
    actor = get_user_by_email(db, _user)
    on_score_saved(db, b, actor_id=actor.id if actor else None)
    db.commit()
    return payload


@router.get("/prospects/{business_id}/score", tags=["pipeline"])
def sales_get_score(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    return score_payload(b)


@router.get("/tasks", tags=["tasks"])
def sales_tasks(view: str = "open", _user: str = Depends(require_user), db=Depends(get_db)):
    stmt = select(Task).order_by(Task.due_at.asc(), Task.id.desc())
    if view != "all":
        stmt = stmt.where(Task.status == "open")
    tasks = db.scalars(stmt).all()
    now = datetime.now(timezone.utc)
    today = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)

    biz_ids = {t.business_id for t in tasks if t.business_id}
    names: dict[int, str] = {}
    if biz_ids:
        for b in db.scalars(select(Business).where(Business.id.in_(biz_ids))).all():
            names[b.id] = b.name or f"#{b.id}"

    def ser(t: Task) -> dict:
        due = t.due_at
        if due and due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        overdue = bool(due and t.status == "open" and due < today)
        channel = ""
        title = t.title or ""
        m = re.search(r"after\s+(\w+)\s*$", title, re.I)
        if m:
            channel = m.group(1).lower()
        return {
            "id": t.id,
            "business_id": t.business_id,
            "business_name": names.get(t.business_id) if t.business_id else "",
            "title": title,
            "description": t.description or "",
            "priority": t.priority,
            "status": t.status,
            "due_at": _iso(t.due_at),
            "completed_at": _iso(t.completed_at),
            "overdue": overdue,
            "channel": channel,
            "message": t.description or "",
        }

    return {"tasks": [ser(t) for t in tasks]}


@router.post("/tasks", tags=["tasks"])
def sales_create_task(body: TaskBody, _user: str = Depends(require_user), db=Depends(get_db)):
    owner = db.scalar(select(User).where(User.email == _user.lower()))
    t = Task(
        business_id=body.business_id,
        title=body.title.strip(),
        description=body.description or "",
        priority=body.priority or "normal",
        status="open",
        due_at=_parse_dt(body.due_at),
        owner_id=owner.id if owner else None,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return {"id": t.id, "title": t.title, "due_at": _iso(t.due_at), "status": t.status}


@router.post("/tasks/{task_id}/complete", tags=["tasks"])
def sales_complete_task(task_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    t.status = "done"
    t.completed_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True, "id": t.id}


class RescheduleBody(BaseModel):
    due_at: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None


@router.post("/tasks/{task_id}/reschedule", tags=["tasks"])
def sales_reschedule_task(
    task_id: int,
    body: Optional[RescheduleBody] = None,
    due_at: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    new_due = (body.due_at if body and body.due_at is not None else due_at) or None
    if new_due is not None:
        t.due_at = _parse_dt(new_due) if new_due else None
    if body:
        if body.title is not None and body.title.strip():
            t.title = body.title.strip()[:300]
        if body.description is not None:
            t.description = body.description
        if body.priority:
            t.priority = body.priority
    t.status = "open"
    t.completed_at = None
    db.commit()
    return {"ok": True, "id": t.id, "due_at": _iso(t.due_at), "title": t.title}


@router.delete("/tasks/{task_id}", tags=["tasks"])
def sales_delete_task(task_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    """Delete task; if linked prospect was Contacted, revert them to To contact."""
    from app.services.automation import _is_contacted_queue_state, revert_to_to_contact

    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    business_id = t.business_id
    db.delete(t)
    db.flush()
    reverted = False
    if business_id:
        b = db.get(Business, business_id)
        if b and _is_contacted_queue_state(b):
            actor = db.scalar(select(User).where(User.email == _user.lower()))
            revert_to_to_contact(
                db,
                b,
                actor_id=actor.id if actor else None,
                note=f"Task #{task_id} deleted",
            )
            reverted = True
            return {"ok": True, "deleted": task_id, "reverted_to_contact": True, "business_id": business_id}
    db.commit()
    return {"ok": True, "deleted": task_id, "reverted_to_contact": reverted, "business_id": business_id}


@router.delete("/activities/{activity_id}", tags=["tasks"])
def sales_delete_activity(activity_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    a = db.get(Activity, activity_id)
    if not a:
        raise HTTPException(404, "Activity not found")
    db.delete(a)
    db.commit()
    return {"ok": True, "deleted": activity_id}


@router.delete("/demos/{demo_id}", tags=["tasks"])
def sales_delete_demo(demo_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    d = db.get(DemoNote, demo_id)
    if not d:
        raise HTTPException(404, "Demo not found")
    db.delete(d)
    db.commit()
    return {"ok": True, "deleted": demo_id}


@router.get("/activities", tags=["tasks"])
def sales_activities(business_id: Optional[int] = None, limit: int = 50, _user: str = Depends(require_user), db=Depends(get_db)):
    stmt = select(Activity).order_by(Activity.created_at.desc()).limit(min(limit, 200))
    if business_id:
        stmt = stmt.where(Activity.business_id == business_id)
    rows = db.scalars(stmt).all()
    biz_ids = {a.business_id for a in rows if a.business_id}
    names = {}
    if biz_ids:
        for b in db.scalars(select(Business).where(Business.id.in_(biz_ids))).all():
            names[b.id] = b.name or f"#{b.id}"
    return {
        "activities": [
            {
                "id": a.id,
                "business_id": a.business_id,
                "business_name": names.get(a.business_id) or (f"#{a.business_id}" if a.business_id else "—"),
                "activity_type": a.activity_type,
                "summary": a.summary,
                "outcome": a.outcome,
                "next_action": a.next_action,
                "message": a.next_action or "",
                "channel": a.channel,
                "created_at": _iso(a.created_at),
            }
            for a in rows
        ]
    }


@router.post("/activities", tags=["tasks"])
def sales_add_activity(body: ActivityBody, _user: str = Depends(require_user), db=Depends(get_db)):
    if not db.get(Business, body.business_id):
        raise HTTPException(404, "Prospect not found")
    owner = db.scalar(select(User).where(User.email == _user.lower()))
    a = Activity(
        business_id=body.business_id,
        contact_id=body.contact_id,
        activity_type=body.activity_type,
        summary=body.summary or "",
        outcome=body.outcome or "",
        next_action=body.next_action or "",
        channel=body.channel or "",
        created_by=owner.id if owner else None,
    )
    db.add(a)
    b = db.get(Business, body.business_id)
    if body.next_action:
        b.next_action = body.next_action[:500]
    db.commit()
    db.refresh(a)
    return {"id": a.id}


@router.get("/plans", tags=["money"])
def sales_plans(product_line: str = "STANDALONE", _user: str = Depends(require_user), db=Depends(get_db)):
    plans = db.scalars(
        select(Plan).where(Plan.product_line == product_line.upper(), Plan.active.is_(True)).order_by(Plan.sort_order)
    ).all()
    out = []
    for p in plans:
        prices = db.scalars(select(PlanPrice).where(PlanPrice.plan_id == p.id, PlanPrice.valid_to.is_(None))).all()
        feats = db.scalars(select(PlanFeature).where(PlanFeature.plan_id == p.id)).all()
        out.append(
            {
                "id": p.id,
                "code": p.code,
                "name": p.name,
                "description": p.description,
                "billing_period": p.billing_period,
                "prices": [{"currency": x.currency, "amount": x.amount} for x in prices],
                "features": [
                    {"key": f.feature_key, "label": f.label, "included": f.included, "limit": f.limit_value}
                    for f in feats
                ],
            }
        )
    return {"plans": out}


@router.post("/proposals", tags=["money"])
def sales_create_proposal(body: ProposalBody, _user: str = Depends(require_user), db=Depends(get_db)):
    b = db.get(Business, body.business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    items = body.line_items
    if body.plan_id and not items:
        plan = db.get(Plan, body.plan_id)
        price = db.scalar(
            select(PlanPrice).where(
                PlanPrice.plan_id == body.plan_id,
                PlanPrice.currency == body.currency.upper(),
                PlanPrice.valid_to.is_(None),
            )
        )
        if not plan or not price:
            raise HTTPException(422, "Plan/price not found for currency")
        items = [{"name": plan.name, "qty": 1, "amount": price.amount}]
    prop = create_proposal(
        db,
        b,
        title=body.title,
        currency=body.currency,
        line_items=items,
        discount_amount=body.discount_amount,
        discount_reason=body.discount_reason,
        tax_rate=body.tax_rate,
        tax_label=body.tax_label,
        plan_id=body.plan_id,
        terms_url=body.terms_url,
        expires_days=body.expires_days,
    )
    return {
        "id": prop.id,
        "reference": prop.reference,
        "status": prop.status,
        "total": prop.total,
        "currency": prop.currency,
        "expires_at": _iso(prop.expires_at),
    }


@router.get("/proposals", tags=["money"])
def sales_list_proposals(business_id: Optional[int] = None, _user: str = Depends(require_user), db=Depends(get_db)):
    stmt = select(Proposal).order_by(Proposal.id.desc())
    if business_id:
        stmt = stmt.where(Proposal.business_id == business_id)
    rows = db.scalars(stmt.limit(100)).all()
    return {
        "proposals": [
            {
                "id": p.id,
                "business_id": p.business_id,
                "reference": p.reference,
                "title": p.title,
                "status": p.status,
                "total": p.total,
                "currency": p.currency,
                "expires_at": _iso(p.expires_at),
            }
            for p in rows
        ]
    }


@router.post("/proposals/{proposal_id}/send", tags=["money"])
def sales_send_proposal(proposal_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.automation import on_proposal_sent

    p = db.get(Proposal, proposal_id)
    if not p:
        raise HTTPException(404, "Proposal not found")
    p.status = "sent"
    p.sent_at = datetime.now(timezone.utc)
    db.add(
        Activity(
            business_id=p.business_id,
            activity_type="proposal_sent",
            summary=f"Proposal {p.reference} sent",
            outcome=f"{p.total} {p.currency}",
        )
    )
    b = db.get(Business, p.business_id)
    actor = get_user_by_email(db, _user)
    if b:
        on_proposal_sent(db, b, actor_id=actor.id if actor else None)
    db.commit()
    return {"ok": True, "status": p.status}


@router.post("/invoices", tags=["money"])
def sales_create_invoice(body: InvoiceBody, _user: str = Depends(require_user), db=Depends(get_db)):
    prop = db.get(Proposal, body.proposal_id)
    if not prop:
        raise HTTPException(404, "Proposal not found")
    # When AppointHive bridge is connected, STANDALONE card PSP (Stripe/PayPal) must use BE pay URL.
    # Manual / Payoneer / Skrill invoices stay available for bank-instruction / multi-link + QR flows.
    biz = db.get(Business, prop.business_id)
    provider = (body.provider or "manual").strip().lower()
    if biz and (biz.product_line or "STANDALONE") == "STANDALONE" and provider in ("stripe", "paypal"):
        from app.services.booking_engine.connect import be_connection_public

        conn = be_connection_public(db=db)
        if conn.get("connected"):
            raise HTTPException(
                409,
                detail={
                    "error": "AppointHive connected — use Send to delivery for Stripe/PayPal, or choose Manual/Payoneer/Skrill for local pay links",
                    "use": "/api/sales/be/send-to-delivery",
                },
            )
    owner = db.scalar(select(User).where(User.email == _user.lower()))
    inv = create_invoice_from_proposal(db, prop, provider=body.provider, actor_id=owner.id if owner else None)
    return {
        "id": inv.id,
        "number": inv.number,
        "status": inv.status,
        "provider": inv.provider,
        "hosted_url": inv.hosted_url,
        "pay_instructions": inv.pay_instructions,
        "total": inv.total,
        "currency": inv.currency,
        "is_test_mode": inv.is_test_mode,
        "expires_at": _iso(inv.expires_at),
    }


@router.get("/invoices", tags=["money"])
def sales_list_invoices(
    business_id: Optional[int] = None,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    stmt = select(Invoice).order_by(Invoice.id.desc()).limit(200)
    if business_id:
        stmt = stmt.where(Invoice.business_id == int(business_id))
    rows = db.scalars(stmt).all()
    biz_ids = {i.business_id for i in rows if i.business_id}
    names = {}
    if biz_ids:
        for b in db.scalars(select(Business).where(Business.id.in_(biz_ids))).all():
            names[b.id] = b.name or f"#{b.id}"
    return {
        "invoices": [
            {
                "id": i.id,
                "number": i.number,
                "business_id": i.business_id,
                "business_name": names.get(i.business_id) or (f"#{i.business_id}" if i.business_id else "—"),
                "status": i.status,
                "provider": i.provider,
                "total": i.total,
                "currency": i.currency,
                "hosted_url": i.hosted_url,
                "pay_instructions": i.pay_instructions,
                "is_test_mode": i.is_test_mode,
                "expires_at": _iso(i.expires_at),
                "paid_at": _iso(i.paid_at),
            }
            for i in rows
        ]
    }


@router.post("/invoices/{invoice_id}/confirm-paid", tags=["money"])
def sales_confirm_paid(invoice_id: int, body: ConfirmPayBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_owner_for_money

    owner = get_user_by_email(db, _user)
    require_owner_for_money(owner)
    pay = confirm_manual_payment(db, invoice_id, actor_id=owner.id if owner else None, provider_ref=body.provider_ref)
    return {
        "payment_id": pay.id,
        "amount": pay.amount,
        "currency": pay.currency,
        "status": pay.status,
        "is_test_mode": pay.is_test_mode,
    }


class VoidInvoiceBody(BaseModel):
    reason: str = ""


@router.post("/invoices/{invoice_id}/void", tags=["money"])
def sales_void_invoice(invoice_id: int, body: VoidInvoiceBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_owner_for_money

    owner = get_user_by_email(db, _user)
    require_owner_for_money(owner)
    inv = void_invoice(db, invoice_id, actor_id=owner.id if owner else None, reason=body.reason or "")
    return {
        "id": inv.id,
        "number": inv.number,
        "status": inv.status,
        "provider": inv.provider,
        "total": inv.total,
        "currency": inv.currency,
    }


@router.get("/payments", tags=["money"])
def sales_payments(_user: str = Depends(require_user), db=Depends(get_db)):
    rows = db.scalars(select(Payment).order_by(Payment.id.desc()).limit(200)).all()
    return {
        "payments": [
            {
                "id": p.id,
                "business_id": p.business_id,
                "invoice_id": p.invoice_id,
                "amount": p.amount,
                "currency": p.currency,
                "status": p.status,
                "provider": p.provider,
                "paid_at": _iso(p.paid_at),
                "is_test_mode": p.is_test_mode,
            }
            for p in rows
        ]
    }


@router.get("/payments/export.csv", tags=["money"])
def sales_payments_export(_user: str = Depends(require_user), db=Depends(get_db)):
    import csv
    import io

    from fastapi.responses import StreamingResponse

    rows = db.scalars(select(Payment).order_by(Payment.id.asc())).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "business_id", "invoice_id", "amount", "currency", "status", "provider", "paid_at", "is_test_mode"])
    for p in rows:
        w.writerow([p.id, p.business_id, p.invoice_id, p.amount, p.currency, p.status, p.provider, _iso(p.paid_at), p.is_test_mode])
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=payments.csv"})


@router.get("/compliance/{country_code}", tags=["compliance"])
def sales_compliance(country_code: str, _user: str = Depends(require_user), db=Depends(get_db)):
    pack = db.scalar(select(CompliancePack).where(CompliancePack.country_code == country_code.upper()))
    if not pack:
        return {
            "country_code": country_code.upper(),
            "title": "No pack yet",
            "bullets_md": "Add a compliance pack in Settings. Not legal advice.",
            "enforce": False,
            "counsel_reviewed": False,
        }
    return {
        "country_code": pack.country_code,
        "title": pack.title,
        "bullets_md": pack.bullets_md,
        "required_fields": json.loads(pack.required_fields_json or "[]"),
        "enforce": pack.enforce,
        "counsel_reviewed": bool(pack.counsel_reviewed_at),
        "disclaimer": "Not legal advice. Confirm with counsel before enforce mode.",
    }


@router.get("/suppressions", tags=["compliance"])
def sales_suppressions(_user: str = Depends(require_user), db=Depends(get_db)):
    rows = db.scalars(select(Suppression).order_by(Suppression.id.desc()).limit(500)).all()
    return {"suppressions": [{"id": s.id, "kind": s.kind, "value": s.value, "reason": s.reason} for s in rows]}


@router.post("/suppressions", tags=["compliance"])
def sales_add_suppression(kind: str, value: str, reason: str = "", _user: str = Depends(require_user), db=Depends(get_db)):
    if kind not in ("email", "phone", "domain"):
        raise HTTPException(422, "kind must be email|phone|domain")
    s = Suppression(kind=kind, value=value.strip().lower(), reason=reason or "")
    db.add(s)
    db.commit()
    return {"id": s.id}


@router.get("/settings", tags=["settings"])
def sales_settings(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.automation import ig_outreach_quota

    rows = db.scalars(select(AppSetting)).all()
    return {
        "settings": {r.key: r.value for r in rows},
        "providers": provider_status(),
        "ig_outreach_quota": ig_outreach_quota(db),
    }


# Owner-writable keys via generic PUT (secrets + signature use dedicated endpoints).
_SETTINGS_PUT_ALLOW = frozenset(
    {
        "saas_enabled",
        "contact_queue_mode",
        "won_on",
        "default_currency",
        "default_timezone",
        "demo_data_enabled",
        "currency_by_country",
        "tax_rate_AU",
        "tax_label_AU",
        "ig_soft_dm_daily_cap",
        "ig_ready_wait_days",
        "scan_booking_limit",
        "scan_booking_chunk",
        "follow_up_reminders.email_enabled",
        "follow_up_reminders.push_enabled",
    }
)


@router.put("/settings/{key}", tags=["settings"])
def sales_put_setting(key: str, value: str, _user: str = Depends(require_user), db=Depends(get_db)):
    owner = db.scalar(select(User).where(User.email == _user.lower()))
    if owner and owner.role != "owner":
        raise HTTPException(403, "Only Owner can change settings")
    if key.startswith("pay.") or key.startswith("mail.") or key.startswith("be."):
        raise HTTPException(422, "Use the dedicated settings endpoint for this key")
    if key in ("email_signature_text", "email_signature_include_logo", "brand_logo_url"):
        raise HTTPException(422, "Use /api/sales/email-signature or /api/sales/brand-logo")
    if key not in _SETTINGS_PUT_ALLOW:
        raise HTTPException(422, f"Unknown or non-writable setting key: {key}")
    store_value = value
    if key == "ig_soft_dm_daily_cap":
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError) as e:
            raise HTTPException(422, "ig_soft_dm_daily_cap must be an integer 0–100") from e
        if n < 0 or n > 100:
            raise HTTPException(422, "ig_soft_dm_daily_cap must be an integer 0–100")
        store_value = str(n)
    if key == "ig_ready_wait_days":
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError) as e:
            raise HTTPException(422, "ig_ready_wait_days must be an integer 0–14") from e
        if n < 0 or n > 14:
            raise HTTPException(422, "ig_ready_wait_days must be an integer 0–14")
        store_value = str(n)
    if key == "scan_booking_limit":
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError) as e:
            raise HTTPException(422, "scan_booking_limit must be an integer 1–200") from e
        if n < 1 or n > 200:
            raise HTTPException(422, "scan_booking_limit must be an integer 1–200")
        store_value = str(n)
    if key == "scan_booking_chunk":
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError) as e:
            raise HTTPException(422, "scan_booking_chunk must be an integer 1–50") from e
        if n < 1 or n > 50:
            raise HTTPException(422, "scan_booking_chunk must be an integer 1–50")
        store_value = str(n)
    if key in ("follow_up_reminders.email_enabled", "follow_up_reminders.push_enabled"):
        store_value = "true" if str(value).strip().lower() in ("1", "true", "yes", "on") else "false"
    row = db.scalar(select(AppSetting).where(AppSetting.key == key))
    if not row:
        row = AppSetting(key=key, value=store_value)
        db.add(row)
    else:
        row.value = store_value
    db.commit()
    return {"key": key, "value": store_value}


@router.get("/search", tags=["pipeline"])
def sales_search(q: str, _user: str = Depends(require_user), db=Depends(get_db)):
    like = f"%{q.strip()}%"
    if len(q.strip()) < 2:
        return {"prospects": [], "tasks": [], "invoices": []}
    prospects = db.scalars(
        select(Business).where(or_(Business.name.ilike(like), Business.email.ilike(like), Business.city.ilike(like))).limit(20)
    ).all()
    tasks = db.scalars(select(Task).where(Task.title.ilike(like)).limit(10)).all()
    invoices = db.scalars(select(Invoice).where(Invoice.number.ilike(like)).limit(10)).all()
    return {
        "prospects": [{"id": b.id, "name": b.name, "city": b.city} for b in prospects],
        "tasks": [{"id": t.id, "title": t.title, "business_id": t.business_id} for t in tasks],
        "invoices": [{"id": i.id, "number": i.number, "status": i.status} for i in invoices],
    }


@router.post("/prospects/{business_id}/discovery", tags=["pipeline"])
def sales_discovery(business_id: int, payload: dict[str, Any], _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.automation import on_discovery_saved

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    note = DiscoveryNote(business_id=business_id)
    for field in (
        "existing_system",
        "current_workflow",
        "painful_issue",
        "frequency_impact",
        "desired_outcome",
        "buying_authority",
        "purchase_timing",
        "switching_concerns",
        "required_capabilities",
        "call_notes",
        "next_action",
    ):
        if field in payload:
            setattr(note, field, str(payload[field] or ""))
    db.add(note)
    actor = get_user_by_email(db, _user)
    on_discovery_saved(
        db,
        b,
        actor_id=actor.id if actor else None,
        painful_issue=str(payload.get("painful_issue") or ""),
    )
    db.commit()
    return {"id": note.id, "reranked": True}


@router.post("/prospects/{business_id}/demo", tags=["pipeline"])
def sales_demo(business_id: int, payload: dict[str, Any], _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.automation import on_demo_saved

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    note = DemoNote(business_id=business_id, demo_at=_parse_dt(payload.get("demo_at")))
    for field in (
        "outcome",
        "features_demonstrated",
        "prospect_reaction",
        "unresolved_concerns",
        "product_gaps",
        "agreed_next_step",
        "call_notes",
    ):
        if field in payload:
            setattr(note, field, str(payload[field] or ""))
    db.add(note)
    actor = get_user_by_email(db, _user)
    on_demo_saved(db, b, actor_id=actor.id if actor else None, outcome=str(payload.get("outcome") or ""))
    db.commit()
    return {"id": note.id}


@router.get("/contacts/{business_id}", tags=["pipeline"])
def sales_contacts(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    rows = db.scalars(select(Contact).where(Contact.business_id == business_id)).all()
    return {
        "contacts": [
            {
                "id": c.id,
                "name": c.name,
                "role": c.role,
                "email": c.email,
                "phone": c.phone,
                "preferred_channel": c.preferred_channel,
                "verified": c.verified,
            }
            for c in rows
        ]
    }


@router.post("/contacts", tags=["pipeline"])
def sales_add_contact(payload: dict[str, Any], _user: str = Depends(require_user), db=Depends(get_db)):
    bid = int(payload.get("business_id") or 0)
    if not db.get(Business, bid):
        raise HTTPException(404, "Prospect not found")
    c = Contact(
        business_id=bid,
        name=str(payload.get("name") or "")[:200],
        role=str(payload.get("role") or "")[:120],
        email=str(payload.get("email") or "")[:320],
        phone=str(payload.get("phone") or "")[:100],
        preferred_channel=str(payload.get("preferred_channel") or "")[:40],
        verified=bool(payload.get("verified")),
        notes=str(payload.get("notes") or ""),
    )
    db.add(c)
    db.commit()
    return {"id": c.id}


class AcceptProposalBody(BaseModel):
    terms_accepted: bool = True


class RefundBody(BaseModel):
    amount: Optional[float] = None
    reason: str = ""


@router.post("/proposals/{proposal_id}/accept", tags=["money"])
def sales_accept_proposal(proposal_id: int, body: AcceptProposalBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.pipeline import get_stage, move_stage
    from app.services.authz import get_user_by_email

    p = db.get(Proposal, proposal_id)
    if not p:
        raise HTTPException(404, "Proposal not found")
    if not body.terms_accepted:
        raise HTTPException(422, "terms_accepted must be true")
    p.status = "accepted"
    p.accepted_at = datetime.now(timezone.utc)
    p.terms_accepted = True
    db.add(
        Activity(
            business_id=p.business_id,
            activity_type="proposal_accepted",
            summary=f"Proposal {p.reference} accepted",
            outcome=f"{p.total} {p.currency}",
        )
    )
    # Only auto-won on acceptance if setting says so
    setting = db.scalar(select(AppSetting).where(AppSetting.key == "won_on"))
    won_on = (setting.value if setting else "first_payment") or "first_payment"
    if won_on == "acceptance":
        b = db.get(Business, p.business_id)
        actor = get_user_by_email(db, _user)
        if b:
            won = get_stage(db, b.product_line or "STANDALONE", "won")
            if not won and (b.product_line or "") == "SAAS":
                won = get_stage(db, "SAAS", "subscribed")
            if won:
                move_stage(db, b, won.id, actor_id=actor.id if actor else None, note="Won on proposal acceptance", force=True)
                return {"ok": True, "status": p.status, "won": True}
    db.commit()
    return {"ok": True, "status": p.status, "won": False}


@router.post("/payments/{payment_id}/refund", tags=["money"])
def sales_refund(payment_id: int, body: RefundBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_owner_for_money
    from app.services.billing.service import record_refund

    owner = get_user_by_email(db, _user)
    require_owner_for_money(owner)
    refund = record_refund(
        db,
        payment_id,
        amount=body.amount,
        actor_id=owner.id if owner else None,
        reason=body.reason,
    )
    return {
        "payment_id": refund.id,
        "amount": refund.amount,
        "currency": refund.currency,
        "status": refund.status,
    }


@router.get("/prospects", tags=["pipeline"])
def sales_prospects(
    q: str = "",
    product_line: str = "",
    country: str = "",
    city: str = "",
    limit: int = 500,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    from app.services.authz import can_view_business, get_user_by_email
    from app.services.pipeline import stages_by_ids

    actor = get_user_by_email(db, _user)
    stmt = select(Business).where(or_(Business.archived.is_(False), Business.archived.is_(None)))
    if product_line:
        stmt = stmt.where(Business.product_line == product_line.upper())
    if country:
        stmt = stmt.where(Business.country.ilike(country))
    if city:
        stmt = stmt.where(Business.city.ilike(city))
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Business.name.ilike(like), Business.email.ilike(like), Business.city.ilike(like)))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = [
        b
        for b in db.scalars(stmt.order_by(Business.updated_at.desc()).limit(min(limit, 2000))).all()
        if can_view_business(actor, b)
    ]

    stages_by_id = stages_by_ids(db, [b.pipeline_stage_id for b in rows])
    out = []
    for b in rows:
        stage = stages_by_id.get(b.pipeline_stage_id) if b.pipeline_stage_id else None
        out.append(prospect_sales_dict(b, stage))
    return {"prospects": out, "sample_size": len(out), "total": int(total)}


@router.get("/demos", tags=["tasks"])
def sales_demos(limit: int = 50, _user: str = Depends(require_user), db=Depends(get_db)):
    rows = db.scalars(select(DemoNote).order_by(DemoNote.id.desc()).limit(min(limit, 200))).all()
    return {
        "demos": [
            {
                "id": d.id,
                "business_id": d.business_id,
                "demo_at": _iso(d.demo_at),
                "outcome": d.outcome,
                "agreed_next_step": d.agreed_next_step,
                "created_at": _iso(d.created_at),
            }
            for d in rows
        ]
    }


def _saas_mrr_by_currency(db) -> dict[str, float]:
    out: dict[str, float] = {}
    for b in db.scalars(select(Business).where(Business.product_line == "SAAS", Business.mrr.is_not(None))).all():
        cur = (b.currency or "USD").upper()
        out[cur] = round(out.get(cur, 0.0) + float(b.mrr or 0), 2)
    return out


@router.get("/reports/summary", tags=["settings"])
def sales_reports(product_line: str = "STANDALONE", _user: str = Depends(require_user), db=Depends(get_db)):
    from app.models import PipelineStage
    from app.services.metrics import collected_revenue, invoiced_outstanding, open_pipeline_and_forecast

    pl = product_line.upper()
    pipeline = open_pipeline_and_forecast(db, pl)
    lost = db.scalars(
        select(Business).where(Business.product_line == pl, Business.lost.is_(True))
    ).all()
    reasons: dict[str, int] = {}
    for b in lost:
        key = (b.lost_reason or b.outcome or "unspecified").strip() or "unspecified"
        reasons[key] = reasons.get(key, 0) + 1
    sources: dict[str, int] = {}
    score_bands = {"0-4": 0, "5-6": 0, "7-8": 0, "9-10": 0, "unscored": 0}
    funnel: list[dict[str, Any]] = []
    stages = list_stages(db, pl)
    for s in stages:
        n = db.scalar(select(func.count()).select_from(Business).where(Business.pipeline_stage_id == s.id)) or 0
        funnel.append({"slug": s.slug, "name": s.name, "count": int(n), "sort_order": s.sort_order})
    for b in db.scalars(select(Business).where(Business.product_line == pl)).all():
        src = (b.lead_source or "unknown").strip() or "unknown"
        sources[src] = sources.get(src, 0) + 1
        sc = b.score_override if b.score_override is not None else b.qualification_score
        if sc is None:
            score_bands["unscored"] += 1
        else:
            v = float(sc)
            if v < 5:
                score_bands["0-4"] += 1
            elif v < 7:
                score_bands["5-6"] += 1
            elif v < 9:
                score_bands["7-8"] += 1
            else:
                score_bands["9-10"] += 1
    won_stage = db.scalar(
        select(PipelineStage).where(
            PipelineStage.product_line == pl,
            PipelineStage.is_won.is_(True),
        )
    )
    lost_stage = db.scalar(
        select(PipelineStage).where(
            PipelineStage.product_line == pl,
            PipelineStage.is_lost.is_(True),
            PipelineStage.slug == "lost",
        )
    )
    won_n = (
        db.scalar(select(func.count()).select_from(Business).where(Business.pipeline_stage_id == won_stage.id))
        if won_stage
        else 0
    ) or 0
    lost_n = (
        db.scalar(select(func.count()).select_from(Business).where(Business.pipeline_stage_id == lost_stage.id))
        if lost_stage
        else 0
    ) or 0
    closed = int(won_n) + int(lost_n)
    discovery_n = db.scalar(select(func.count()).select_from(DiscoveryNote)) or 0
    contacted_n = (
        db.scalar(
            select(func.count())
            .select_from(Business)
            .where(Business.product_line == pl, Business.contacted.is_(True))
        )
        or 0
    )
    return {
        "product_line": pl,
        "pipeline": pipeline,
        "collected": collected_revenue(db),
        "invoiced_outstanding": invoiced_outstanding(db),
        "lost_reasons": reasons,
        "lost_reasons_n": len(lost),
        "lead_sources": sources,
        "score_bands": score_bands,
        "funnel": funnel,
        "engagement": {
            "contacted": int(contacted_n),
            "discovery_notes": int(discovery_n),
            "proposals": db.scalar(select(func.count()).select_from(Proposal)) or 0,
            "invoices_open": db.scalar(select(func.count()).select_from(Invoice).where(Invoice.status == "open")) or 0,
        },
        "saas_mrr": {
            "by_currency": _saas_mrr_by_currency(db),
            "trialing": db.scalar(
                select(func.count())
                .select_from(Business)
                .where(Business.product_line == "SAAS", Business.trial_ends_at.is_not(None))
            )
            or 0,
            "with_mrr": db.scalar(
                select(func.count()).select_from(Business).where(Business.product_line == "SAAS", Business.mrr.is_not(None))
            )
            or 0,
            "note": "MRR is manually tracked on SaaS prospects until subscription billing is wired",
        },
        "win_rate": {
            "won": int(won_n),
            "lost": int(lost_n),
            "rate": (int(won_n) / closed) if closed else None,
            "sample_size": closed,
            "note": "Avoid relying on % when n < 10",
        },
    }


@router.get("/contact-queue/meta", tags=["pipeline"])
def sales_contact_queue_meta(
    product_line: str = "STANDALONE",
    mode: str = "",
    country: str = "",
    city: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Cheap count + max_updated_at fingerprint for client list-cache gating."""
    from app.services.automation import contact_queue_meta
    from app.services.read_cache import TTL_CQ_META_S, get_or_set

    pl = product_line.upper()
    mode_s = (mode or "").strip()
    country_s = (country or "").strip()
    city_s = (city or "").strip()
    key = f"cqmeta:{pl}:{mode_s or 'default'}:{country_s}:{city_s}"
    return get_or_set(
        key,
        TTL_CQ_META_S,
        lambda: contact_queue_meta(
            db,
            product_line=pl,
            mode=mode_s or None,
            country=country_s or None,
            city=city_s or None,
        ),
    )


def _cq_is_engaged(lead: dict) -> bool:
    if lead.get("engaged"):
        return True
    stage = lead.get("stage") or {}
    return (stage.get("slug") or "") == "engaged"


def _cq_is_not_engaged(lead: dict) -> bool:
    if lead.get("not_engaged"):
        return True
    if str(lead.get("follow_up_kind") or "").strip().lower() == "not_engaged":
        return True
    stage = lead.get("stage") or {}
    return (stage.get("slug") or "") == "not_engaged"


def _cq_is_lined_up(lead: dict) -> bool:
    """Promoted ready but not yet sendable (warm wait / follow-back)."""
    if not lead.get("ready_for_contact"):
        return False
    if _cq_contacted_like(lead):
        return False
    if lead.get("cannot_contact") or lead.get("already_connected") or lead.get("has_booking"):
        return False
    if lead.get("ig_awaiting_follow_back"):
        return True
    wait = lead.get("ig_ready_wait") or {}
    if wait.get("applies") and wait.get("unlocked") is False:
        return True
    if lead.get("can_message") is False:
        reason = str(lead.get("can_message_reason") or "").lower()
        if "daily" in reason or "cap" in reason or "quota" in reason:
            return False
        return True
    return False


def _cq_contacted_like(lead: dict) -> bool:
    return bool(
        lead.get("contacted")
        or lead.get("email_sent")
        or lead.get("whatsapp_sent")
        or lead.get("instagram_sent")
    )


def _cq_follow_bucket(lead: dict) -> str:
    """Mirror web Contacted timing buckets for mobile tab filtering."""
    from datetime import date as date_cls

    kind = str(lead.get("follow_up_kind") or "").strip().lower()
    due_raw = (lead.get("next_follow_up_at") or "").strip()
    last_raw = (lead.get("last_contacted_at") or "").strip()
    today = datetime.now(timezone.utc).date().isoformat()

    def _day(iso: str) -> str:
        return iso[:10] if iso else ""

    due = _day(due_raw)
    last = _day(last_raw)
    due_passed = bool(due and due <= today)
    is_plus7 = kind in ("plus7", "plus_7", "+7")

    if kind == "call_today" and not due_passed:
        return "today"
    if kind == "ladder_complete":
        return "sent"
    if due and not due_passed:
        return "today" if last == today else "sent"
    if due_passed:
        return "plus7" if is_plus7 else "plus3"
    if last:
        try:
            since = (date_cls.fromisoformat(today) - date_cls.fromisoformat(last)).days
        except Exception:
            since = -1
        if since >= 3:
            return "plus7" if is_plus7 else "plus3"
        if last == today:
            return "today"
        return "sent"
    return "sent"


def _parse_sent_channels(sent_channels: str) -> set[str]:
    raw = {
        c.strip().lower()
        for c in (sent_channels or "").replace(";", ",").split(",")
        if c.strip()
    }
    out: set[str] = set()
    for c in raw:
        if c in ("whatsapp", "wa"):
            out.add("whatsapp")
        elif c in ("instagram", "ig"):
            out.add("instagram")
        elif c == "email":
            out.add("email")
    return out


def _cq_sent_channel_ok(lead: dict, chans: set[str]) -> bool:
    if not chans:
        return True
    if "whatsapp" in chans and lead.get("whatsapp_sent"):
        return True
    if "instagram" in chans and lead.get("instagram_sent"):
        return True
    if "email" in chans and lead.get("email_sent"):
        return True
    return False


def _filter_contact_queue_leads(
    leads: list,
    *,
    tab: str = "",
    sent_channels: str = "",
) -> list:
    """Optional server-side tab / sent-channel filter for mobile clients."""
    tab = (tab or "").strip().lower()
    chans = _parse_sent_channels(sent_channels)
    apply_sent = bool(chans) and tab in ("", "all", "contacted")

    out = []
    for lead in leads:
        engaged = _cq_is_engaged(lead)
        not_engaged = _cq_is_not_engaged(lead)

        if tab == "engaged":
            if engaged:
                out.append(lead)
            continue
        if tab == "not_engaged":
            if not_engaged and not engaged:
                out.append(lead)
            continue
        if engaged and tab not in ("", "all"):
            continue
        if not_engaged and tab not in ("", "all"):
            continue

        if tab == "selected":
            if not (
                lead.get("marked_for_contact")
                and not lead.get("ready_for_contact")
                and not _cq_contacted_like(lead)
                and not lead.get("cannot_contact")
                and not lead.get("already_connected")
                and not lead.get("has_booking")
            ):
                continue
        elif tab in ("ready", "lined_up"):
            if not (
                lead.get("ready_for_contact")
                and not _cq_contacted_like(lead)
                and not lead.get("cannot_contact")
                and not lead.get("already_connected")
                and not lead.get("has_booking")
            ):
                continue
            lined = _cq_is_lined_up(lead)
            if tab == "lined_up" and not lined:
                continue
            if tab == "ready" and lined:
                continue
        elif tab == "contacted":
            if engaged or not _cq_contacted_like(lead):
                continue
            if lead.get("cannot_contact") or lead.get("already_connected"):
                continue
            if _cq_follow_bucket(lead) not in ("today", "sent"):
                continue
        elif tab == "plus3":
            if engaged or not _cq_contacted_like(lead) or _cq_follow_bucket(lead) != "plus3":
                continue
        elif tab == "plus7":
            if engaged or not _cq_contacted_like(lead) or _cq_follow_bucket(lead) != "plus7":
                continue
        elif tab == "cannot":
            if not lead.get("cannot_contact"):
                continue
        elif tab == "connected":
            if not lead.get("already_connected"):
                continue
        elif tab == "booking":
            if not lead.get("has_booking"):
                continue
        elif tab and tab != "all":
            continue

        if apply_sent and _cq_contacted_like(lead) and not _cq_sent_channel_ok(lead, chans):
            continue
        out.append(lead)
    return out


def _sales_contact_queue_payload(
    db,
    *,
    product_line: str = "STANDALONE",
    limit: int = 2000,
    mode: str = "",
    country: str = "",
    city: str = "",
    tab: str = "",
    sent_channels: str = "",
) -> dict:
    """Ranked CQ payload. Unscoped results share a TTL cache with geo-counts (web+mobile)."""
    import copy

    from app.services.automation import rank_contact_queue
    from app.services.read_cache import TTL_CQ_UNIVERSE_S, get_or_set

    pl = product_line.upper()
    mode_s = (mode or "").strip()
    country_s = (country or "").strip()
    city_s = (city or "").strip()
    mode_arg = mode_s or None

    if not country_s and not city_s:
        # Shared universe: always rank full set (limit<=0); slice after cache hit.
        cache_key = f"cquniverse:{pl}:{mode_s or 'default'}"

        def _load():
            return rank_contact_queue(
                db,
                product_line=pl,
                limit=0,
                mode=mode_arg,
                country=None,
                city=None,
            )

        data = copy.deepcopy(get_or_set(cache_key, TTL_CQ_UNIVERSE_S, _load))
        lim = int(limit or 0)
        if lim > 0:
            leads = data.get("leads") or []
            if len(leads) > lim:
                data = {**data, "leads": leads[:lim], "sample_size": lim}
    else:
        data = rank_contact_queue(
            db,
            product_line=pl,
            limit=limit,
            mode=mode_arg,
            country=country_s or None,
            city=city_s or None,
        )

    tab_f = (tab or "").strip().lower()
    sent_f = (sent_channels or "").strip()
    if tab_f or sent_f:
        leads = data.get("leads") or []
        filtered = _filter_contact_queue_leads(leads, tab=tab_f, sent_channels=sent_f)
        data = {
            **data,
            "leads": filtered,
            "sample_size": len(filtered),
            "tab": tab_f or "all",
            "sent_channels": sent_f,
        }
    return data


@router.get("/contact-queue", tags=["pipeline"])
def sales_contact_queue(
    product_line: str = "STANDALONE",
    limit: int = 2000,
    mode: str = "",
    country: str = "",
    city: str = "",
    tab: str = "",
    sent_channels: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Ranked contact queue. Optional mobile filters: tab (selected|lined_up|ready|…), sent_channels (wa,ig,email)."""
    return _sales_contact_queue_payload(
        db,
        product_line=product_line,
        limit=limit,
        mode=mode,
        country=country,
        city=city,
        tab=tab,
        sent_channels=sent_channels,
    )


@router.get("/contact-queue/lined-up", tags=["pipeline"])
def sales_contact_queue_lined_up(
    product_line: str = "STANDALONE",
    limit: int = 2000,
    mode: str = "",
    country: str = "",
    city: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Mobile: Lined up tab — promoted but waiting (warm unlock / follow-back)."""
    return _sales_contact_queue_payload(
        db,
        product_line=product_line,
        limit=limit,
        mode=mode,
        country=country,
        city=city,
        tab="lined_up",
    )


@router.get("/contact-queue/ready", tags=["pipeline"])
def sales_contact_queue_ready(
    product_line: str = "STANDALONE",
    limit: int = 2000,
    mode: str = "",
    country: str = "",
    city: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Mobile: Ready to contact tab — unlocked / sendable cold messages only."""
    return _sales_contact_queue_payload(
        db,
        product_line=product_line,
        limit=limit,
        mode=mode,
        country=country,
        city=city,
        tab="ready",
    )


def _cq_is_discovered(lead: dict) -> bool:
    """Mirror Discover fresh pool (not To contact / Contacted / parks)."""
    if lead.get("archived") or lead.get("lost"):
        return False
    if lead.get("marked_for_contact"):
        return False
    if _cq_contacted_like(lead):
        return False
    if lead.get("has_booking") or lead.get("already_connected") or lead.get("cannot_contact"):
        return False
    return True


_GEO_COUNT_BUCKETS = (
    "discovered",
    "selected",
    "lined_up",
    "ready",
    "contacted",
    "plus3",
    "plus7",
    "not_engaged",
    "engaged",
    "booking",
    "cannot",
    "connected",
)


@router.get("/contact-queue/geo-counts", tags=["pipeline"])
def sales_contact_queue_geo_counts(
    product_line: str = "STANDALONE",
    limit: int = 5000,
    mode: str = "",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """At-a-glance contact counts by country × city × Contact queue / Discover bucket.

    Counts only — click-through uses the same tab filters as Contact queue.
    """
    data = _sales_contact_queue_payload(
        db,
        product_line=product_line,
        limit=max(1, min(int(limit or 5000), 10000)),
        mode=mode,
    )
    leads = data.get("leads") or []
    cq_tabs = [b for b in _GEO_COUNT_BUCKETS if b != "discovered"]
    zero = {b: 0 for b in _GEO_COUNT_BUCKETS}
    by_geo: dict[tuple[str, str], dict[str, int]] = {}

    for lead in leads:
        country = (lead.get("country") or "").strip() or "—"
        city = (lead.get("city") or "").strip() or "—"
        key = (country, city)
        row = by_geo.get(key)
        if row is None:
            row = dict(zero)
            by_geo[key] = row
        if _cq_is_discovered(lead):
            row["discovered"] += 1
        # Independent tab filters — same rules as Contact queue / mobile tab=…
        for tab in cq_tabs:
            if _filter_contact_queue_leads([lead], tab=tab):
                row[tab] += 1

    rows = []
    totals = dict(zero)
    for (country, city), counts in sorted(
        by_geo.items(), key=lambda kv: (kv[0][0].lower(), kv[0][1].lower())
    ):
        if not any(counts.values()):
            continue
        item = {"country": country, "city": city, **counts}
        rows.append(item)
        for b in _GEO_COUNT_BUCKETS:
            totals[b] += counts[b]

    return {
        "product_line": (product_line or "STANDALONE").upper(),
        "mode": data.get("mode") or "",
        "buckets": list(_GEO_COUNT_BUCKETS),
        "rows": rows,
        "totals": totals,
        "sample_size": len(leads),
    }


@router.post("/prospects/auto-setup", tags=["pipeline"])
def sales_auto_setup_prospects(_user: str = Depends(require_user), db=Depends(get_db)):
    """Backfill product_line, currency, stage, and follow-up tasks for all prospects."""
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    result = backfill_prospect_stages(db)
    db.commit()
    return {"ok": True, **result}


@router.post("/prospects/backfill-due-plus3", tags=["pipeline"])
def sales_backfill_due_plus3(
    product_line: str = "STANDALONE",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Move already-due Contacted leads into Follow-up +3 (kind + pipeline column).

    Also idempotently seeds missing Day 3 / Day 7 follow-up templates for live DBs.
    Skips plus7 / ladder_complete. Safe one-shot for legacy Contacted cards.
    """
    from app.main import seed_default_templates
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import backfill_due_contacted_to_plus3

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    pl = (product_line or "STANDALONE").strip().upper() or "STANDALONE"
    templates = seed_default_templates(db, commit=False)
    result = backfill_due_contacted_to_plus3(
        db, product_line=pl, actor_id=actor.id if actor else None
    )
    return {**result, "templates": templates}


@router.post("/prospects/demote-plus7-missing-plus3", tags=["pipeline"])
def sales_demote_plus7_missing_plus3(
    product_line: str = "STANDALONE",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Plus7 leads with no +3 confirm-sent evidence → Follow-up +3 (kind + column).

    Safe one-shot cleanup when calendar age wrongly left kind=plus7 without a +3 send.
    Leaves legitimate plus7 (2+ confirms) and ladder_complete alone.
    """
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import demote_plus7_missing_plus3_send

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    pl = (product_line or "STANDALONE").strip().upper() or "STANDALONE"
    return demote_plus7_missing_plus3_send(
        db, product_line=pl, actor_id=actor.id if actor else None
    )


@router.post("/prospects/backfill-follow-up-sent-flags", tags=["pipeline"])
def sales_backfill_follow_up_sent_flags(
    product_line: str = "STANDALONE",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Set follow_up_3_sent / follow_up_7_sent from existing ladder evidence.

    For leads that already sent +3/+7 before flags existed. Never clears true flags.
    """
    from app.services.authz import get_user_by_email, require_role
    from app.services.automation import backfill_follow_up_sent_flags

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    pl = (product_line or "STANDALONE").strip().upper() or "STANDALONE"
    return backfill_follow_up_sent_flags(db, product_line=pl)


@router.post("/templates/ensure-defaults", tags=["pipeline"])
def sales_ensure_default_templates(_user: str = Depends(require_user), db=Depends(get_db)):
    """Idempotent seed of soft openers + Day 3 / Day 7 follow-up templates (live-safe)."""
    from app.main import seed_default_templates
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    result = seed_default_templates(db, commit=True)
    return {"ok": True, **result}


@router.post("/prospects/normalize-currency", tags=["pipeline"])
def sales_normalize_currency(
    from_currency: str = "AUD",
    to_currency: str = "USD",
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Bulk-set prospect currencies.

    - from_currency=AUD (etc.): only that code + blank → to_currency
    - from_currency=ALL|*: every prospect not already on to_currency → to_currency
    """
    from app.config import DEFAULT_CURRENCY
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    src = (from_currency or "AUD").strip().upper() or "AUD"
    dst = (to_currency or DEFAULT_CURRENCY or "USD").strip().upper() or "USD"
    convert_all = src in ("*", "ALL", "ANY")
    if not convert_all and len(src) != 3:
        raise HTTPException(422, "from_currency must be a 3-letter code or ALL")
    if len(dst) != 3:
        raise HTTPException(422, "to_currency must be a 3-letter code (e.g. USD)")
    rows = db.scalars(select(Business)).all()
    updated = 0
    kept = 0
    for b in rows:
        cur = (b.currency or "").strip().upper()
        if convert_all:
            match = cur != dst
        else:
            match = (not cur) or cur == src
        if match and cur != dst:
            b.currency = dst
            b.updated_at = datetime.now(timezone.utc)
            updated += 1
        else:
            kept += 1
    db.commit()
    return {
        "ok": True,
        "from_currency": "ALL" if convert_all else src,
        "to_currency": dst,
        "updated": updated,
        "kept": kept,
        "total": len(rows),
    }


@router.post("/demo-data/wipe", tags=["settings"])
def wipe_demo_data(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    rows = db.scalars(select(Business).where(Business.is_demo_data.is_(True))).all()
    n = 0
    for b in rows:
        db.delete(b)
        n += 1
    db.commit()
    return {"deleted": n}


class SavedViewBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    filters: dict[str, Any] = Field(default_factory=dict)


@router.get("/saved-views", tags=["settings"])
def list_saved_views(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email

    actor = get_user_by_email(db, _user)
    stmt = select(SavedView).order_by(SavedView.id.desc()).limit(100)
    if actor:
        stmt = select(SavedView).where(
            or_(SavedView.user_id == actor.id, SavedView.user_id.is_(None))
        ).order_by(SavedView.id.desc()).limit(100)
    rows = db.scalars(stmt).all()
    out = []
    for v in rows:
        try:
            filters = json.loads(v.filters_json or "{}")
        except Exception:
            filters = {}
        out.append(
            {
                "id": v.id,
                "name": v.name,
                "filters": filters,
                "user_id": v.user_id,
                "created_at": _iso(v.created_at),
            }
        )
    return {"views": out}


@router.post("/saved-views", tags=["settings"])
def create_saved_view(body: SavedViewBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    view = SavedView(
        user_id=actor.id if actor else None,
        name=body.name.strip()[:200],
        filters_json=json.dumps(body.filters or {}),
    )
    db.add(view)
    db.commit()
    db.refresh(view)
    return {"id": view.id, "name": view.name, "filters": body.filters or {}}


@router.delete("/saved-views/{view_id}", tags=["settings"])
def delete_saved_view(view_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    view = db.get(SavedView, view_id)
    if not view:
        raise HTTPException(404, "Saved view not found")
    if actor and view.user_id and view.user_id != actor.id and (actor.role or "") != "owner":
        raise HTTPException(403, "Cannot delete another user's saved view")
    db.delete(view)
    db.commit()
    return {"ok": True, "deleted": view_id}


# —— Ranking modes CRUD ——
class RankingModeBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: str = ""
    description: str = ""
    filter: dict = Field(default_factory=dict)
    boost: dict = Field(default_factory=dict)
    sort_order: int = 0
    active: bool = True


@router.get("/ranking-modes", tags=["settings"])
def list_ranking_modes(include_inactive: bool = False, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services import ranking_modes as rm

    return {"modes": rm.list_modes(db, active_only=not include_inactive)}


@router.post("/ranking-modes", tags=["settings"])
def create_ranking_mode(body: RankingModeBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services import ranking_modes as rm
    from app.models import ContactQueueMode

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    slug = (body.slug or rm.slugify(body.name)).strip()[:80]
    if db.scalar(select(ContactQueueMode).where(ContactQueueMode.slug == slug)):
        raise HTTPException(409, "Slug already exists")
    row = ContactQueueMode(
        slug=slug,
        name=body.name.strip()[:200],
        description=(body.description or "")[:2000],
        filter_json=json.dumps(body.filter or {}),
        boost_json=json.dumps(body.boost or {}),
        sort_order=int(body.sort_order or 0),
        active=bool(body.active),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return rm.mode_to_dict(row)


@router.put("/ranking-modes/{mode_id}", tags=["settings"])
def update_ranking_mode(mode_id: int, body: RankingModeBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services import ranking_modes as rm
    from app.models import ContactQueueMode

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    row = db.get(ContactQueueMode, mode_id)
    if not row:
        raise HTTPException(404, "Mode not found")
    slug = (body.slug or row.slug).strip()[:80]
    clash = db.scalar(select(ContactQueueMode).where(ContactQueueMode.slug == slug, ContactQueueMode.id != mode_id))
    if clash:
        raise HTTPException(409, "Slug already exists")
    row.slug = slug
    row.name = body.name.strip()[:200]
    row.description = (body.description or "")[:2000]
    row.filter_json = json.dumps(body.filter or {})
    row.boost_json = json.dumps(body.boost or {})
    row.sort_order = int(body.sort_order or 0)
    row.active = bool(body.active)
    db.commit()
    db.refresh(row)
    return rm.mode_to_dict(row)


@router.delete("/ranking-modes/{mode_id}", tags=["settings"])
def delete_ranking_mode(mode_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.models import ContactQueueMode

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    row = db.get(ContactQueueMode, mode_id)
    if not row:
        raise HTTPException(404, "Mode not found")
    if row.slug == "default":
        raise HTTPException(400, "Cannot delete the default mode — deactivate instead")
    db.delete(row)
    db.commit()
    return {"ok": True, "deleted": mode_id}


# —— Demo media library ——
class DemoAssetBody(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    kind: str = "link"
    url: str = ""
    notes: str = ""
    active: bool = True


def _demo_dict(a) -> dict:
    file_url = ""
    if a.url and str(a.url).startswith("http"):
        file_url = a.url
    elif a.file_path:
        file_url = f"/uploads/{a.file_path}"
    return {
        "id": a.id,
        "title": a.title,
        "kind": a.kind,
        "url": a.url or "",
        "file_path": a.file_path or "",
        "file_url": file_url,
        "notes": a.notes or "",
        "active": bool(a.active),
        "created_at": _iso(a.created_at),
    }


@router.get("/demo-assets", tags=["settings"])
def list_demo_assets(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.models import DemoAsset

    rows = db.scalars(select(DemoAsset).order_by(DemoAsset.id.desc())).all()
    return {"assets": [_demo_dict(a) for a in rows]}


@router.post("/demo-assets", tags=["settings"])
def create_demo_asset(body: DemoAssetBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.models import DemoAsset

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    kind = (body.kind or "link").lower()
    if kind not in ("link", "video", "file"):
        raise HTTPException(422, "kind must be link|video|file")
    a = DemoAsset(
        title=body.title.strip()[:300],
        kind=kind,
        url=(body.url or "").strip()[:2000],
        notes=(body.notes or "")[:4000],
        active=bool(body.active),
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    return _demo_dict(a)


@router.put("/demo-assets/{asset_id}", tags=["settings"])
def update_demo_asset(asset_id: int, body: DemoAssetBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.models import DemoAsset

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    a = db.get(DemoAsset, asset_id)
    if not a:
        raise HTTPException(404, "Asset not found")
    a.title = body.title.strip()[:300]
    a.kind = (body.kind or a.kind).lower()
    a.url = (body.url or "").strip()[:2000]
    a.notes = (body.notes or "")[:4000]
    a.active = bool(body.active)
    db.commit()
    db.refresh(a)
    return _demo_dict(a)


@router.delete("/demo-assets/{asset_id}", tags=["settings"])
def delete_demo_asset(asset_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.models import DemoAsset

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    a = db.get(DemoAsset, asset_id)
    if not a:
        raise HTTPException(404, "Asset not found")
    db.delete(a)
    db.commit()
    return {"ok": True, "deleted": asset_id}


@router.post("/demo-assets/upload", tags=["settings"])
async def upload_demo_asset(request: Request, _user: str = Depends(require_user), db=Depends(get_db)):
    """Multipart: title, notes, file. Local disk, Vercel Blob (BLOB_READ_WRITE_TOKEN), or optional S3."""
    from pathlib import Path
    import uuid
    from app.services.authz import get_user_by_email, require_role
    from app.services import storage as store
    from app.models import DemoAsset

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    form = await request.form()
    upload = form.get("file")
    if not upload or not hasattr(upload, "filename"):
        raise HTTPException(422, "file required")
    title = str(form.get("title") or upload.filename or "Demo video")[:300]
    notes = str(form.get("notes") or "")[:4000]
    raw = await upload.read()
    if len(raw) > 80 * 1024 * 1024:
        raise HTTPException(413, "File too large (max 80MB)")
    ext = Path(upload.filename or "demo.bin").suffix[:12] or ".bin"
    safe = f"demos/{uuid.uuid4().hex}{ext}"
    ctype = getattr(upload, "content_type", None) or "application/octet-stream"
    try:
        saved = store.save_bytes(safe, raw, content_type=ctype)
    except Exception as exc:
        raise HTTPException(500, f"Upload failed: {exc}") from exc
    a = DemoAsset(
        title=title,
        kind="video",
        url=saved.get("url") or "",
        file_path=saved.get("file_path") or safe,
        notes=notes,
        active=True,
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    return _demo_dict(a)


@router.post("/brand-logo", tags=["settings"])
async def upload_brand_logo(request: Request, _user: str = Depends(require_user), db=Depends(get_db)):
    """Owner: upload logo for email signatures. Stored under uploads/brand/ + AppSetting brand_logo_url."""
    from pathlib import Path
    import uuid
    from app.services.authz import get_user_by_email, require_role
    from app.services import storage as store

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    form = await request.form()
    upload = form.get("file")
    if not upload or not hasattr(upload, "filename"):
        raise HTTPException(422, "file required")
    raw = await upload.read()
    if len(raw) > 2 * 1024 * 1024:
        raise HTTPException(413, "Logo too large (max 2MB)")
    ctype = getattr(upload, "content_type", None) or "application/octet-stream"
    if not str(ctype).startswith("image/") and not str(upload.filename or "").lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".svg")):
        raise HTTPException(422, "Image file required")
    ext = Path(upload.filename or "logo.png").suffix[:12] or ".png"
    safe = f"brand/{uuid.uuid4().hex}{ext}"
    try:
        saved = store.save_bytes(safe, raw, content_type=ctype)
    except Exception as exc:
        raise HTTPException(500, f"Upload failed: {exc}") from exc
    url = saved.get("url") or f"/uploads/{safe}"
    row = db.scalar(select(AppSetting).where(AppSetting.key == "brand_logo_url"))
    if not row:
        row = AppSetting(key="brand_logo_url", value=url)
        db.add(row)
    else:
        row.value = url
    db.commit()
    return {"ok": True, "url": url}


@router.delete("/brand-logo", tags=["settings"])
def clear_brand_logo(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    row = db.scalar(select(AppSetting).where(AppSetting.key == "brand_logo_url"))
    if row:
        row.value = ""
        db.commit()
    return {"ok": True, "url": ""}


@router.get("/email-signature", tags=["settings"])
def get_email_signature(_user: str = Depends(require_user), db=Depends(get_db)):
    """Any signed-in user (Bearer or cookie): load signature for compose + Settings."""
    from app.services.email_signature import signature_payload

    return signature_payload(db)


@router.put("/email-signature", tags=["settings"])
def put_email_signature(body: EmailSignatureBody, _user: str = Depends(require_user), db=Depends(get_db)):
    """Owner: update email signature text and logo toggle via authenticated API."""
    from app.services.authz import get_user_by_email, require_role
    from app.services.email_signature import update_signature

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    try:
        payload = update_signature(db, text=body.text, include_logo=body.include_logo)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    return {"ok": True, **payload}


# —— Payment provider settings (Owner) ——
@router.get("/payment-settings", tags=["money"])
def get_payment_settings(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.secrets import payment_settings_public

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return {"settings": payment_settings_public(db=db), "providers": provider_status(db=db)}


class PaymentSettingBody(BaseModel):
    key: str
    value: str = ""


@router.put("/payment-settings", tags=["money"])
def put_payment_setting(body: PaymentSettingBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.secrets import PAY_SETTING_KEYS, payment_settings_public, store_setting_value

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    allowed = {k: secret for k, _, secret in PAY_SETTING_KEYS}
    if body.key not in allowed:
        raise HTTPException(422, "Unknown payment setting key")
    store_setting_value(db, body.key, body.value or "", secret=bool(allowed[body.key]))
    db.commit()
    return {"ok": True, "settings": payment_settings_public(db=db)}


class PaymentSettingsBulkBody(BaseModel):
    settings: dict[str, str] = Field(default_factory=dict)


@router.put("/payment-settings/bulk", tags=["money"])
def put_payment_settings_bulk(body: PaymentSettingsBulkBody, _user: str = Depends(require_user), db=Depends(get_db)):
    """Save many payment keys from the configure form. Empty string clears DB override."""
    from app.services.authz import get_user_by_email, require_role
    from app.services.secrets import PAY_SETTING_KEYS, payment_settings_public, store_setting_value

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    allowed = {k: secret for k, _, secret in PAY_SETTING_KEYS}
    saved = []
    for key, value in (body.settings or {}).items():
        if key not in allowed:
            raise HTTPException(422, f"Unknown payment setting key: {key}")
        # Skip blank secret fields so we don't wipe existing secrets when form leaves password empty
        if allowed[key] and not str(value or "").strip():
            continue
        store_setting_value(db, key, value or "", secret=bool(allowed[key]))
        saved.append(key)
    db.commit()
    return {"ok": True, "saved": saved, "settings": payment_settings_public(db=db), "providers": provider_status(db=db)}


class PaymentValidateBody(BaseModel):
    provider: str = Field(min_length=2, max_length=40)


@router.post("/payment-settings/validate", tags=["money"])
def validate_payment_provider(body: PaymentValidateBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.payment_validate import validate_provider

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return validate_provider(body.provider)


@router.post("/payment-settings/fill-local-defaults", tags=["money"])
def fill_local_payment_defaults(_user: str = Depends(require_user), db=Depends(get_db)):
    """
    Owner-only LOCAL helpers: test/sandbox modes, public URL, Payoneer/Skrill payee + webhook secrets.
    Never invents live Stripe/PayPal API keys — those must be pasted from the provider dashboard.
    """
    import secrets as pysecrets

    from app.services.authz import get_user_by_email, require_role
    from app.services.secrets import payment_settings_public, store_setting_value

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")

    defaults = {
        "pay.stripe_mode": ("test", False),
        "pay.paypal_mode": ("sandbox", False),
        "pay.public_base_url": ("http://localhost:8000", False),
        "pay.payoneer_payee_email": ("hello@appointhive.com", False),
        "pay.skrill_pay_to_email": ("hello@appointhive.com", False),
        "pay.payoneer_webhook_secret": (f"local_po_{pysecrets.token_hex(12)}", True),
        "pay.skrill_webhook_secret": (f"local_sk_{pysecrets.token_hex(12)}", True),
    }
    saved = []
    for key, (value, is_secret) in defaults.items():
        store_setting_value(db, key, value, secret=is_secret)
        saved.append(key)
    db.commit()
    return {
        "ok": True,
        "saved": saved,
        "note": "Local defaults applied. Stripe/PayPal Checkout still need real sk_test / client credentials in Pay setup.",
        "settings": payment_settings_public(db=db),
        "providers": provider_status(db=db),
    }


@router.get("/mail-settings", tags=["money"])
def get_mail_settings(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.mail import mail_settings_public, smtp_configured
    from app.services import storage as store

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return {"settings": mail_settings_public(db=db), "smtp_ready": smtp_configured(db=db), "storage": store.storage_status()}


@router.put("/mail-settings", tags=["money"])
def put_mail_setting(body: PaymentSettingBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.mail import MAIL_SETTING_KEYS, mail_settings_public
    from app.services.secrets import store_setting_value

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    allowed = {k: secret for k, _, secret in MAIL_SETTING_KEYS}
    if body.key not in allowed:
        raise HTTPException(422, "Unknown mail setting key")
    store_setting_value(db, body.key, body.value or "", secret=bool(allowed[body.key]))
    db.commit()
    return {"ok": True, "settings": mail_settings_public(db=db)}


# —— Invoice view / PDF / compose helpers ——
def _invoice_logo_url(db) -> str:
    row = db.scalar(select(AppSetting).where(AppSetting.key == "brand_logo_url"))
    return (row.value or "").strip() if row else ""


def _invoice_context(db, invoice_id: int):
    from app.models import BillingEntity, Proposal
    from app.services.invoices_pdf import invoice_view_payload

    inv = db.get(Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, "Invoice not found")
    b = db.get(Business, inv.business_id)
    ent = db.get(BillingEntity, inv.billing_entity_id) if inv.billing_entity_id else db.scalar(
        select(BillingEntity).where(BillingEntity.active.is_(True))
    )
    prop = db.get(Proposal, inv.proposal_id) if inv.proposal_id else None
    payload = invoice_view_payload(inv, b, ent, prop, logo_url=_invoice_logo_url(db))
    return inv, payload


@router.get("/invoices/{invoice_id}/view", tags=["money"])
def invoice_view(invoice_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    _inv, payload = _invoice_context(db, invoice_id)
    return payload


@router.get("/invoices/{invoice_id}/pdf", tags=["money"])
def invoice_pdf(invoice_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from fastapi.responses import Response
    from app.services.invoices_pdf import build_invoice_pdf_bytes

    inv, payload = _invoice_context(db, invoice_id)
    try:
        pdf = build_invoice_pdf_bytes(payload)
    except Exception as exc:
        raise HTTPException(500, f"PDF generation failed: {exc}") from exc
    fname = f"{(inv.number or 'invoice').replace('/', '-')}.pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/invoices/{invoice_id}/compose-copy", tags=["money"])
def invoice_compose_copy(
    invoice_id: int,
    template_id: Optional[int] = None,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Message body for copy/paste outreach; PDF is downloaded separately (clipboard cannot attach files)."""
    from app.models import MessageTemplate
    from app.services.invoices_pdf import invoice_email_body

    inv, payload = _invoice_context(db, invoice_id)
    b = db.get(Business, inv.business_id)
    tpl = None
    if template_id:
        tpl = db.get(MessageTemplate, template_id)
        if not tpl or tpl.channel != "invoice":
            raise HTTPException(404, "Invoice template not found")
    else:
        tpl = db.scalar(
            select(MessageTemplate)
            .where(MessageTemplate.channel == "invoice", MessageTemplate.is_default.is_(True))
            .limit(1)
        ) or db.scalar(select(MessageTemplate).where(MessageTemplate.channel == "invoice").limit(1))
    subject, body = invoice_email_body(
        payload,
        subject_tpl=(tpl.subject if tpl else "") or "",
        body_tpl=(tpl.body if tpl else "") or "",
    )
    from app.services.mail import smtp_configured

    return {
        "subject": subject,
        "body": body,
        "template_id": tpl.id if tpl else None,
        "template_name": tpl.name if tpl else None,
        "pdf_url": f"/api/sales/invoices/{inv.id}/pdf",
        "view_url": f"/api/sales/invoices/{inv.id}/view",
        "to": (b.email if b else "") or "",
        "smtp_ready": smtp_configured(),
        "note": (
            "SMTP ready — use Send email with PDF."
            if smtp_configured()
            else "SMTP not configured — copy message and attach PDF manually, or set Mail settings under Money."
        ),
    }


class InvoiceSendBody(BaseModel):
    to: str = ""
    subject: str = ""
    body: str = ""
    template_id: Optional[int] = None


@router.post("/invoices/{invoice_id}/send-email", tags=["money"])
def invoice_send_email(
    invoice_id: int,
    body: InvoiceSendBody,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    """Send invoice email with PDF attachment via SMTP."""
    from app.models import Activity, MessageTemplate
    from app.services.authz import get_user_by_email, require_role
    from app.services.invoices_pdf import build_invoice_pdf_bytes, invoice_email_body
    from app.services.mail import send_email, smtp_configured

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner", "sales")
    if not smtp_configured():
        raise HTTPException(503, "SMTP not configured — set Mail settings (host + from) under Money")
    inv, payload = _invoice_context(db, invoice_id)
    b = db.get(Business, inv.business_id)
    tpl = None
    if body.template_id:
        tpl = db.get(MessageTemplate, body.template_id)
    else:
        tpl = db.scalar(
            select(MessageTemplate)
            .where(MessageTemplate.channel == "invoice", MessageTemplate.is_default.is_(True))
            .limit(1)
        )
    subject, text = invoice_email_body(
        payload,
        subject_tpl=(tpl.subject if tpl else "") or "",
        body_tpl=(tpl.body if tpl else "") or "",
    )
    if body.subject.strip():
        subject = body.subject.strip()
    if body.body.strip():
        text = body.body.strip()
    to = (body.to or "").strip() or ((b.email if b else "") or "").strip()
    if not to:
        raise HTTPException(422, "Recipient email required")
    try:
        pdf = build_invoice_pdf_bytes(payload)
    except Exception as exc:
        raise HTTPException(500, f"PDF generation failed: {exc}") from exc
    fname = f"{(inv.number or 'invoice').replace('/', '-')}.pdf"
    try:
        result = send_email(to=to, subject=subject, body=text, attachment_bytes=pdf, attachment_name=fname)
    except Exception as exc:
        raise HTTPException(502, f"Send failed: {exc}") from exc
    try:
        db.add(
            Activity(
                business_id=inv.business_id,
                activity_type="invoice_email_sent",
                channel="email",
                summary=f"Invoice {inv.number} emailed to {to}",
                outcome="sent",
                created_by=actor.id if actor else None,
            )
        )
        db.commit()
    except Exception:
        db.rollback()
    return {"ok": True, **result, "invoice_id": inv.id, "number": inv.number}


# —— AppointHive Booking Engine bridge ——
class BeManualConnectBody(BaseModel):
    base_url: str = Field(min_length=8, max_length=500)
    shared_secret: str = Field(default="", max_length=500)


class BeSendPurchaseBody(BaseModel):
    business_id: int
    product_revision_id: str = Field(min_length=1, max_length=200)
    provider: Optional[str] = None
    proposal_id: Optional[int] = None


class BeSendRequestBody(BaseModel):
    business_id: int
    message: str = ""
    requested_edition: Optional[str] = None


class BeSendUpgradeBody(BaseModel):
    business_id: int
    to_revision_id: str = Field(min_length=1, max_length=200)
    from_revision_id: Optional[str] = None
    provider: Optional[str] = None


class BePaymentEvidenceBody(BaseModel):
    """Bank/manual evidence only — Sales OS never marks PAID (AH verifies)."""
    business_id: int
    purchase_id: Optional[str] = None
    method: str = Field(default="BANK_TRANSFER", max_length=40)
    amount_cents: int = Field(ge=0)
    currency: Optional[str] = Field(default=None, max_length=10)
    reference_note: str = Field(default="", max_length=2000)


@router.get("/be/connection", tags=["be-bridge"])
def be_get_connection(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.connect import be_connection_public

    return be_connection_public(db=db)


@router.post("/be/connection/pair-code", tags=["be-bridge"])
def be_pair_code(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.connect import generate_pairing_code

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return generate_pairing_code(db)


@router.post("/be/connection/manual", tags=["be-bridge"])
def be_manual_connect(body: BeManualConnectBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.connect import save_manual_connection

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return save_manual_connection(db, base_url=body.base_url, shared_secret=body.shared_secret)


@router.post("/be/connection/test", tags=["be-bridge"])
def be_test_connection(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.connect import test_be_connection

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return test_be_connection(db)


@router.post("/be/connection/disconnect", tags=["be-bridge"])
def be_disconnect(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.connect import disconnect_be

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return disconnect_be(db)


@router.get("/be/catalog", tags=["be-bridge"])
def be_catalog(product_line: str = "STANDALONE", _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.client import BeClientError, BookingEngineClient
    from app.services.booking_engine.errors import be_http_detail

    client = BookingEngineClient(db=db)
    try:
        return client.get_catalog(product_line)
    except BeClientError as exc:
        raise HTTPException(exc.status or 502, detail=be_http_detail(exc)) from exc
    except HTTPException:
        raise


@router.get("/be/revisions", tags=["be-bridge"])
def be_revisions(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.client import BeClientError, BookingEngineClient
    from app.services.booking_engine.errors import be_http_detail

    client = BookingEngineClient(db=db)
    try:
        return client.list_revisions()
    except BeClientError as exc:
        raise HTTPException(exc.status or 502, detail=be_http_detail(exc)) from exc


@router.get("/be/upgrade-quote", tags=["be-bridge"])
def be_upgrade_quote(
    installation_id: Optional[str] = None,
    from_revision_id: Optional[str] = None,
    to_revision_id: Optional[str] = None,
    requested_edition: Optional[str] = None,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    from app.services.booking_engine.client import BeClientError, BookingEngineClient
    from app.services.booking_engine.errors import be_http_detail

    params = {}
    if installation_id:
        params["installationId"] = installation_id
    if from_revision_id:
        params["fromRevisionId"] = from_revision_id
    if to_revision_id:
        params["toRevisionId"] = to_revision_id
    if requested_edition:
        params["requestedEdition"] = requested_edition
    client = BookingEngineClient(db=db)
    try:
        return client.upgrade_quote(params)
    except BeClientError as exc:
        raise HTTPException(exc.status or 502, detail=be_http_detail(exc)) from exc


@router.post("/be/send-to-delivery", tags=["be-bridge"])
def be_send_to_delivery(body: BeSendPurchaseBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.booking_engine.handoff import send_purchase

    actor = get_user_by_email(db, _user)
    return send_purchase(
        db,
        business_id=body.business_id,
        product_revision_id=body.product_revision_id,
        provider=body.provider,
        proposal_id=body.proposal_id,
        actor_id=actor.id if actor else None,
    )


@router.post("/be/send-request", tags=["be-bridge"])
def be_send_request(body: BeSendRequestBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.booking_engine.handoff import send_request

    actor = get_user_by_email(db, _user)
    return send_request(
        db,
        business_id=body.business_id,
        message=body.message or "",
        requested_edition=body.requested_edition,
        actor_id=actor.id if actor else None,
    )


@router.post("/be/send-upgrade", tags=["be-bridge"])
def be_send_upgrade(body: BeSendUpgradeBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email
    from app.services.booking_engine.handoff import send_upgrade

    actor = get_user_by_email(db, _user)
    return send_upgrade(
        db,
        business_id=body.business_id,
        to_revision_id=body.to_revision_id,
        from_revision_id=body.from_revision_id,
        provider=body.provider,
        actor_id=actor.id if actor else None,
    )


@router.post("/be/payment-evidence", tags=["be-bridge"])
def be_submit_payment_evidence(
    body: BePaymentEvidenceBody, _user: str = Depends(require_user), db=Depends(get_db)
):
    """Forward PENDING bank/manual evidence to AppointHive. Never marks paid."""
    from app.services.authz import get_user_by_email
    from app.services.booking_engine.handoff import submit_payment_evidence

    actor = get_user_by_email(db, _user)
    return submit_payment_evidence(
        db,
        business_id=body.business_id,
        purchase_id=body.purchase_id,
        method=body.method,
        amount_cents=body.amount_cents,
        currency=body.currency,
        reference_note=body.reference_note or "",
        recorded_by_email=_user,
        actor_id=actor.id if actor else None,
    )


class BeSaasDemoBody(BaseModel):
    business_name: str = Field(min_length=2, max_length=200)
    owner_email: str = Field(min_length=3, max_length=200)
    owner_phone: Optional[str] = None
    brand_color: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    website: Optional[str] = None
    sample_data: Optional[bool] = None


class BeSaasTrialBody(BaseModel):
    business_name: str = Field(min_length=2, max_length=200)
    owner_email: str = Field(min_length=3, max_length=200)
    owner_phone: Optional[str] = None
    client_id: Optional[str] = None
    plan_code: Optional[str] = None


@router.post("/be/saas/demos", tags=["be-bridge"])
def be_create_saas_demo(body: BeSaasDemoBody, _user: str = Depends(require_user), db=Depends(get_db)):
    """Thin proxy to AppointHive SaaS demo provision (AH owns tenant lifecycle)."""
    from app.services.booking_engine.client import BeClientError, BookingEngineClient
    from app.services.booking_engine.errors import be_http_detail

    client = BookingEngineClient(db=db)
    payload = {
        "businessName": body.business_name,
        "ownerEmail": body.owner_email,
        "ownerPhone": body.owner_phone,
        "brandColor": body.brand_color,
        "city": body.city,
        "country": body.country,
        "website": body.website,
        "sampleData": body.sample_data,
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        return client.create_demo(payload)
    except BeClientError as exc:
        raise HTTPException(exc.status or 502, detail=be_http_detail(exc)) from exc


@router.post("/be/saas/trials", tags=["be-bridge"])
def be_create_saas_trial(body: BeSaasTrialBody, _user: str = Depends(require_user), db=Depends(get_db)):
    """Thin proxy to AppointHive SaaS trial start."""
    from app.services.booking_engine.client import BeClientError, BookingEngineClient
    from app.services.booking_engine.errors import be_http_detail

    client = BookingEngineClient(db=db)
    payload = {
        "businessName": body.business_name,
        "ownerEmail": body.owner_email,
        "ownerPhone": body.owner_phone,
        "clientId": body.client_id,
        "planCode": body.plan_code,
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        return client.create_trial(payload)
    except BeClientError as exc:
        raise HTTPException(exc.status or 502, detail=be_http_detail(exc)) from exc


@router.get("/be/saas/clients/{client_id}", tags=["be-bridge"])
def be_get_saas_client(client_id: str, _user: str = Depends(require_user), db=Depends(get_db)):
    """Thin proxy to AppointHive SaaS client snapshot."""
    from app.services.booking_engine.client import BeClientError, BookingEngineClient
    from app.services.booking_engine.errors import be_http_detail

    client = BookingEngineClient(db=db)
    try:
        return client.get_client(client_id)
    except BeClientError as exc:
        raise HTTPException(exc.status or 502, detail=be_http_detail(exc)) from exc


@router.get("/be/deliveries", tags=["be-bridge"])
def be_list_deliveries(business_id: Optional[int] = None, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.models import BeDelivery
    from app.services.booking_engine.handoff import delivery_dict

    q = select(BeDelivery).order_by(BeDelivery.id.desc()).limit(100)
    if business_id:
        q = select(BeDelivery).where(BeDelivery.business_id == business_id).order_by(BeDelivery.id.desc()).limit(50)
    rows = db.scalars(q).all()
    return {"deliveries": [delivery_dict(r) for r in rows]}


@router.post("/be/deliveries/{delivery_id}/refresh", tags=["be-bridge"])
def be_refresh_delivery(delivery_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.handoff import refresh_delivery

    return refresh_delivery(db, delivery_id)


@router.get("/be/monitor", tags=["be-bridge"])
def be_monitor(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.commercial import monitor_bundle

    return monitor_bundle(db)


@router.get("/be/events", tags=["be-bridge"])
def be_list_events(
    status: Optional[str] = None,
    limit: int = 50,
    _user: str = Depends(require_user),
    db=Depends(get_db),
):
    from app.services.booking_engine.events import event_counts, inbox_dict, list_events, prospect_name_for

    rows = list_events(db, status=status, limit=limit)
    events = []
    for row in rows:
        item = inbox_dict(row)
        item["prospect_name"] = prospect_name_for(db, row.business_id)
        events.append(item)
    return {"events": events, "counts": event_counts(db)}


@router.get("/be/events/{event_id}", tags=["be-bridge"])
def be_get_event(event_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.events import get_event, inbox_dict, prospect_name_for

    row = get_event(db, event_id)
    if not row:
        raise HTTPException(404, detail={"error": "Event not found", "code": "EVENT_NOT_FOUND"})
    item = inbox_dict(row)
    item["prospect_name"] = prospect_name_for(db, row.business_id)
    return item


@router.post("/be/events/{event_id}/retry", tags=["be-bridge"])
def be_retry_event(event_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.events import retry_failed_event

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return retry_failed_event(db, event_id)


@router.post("/be/sync/heartbeat", tags=["be-bridge"])
def be_heartbeat(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.sync import run_heartbeat

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    return run_heartbeat(db)


@router.get("/be/prospects/{business_id}/commercial", tags=["be-bridge"])
def be_prospect_commercial(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.commercial import commercial_for_business

    return commercial_for_business(db, business_id)


@router.get("/be/prospects/{business_id}/milestones", tags=["be-bridge"])
def be_prospect_milestones(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.commercial import commercial_for_business

    data = commercial_for_business(db, business_id)
    return {
        "milestones": data.get("milestones") or [],
        "summary": data.get("milestone_summary") or {},
        "read_only": True,
    }


class BeWonPolicyBody(BaseModel):
    auto_won_on_be_paid: Optional[bool] = None
    require_agreement_accepted: Optional[bool] = None
    require_initial_milestone_paid: Optional[bool] = None
    require_fully_paid: Optional[bool] = None


@router.get("/be/won-policy", tags=["be-bridge"])
def be_get_won_policy(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.booking_engine.policy import get_won_policy

    return get_won_policy(db)


@router.put("/be/won-policy", tags=["be-bridge"])
def be_put_won_policy(body: BeWonPolicyBody, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.policy import get_won_policy, save_won_policy

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    current = get_won_policy(db)
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    current.update(patch)
    return save_won_policy(db, current)


@router.get("/prospects/{business_id}/stage-history", tags=["pipeline"])
def sales_stage_history(business_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.models import StageHistory
    from app.services.pipeline import stages_by_ids

    b = db.get(Business, business_id)
    if not b:
        raise HTTPException(404, "Prospect not found")
    rows = db.scalars(
        select(StageHistory).where(StageHistory.business_id == business_id).order_by(StageHistory.id.desc()).limit(100)
    ).all()
    stage_ids = []
    for h in rows:
        if h.from_stage_id:
            stage_ids.append(h.from_stage_id)
        if h.to_stage_id:
            stage_ids.append(h.to_stage_id)
    stages_map = stages_by_ids(db, stage_ids)
    out = []
    for h in rows:
        fr = stages_map.get(h.from_stage_id) if h.from_stage_id else None
        to = stages_map.get(h.to_stage_id) if h.to_stage_id else None
        out.append(
            {
                "id": h.id,
                "from_stage_id": h.from_stage_id,
                "to_stage_id": h.to_stage_id,
                "from_stage": fr.name if fr else "",
                "to_stage": to.name if to else "",
                "changed_by": h.changed_by,
                "note": h.note or "",
                "created_at": h.created_at.isoformat() if h.created_at else "",
            }
        )
    return {"history": out}


@router.get("/be/customers/{customer_ref}", tags=["be-bridge"])
def be_customer_profile(customer_ref: str, _user: str = Depends(require_user), db=Depends(get_db)):
    """Prospects sharing an AppointHive customer reference (no second customer invent)."""
    ref = (customer_ref or "").strip()
    if not ref:
        raise HTTPException(422, detail={"error": "customer_ref required", "code": "CUSTOMER_REF_REQUIRED"})
    from app.models import BeDelivery
    from app.services.booking_engine.commercial import commercial_for_business

    prospects = list(
        db.scalars(select(Business).where(Business.be_customer_ref == ref).order_by(Business.id.desc()).limit(50)).all()
    )
    if not prospects:
        # Also match delivery snapshot refs
        dels = list(
            db.scalars(select(BeDelivery).where(BeDelivery.customer_ref == ref).order_by(BeDelivery.id.desc()).limit(50)).all()
        )
        seen = set()
        for d in dels:
            if d.business_id in seen:
                continue
            seen.add(d.business_id)
            b = db.get(Business, d.business_id)
            if b:
                prospects.append(b)
    if not prospects:
        raise HTTPException(404, detail={"error": "No prospects for customer ref", "code": "CUSTOMER_NOT_FOUND"})
    primary = prospects[0]
    return {
        "customer_ref": ref,
        "primary_prospect_id": primary.id,
        "prospects": [prospect_sales_dict(p) for p in prospects],
        "commercial": commercial_for_business(db, primary.id),
    }


@router.get("/be/outbound-failures", tags=["be-bridge"])
def be_outbound_failures(_user: str = Depends(require_user), db=Depends(get_db)):
    from app.models import BeOutboundFailure
    from app.services.booking_engine.events import prospect_name_for

    rows = list(
        db.scalars(
            select(BeOutboundFailure).where(BeOutboundFailure.status == "failed").order_by(BeOutboundFailure.id.desc()).limit(100)
        ).all()
    )
    return {
        "failures": [
            {
                "id": r.id,
                "business_id": r.business_id,
                "operation": r.operation,
                "error": r.error,
                "attempts": r.attempts,
                "created_at": r.created_at.isoformat() if r.created_at else "",
                "prospect_name": prospect_name_for(db, r.business_id),
            }
            for r in rows
        ]
    }


@router.post("/be/outbound-failures/{failure_id}/resolve", tags=["be-bridge"])
def be_resolve_outbound(failure_id: int, _user: str = Depends(require_user), db=Depends(get_db)):
    from app.services.authz import get_user_by_email, require_role
    from app.services.booking_engine.status import resolve_outbound_failure

    actor = get_user_by_email(db, _user)
    require_role(actor, "owner")
    row = resolve_outbound_failure(db, failure_id)
    if not row:
        raise HTTPException(404, detail={"error": "Failure not found", "code": "OUTBOUND_NOT_FOUND"})
    db.commit()
    return {"ok": True, "id": row.id, "status": row.status}
