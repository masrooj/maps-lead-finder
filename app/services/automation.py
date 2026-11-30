"""Sales flow automation: outreach → activity/task → stage advances → contact ranking."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select

from app.models import Activity, AppSetting, Business, DiscoveryNote, PipelineStage, Task
from app.services.already_connected import (
    already_connected_payload,
    clear_already_connected,
    is_already_connected,
)
from app.services.cannot_contact import cannot_contact_payload, clear_cannot_contact, is_cannot_contact
from app.services.pipeline import get_stage, list_stages, move_stage


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


STANDALONE_ORDER = [
    "identified",
    "to_contact",
    "ready_to_contact",
    "contacted",
    "follow_up_3",
    "follow_up_7",
    "not_engaged",
    "engaged",
    "qualified",
    "demo_scheduled",
    "demo_completed",
    "proposal_sent",
    "negotiation",
    "won",
]

SAAS_ORDER = [
    "identified",
    "to_contact",
    "ready_to_contact",
    "contacted",
    "follow_up_3",
    "follow_up_7",
    "not_engaged",
    "engaged",
    "qualified",
    "demo_scheduled",
    "demo_completed",
    "trial_offered",
    "trial_active",
    "subscribed",
]

# Legacy single follow_up maps into the +3 column for ordering comparisons.
_FOLLOW_UP_SLUGS = frozenset({"follow_up", "follow_up_3", "follow_up_7"})

OUTREACH_CHANNELS = ("whatsapp", "instagram", "email")

# Map STANDALONE-oriented targets onto SaaS equivalents when needed
_SAAS_ALIAS = {
    "proposal_sent": "trial_offered",
    "negotiation": "trial_active",
    "won": "subscribed",
}


def _order_for(product_line: str) -> list[str]:
    return SAAS_ORDER if (product_line or "").upper() == "SAAS" else STANDALONE_ORDER


def _stage_index(slug: str, product_line: str = "STANDALONE") -> int:
    order = _order_for(product_line)
    if slug == "follow_up":
        slug = "follow_up_3"
    try:
        return order.index(slug)
    except ValueError:
        return -1


def days_since_last_contact(b: Business) -> int:
    """Calendar days since last_contacted_at (0 = today). -1 if unknown."""
    last = getattr(b, "last_contacted_at", None)
    if not last:
        return -1
    last_aware = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    return (_utcnow().date() - last_aware.date()).days


# System-owned ladder kinds (no manual date setup).
_PLUS7_KINDS = frozenset({"plus7", "plus_7", "+7"})
_LADDER_COMPLETE_KIND = "ladder_complete"
_NOT_ENGAGED_KIND = "not_engaged"
# Days after +7 confirm-sent before auto-move to Not engaged (manual Engaged / Lost).
_LADDER_GRACE_DAYS = 3


def follow_up_target_slug(b: Business) -> str:
    """Pick Follow-up +3 vs +7 from follow_up_kind only.

    +7 requires kind graduated by a follow-up confirm-sent — never calendar days alone.
    ladder_complete stays on the +7 column until grace → Not engaged.
    """
    kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
    if kind == _NOT_ENGAGED_KIND:
        return "not_engaged"
    if kind == _LADDER_COMPLETE_KIND or kind in _PLUS7_KINDS:
        return "follow_up_7"
    return "follow_up_3"


def classify_follow_up_kind(follow_up_at: Optional[datetime], *, same_day_call: bool = False) -> str:
    """Legacy helper for PATCH classification — ladder confirm-sent ignores this."""
    if same_day_call:
        return "call_today"
    if not follow_up_at:
        return "plus3"
    due_aware = follow_up_at if follow_up_at.tzinfo else follow_up_at.replace(tzinfo=timezone.utc)
    delta_days = (due_aware.date() - _utcnow().date()).days
    if delta_days > 3:
        return "plus7"
    return "plus3"


def cancel_open_follow_ups(db, b: Business, *, commit: bool = False) -> int:
    """Cancel open follow-up / call / ladder tasks and clear due fields.

    Keeps follow_up_3_sent / follow_up_7_sent (historical send marks).
    """
    b.next_follow_up_at = None
    b.follow_up_kind = ""
    b.updated_at = _utcnow()
    tasks = db.scalars(
        select(Task).where(
            Task.business_id == b.id,
            Task.status == "open",
            or_(
                Task.title.ilike("%follow%"),
                Task.title.ilike("%call today%"),
                Task.title.ilike("%reply window%"),
                Task.title.ilike("%ladder%"),
            ),
        )
    ).all()
    cancelled = 0
    for t in tasks:
        t.status = "cancelled"
        t.updated_at = _utcnow()
        cancelled += 1
    if commit:
        db.commit()
    else:
        db.flush()
    return cancelled


def advance_at_least(
    db,
    b: Business,
    target_slug: str,
    *,
    actor_id: Optional[int] = None,
    note: str = "",
    commit: bool = True,
) -> bool:
    """Move forward only (never regress). Returns True if stage changed."""
    pl = (b.product_line or "STANDALONE").upper()
    if pl == "SAAS":
        target_slug = _SAAS_ALIAS.get(target_slug, target_slug)
    target = get_stage(db, pl, target_slug)
    if not target:
        return False
    current = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    terminal_block = ("won", "lost", "nurture", "subscribed", "churned")
    if current and current.slug in terminal_block:
        return False
    if current and _stage_index(current.slug, pl) >= _stage_index(target_slug, pl):
        return False
    move_stage(
        db,
        b,
        target.id,
        actor_id=actor_id,
        note=note or f"Auto → {target_slug}",
        force=True,
        commit=commit,
    )
    return True


def ig_warm_follow_only(b: Business) -> bool:
    """Already-contacted leads only need Follow (not like/comment) for IG soft-ask."""
    return bool(getattr(b, "contacted", False) or getattr(b, "instagram_sent", False))


def ig_warm_tick_count(b: Business) -> int:
    return sum(
        1
        for field in ("ig_warm_follow", "ig_warm_like", "ig_warm_comment")
        if getattr(b, field, False)
    )


def ig_warm_complete(b: Business) -> bool:
    """Cold: Follow required + ≥1 of like/comment (2 of 3). Contacted: Follow only."""
    follow = bool(getattr(b, "ig_warm_follow", False))
    if ig_warm_follow_only(b):
        return follow
    if not follow:
        return False
    return bool(getattr(b, "ig_warm_like", False) or getattr(b, "ig_warm_comment", False))


def ig_warm_payload(b: Business) -> dict:
    follow = bool(getattr(b, "ig_warm_follow", False))
    like = bool(getattr(b, "ig_warm_like", False))
    comment = bool(getattr(b, "ig_warm_comment", False))
    follow_only = ig_warm_follow_only(b)
    complete = ig_warm_complete(b)
    return {
        "ig_warm_follow": follow,
        "ig_warm_like": like,
        "ig_warm_comment": comment,
        "ig_warm_follow_only": follow_only,
        "ig_warm_complete": complete,
        "ig_warm_tick_count": ig_warm_tick_count(b),
    }


def normalize_outreach_channel(value: Any) -> str:
    ch = str(value or "").strip().lower()
    return ch if ch in OUTREACH_CHANNELS else ""


def can_ready_for_contact(b: Business, channel: Optional[str] = None) -> tuple[bool, str]:
    """Whether promote-to-Ready is allowed. Returns (ok, reason).

    Intentionally ignores IG soft-DM daily cap — that gate is Confirm sent only.
    """
    if is_already_connected(b):
        return False, "Already connected to another location — clear park first"
    if is_cannot_contact(b):
        return False, "Can't contact — clear park first"
    if bool((getattr(b, "current_booking_software", None) or "").strip()):
        return False, "Has booking — clear park first"
    ch = normalize_outreach_channel(channel if channel is not None else getattr(b, "outreach_channel", ""))
    if not ch:
        return False, "Pick WhatsApp, Instagram, or Email first"
    facts = _channel_facts(b)
    if ch == "whatsapp":
        if not facts.get("has_phone"):
            return False, "No phone for WhatsApp"
        return True, ""
    if ch == "email":
        if not facts.get("has_email"):
            return False, "No email address"
        return True, ""
    if ch == "instagram":
        if not facts.get("has_instagram"):
            return False, "No Instagram handle"
        if not ig_warm_complete(b):
            return False, "IG warm needs Follow + like or comment"
        return True, ""
    return False, "Unknown channel"


def assert_ready_for_contact(b: Business, channel: Optional[str] = None) -> None:
    ok, reason = can_ready_for_contact(b, channel)
    if not ok:
        raise ValueError(reason or "Not ready for contact")


def assert_confirm_sent_ready(b: Business, *, allow_unready: bool = False) -> None:
    """First cold confirm-sent requires Ready (UI + API). Invoice/pay may pass allow_unready."""
    if is_already_connected(b):
        raise ValueError("Already connected — do not message this location")
    if bool(getattr(b, "ig_awaiting_follow_back", False)):
        raise ValueError("Awaiting IG follow-back — clear hold before messaging")
    if allow_unready or _is_contacted_queue_state(b):
        return
    if not bool(getattr(b, "ready_for_contact", False)):
        raise ValueError(
            "Move to Ready to contact first (pick channel + IG warm on To contact)"
        )


def apply_outreach_channel(b: Business, channel: str) -> None:
    """Set outreach channel; demote from Ready if switching to IG without warm."""
    ch = normalize_outreach_channel(channel)
    if not ch:
        raise ValueError("outreach_channel must be whatsapp, instagram, or email")
    facts = _channel_facts(b)
    if ch == "whatsapp" and not facts.get("has_phone"):
        raise ValueError("No phone for WhatsApp")
    if ch == "email" and not facts.get("has_email"):
        raise ValueError("No email address")
    if ch == "instagram" and not facts.get("has_instagram"):
        raise ValueError("No Instagram handle")
    b.outreach_channel = ch
    if ch == "instagram" and not ig_warm_complete(b):
        b.ready_for_contact = False
        clear_ig_ready_at(b)
    elif bool(getattr(b, "ready_for_contact", False)):
        # Re-stamp wait clock when channel changes while already Ready
        stamp_ig_ready_at(b)
    else:
        clear_ig_ready_at(b)
    b.updated_at = _utcnow()


def stamp_ig_ready_at(b: Business) -> None:
    """Clock starts when lead enters Ready (any channel) — Settings-timezone day wait."""
    b.ig_ready_at = _utcnow()


def clear_ig_ready_at(b: Business) -> None:
    b.ig_ready_at = None


def ig_ready_wait_days(db) -> int:
    raw = _setting_value(db, "ig_ready_wait_days", "1").strip() or "1"
    try:
        return max(0, min(14, int(raw)))
    except ValueError:
        return 1


def ig_ready_wait_payload(
    db,
    b: Business,
    *,
    wait_days: Optional[int] = None,
    tz_pair: Optional[tuple] = None,
) -> dict:
    """Ready unlock after N calendar days in Settings timezone (promote stamp).

    Applies to IG / WA / Email cold outreach. Missing stamp → grandfather (unlocked).
    Already-contacted skips wait. Pass wait_days / tz_pair to avoid per-lead SELECTs.
    """
    if wait_days is None:
        wait_days = ig_ready_wait_days(db)
    if tz_pair is None:
        tz, tz_name = _timezone_for_quota(db)
    else:
        tz, tz_name = tz_pair
    ch = normalize_outreach_channel(getattr(b, "outreach_channel", ""))
    stamp = getattr(b, "ig_ready_at", None)
    stamp_iso = stamp.isoformat() if stamp else ""
    base = {
        "applies": False,
        "wait_days": wait_days,
        "unlocked": True,
        "ig_ready_at": stamp_iso,
        "unlocks_on": None,
        "unlocks_at": None,
        "timezone": tz_name,
        "reason": "",
        "can_message": True,
    }
    if bool(getattr(b, "ig_awaiting_follow_back", False)):
        return {
            **base,
            "applies": True,
            "unlocked": False,
            "can_message": False,
            "reason": "Awaiting IG follow-back",
        }
    # Bumps / already contacted: no Ready wait (Follow-only warm still applies separately).
    if ig_warm_follow_only(b):
        return base
    ready = bool(getattr(b, "ready_for_contact", False))
    if not ready:
        return {**base, "can_message": False}
    if not ch:
        return {**base, "can_message": False, "reason": "Pick a channel first"}
    # Grandfather existing Ready leads without a stamp.
    if not stamp:
        return {**base, "applies": True, "unlocked": True, "can_message": True}
    stamp_aware = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    stamp_local = stamp_aware.astimezone(tz)
    if wait_days <= 0:
        return {
            **base,
            "applies": True,
            "unlocked": True,
            "can_message": True,
            "unlocks_on": stamp_local.date().isoformat(),
        }

    unlock_date = stamp_local.date() + timedelta(days=wait_days)
    now_local = datetime.now(timezone.utc).astimezone(tz)
    unlocked = now_local.date() >= unlock_date
    unlocks_at = datetime.combine(unlock_date, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
    reason = ""
    if not unlocked:
        days_left = (unlock_date - now_local.date()).days
        if wait_days == 1 and days_left == 1:
            reason = "Warming — soft ask tomorrow"
        elif days_left <= 1:
            reason = f"Warming — soft ask unlocks {unlock_date.isoformat()}"
        else:
            reason = f"Warming — soft ask in {days_left} days ({unlock_date.isoformat()})"
    return {
        "applies": True,
        "wait_days": wait_days,
        "unlocked": unlocked,
        "ig_ready_at": stamp_iso,
        "unlocks_on": unlock_date.isoformat(),
        "unlocks_at": unlocks_at.isoformat(),
        "timezone": tz_name,
        "reason": reason,
        "can_message": unlocked,
    }


def assert_ig_ready_wait_elapsed(db, b: Business) -> None:
    payload = ig_ready_wait_payload(db, b)
    if payload.get("applies") and not payload.get("unlocked"):
        raise ValueError(payload.get("reason") or "Ready wait not elapsed")


def messaging_gate_payload(
    db,
    b: Business,
    *,
    wait_days: Optional[int] = None,
    tz_pair: Optional[tuple] = None,
) -> dict:
    """Unified can_message for CQ / ready-status / mobile."""
    wait = ig_ready_wait_payload(db, b, wait_days=wait_days, tz_pair=tz_pair)
    reason = ""
    can = True
    if is_already_connected(b):
        can = False
        reason = "Already connected to another location"
    elif is_cannot_contact(b):
        can = False
        reason = "Can't contact"
    elif bool((getattr(b, "current_booking_software", None) or "").strip()):
        can = False
        reason = "Has booking"
    elif bool(getattr(b, "ig_awaiting_follow_back", False)):
        can = False
        reason = "Awaiting IG follow-back"
    elif not bool(getattr(b, "ready_for_contact", False)) and not _is_contacted_queue_state(b):
        can = False
        reason = "Not on Ready"
    elif wait.get("applies") and not wait.get("unlocked"):
        can = False
        reason = wait.get("reason") or "IG Ready wait not elapsed"
    elif wait.get("can_message") is False:
        can = False
        reason = wait.get("reason") or "Cannot message yet"
    return {
        "can_message": can,
        "can_message_reason": reason,
        "ig_awaiting_follow_back": bool(getattr(b, "ig_awaiting_follow_back", False)),
        "ig_ready_wait": wait,
        **already_connected_payload(b),
    }


def is_lined_up_waiting(
    db,
    b: Business,
    *,
    wait: Optional[dict] = None,
    gate: Optional[dict] = None,
) -> bool:
    """Promoted Ready but not sendable yet (warm wait / follow-back).

    Daily IG soft-DM cap stays on Ready (same-day reset) — not Lined up.
    """
    if not bool(getattr(b, "ready_for_contact", False)):
        return False
    if _is_contacted_queue_state(b):
        return False
    if is_cannot_contact(b) or is_already_connected(b):
        return False
    if bool((getattr(b, "current_booking_software", None) or "").strip()):
        return False
    if bool(getattr(b, "ig_awaiting_follow_back", False)):
        return True
    wait_p = wait if wait is not None else ig_ready_wait_payload(db, b)
    if wait_p.get("applies") and wait_p.get("unlocked") is False:
        return True
    gate_p = gate if gate is not None else messaging_gate_payload(db, b)
    if gate_p.get("can_message") is False:
        reason = str(gate_p.get("can_message_reason") or "").lower()
        if "daily" in reason or "cap" in reason or "quota" in reason:
            return False
        return True
    return False


def contact_queue_tab_slug(
    db,
    b: Business,
    *,
    stage=None,
    wait: Optional[dict] = None,
    gate: Optional[dict] = None,
) -> str:
    """Mobile/web CQ tab id for this prospect (selected|lined_up|ready|…)."""
    if is_already_connected(b):
        return "connected"
    if is_cannot_contact(b):
        return "cannot"
    if bool((getattr(b, "current_booking_software", None) or "").strip()):
        return "booking"
    slug = ""
    if stage is not None:
        slug = (getattr(stage, "slug", None) or "") or ""
    elif getattr(b, "pipeline_stage_id", None):
        st = db.get(PipelineStage, b.pipeline_stage_id)
        slug = (st.slug if st else "") or ""
    if slug == "engaged":
        return "engaged"
    kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
    if slug == "not_engaged" or kind == _NOT_ENGAGED_KIND:
        return "not_engaged"
    if _is_contacted_queue_state(b):
        return "contacted"
    if bool(getattr(b, "ready_for_contact", False)):
        return "lined_up" if is_lined_up_waiting(db, b, wait=wait, gate=gate) else "ready"
    if bool(getattr(b, "marked_for_contact", False)):
        return "selected"
    return "all"


def lined_up_payload(
    db,
    b: Business,
    *,
    stage=None,
    wait: Optional[dict] = None,
    gate: Optional[dict] = None,
) -> dict:
    """Fields mobile clients use to place a lead on Lined up vs Ready."""
    wait_p = wait if wait is not None else ig_ready_wait_payload(db, b)
    gate_p = gate if gate is not None else messaging_gate_payload(db, b)
    lined = is_lined_up_waiting(db, b, wait=wait_p, gate=gate_p)
    tab = contact_queue_tab_slug(db, b, stage=stage, wait=wait_p, gate=gate_p)
    return {
        "lined_up": lined,
        "queue_tab": tab,
        "can_message": bool(gate_p.get("can_message")),
        "can_message_reason": gate_p.get("can_message_reason") or "",
        "ig_ready_wait": wait_p,
    }


def set_ig_awaiting_follow_back(b: Business, awaiting: bool) -> None:
    b.ig_awaiting_follow_back = bool(awaiting)
    b.updated_at = _utcnow()


def promote_to_ready(db, b: Business, *, actor_id: Optional[int] = None) -> dict:
    assert_ready_for_contact(b)
    b.marked_for_contact = True
    b.ready_for_contact = True
    stamp_ig_ready_at(b)
    clear_cannot_contact(b, rematch=False)
    if is_already_connected(b):
        clear_already_connected(b, rematch=False)
        b.marked_for_contact = True
        b.ready_for_contact = True
    b.updated_at = _utcnow()
    advance_at_least(db, b, "ready_to_contact", actor_id=actor_id, note="Promoted to Ready to contact")
    db.commit()
    db.refresh(b)
    wait = ig_ready_wait_payload(db, b)
    gate = messaging_gate_payload(db, b)
    lined = lined_up_payload(db, b, wait=wait, gate=gate)
    return {
        "ok": True,
        "ready_for_contact": True,
        "outreach_channel": b.outreach_channel or "",
        "ig_ready_at": wait.get("ig_ready_at") or "",
        "ig_ready_wait": wait,
        **gate,
        "lined_up": lined["lined_up"],
        "queue_tab": lined["queue_tab"],
    }


def demote_to_to_contact(db, b: Business, *, actor_id: Optional[int] = None, note: str = "") -> dict:
    """Ready → To contact prep; keep channel + warm ticks."""
    b.marked_for_contact = True
    b.ready_for_contact = False
    b.contacted = False
    clear_ig_ready_at(b)
    b.updated_at = _utcnow()
    db.add(
        Activity(
            business_id=b.id,
            activity_type="demoted_to_contact",
            summary="Demoted from Ready to To contact",
            outcome=(note or "")[:500],
            created_by=actor_id,
        )
    )
    pl = (b.product_line or "STANDALONE").upper()
    target = get_stage(db, pl, "to_contact")
    moved = False
    if target:
        # move_stage commits flags + stage together
        move_stage(db, b, target.id, actor_id=actor_id, note=note or "Demoted to To contact", force=True)
        moved = True
    else:
        db.commit()
        db.refresh(b)
    return {"ok": True, "ready_for_contact": False, "stage_moved": moved, "ig_ready_at": ""}


def maybe_promote_follow_up(
    db, b: Business, *, actor_id: Optional[int] = None, commit: bool = True
) -> bool:
    """Move contacted → follow_up_3 / follow_up_7 when due/past or days-since gap.

    Skips call_today and ladder_complete (grace → Lost via close_exhausted_ladders).
    Syncs Pipeline Follow-up columns with Contacted +3/+7 passed buckets.
    """
    if not b.contacted or b.lost:
        return False
    kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
    if kind in ("call_today", _LADDER_COMPLETE_KIND):
        return False
    due = getattr(b, "next_follow_up_at", None)
    since = days_since_last_contact(b)
    ready = False
    if due:
        due_aware = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
        if due_aware <= _utcnow():
            ready = True
    elif since >= 3:
        # No due date but Contacted filter already shows +3/+7 passed
        ready = True
    if not ready:
        return False
    target = follow_up_target_slug(b)
    current = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
    if current and current.slug not in ("contacted", "ready_to_contact", "to_contact", "identified", "follow_up"):
        if current.slug in _FOLLOW_UP_SLUGS:
            # Allow +3 → +7 if kind/horizon says so; never regress.
            if _stage_index(current.slug, b.product_line or "STANDALONE") >= _stage_index(
                target, b.product_line or "STANDALONE"
            ):
                return False
        elif _stage_index(current.slug, b.product_line or "STANDALONE") > _stage_index(
            "follow_up_7", b.product_line or "STANDALONE"
        ):
            return False
    return advance_at_least(
        db,
        b,
        target,
        actor_id=actor_id,
        note=f"Auto: scheduled follow-up due → {target}",
        commit=commit,
    )


def follow_up_badge(b: Business) -> dict:
    """UI badge helpers for Contacted / Follow-up columns."""
    due = getattr(b, "next_follow_up_at", None)
    kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
    if kind == "call_today":
        return {"kind": "call_today", "label": "Call today", "days": 0}
    if kind == _NOT_ENGAGED_KIND:
        return {"kind": "not_engaged", "label": "Not engaged — Engaged or Lost", "days": None}
    if kind == _LADDER_COMPLETE_KIND:
        if not due:
            return {"kind": "ladder_complete", "label": "Ladder done — moving to Not engaged", "days": None}
        due_aware = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
        delta_days = (due_aware.date() - _utcnow().date()).days
        if delta_days < 0:
            return {"kind": "ladder_complete", "label": "Closing → Not engaged", "days": delta_days}
        if delta_days == 0:
            return {"kind": "ladder_complete", "label": "Not engaged starts today", "days": 0}
        return {"kind": "ladder_complete", "label": f"Not engaged in {delta_days}d", "days": delta_days}
    if not due:
        return {"kind": "", "label": "", "days": None}
    due_aware = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
    now = _utcnow()
    delta_days = (due_aware.date() - now.date()).days
    if delta_days < 0:
        return {"kind": "overdue", "label": f"Overdue {-delta_days}d", "days": delta_days}
    if delta_days == 0:
        return {"kind": "due_today", "label": "Due today", "days": 0}
    # Future due — still Contacted (waiting); do not label as Follow-up +3/+7 yet
    return {
        "kind": "scheduled",
        "label": f"Follow-up due in {delta_days}d",
        "days": delta_days,
    }


def _setting_value(db, key: str, default: str = "") -> str:
    """Read AppSetting with short process TTL to avoid repeat SELECTs (Prisma ops)."""
    from app.services.read_cache import TTL_APP_SETTING_S, get_or_set

    cache_key = f"appsetting:{key}"

    def _load():
        row = db.scalar(select(AppSetting).where(AppSetting.key == key))
        if not row or row.value is None:
            return None
        return str(row.value)

    cached = get_or_set(cache_key, TTL_APP_SETTING_S, _load)
    if cached is None:
        return default
    return cached


def ig_soft_dm_daily_cap(db) -> int:
    raw = _setting_value(db, "ig_soft_dm_daily_cap", "8").strip() or "8"
    try:
        return max(0, int(raw))
    except ValueError:
        return 8


def _timezone_for_quota(db):
    from zoneinfo import ZoneInfo

    name = _setting_value(db, "default_timezone", "Australia/Sydney").strip() or "Australia/Sydney"
    try:
        return ZoneInfo(name), name
    except Exception:
        return ZoneInfo("Australia/Sydney"), "Australia/Sydney"


def ig_soft_dm_day_bounds(db) -> tuple[datetime, datetime, str]:
    """UTC-aware [start, end) for 'today' in default_timezone."""
    tz, name = _timezone_for_quota(db)
    now_local = datetime.now(timezone.utc).astimezone(tz)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), name


def ig_soft_dm_usage_today(db) -> int:
    """Count IG outreach_sent activities created today (default_timezone day)."""
    start, end, _ = ig_soft_dm_day_bounds(db)
    rows = db.scalars(
        select(Activity).where(
            Activity.activity_type == "outreach_sent",
            Activity.channel == "instagram",
            Activity.created_at >= start,
            Activity.created_at < end,
        )
    ).all()
    return len(rows)


def _lock_ig_soft_dm_cap_setting(db) -> AppSetting:
    """Row-lock the cap setting so concurrent confirms serialize quota checks."""
    row = db.scalar(
        select(AppSetting).where(AppSetting.key == "ig_soft_dm_daily_cap").with_for_update()
    )
    if row:
        return row
    db.add(AppSetting(key="ig_soft_dm_daily_cap", value="8"))
    db.flush()
    row = db.scalar(
        select(AppSetting).where(AppSetting.key == "ig_soft_dm_daily_cap").with_for_update()
    )
    if not row:
        raise RuntimeError("ig_soft_dm_daily_cap setting missing after insert")
    return row


def ig_outreach_quota(db) -> dict:
    cap = ig_soft_dm_daily_cap(db)
    used = ig_soft_dm_usage_today(db)
    _, _, tz_name = ig_soft_dm_day_bounds(db)
    remaining = max(0, cap - used)
    return {
        "cap": cap,
        "used": used,
        "remaining": remaining,
        "timezone": tz_name,
    }


def assert_ig_soft_send_allowed(db, b: Business, *, skip_cap: bool = False) -> None:
    """Raise ValueError with operator-facing message if IG soft confirm is blocked.

    When skip_cap is True (already instagram_sent), warm is not re-required for note-only
    re-confirms. Fresh IG sends on already-contacted leads only need Follow ticked.
    """
    if not skip_cap:
        _lock_ig_soft_dm_cap_setting(db)
    if not ig_warm_complete(b):
        if skip_cap:
            # Re-confirm / note update on a lead already marked IG-sent.
            return
        if ig_warm_follow_only(b):
            raise ValueError("IG warm incomplete: follow")
        missing = []
        if not getattr(b, "ig_warm_follow", False):
            missing.append("follow")
        if not (getattr(b, "ig_warm_like", False) or getattr(b, "ig_warm_comment", False)):
            missing.append("like or comment")
        raise ValueError(f"IG warm incomplete: {', '.join(missing) or 'follow + like/comment'}")
    if skip_cap:
        return
    assert_ig_ready_wait_elapsed(db, b)
    quota = ig_outreach_quota(db)
    if quota["remaining"] <= 0:
        raise ValueError(
            f"IG soft DM daily cap reached ({quota['used']}/{quota['cap']} in {quota['timezone']})"
        )


def maybe_log_ig_warm_complete(db, b: Business, *, actor_id: Optional[int] = None, before: dict) -> None:
    """When required warm ticks flip complete, log one sales Activity (not outreach_sent)."""
    follow_only = ig_warm_follow_only(b)
    if follow_only:
        was = bool(before.get("ig_warm_follow"))
        outcome = "follow"
    else:
        was_follow = bool(before.get("ig_warm_follow"))
        was_extra = bool(before.get("ig_warm_like") or before.get("ig_warm_comment"))
        was = was_follow and was_extra
        outcome = "follow+" + ("like" if getattr(b, "ig_warm_like", False) else "comment")
    if was or not ig_warm_complete(b):
        return
    db.add(
        Activity(
            business_id=b.id,
            activity_type="instagram",
            channel="instagram",
            summary="IG warm complete",
            outcome=outcome,
            created_by=actor_id,
        )
    )


def remap_legacy_follow_up_stages(
    db, *, product_line: Optional[str] = None, limit: int = 2000, commit: bool = True
) -> int:
    """Move prospects still on inactive legacy follow_up → follow_up_3 / follow_up_7."""
    stages = list(db.scalars(select(PipelineStage).where(PipelineStage.slug == "follow_up")).all())
    if product_line:
        stages = [s for s in stages if s.product_line == product_line.upper()]
    if not stages:
        return 0
    stage_ids = [s.id for s in stages]
    rows = db.scalars(
        select(Business)
        .where(Business.pipeline_stage_id.in_(stage_ids))
        .limit(max(1, min(int(limit), 5000)))
    ).all()
    moved = 0
    for b in rows:
        target_slug = follow_up_target_slug(b)
        pl = (b.product_line or "STANDALONE").upper()
        target = get_stage(db, pl, target_slug)
        if not target:
            continue
        move_stage(
            db,
            b,
            target.id,
            note=f"Auto: legacy follow_up → {target_slug}",
            force=True,
            commit=commit,
        )
        moved += 1
    return moved


def promote_due_follow_ups(db, *, product_line: Optional[str] = None, actor_id: Optional[int] = None, limit: int = 500) -> int:
    """Batch promote contacted → follow_up_3/7 when scheduled due is due/past.

    Also moves ladder_complete grace → Not engaged. Single commit at the end.
    """
    remap_legacy_follow_up_stages(db, product_line=product_line, limit=limit, commit=False)
    q = select(Business).where(
        Business.contacted.is_(True),
        or_(Business.lost.is_(False), Business.lost.is_(None)),
        Business.next_follow_up_at.is_not(None),
    )
    if product_line:
        q = q.where(Business.product_line == product_line.upper())
    rows = db.scalars(q.limit(max(1, min(int(limit), 2000)))).all()
    moved = 0
    for b in rows:
        if maybe_promote_follow_up(db, b, actor_id=actor_id, commit=False):
            moved += 1
    closed = close_exhausted_ladders(db, actor_id=actor_id, limit=limit, commit=False)
    db.commit()
    return moved + closed


def _contacted_is_due_for_plus3(b: Business) -> bool:
    """True when Contacted lead belongs in +3 work (due/past or 3d+ since last send)."""
    kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
    if kind in _PLUS7_KINDS or kind == _LADDER_COMPLETE_KIND:
        return False
    due = getattr(b, "next_follow_up_at", None)
    if due:
        due_aware = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
        return due_aware <= _utcnow()
    return days_since_last_contact(b) >= 3


def backfill_due_contacted_to_plus3(
    db, *, product_line: Optional[str] = None, actor_id: Optional[int] = None, limit: int = 2000
) -> dict:
    """One-shot: due Contacted cards → follow_up_kind=plus3 + Pipeline Follow-up +3.

    Skips plus7 / ladder_complete. Converts empty / call_today / scheduled kinds.
    Ensures next_follow_up_at is due (now) when missing so CQ +3 filter matches.
    """
    q = select(Business).where(
        Business.contacted.is_(True),
        or_(Business.lost.is_(False), Business.lost.is_(None)),
        or_(Business.archived.is_(False), Business.archived.is_(None)),
    )
    if product_line:
        q = q.where(Business.product_line == product_line.upper())
    rows = db.scalars(q.limit(max(1, min(int(limit), 5000)))).all()
    updated = 0
    promoted = 0
    skipped = 0
    samples: list[dict] = []
    for b in rows:
        if not _contacted_is_due_for_plus3(b):
            skipped += 1
            continue
        kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
        changed = False
        if kind not in ("plus3",):
            b.follow_up_kind = "plus3"
            changed = True
        if not getattr(b, "next_follow_up_at", None):
            b.next_follow_up_at = _utcnow()
            changed = True
        elif kind == "call_today":
            # Clear same-day call hold so promote + CQ treat as +3 due
            b.follow_up_kind = "plus3"
            changed = True
        b.updated_at = _utcnow()
        if changed:
            updated += 1
        if maybe_promote_follow_up(db, b, actor_id=actor_id, commit=False):
            promoted += 1
        if len(samples) < 25:
            samples.append(
                {
                    "id": b.id,
                    "name": b.name,
                    "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
                    "next_follow_up_at": (
                        b.next_follow_up_at.isoformat() if b.next_follow_up_at else ""
                    ),
                }
            )
    db.commit()
    return {
        "ok": True,
        "scanned": len(rows),
        "kind_updated": updated,
        "promoted_follow_up_3": promoted,
        "skipped_not_due_or_past_plus3": skipped,
        "sample": samples,
    }


def _activity_summary_mentions(db, business_id: int, needle: str) -> bool:
    n = int(
        db.scalar(
            select(func.count())
            .select_from(Activity)
            .where(
                Activity.business_id == business_id,
                Activity.summary.ilike(f"%{needle}%"),
            )
        )
        or 0
    )
    return n > 0


def _plus3_send_activity_evidence(db, business_id: int) -> bool:
    """Activity/log evidence of a post-cold follow-up confirm (ignores flags)."""
    outreach = int(
        db.scalar(
            select(func.count())
            .select_from(Activity)
            .where(
                Activity.business_id == business_id,
                Activity.activity_type == "outreach_sent",
            )
        )
        or 0
    )
    if outreach >= 2:
        return True
    from app.models import ActivityLog

    legacy = int(
        db.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.business_id == business_id,
                ActivityLog.kind == "confirmed_sent",
            )
        )
        or 0
    )
    if legacy >= 2:
        return True
    notes = int(
        db.scalar(
            select(func.count())
            .select_from(Activity)
            .where(
                Activity.business_id == business_id,
                Activity.activity_type == "note",
                Activity.summary.ilike("%Updated after%"),
            )
        )
        or 0
    )
    if outreach >= 1 and notes >= 1:
        return True
    return _activity_summary_mentions(db, business_id, "Follow-up +3")


def plus3_follow_up_was_sent(db, business_id: int) -> bool:
    """True when there is evidence of a post-cold follow-up confirm (required before +7).

    Signals (any one is enough):
      - follow_up_3_sent flag
      - ladder kind past +3 (plus7 / ladder_complete / not_engaged)
      - 2+ outreach_sent / confirmed_sent / reconfirm note
      - activity summary mentioning Follow-up +3
    """
    b = db.get(Business, business_id)
    if b and bool(getattr(b, "follow_up_3_sent", False)):
        return True
    if b:
        kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
        if kind in _PLUS7_KINDS or kind in (_LADDER_COMPLETE_KIND, _NOT_ENGAGED_KIND):
            return True
        if bool(getattr(b, "follow_up_7_sent", False)):
            return True
    return _plus3_send_activity_evidence(db, business_id)


def plus7_follow_up_was_sent(db, business_id: int) -> bool:
    """True when there is evidence of a +7 follow-up confirm-sent."""
    b = db.get(Business, business_id)
    if b and bool(getattr(b, "follow_up_7_sent", False)):
        return True
    if b:
        kind = (getattr(b, "follow_up_kind", None) or "").strip().lower()
        if kind in (_LADDER_COMPLETE_KIND, _NOT_ENGAGED_KIND):
            return True
        if getattr(b, "pipeline_stage_id", None):
            st = db.get(PipelineStage, b.pipeline_stage_id)
            if st and (st.slug or "") == "not_engaged":
                return True
    return _activity_summary_mentions(db, business_id, "Follow-up +7")


def backfill_follow_up_sent_flags(
    db, *, product_line: Optional[str] = None, limit: int = 5000
) -> dict:
    """Set follow_up_3_sent / follow_up_7_sent from existing ladder evidence.

    One-shot for leads that already sent +3/+7 before flags existed.
    Never clears a true flag.
    """
    q = select(Business).where(
        Business.contacted.is_(True),
        or_(Business.lost.is_(False), Business.lost.is_(None)),
        or_(Business.archived.is_(False), Business.archived.is_(None)),
    )
    if product_line:
        q = q.where(Business.product_line == product_line.upper())
    rows = db.scalars(q.limit(max(1, min(int(limit), 10000)))).all()
    set_plus3 = 0
    set_plus7 = 0
    skipped = 0
    samples: list[dict] = []
    for b in rows:
        want3 = plus3_follow_up_was_sent(db, b.id)
        want7 = plus7_follow_up_was_sent(db, b.id)
        # +7 evidence implies +3 was also sent on the ladder
        if want7:
            want3 = True
        changed = False
        if want3 and not bool(getattr(b, "follow_up_3_sent", False)):
            b.follow_up_3_sent = True
            set_plus3 += 1
            changed = True
        if want7 and not bool(getattr(b, "follow_up_7_sent", False)):
            b.follow_up_7_sent = True
            set_plus7 += 1
            changed = True
        if changed:
            b.updated_at = _utcnow()
            if len(samples) < 25:
                samples.append(
                    {
                        "id": b.id,
                        "name": b.name,
                        "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
                        "follow_up_3_sent": bool(b.follow_up_3_sent),
                        "follow_up_7_sent": bool(b.follow_up_7_sent),
                    }
                )
        else:
            skipped += 1
    db.commit()
    return {
        "ok": True,
        "scanned": len(rows),
        "set_follow_up_3_sent": set_plus3,
        "set_follow_up_7_sent": set_plus7,
        "skipped_unchanged": skipped,
        "sample": samples,
    }


def demote_plus7_missing_plus3_send(
    db, *, product_line: Optional[str] = None, actor_id: Optional[int] = None, limit: int = 2000
) -> dict:
    """Move plus7 leads that never had a +3 confirm-sent back to plus3.

    Keeps ladder_complete alone. Sets due to now so Contact queue shows Follow-up +3,
    and force-moves Pipeline follow_up_7 → follow_up_3 when needed.
    """
    q = select(Business).where(
        Business.contacted.is_(True),
        or_(Business.lost.is_(False), Business.lost.is_(None)),
        or_(Business.archived.is_(False), Business.archived.is_(None)),
        Business.follow_up_kind.in_(tuple(_PLUS7_KINDS)),
    )
    if product_line:
        q = q.where(Business.product_line == product_line.upper())
    rows = db.scalars(q.limit(max(1, min(int(limit), 5000)))).all()
    demoted = 0
    skipped_ok = 0
    samples: list[dict] = []
    for b in rows:
        if plus3_follow_up_was_sent(db, b.id):
            skipped_ok += 1
            continue
        b.follow_up_kind = "plus3"
        b.follow_up_7_sent = False
        # Due now → CQ Follow-up +3 (not waiting Contacted / not +7)
        b.next_follow_up_at = _utcnow()
        b.updated_at = _utcnow()
        pl = (b.product_line or "STANDALONE").upper()
        target = get_stage(db, pl, "follow_up_3")
        current = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
        if target and (not current or current.slug != "follow_up_3"):
            move_stage(
                db,
                b,
                target.id,
                actor_id=actor_id,
                note="Auto: +7 without +3 send → Follow-up +3",
                force=True,
                commit=False,
            )
        demoted += 1
        if len(samples) < 25:
            samples.append(
                {
                    "id": b.id,
                    "name": b.name,
                    "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
                    "next_follow_up_at": (
                        b.next_follow_up_at.isoformat() if b.next_follow_up_at else ""
                    ),
                }
            )
    db.commit()
    return {
        "ok": True,
        "scanned": len(rows),
        "demoted_to_plus3": demoted,
        "skipped_has_plus3_send": skipped_ok,
        "sample": samples,
    }


def on_outreach_confirmed(
    db,
    b: Business,
    *,
    channel: str,
    actor_id: Optional[int] = None,
    follow_up_at: Optional[datetime] = None,
    outcome: str = "",
    notes: str = "",
    message: str = "",
    record_send: bool = True,
    already_contacted: bool = False,
) -> dict:
    """Email/WA/IG confirm-sent: activity + system ladder + auto stage advance.

    Ladder (client next_follow_up_at ignored):
      cold confirm → plus3 (+3 days)
      +3 follow-up confirm → marks follow_up_3_sent, plus7 (+7 days from that send)
      +7 follow-up confirm → marks follow_up_7_sent, ladder_complete (+3 day grace → Not engaged)

    record_send=False skips a new outreach_sent row (re-confirm / note-only) so IG
    daily cap is not burned twice for the same lead.
    """
    _ = follow_up_at  # system-owned; ignore client due
    biz_name = (b.name or f"#{b.id}").strip()
    msg = (message or "").strip()
    note = (notes or "").strip()
    # Prefer full sent body for history; keep operator notes on the activity outcome line.
    stored_message = msg or note
    outcome_bits = [x for x in (outcome.strip() if outcome else "", f"note: {note}" if msg and note else "") if x]
    kind_before = (getattr(b, "follow_up_kind", None) or "").strip().lower()
    if already_contacted:
        if kind_before in _PLUS7_KINDS or kind_before == _LADDER_COMPLETE_KIND:
            step_label = "Follow-up +7"
        else:
            step_label = "Follow-up +3"
    else:
        step_label = "Cold"
    if record_send:
        db.add(
            Activity(
                business_id=b.id,
                activity_type="outreach_sent",
                channel=channel,
                summary=f"{biz_name} · Confirmed {channel} · {step_label}",
                outcome=" · ".join(outcome_bits),
                next_action=stored_message,
                created_by=actor_id,
            )
        )
    elif note or outcome or msg:
        db.add(
            Activity(
                business_id=b.id,
                activity_type="note",
                channel=channel,
                summary=f"{biz_name} · Updated after {channel} confirm · {step_label}",
                outcome=" · ".join(outcome_bits) or note,
                next_action=stored_message,
                created_by=actor_id,
            )
        )
    ladder_complete = False
    follow_up_step_sent = ""
    if already_contacted:
        if kind_before == _LADDER_COMPLETE_KIND:
            due = getattr(b, "next_follow_up_at", None) or (_utcnow() + timedelta(days=_LADDER_GRACE_DAYS))
            b.next_follow_up_at = due
            b.follow_up_kind = _LADDER_COMPLETE_KIND
            b.follow_up_7_sent = True
            ladder_complete = True
            follow_up_step_sent = "plus7"
        elif kind_before in _PLUS7_KINDS:
            due = _utcnow() + timedelta(days=_LADDER_GRACE_DAYS)
            b.next_follow_up_at = due
            b.follow_up_kind = _LADDER_COMPLETE_KIND
            b.follow_up_7_sent = True
            ladder_complete = True
            follow_up_step_sent = "plus7"
        else:
            # plus3 / call_today / empty → graduate to +7 after follow-up send
            due = _utcnow() + timedelta(days=7)
            b.next_follow_up_at = due
            b.follow_up_kind = "plus7"
            b.follow_up_3_sent = True
            follow_up_step_sent = "plus3"
    else:
        due = _utcnow() + timedelta(days=3)
        b.next_follow_up_at = due
        b.follow_up_kind = "plus3"

    if ladder_complete:
        title = f"{biz_name} · Reply window after +7"
        description = msg or note or (
            f"Ladder complete — mark Engaged if they reply, else Not engaged in {_LADDER_GRACE_DAYS} days"
        )
    else:
        title = f"{biz_name} · Follow up after {channel}"
        description = msg or note or "Auto-created when outreach was confirmed sent"

    existing = db.scalar(
        select(Task).where(
            Task.business_id == b.id,
            Task.status == "open",
            or_(
                Task.title.ilike("%follow%"),
                Task.title.ilike("%call today%"),
                Task.title.ilike("%reply window%"),
                Task.title.ilike("%ladder%"),
                Task.title.ilike("%not engaged%"),
            ),
        )
    )
    if existing:
        existing.title = title
        existing.description = description
        existing.due_at = due
        existing.priority = existing.priority or "high"
        existing.updated_at = _utcnow()
    else:
        db.add(
            Task(
                business_id=b.id,
                title=title,
                description=description,
                priority="high",
                status="open",
                due_at=due,
                owner_id=actor_id,
            )
        )
    # Confirm-sent lands in Contacted only. Follow-up waits for scheduled due.
    # After +7 send, keep pipeline on follow_up_7 during reply grace → Not engaged.
    b.ready_for_contact = False
    clear_ig_ready_at(b)
    if ladder_complete:
        advance_at_least(
            db, b, "follow_up_7", actor_id=actor_id, note=f"Auto: +7 sent · reply grace after {channel}"
        )
    else:
        advance_at_least(db, b, "contacted", actor_id=actor_id, note=f"Auto after {channel} confirm-sent")
    return {
        "ok": True,
        "channel": channel,
        "same_day_call": False,
        "follow_up_kind": b.follow_up_kind,
        "follow_up_step_sent": follow_up_step_sent,
        "follow_up_3_sent": bool(getattr(b, "follow_up_3_sent", False)),
        "follow_up_7_sent": bool(getattr(b, "follow_up_7_sent", False)),
        "ladder_complete": ladder_complete,
    }


def close_exhausted_ladders(
    db, *, actor_id: Optional[int] = None, limit: int = 500, commit: bool = True
) -> int:
    """Move ladder_complete leads past reply grace → Not engaged (manual Engaged / Lost)."""
    rows = db.scalars(
        select(Business)
        .where(
            Business.contacted.is_(True),
            Business.follow_up_kind == _LADDER_COMPLETE_KIND,
            Business.next_follow_up_at.is_not(None),
            or_(Business.lost.is_(False), Business.lost.is_(None)),
            or_(Business.archived.is_(False), Business.archived.is_(None)),
        )
        .limit(max(1, min(int(limit), 2000)))
    ).all()
    now = _utcnow()
    closed = 0
    for b in rows:
        due = getattr(b, "next_follow_up_at", None)
        if not due:
            continue
        due_aware = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
        if due_aware > now:
            continue
        cancel_open_follow_ups(db, b, commit=False)
        b.follow_up_kind = _NOT_ENGAGED_KIND
        b.updated_at = now
        ne_stage = get_stage(db, b.product_line or "STANDALONE", "not_engaged")
        if not ne_stage:
            continue
        move_stage(
            db,
            b,
            ne_stage.id,
            actor_id=actor_id,
            note="Auto: +7 sent, no engagement → Not engaged",
            force=True,
            commit=False,
        )
        closed += 1
    if commit and closed:
        db.commit()
    elif not commit:
        db.flush()
    return closed


def _is_contacted_queue_state(b: Business) -> bool:
    return bool(b.contacted or b.email_sent or b.whatsapp_sent or b.instagram_sent)


def revert_to_to_contact(
    db,
    b: Business,
    *,
    actor_id: Optional[int] = None,
    note: str = "",
    move_pipeline: bool = True,
) -> dict:
    """Undo confirm-sent: back to Ready (keep outreach_channel + warm ticks)."""
    was_contacted = _is_contacted_queue_state(b)
    b.contacted = False
    b.email_sent = False
    b.whatsapp_sent = False
    b.instagram_sent = False
    b.marked_for_contact = True
    b.ready_for_contact = True
    stamp_ig_ready_at(b)
    clear_cannot_contact(b, rematch=True)
    b.last_contacted_at = None
    b.next_follow_up_at = None
    b.follow_up_kind = ""
    b.follow_up_3_sent = False
    b.follow_up_7_sent = False
    b.updated_at = _utcnow()
    db.add(
        Activity(
            business_id=b.id,
            activity_type="reverted_to_contact",
            summary="Reverted from Contacted to Ready to contact",
            outcome=(note or "")[:500],
            created_by=actor_id,
        )
    )
    moved = False
    if move_pipeline:
        pl = (b.product_line or "STANDALONE").upper()
        target = get_stage(db, pl, "ready_to_contact")
        current = db.get(PipelineStage, b.pipeline_stage_id) if b.pipeline_stage_id else None
        terminal = ("won", "lost", "nurture", "subscribed", "churned")
        early = (
            "identified",
            "to_contact",
            "ready_to_contact",
            "contacted",
            "follow_up",
            "follow_up_3",
            "follow_up_7",
            "not_engaged",
        )
        if target and (not current or current.slug in early) and not (current and current.slug in terminal):
            if not current or current.slug != "ready_to_contact":
                move_stage(
                    db,
                    b,
                    target.id,
                    actor_id=actor_id,
                    note=note or "Reverted to Ready to contact",
                    force=True,
                )
                moved = True
                return {"ok": True, "reverted": True, "was_contacted": was_contacted, "stage_moved": moved}
    db.commit()
    db.refresh(b)
    return {"ok": True, "reverted": True, "was_contacted": was_contacted, "stage_moved": moved}


def on_marked_for_contact(db, b: Business, *, actor_id: Optional[int] = None) -> None:
    b.ready_for_contact = False
    clear_ig_ready_at(b)
    advance_at_least(db, b, "to_contact", actor_id=actor_id, note="Auto: marked for contact")


def mark_for_contact(db, b: Business, *, actor_id: Optional[int] = None, marked: bool = True) -> dict:
    """Discover / All → To contact (or unmark back to Discover). Mobile + web sales prefix."""
    from app.services.cannot_contact import clear_cannot_contact

    if marked:
        clear_cannot_contact(b, rematch=False)
        before = bool(getattr(b, "marked_for_contact", False))
        b.marked_for_contact = True
        b.ready_for_contact = False
        clear_ig_ready_at(b)
        b.updated_at = _utcnow()
        if not before:
            # on_marked_for_contact → advance_at_least commits the stage move
            on_marked_for_contact(db, b, actor_id=actor_id)
            db.add(
                Activity(
                    business_id=b.id,
                    activity_type="marked",
                    summary="Marked for To contact",
                    created_by=actor_id,
                )
            )
            db.commit()
            db.refresh(b)
        else:
            db.commit()
            db.refresh(b)
        return {"ok": True, "marked_for_contact": True, "ready_for_contact": False}

    b.marked_for_contact = False
    b.ready_for_contact = False
    b.outreach_channel = ""
    clear_ig_ready_at(b)
    b.updated_at = _utcnow()
    db.add(
        Activity(
            business_id=b.id,
            activity_type="unmarked",
            summary="Removed from To contact",
            created_by=actor_id,
        )
    )
    db.commit()
    db.refresh(b)
    return {"ok": True, "marked_for_contact": False, "ready_for_contact": False}


def on_discovery_saved(db, b: Business, *, actor_id: Optional[int] = None, painful_issue: str = "") -> None:
    # Discovery notes no longer auto-jump to Engaged (skips Contacted / +3/+7).
    # Pain still can nudge Qualified once already Engaged+.
    if painful_issue and len(painful_issue.strip()) > 20:
        stage = None
        if b.pipeline_stage_id:
            stage = db.get(PipelineStage, b.pipeline_stage_id)
        slug = (stage.slug if stage else "") or ""
        order = SAAS_ORDER if (b.product_line or "").upper() == "SAAS" else STANDALONE_ORDER
        if slug in order and order.index(slug) >= order.index("engaged"):
            advance_at_least(db, b, "qualified", actor_id=actor_id, note="Auto: discovery pain captured")


def on_demo_saved(db, b: Business, *, actor_id: Optional[int] = None, outcome: str = "") -> None:
    advance_at_least(db, b, "demo_completed", actor_id=actor_id, note="Auto: demo logged")
    oc = (outcome or "").lower()
    if any(k in oc for k in ("positive", "interested", "booked", "yes")):
        advance_at_least(db, b, "proposal_sent", actor_id=actor_id, note="Auto: positive demo")


def on_score_saved(db, b: Business, *, actor_id: Optional[int] = None) -> None:
    # Scores no longer auto-advance to Engaged — use mark_engaged explicitly.
    score = b.score_override if b.score_override is not None else b.qualification_score
    if score is not None and float(score) >= 7:
        stage = None
        if b.pipeline_stage_id:
            stage = db.get(PipelineStage, b.pipeline_stage_id)
        slug = (stage.slug if stage else "") or ""
        order = SAAS_ORDER if (b.product_line or "").upper() == "SAAS" else STANDALONE_ORDER
        if slug in order and order.index(slug) >= order.index("engaged"):
            advance_at_least(db, b, "qualified", actor_id=actor_id, note=f"Auto: score {score} ≥ 7")


def mark_engaged(
    db,
    b: Business,
    *,
    actor_id: Optional[int] = None,
    note: str = "",
    customer_response: str = "",
) -> dict:
    """Explicit Engaged transition (reply / human signal) — not auto from discovery/score.

    Cancels open ladder follow-ups — Engaged leaves the cold/+3/+7 cadence.
    Persists customer_response for the Contact queue Engaged tab.
    """
    if is_already_connected(b):
        raise ValueError("Already connected park — clear before Engaged")
    clear_cannot_contact(b, rematch=False)
    b.ig_awaiting_follow_back = False
    reply = (customer_response or "").strip()[:5000]
    if reply:
        b.customer_response = reply
    cancel_open_follow_ups(db, b, commit=False)
    b.updated_at = _utcnow()
    moved = advance_at_least(
        db,
        b,
        "engaged",
        actor_id=actor_id,
        note=(note or "Marked Engaged").strip()[:500] or "Marked Engaged",
    )
    outcome_bits = []
    if reply:
        outcome_bits.append(f"reply: {reply[:400]}")
    if (note or "").strip():
        outcome_bits.append((note or "").strip()[:400])
    db.add(
        Activity(
            business_id=b.id,
            activity_type="stage",
            summary="Marked Engaged",
            outcome=" · ".join(outcome_bits)[:500],
            created_by=actor_id,
        )
    )
    db.commit()
    db.refresh(b)
    return {
        "ok": True,
        "stage_moved": moved,
        "engaged": True,
        "customer_response": getattr(b, "customer_response", "") or "",
    }


def mark_lost(
    db,
    b: Business,
    *,
    actor_id: Optional[int] = None,
    lost_reason: str = "",
    note: str = "",
) -> dict:
    """Explicit Lost (e.g. from Not engaged tab) — cancels open ladder follow-ups."""
    if is_already_connected(b):
        raise ValueError("Already connected park — clear before Lost")
    reason = (lost_reason or "").strip()[:500]
    if not reason:
        raise ValueError("lost_reason is required")
    clear_cannot_contact(b, rematch=False)
    b.ig_awaiting_follow_back = False
    cancel_open_follow_ups(db, b, commit=False)
    b.updated_at = _utcnow()
    lost_stage = get_stage(db, b.product_line or "STANDALONE", "lost")
    if not lost_stage:
        raise ValueError("Lost stage missing — run stage seed")
    move_stage(
        db,
        b,
        lost_stage.id,
        actor_id=actor_id,
        note=(note or "Marked Lost").strip()[:500] or "Marked Lost",
        lost_reason=reason,
        force=True,
        commit=False,
    )
    db.add(
        Activity(
            business_id=b.id,
            activity_type="stage",
            summary="Marked Lost",
            outcome=reason[:500],
            created_by=actor_id,
        )
    )
    db.commit()
    db.refresh(b)
    return {"ok": True, "lost": True, "lost_reason": b.lost_reason or reason}


def on_proposal_sent(db, b: Business, *, actor_id: Optional[int] = None) -> None:
    advance_at_least(db, b, "proposal_sent", actor_id=actor_id, note="Auto: proposal/invoice created")


def _discovery_boost_from_notes(notes: list) -> float:
    if not notes:
        return 0.0
    boost = 1.5
    latest = notes[0]
    filled = sum(
        1
        for f in (
            "painful_issue",
            "desired_outcome",
            "buying_authority",
            "purchase_timing",
            "required_capabilities",
        )
        if (getattr(latest, f, None) or "").strip()
    )
    boost += filled * 0.6
    if (latest.painful_issue or "").strip():
        boost += min(2.0, len(latest.painful_issue.strip()) / 80.0)
    return boost


def _discovery_boost(db, business_id: int) -> float:
    notes = db.scalars(
        select(DiscoveryNote).where(DiscoveryNote.business_id == business_id).order_by(DiscoveryNote.id.desc()).limit(3)
    ).all()
    return _discovery_boost_from_notes(list(notes))


def _discovery_boost_map(db, business_ids: list[int]) -> dict[int, float]:
    """One query for discovery-note boosts (avoids N+1 in contact-queue ranking)."""
    ids = [int(i) for i in business_ids if i is not None]
    if not ids:
        return {}
    # Newest notes first; keep ≤3 per business in Python.
    rows = db.scalars(
        select(DiscoveryNote)
        .where(DiscoveryNote.business_id.in_(ids))
        .order_by(DiscoveryNote.id.desc())
    ).all()
    by_biz: dict[int, list] = {}
    for note in rows:
        bid = int(note.business_id)
        bucket = by_biz.setdefault(bid, [])
        if len(bucket) < 3:
            bucket.append(note)
    return {bid: _discovery_boost_from_notes(notes) for bid, notes in by_biz.items()}


_IG_BLOCKED_PATHS = frozenset(
    {
        "p",
        "reel",
        "reels",
        "stories",
        "direct",
        "explore",
        "accounts",
        "account",
        "about",
        "legal",
        "developer",
        "directory",
        "nametag",
        "login",
        "signup",
    }
)


def normalize_instagram_profile(value: Any) -> str:
    """
    Canonical https://www.instagram.com/{handle}/ or '' when empty.
    Raises ValueError for non-empty invalid input (reel/post/login/garbage).
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    if re.match(r"^(www\.)?instagram\.com([/?#]|$)", raw, flags=re.I):
        raw = "https://" + raw
    handle = ""
    if not re.match(r"^https?://", raw, flags=re.I):
        handle = raw.lstrip("@").strip().split("/")[0].split("?")[0].split("#")[0].strip()
    else:
        try:
            from urllib.parse import unquote, urlparse

            u = urlparse(raw)
            host = (u.hostname or "").lower()
            if host and "instagram.com" not in host:
                raise ValueError(
                    "Enter a valid Instagram @handle or profile URL (not a reel/post/login link)"
                )
            path = unquote(u.path or "").strip("/")
            part = (path.split("/")[0] if path else "").lstrip("@").strip()
            handle = part
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(
                "Enter a valid Instagram @handle or profile URL (not a reel/post/login link)"
            ) from e
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", handle or ""):
        raise ValueError(
            "Enter a valid Instagram @handle or profile URL (not a reel/post/login link)"
        )
    if handle.lower() in _IG_BLOCKED_PATHS:
        raise ValueError(
            "Enter a valid Instagram @handle or profile URL (not a reel/post/login link)"
        )
    return f"https://www.instagram.com/{handle}/"


def _channel_facts(b: Business) -> dict[str, Any]:
    try:
        socials = json.loads(b.social_links_json or "{}") or {}
    except Exception:
        socials = {}
    if not isinstance(socials, dict):
        socials = {}
    phone = (b.international_phone or b.phone or "").strip()
    digits = re.sub(r"\D+", "", phone)
    emails = [e.strip() for e in str(b.email or "").split(",") if e.strip()]
    website = (b.website or "").strip()
    ig = str(socials.get("instagram") or "").strip()
    return {
        "has_email": bool(emails),
        "has_phone": len(digits) >= 8,
        "has_website": bool(website),
        "has_instagram": bool(ig),
        "social_links": socials,
        "email": b.email or "",
        "phone": b.phone or "",
        "international_phone": b.international_phone or "",
        "website": website,
    }


def _get_queue_mode(db, mode: Optional[str] = None) -> dict:
    from app.services import ranking_modes as rm

    modes = rm.list_modes(db, active_only=True)
    by_slug = {m["slug"]: m for m in modes}
    if mode and mode.strip() in by_slug:
        return by_slug[mode.strip()]
    row = db.scalar(select(AppSetting).where(AppSetting.key == "contact_queue_mode"))
    val = (row.value if row else "") or "default"
    if val in by_slug:
        return by_slug[val]
    return modes[0] if modes else {"slug": "default", "name": "Balanced", "description": "", "filter": {}, "boost": {}}


def contact_queue_meta(
    db,
    *,
    product_line: str = "STANDALONE",
    mode: Optional[str] = None,
    country: Optional[str] = None,
    city: Optional[str] = None,
) -> dict:
    """Cheap fingerprint for contact-queue cache gating (no ranking / promote / gates)."""
    mode_meta = _get_queue_mode(db, mode)
    active = mode_meta.get("slug") or "default"
    pl = (product_line or "STANDALONE").upper()
    country_f = (country or "").strip()
    city_f = (city or "").strip()

    terminal_ids = list(
        db.scalars(
            select(PipelineStage.id).where(
                PipelineStage.product_line == pl,
                or_(
                    PipelineStage.is_won.is_(True),
                    PipelineStage.is_lost.is_(True),
                    PipelineStage.slug.in_(("won", "lost", "churned")),
                ),
            )
        ).all()
    )

    clauses = [
        or_(Business.archived.is_(False), Business.archived.is_(None)),
        or_(Business.opt_out.is_(False), Business.opt_out.is_(None)),
        Business.product_line == pl,
        or_(Business.lost.is_(False), Business.lost.is_(None)),
    ]
    if terminal_ids:
        clauses.append(
            or_(Business.pipeline_stage_id.is_(None), Business.pipeline_stage_id.notin_(terminal_ids))
        )
    if country_f:
        clauses.append(func.lower(Business.country) == country_f.lower())
    if city_f:
        clauses.append(func.lower(Business.city) == city_f.lower())

    row = db.execute(
        select(func.count(), func.max(Business.updated_at)).where(and_(*clauses))
    ).one()
    count = int(row[0] or 0)
    max_updated = row[1]
    max_iso = ""
    if max_updated is not None:
        if getattr(max_updated, "tzinfo", None) is None:
            max_updated = max_updated.replace(tzinfo=timezone.utc)
        max_iso = max_updated.isoformat()

    return {
        "count": count,
        "max_updated_at": max_iso,
        "mode": active,
        "product_line": pl,
        "country": country_f,
        "city": city_f,
    }


def rank_contact_queue(
    db,
    *,
    product_line: str = "STANDALONE",
    limit: int = 2000,
    mode: Optional[str] = None,
    country: Optional[str] = None,
    city: Optional[str] = None,
) -> dict:
    """Rank open prospects using a DB-backed ranking mode (CRUD)."""
    from app.services import ranking_modes as rm

    mode_meta = _get_queue_mode(db, mode)
    active = mode_meta.get("slug") or "default"
    filt = mode_meta.get("filter") or {}
    boost_cfg = mode_meta.get("boost") or {}
    stages = {s.id: s for s in list_stages(db, product_line)}
    # Hoist settings once — messaging_gate / ig_ready_wait used to SELECT AppSetting per lead.
    wait_days = ig_ready_wait_days(db)
    tz_pair = _timezone_for_quota(db)
    country_f = (country or "").strip()
    city_f = (city or "").strip()
    base_clauses = [
        or_(Business.archived.is_(False), Business.archived.is_(None)),
        or_(Business.opt_out.is_(False), Business.opt_out.is_(None)),
        Business.product_line == product_line,
    ]
    # Unscoped rows power the country/city filter menus (never collapse to the active filter).
    all_rows = db.scalars(select(Business).where(*base_clauses)).all()
    loc_map: dict[str, set[str]] = {}
    for b in all_rows:
        ctry = (b.country or "").strip() or "—"
        cty = (b.city or "").strip()
        loc_map.setdefault(ctry, set())
        if cty:
            loc_map[ctry].add(cty)
    locations = {
        ctry: sorted(cities, key=lambda x: x.lower())
        for ctry, cities in sorted(loc_map.items(), key=lambda kv: kv[0].lower())
    }
    rows = all_rows
    if country_f or city_f:
        rows = [
            b
            for b in all_rows
            if (not country_f or (b.country or "").strip().lower() == country_f.lower())
            and (not city_f or (b.city or "").strip().lower() == city_f.lower())
        ]
    disc_map = _discovery_boost_map(db, [b.id for b in rows])
    ranked = []
    for b in rows:
        stage = stages.get(b.pipeline_stage_id) if b.pipeline_stage_id else None
        if stage and (stage.is_won or stage.is_lost or stage.slug in ("won", "lost", "churned")):
            continue
        if b.lost:
            continue
        ch = _channel_facts(b)
        flags = {
            "email_sent": bool(b.email_sent),
            "whatsapp_sent": bool(b.whatsapp_sent),
            "instagram_sent": bool(b.instagram_sent),
            "marked_for_contact": bool(b.marked_for_contact),
            "ready_for_contact": bool(getattr(b, "ready_for_contact", False)),
            "contacted": bool(b.contacted),
        }
        # Always keep workflow tabs populated even when the active ranking mode
        # filters by channel (otherwise Discover → To contact "disappears").
        has_booking = bool((getattr(b, "current_booking_software", None) or "").strip())
        stage_slug = (stage.slug if stage else "") or ""
        keep_for_tab = (
            is_cannot_contact(b)
            or has_booking
            or is_already_connected(b)
            or bool(flags.get("ready_for_contact"))
            or bool(flags.get("marked_for_contact"))
            or bool(flags.get("contacted"))
            or bool(flags.get("email_sent"))
            or bool(flags.get("whatsapp_sent"))
            or bool(flags.get("instagram_sent"))
            or stage_slug == "engaged"
            or stage_slug == "not_engaged"
        )
        if not rm.match_filter(filt, ch=ch, b_flags=flags) and not keep_for_tab:
            continue
        base = float(b.score_override if b.score_override is not None else (b.qualification_score or 0) or 0)
        disc = float(disc_map.get(int(b.id), 0.0))
        marked = 2.0 if b.marked_for_contact else 0.0
        contacted_penalty = -1.5 if b.contacted and not b.next_follow_up_at else 0.0
        stage_bonus = 0.0
        if stage:
            stage_bonus = {
                "ready_to_contact": 3.5,
                "to_contact": 3.0,
                "identified": 1.0,
                "contacted": 0.5,
                "follow_up": 2.5,
                "follow_up_3": 2.5,
                "follow_up_7": 2.6,
                "not_engaged": 2.4,
                "engaged": 2.0,
                "qualified": 1.5,
            }.get(stage.slug, 0.0)
        mode_pts, mode_tags = rm.mode_boost_points(boost_cfg)
        if active == "default":
            # Max-yield To contact order: phone+IG → IG only → phone only → rest
            if ch["has_phone"] and ch["has_instagram"]:
                mode_pts += 2.0
                mode_tags.append("phone + IG")
            elif ch["has_instagram"]:
                mode_pts += 1.2
                mode_tags.append("IG only")
            elif ch["has_phone"]:
                mode_pts += 0.8
                mode_tags.append("phone only")
            if ch["has_website"] and not ch["has_email"]:
                mode_pts += 0.3
                mode_tags.append("site w/o email")
        rank = round(base + disc + marked + contacted_penalty + stage_bonus + mode_pts, 2)
        why = []
        if base:
            why.append(f"score {base:g}")
        if disc:
            why.append(f"discovery +{disc:.1f}")
        if marked:
            why.append("starred")
        if stage:
            why.append(stage.name)
        why.extend(mode_tags)
        gate = messaging_gate_payload(db, b, wait_days=wait_days, tz_pair=tz_pair)
        wait_p = gate.get("ig_ready_wait") or {}
        lined = is_lined_up_waiting(db, b, wait=wait_p, gate=gate)
        qtab = contact_queue_tab_slug(db, b, stage=stage, wait=wait_p, gate=gate)
        ranked.append(
            {
                "id": b.id,
                "name": b.name,
                "city": b.city,
                "country": b.country,
                "category": b.category,
                "product_line": b.product_line,
                "stage": {"id": stage.id, "name": stage.name, "slug": stage.slug} if stage else None,
                "qualification_score": b.qualification_score,
                "score_override": b.score_override,
                "marked_for_contact": bool(b.marked_for_contact),
                "ready_for_contact": bool(getattr(b, "ready_for_contact", False)),
                "outreach_channel": (getattr(b, "outreach_channel", None) or "").strip(),
                "follow_up_kind": (getattr(b, "follow_up_kind", None) or "").strip(),
                "follow_up_3_sent": bool(getattr(b, "follow_up_3_sent", False)),
                "follow_up_7_sent": bool(getattr(b, "follow_up_7_sent", False)),
                "follow_up_badge": follow_up_badge(b),
                "contacted": bool(b.contacted),
                "engaged": stage_slug == "engaged",
                "not_engaged": stage_slug == "not_engaged" or (getattr(b, "follow_up_kind", None) or "").strip().lower() == "not_engaged",
                "lined_up": lined,
                "queue_tab": qtab,
                "opt_out": bool(b.opt_out),
                "outcome": b.outcome or "",
                "customer_response": (getattr(b, "customer_response", None) or "").strip(),
                **cannot_contact_payload(b),
                **already_connected_payload(b),
                "ig_awaiting_follow_back": bool(getattr(b, "ig_awaiting_follow_back", False)),
                "email": ch["email"],
                "phone": ch["phone"],
                "international_phone": ch["international_phone"],
                "website": ch["website"],
                "social_links": ch["social_links"],
                "email_sent": bool(b.email_sent),
                "whatsapp_sent": bool(b.whatsapp_sent),
                "instagram_sent": bool(b.instagram_sent),
                **ig_warm_payload(b),
                "ig_ready_at": b.ig_ready_at.isoformat() if getattr(b, "ig_ready_at", None) else "",
                "ig_ready_wait": wait_p,
                "can_message": gate.get("can_message"),
                "can_message_reason": gate.get("can_message_reason") or "",
                "last_contacted_at": b.last_contacted_at.isoformat() if getattr(b, "last_contacted_at", None) else "",
                "channels": {
                    "email": ch["has_email"],
                    "whatsapp": ch["has_phone"],
                    "instagram": ch["has_instagram"],
                },
                "google_maps_url": b.google_maps_url or "",
                "current_booking_software": (getattr(b, "current_booking_software", None) or "").strip(),
                "has_booking": bool((getattr(b, "current_booking_software", None) or "").strip()),
                "next_follow_up_at": b.next_follow_up_at.isoformat() if b.next_follow_up_at else "",
                "rank_score": rank,
                "why": ", ".join(why) or "base priority",
                "why_parts": why,
            }
        )
    ranked.sort(key=lambda r: (-r["rank_score"], (r.get("country") or ""), (r.get("city") or ""), r["name"] or ""))
    # limit<=0 means return every matching candidate (hard safety ceiling still applies)
    hard_ceiling = 10000
    if int(limit or 0) <= 0:
        out = ranked[:hard_ceiling]
    else:
        out = ranked[: max(1, min(int(limit), hard_ceiling))]
    modes_ui = [
        {"id": m["slug"], "slug": m["slug"], "label": m["name"], "name": m["name"], "description": m["description"]}
        for m in rm.list_modes(db, active_only=True)
    ]
    return {
        "mode": active,
        "modes": modes_ui,
        "definition": mode_meta.get("description") or "",
        "mode_label": mode_meta.get("name") or active,
        "sample_size": len(out),
        "total_candidates": len(ranked),
        "country": country_f,
        "city": city_f,
        "locations": locations,
        "leads": out,
    }
