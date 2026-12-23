"""Settings, model escalation and spending."""
from fastapi import APIRouter, HTTPException

import cloud
import core

router = APIRouter()

@router.get("/api/config")
async def get_config():
    return core.load_config()

@router.post("/api/config")
async def set_config(cfg: dict):
    if not isinstance(cfg, dict):
        raise HTTPException(422, detail="Expected a JSON object")
    existing = core.load_config()
    # cloud_budget is the monthly paid-model spend ceiling; validate it as a
    # positive number (or None to disable the meter) before it lands.
    if "cloud_budget" in cfg:
        try:
            v = cfg["cloud_budget"]
            if v is not None and float(v) < 0:
                raise ValueError
            cfg["cloud_budget"] = None if v is None else float(v)
        except (TypeError, ValueError):
            raise HTTPException(422, detail="cloud_budget must be a non-negative number or None")
    existing.update(cfg)
    # teacher_tiers: free/paid model slugs for the tiered teacher system
    if "teacher_tiers" in cfg:
        tiers = cfg["teacher_tiers"]
        if isinstance(tiers, dict):
            for t in ("free", "paid"):
                if t in tiers and not isinstance(tiers[t], str):
                    raise HTTPException(422, detail=f"teacher_tiers.{t} must be a string")
    core.write_config(existing)
    return {"ok": True}


@router.post("/api/router/escalate")
async def router_escalate(req: dict):
    """Return the appropriate teacher model based on tier.
    Body: {"tier": "free" | "paid"} — returns {"model": <slug>, "tier": <tier>, "configured": bool}"""
    tier = req.get("tier", "free")
    model = cloud._get_teacher_model(tier)
    return {"model": model, "tier": tier, "configured": bool(model)}


@router.get("/api/router/teacher")
async def router_teacher():
    """Return current teacher model configuration."""
    cfg = core.load_config()
    return {
        "teacher_model": cfg.get("teacher_model", ""),
        "teacher_tiers": cfg.get("teacher_tiers", {"free": "", "paid": ""}),
    }


@router.get("/api/cost/summary")
async def cost_summary():
    """Month-to-date cloud spend vs. the configured budget — powers the
    '≈$X.XX used · N% left' line under the token count for paid models, and
    the same figure on each configured Paid-section card. Was @app.post while
    the frontend's refreshCostSummary() always called it with a bare fetch()
    (GET) — every request 404'd/405'd silently (try/catch swallowed it), so
    this line had never actually rendered."""
    return cloud._cost_summary()
