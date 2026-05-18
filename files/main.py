from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from supabase import create_client, Client
from dotenv import load_dotenv
from typing import Optional, List
from datetime import date, datetime
import os
from models import (
    GoalCreate, GoalUpdate, CheckinCreate, CheckinCommentUpdate,
    ShareGoalRequest, ReworkRequest
)

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

app = FastAPI(title="AtomQuest API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ====================== AUTH ======================
async def get_current_user(authorization: str = Header(...)):
    try:
        token = authorization.replace("Bearer ", "")
        user_resp = supabase.auth.get_user(token)
        if not user_resp or not user_resp.user:
            raise HTTPException(status_code=401, detail="Invalid token")

        user_id = user_resp.user.id
        profile = supabase.table("profiles").select("*").eq("id", user_id).single().execute()
        if not profile.data:
            raise HTTPException(status_code=401, detail="Profile not found")
        return profile.data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Unauthorized: {str(e)}")


def require_role(user: dict, *roles: str):
    if user["role"] not in roles:
        raise HTTPException(status_code=403, detail=f"Access denied. Required: {', '.join(roles)}")


# ====================== QUARTER LOGIC ======================
def is_goal_setting_phase() -> bool:
    """
    BRD: Goal Setting Phase opens 1st May.
    For hackathon demo we also allow it always — controlled by env var.
    Set BYPASS_PHASE_CHECK=true in Railway to allow goal creation any time.
    """
    if os.getenv("BYPASS_PHASE_CHECK", "false").lower() == "true":
        return True
    return datetime.now().month == 5


def get_active_quarter() -> str | None:
    month = datetime.now().month
    if month in [7, 8, 9]:   return "Q1"
    if month in [10, 11, 12]: return "Q2"
    if month in [1, 2, 3]:    return "Q3"
    if month in [4]:           return "Q4"
    return None


def is_quarter_open(quarter: str) -> bool:
    """Also bypassable for demo."""
    if os.getenv("BYPASS_PHASE_CHECK", "false").lower() == "true":
        return True
    if is_goal_setting_phase():
        return False
    month = datetime.now().month
    windows = {"Q1": [7, 8, 9], "Q2": [10, 11, 12], "Q3": [1, 2, 3], "Q4": [4]}
    return month in windows.get(quarter, [])


# ====================== SCORE COMPUTATION ======================
def compute_score(
    uom_type: str,
    target: float,
    achievement: float | None,
    completion_date=None,
    deadline=None,
) -> float | None:
    if achievement is None:
        return None
    try:
        if uom_type == "min":
            return min((achievement / target) * 100, 100) if target else 0
        elif uom_type == "max":
            return min((target / achievement) * 100, 100) if achievement > 0 else 0
        elif uom_type == "timeline":
            if not completion_date or not deadline:
                return None
            comp = date.fromisoformat(str(completion_date))
            dead = date.fromisoformat(str(deadline))
            if comp <= dead:
                return 100.0
            days_late = (comp - dead).days
            return max(0.0, 100.0 - days_late * 2)
        elif uom_type == "zero":
            return 100.0 if achievement == 0 else 0.0
    except Exception:
        return None


# ====================== HELPERS ======================
def map_goal_to_frontend(g: dict) -> dict:
    """Normalize DB row to the shape the frontend Goal type expects."""
    uom_map = {
        "min": "Min — Higher is better",
        "max": "Max — Lower is better",
        "timeline": "Timeline — Date based",
        "zero": "Zero-based — Zero = Success",
    }
    status_map = {
        "draft": "Draft",
        "submitted": "Submitted",
        "approved": "Approved",
        "rework": "Rework",
    }
    raw_status = g.get("status", "draft")
    fe_status = status_map.get(raw_status, "Draft")
    if g.get("locked") and raw_status == "approved":
        fe_status = "Locked"

    return {
        "id": g["id"],
        "thrustArea": g.get("thrust_area", ""),
        "title": g.get("title", ""),
        "description": g.get("description") or "",
        "uomType": g.get("uom_type", "min"),
        "uomLabel": uom_map.get(g.get("uom_type", "min"), g.get("uom_type", "")),
        "target": str(g.get("target") or g.get("deadline") or ""),
        "deadline": str(g.get("deadline")) if g.get("deadline") else None,
        "weightage": float(g.get("weightage") or 0),
        "status": fe_status,
        "score": None,  # computed from checkins — extend later
        "locked": bool(g.get("locked")),
    }


# ====================== ROUTES ======================
@app.get("/health")
def health():
    return {
        "status": "ok",
        "phase": "Goal Setting" if is_goal_setting_phase() else (get_active_quarter() or "Off-cycle"),
        "bypass_phase": os.getenv("BYPASS_PHASE_CHECK", "false"),
    }

@app.get("/quarter-status")
def quarter_status():
    return {
        "goal_setting_phase": is_goal_setting_phase(),
        "active_quarter": get_active_quarter(),
        "message": "May = Goal Setting Phase. Check-ins open from July.",
    }

@app.get("/me")
def get_me(user=Depends(get_current_user)):
    return user


# ──────────────────────────── GOALS ────────────────────────────

@app.get("/goals")
def get_my_goals(user=Depends(get_current_user)):
    require_role(user, "employee")
    data = (
        supabase.table("goals")
        .select("*")
        .eq("employee_id", user["id"])
        .order("created_at", desc=True)
        .execute()
    )
    return [map_goal_to_frontend(g) for g in (data.data or [])]


@app.post("/goals")
def create_goal(body: GoalCreate, user=Depends(get_current_user)):
    require_role(user, "employee")

    if not is_goal_setting_phase():
        raise HTTPException(
            400,
            "Goal creation is only allowed during Goal Setting Phase (May). "
            "Set BYPASS_PHASE_CHECK=true on Railway to enable for demo.",
        )

    # Count existing goals (exclude shared ones that were pushed to this employee)
    existing = (
        supabase.table("goals")
        .select("id")
        .eq("employee_id", user["id"])
        .execute()
    )
    if len(existing.data or []) >= 8:
        raise HTTPException(400, "Maximum 8 goals allowed per employee")

    if body.weightage < 10:
        raise HTTPException(400, "Minimum weightage per goal is 10%")

    # ── FIX: target must be numeric in DB; for timeline goals the frontend
    #    sends deadline separately and target=0. ──
    numeric_target: float
    if body.uom_type == "timeline":
        numeric_target = 0.0          # deadline is the real target for timeline goals
    elif body.uom_type == "zero":
        numeric_target = 0.0
    else:
        numeric_target = float(body.target) if body.target is not None else 0.0

    goal_data = {
        "employee_id": user["id"],
        "thrust_area": body.thrust_area,
        "title": body.title,
        "description": body.description,
        "uom_type": body.uom_type,
        "target": numeric_target,
        "deadline": str(body.deadline) if body.deadline else None,
        "weightage": float(body.weightage),
        "status": "draft",
        "locked": False,
        "is_shared": False,
    }

    try:
        result = supabase.table("goals").insert(goal_data).execute()
        if not result.data:
            raise HTTPException(500, "Failed to insert goal — no data returned")
        return map_goal_to_frontend(result.data[0])
    except HTTPException:
        raise
    except Exception as e:
        print("Supabase Error:", str(e))
        raise HTTPException(400, f"Failed to create goal: {str(e)}")


@app.put("/goals/{goal_id}")
def update_goal(goal_id: str, body: GoalUpdate, user=Depends(get_current_user)):
    """Allow employee to edit draft goals, or manager to edit during approval."""
    goal = supabase.table("goals").select("*").eq("id", goal_id).single().execute()
    if not goal.data:
        raise HTTPException(404, "Goal not found")

    g = goal.data
    # Employee can only edit their own draft/rework goals
    if user["role"] == "employee":
        if g["employee_id"] != user["id"]:
            raise HTTPException(403, "Not your goal")
        if g["status"] not in ("draft", "rework"):
            raise HTTPException(400, "Only draft or rework goals can be edited")

    update_data = {k: v for k, v in body.dict().items() if v is not None}
    if "deadline" in update_data:
        update_data["deadline"] = str(update_data["deadline"])

    result = supabase.table("goals").update(update_data).eq("id", goal_id).execute()
    # Audit if locked
    if g.get("locked"):
        for field, new_val in update_data.items():
            supabase.table("audit_log").insert({
                "goal_id": goal_id,
                "changed_by": user["id"],
                "field_changed": field,
                "old_value": str(g.get(field)),
                "new_value": str(new_val),
            }).execute()
    return map_goal_to_frontend(result.data[0])


@app.post("/goals/submit")
def submit_goals(user=Depends(get_current_user)):
    require_role(user, "employee")

    if not is_goal_setting_phase():
        raise HTTPException(400, "Goal submission only allowed during Goal Setting Phase (May)")

    goals = (
        supabase.table("goals")
        .select("*")
        .eq("employee_id", user["id"])
        .eq("status", "draft")
        .execute()
    )

    if not goals.data:
        raise HTTPException(400, "No draft goals found to submit")

    total = sum(float(g.get("weightage") or 0) for g in goals.data)
    if round(total) != 100:
        raise HTTPException(400, f"Total weightage must be exactly 100% (currently {total}%)")

    for g in goals.data:
        if float(g.get("weightage") or 0) < 10:
            raise HTTPException(400, f"Goal '{g.get('title')}' has weightage below 10%")

    ids = [g["id"] for g in goals.data]
    for gid in ids:
        supabase.table("goals").update({"status": "submitted"}).eq("id", gid).execute()

    return {"message": "Goals submitted successfully for manager approval", "count": len(ids)}


# ──────────────────────────── MANAGER ────────────────────────────

@app.get("/team-goals")
def get_team_goals(user=Depends(get_current_user)):
    require_role(user, "manager")
    employees = (
        supabase.table("profiles")
        .select("id,name,department,email")
        .eq("manager_id", user["id"])
        .execute()
    )
    if not employees.data:
        return {"employees": [], "goals": []}
    emp_ids = [e["id"] for e in employees.data]
    goals = (
        supabase.table("goals")
        .select("*")
        .in_("employee_id", emp_ids)
        .order("created_at", desc=True)
        .execute()
    )
    return {
        "employees": employees.data,
        "goals": [map_goal_to_frontend(g) for g in (goals.data or [])],
    }


@app.post("/goals/{goal_id}/approve")
def approve_goal(goal_id: str, user=Depends(get_current_user)):
    require_role(user, "manager")
    goal = supabase.table("goals").select("*").eq("id", goal_id).single().execute()
    if not goal.data:
        raise HTTPException(404, "Goal not found")
    supabase.table("goals").update({"status": "approved", "locked": True}).eq("id", goal_id).execute()
    supabase.table("audit_log").insert({
        "goal_id": goal_id,
        "changed_by": user["id"],
        "field_changed": "status",
        "old_value": goal.data["status"],
        "new_value": "approved",
    }).execute()
    return {"approved": True}


@app.post("/goals/{goal_id}/rework")
def rework_goal(goal_id: str, body: ReworkRequest, user=Depends(get_current_user)):
    require_role(user, "manager")
    goal = supabase.table("goals").select("*").eq("id", goal_id).single().execute()
    if not goal.data:
        raise HTTPException(404, "Goal not found")
    supabase.table("goals").update({"status": "rework", "locked": False}).eq("id", goal_id).execute()
    supabase.table("audit_log").insert({
        "goal_id": goal_id,
        "changed_by": user["id"],
        "field_changed": "status",
        "old_value": goal.data["status"],
        "new_value": f"rework: {body.reason}",
    }).execute()
    return {"rework": True}


@app.post("/goals/{goal_id}/unlock")
def unlock_goal(goal_id: str, user=Depends(get_current_user)):
    """Admin-only: unlock a goal for editing."""
    require_role(user, "admin")
    goal = supabase.table("goals").select("*").eq("id", goal_id).single().execute()
    if not goal.data:
        raise HTTPException(404, "Goal not found")
    supabase.table("goals").update({"locked": False, "status": "draft"}).eq("id", goal_id).execute()
    supabase.table("audit_log").insert({
        "goal_id": goal_id,
        "changed_by": user["id"],
        "field_changed": "locked",
        "old_value": "true",
        "new_value": "false (admin unlock)",
    }).execute()
    return {"unlocked": True}


# ──────────────────────────── SHARED GOALS ────────────────────────────

@app.post("/goals/share")
def share_goal(body: ShareGoalRequest, user=Depends(get_current_user)):
    require_role(user, "admin", "manager")
    inserted = []
    base = body.dict(exclude={"employee_ids"})
    # target must be numeric
    if base.get("uom_type") in ("timeline", "zero"):
        base["target"] = 0.0
    if base.get("deadline"):
        base["deadline"] = str(base["deadline"])

    for emp_id in body.employee_ids:
        res = supabase.table("goals").insert({
            **base,
            "employee_id": emp_id,
            "status": "approved",
            "locked": True,
            "is_shared": True,
            "shared_from": user["id"],
        }).execute()
        if res.data:
            inserted.append(map_goal_to_frontend(res.data[0]))
    return {"shared_count": len(inserted), "goals": inserted}


# ──────────────────────────── CHECK-INS ────────────────────────────

@app.get("/checkins")
def get_checkins(goal_id: Optional[str] = None, user=Depends(get_current_user)):
    query = supabase.table("checkins").select("*")
    if goal_id:
        query = query.eq("goal_id", goal_id)
    return query.order("created_at", desc=True).execute().data or []


@app.post("/checkins")
def create_checkin(body: CheckinCreate, user=Depends(get_current_user)):
    if not is_quarter_open(body.quarter):
        raise HTTPException(400, f"{body.quarter} check-in window is not currently open")

    # Verify goal belongs to this employee (or manager viewing team)
    goal = supabase.table("goals").select("*").eq("id", body.goal_id).single().execute()
    if not goal.data:
        raise HTTPException(404, "Goal not found")
    if user["role"] == "employee" and goal.data["employee_id"] != user["id"]:
        raise HTTPException(403, "Not your goal")

    existing = (
        supabase.table("checkins")
        .select("id")
        .eq("goal_id", body.goal_id)
        .eq("quarter", body.quarter)
        .execute()
    )
    data = {
        **body.dict(),
        "employee_id": user["id"],
        "completion_date": str(body.completion_date) if body.completion_date else None,
    }
    if existing.data:
        result = supabase.table("checkins").update(data).eq("id", existing.data[0]["id"]).execute()
    else:
        result = supabase.table("checkins").insert(data).execute()
    return result.data[0]


@app.post("/checkins/{checkin_id}/comment")
def add_manager_comment(checkin_id: str, body: CheckinCommentUpdate, user=Depends(get_current_user)):
    require_role(user, "manager")
    result = supabase.table("checkins").update({"manager_comment": body.comment}).eq("id", checkin_id).execute()
    if not result.data:
        raise HTTPException(404, "Check-in not found")
    return result.data[0]


# ──────────────────────────── ADMIN ────────────────────────────

@app.get("/admin/employees")
def get_all_employees(user=Depends(get_current_user)):
    require_role(user, "admin")
    data = supabase.table("profiles").select("*").eq("role", "employee").execute()
    return data.data or []


@app.get("/admin/completion-dashboard")
def completion_dashboard(user=Depends(get_current_user)):
    require_role(user, "admin", "manager")
    employees = supabase.table("profiles").select("*").eq("role", "employee").execute()
    result = []
    active_q = get_active_quarter()
    for emp in (employees.data or []):
        goals = supabase.table("goals").select("id,status").eq("employee_id", emp["id"]).execute()
        total_goals = len(goals.data or [])
        submitted = sum(1 for g in (goals.data or []) if g["status"] in ("submitted", "approved"))
        checkin_done = 0
        if active_q:
            for g in (goals.data or []):
                c = supabase.table("checkins").select("id").eq("goal_id", g["id"]).eq("quarter", active_q).execute()
                if c.data:
                    checkin_done += 1
        result.append({
            "employee_id": emp["id"],
            "name": emp["name"],
            "department": emp["department"],
            "total_goals": total_goals,
            "submitted_goals": submitted,
            "goals_submitted_pct": round((submitted / total_goals * 100) if total_goals else 0),
            "checkins_completed": checkin_done,
            "active_quarter": active_q,
        })
    return result


@app.get("/audit-log")
def get_audit_log(user=Depends(get_current_user)):
    require_role(user, "admin")
    logs = (
        supabase.table("audit_log")
        .select("*, goals(title), profiles(name, role)")
        .order("changed_at", desc=True)
        .limit(200)
        .execute()
    )
    return logs.data or []


@app.get("/export/achievements")
def export_achievements(user=Depends(get_current_user)):
    require_role(user, "admin")
    employees = supabase.table("profiles").select("*").eq("role", "employee").execute()
    rows = []
    for emp in (employees.data or []):
        goals = supabase.table("goals").select("*").eq("employee_id", emp["id"]).execute()
        for g in (goals.data or []):
            for q in ["Q1", "Q2", "Q3", "Q4"]:
                checkin = (
                    supabase.table("checkins")
                    .select("*")
                    .eq("goal_id", g["id"])
                    .eq("quarter", q)
                    .execute()
                )
                c = checkin.data[0] if checkin.data else None
                achievement = c["actual_achievement"] if c else None
                score = (
                    compute_score(
                        g["uom_type"],
                        float(g["target"] or 0),
                        achievement,
                        c["completion_date"] if c else None,
                        g["deadline"],
                    )
                    if c
                    else None
                )
                rows.append({
                    "employee_name": emp["name"],
                    "employee_email": emp["email"],
                    "department": emp["department"],
                    "thrust_area": g["thrust_area"],
                    "goal_title": g["title"],
                    "uom_type": g["uom_type"],
                    "planned_target": g["target"],
                    "weightage": g["weightage"],
                    "quarter": q,
                    "actual_achievement": achievement,
                    "progress_status": c["progress_status"] if c else None,
                    "computed_score": round(score, 1) if score is not None else None,
                    "goal_status": g["status"],
                })
    return rows
