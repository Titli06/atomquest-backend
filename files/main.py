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
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")


def require_role(user: dict, *roles: str):
    if user["role"] not in roles:
        raise HTTPException(status_code=403, detail=f"Access denied. Required: {', '.join(roles)}")


# ====================== QUARTER LOGIC (Exact BRD) ======================
def is_goal_setting_phase() -> bool:
    """Goal Setting Phase: May only"""
    return datetime.now().month == 5

def get_active_quarter() -> str | None:
    month = datetime.now().month
    if month in [7, 8, 9]: return "Q1"
    if month in [10, 11, 12]: return "Q2"
    if month in [1, 2, 3]: return "Q3"
    if month in [4]: return "Q4"
    return None

def is_quarter_open(quarter: str) -> bool:
    if is_goal_setting_phase():
        return False
    month = datetime.now().month
    windows = {"Q1": [7,8,9], "Q2": [10,11,12], "Q3": [1,2,3], "Q4": [4]}
    return month in windows.get(quarter, [])


# ====================== SCORE COMPUTATION ======================
def compute_score(uom_type: str, target: float, achievement: float | None,
                  completion_date=None, deadline=None) -> float | None:
    if achievement is None:
        return None
    try:
        if uom_type == "min":
            return min((achievement / target) * 100, 100) if target else 0
        elif uom_type == "max":
            return min((target / achievement) * 100, 100) if achievement > 0 else 0
        elif uom_type == "timeline":
            if not completion_date or not deadline: return None
            comp = date.fromisoformat(str(completion_date))
            dead = date.fromisoformat(str(deadline))
            if comp <= dead:
                return 100.0
            days_late = (comp - dead).days
            return max(0, 100 - days_late * 2)
        elif uom_type == "zero":
            return 100.0 if achievement == 0 else 0.0
    except:
        return None


# ====================== ROUTES ======================
@app.get("/health")
def health():
    return {"status": "ok", "phase": "Goal Setting" if is_goal_setting_phase() else get_active_quarter()}

@app.get("/quarter-status")
def quarter_status():
    return {
        "goal_setting_phase": is_goal_setting_phase(),
        "active_quarter": get_active_quarter(),
        "message": "May = Goal Setting Phase. Check-ins open from July."
    }

@app.get("/me")
def get_me(user=Depends(get_current_user)):
    return user

# Goals
@app.get("/goals")
def get_my_goals(user=Depends(get_current_user)):
    require_role(user, "employee")
    data = supabase.table("goals").select("*").eq("employee_id", user["id"]).order("created_at", desc=True).execute()
    return data.data

@app.get("/team-goals")
def get_team_goals(user=Depends(get_current_user)):
    require_role(user, "manager")
    employees = supabase.table("profiles").select("id,name,department").eq("manager_id", user["id"]).execute()
    if not employees.data:
        return {"employees": [], "goals": []}
    emp_ids = [e["id"] for e in employees.data]
    goals = supabase.table("goals").select("*").in_("employee_id", emp_ids).execute()
    return {"employees": employees.data, "goals": goals.data}

@app.post("/goals")
def create_goal(body: GoalCreate, user=Depends(get_current_user)):
    require_role(user, "employee")
    
    if not is_goal_setting_phase():
        raise HTTPException(400, "Goal creation is only allowed during Goal Setting Phase (May)")

    # BRD Validation
    existing = supabase.table("goals").select("id").eq("employee_id", user["id"]).execute()
    if len(existing.data) >= 8:
        raise HTTPException(400, "Maximum 8 goals allowed per employee")

    if body.weightage < 10:
        raise HTTPException(400, "Minimum weightage per goal is 10%")

    goal_data = {
        "employee_id": user["id"],
        "thrust_area": body.thrust_area,
        "title": body.title,
        "description": body.description,
        "uom_type": body.uom_type,
        "target": str(body.target),           # Store as string to handle numbers & dates
        "deadline": body.deadline,
        "weightage": int(body.weightage),     # Ensure integer
        "status": "draft",
        "locked": False
    }

    try:
        result = supabase.table("goals").insert(goal_data).execute()
        if not result.data:
            raise HTTPException(500, "Failed to insert goal")
        return result.data[0]
    except Exception as e:
        print("Supabase Error:", str(e))   # For your logs
        raise HTTPException(400, f"Failed to create goal: {str(e)}")


@app.post("/goals/submit")
def submit_goals(user=Depends(get_current_user)):
    require_role(user, "employee")
    
    if not is_goal_setting_phase():
        raise HTTPException(400, "Goal submission only allowed during Goal Setting Phase (May)")

    goals = supabase.table("goals").select("*")\
        .eq("employee_id", user["id"])\
        .eq("status", "draft").execute()

    if not goals.data:
        raise HTTPException(400, "No draft goals found")

    total = sum(g.get("weightage") or 0 for g in goals.data)
    if total != 100:
        raise HTTPException(400, f"Total weightage must be exactly 100% (currently {total}%)")

    for g in goals.data:
        if (g.get("weightage") or 0) < 10:
            raise HTTPException(400, f"Goal '{g.get('title')}' has weightage below 10%")

    # Update all to submitted
    for g in goals.data:
        supabase.table("goals").update({"status": "submitted"}).eq("id", g["id"]).execute()

    return {"message": "Goals submitted successfully for manager approval"}

# Approve, Rework, Unlock, Share
@app.post("/goals/{goal_id}/approve")
def approve_goal(goal_id: str, user=Depends(get_current_user)):
    require_role(user, "manager")
    goal = supabase.table("goals").select("*").eq("id", goal_id).single().execute()
    if not goal.data:
        raise HTTPException(404, "Goal not found")
    supabase.table("goals").update({"status": "approved", "locked": True}).eq("id", goal_id).execute()
    # Audit log
    supabase.table("audit_log").insert({
        "goal_id": goal_id,
        "changed_by": user["id"],
        "field_changed": "status",
        "old_value": goal.data["status"],
        "new_value": "approved"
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
        "new_value": f"rework: {body.reason}"
    }).execute()
    return {"rework": True}

@app.post("/goals/share")
def share_goal(body: ShareGoalRequest, user=Depends(get_current_user)):
    require_role(user, "admin", "manager")
    inserted = []
    for emp_id in body.employee_ids:
        res = supabase.table("goals").insert({
            "employee_id": emp_id,
            **body.dict(exclude={"employee_ids"}),
            "status": "approved",
            "locked": True,
            "is_shared": True,
            "shared_from": user["id"]
        }).execute()
        inserted.append(res.data[0])
    return {"shared_count": len(inserted), "goals": inserted}

# Check-ins, Score, Audit, Export (your original logic is solid - keeping core)
@app.get("/checkins")
def get_checkins(goal_id: Optional[str] = None, user=Depends(get_current_user)):
    query = supabase.table("checkins").select("*")
    if goal_id:
        query = query.eq("goal_id", goal_id)
    return query.order("created_at", desc=True).execute().data

@app.post("/checkins")
def create_checkin(body: CheckinCreate, user=Depends(get_current_user)):
    if not is_quarter_open(body.quarter):
        raise HTTPException(400, f"{body.quarter} check-in window is not open")
    # ... rest of your logic
    existing = supabase.table("checkins").select("id").eq("goal_id", body.goal_id).eq("quarter", body.quarter).execute()
    data = {**body.dict(), "employee_id": user["id"]}
    if existing.data:
        result = supabase.table("checkins").update(data).eq("id", existing.data[0]["id"]).execute()
    else:
        result = supabase.table("checkins").insert(data).execute()
    return result.data[0]


# ---------- Audit Log ----------

@app.get("/audit-log")
def get_audit_log(user=Depends(get_current_user)):
    require_role(user, "admin")
    logs = supabase.table("audit_log").select(
        "*, goals(title), profiles(name, role)"
    ).order("changed_at", desc=True).limit(100).execute()
    return logs.data


# ---------- Export ----------

@app.get("/export/achievements")
def export_achievements(user=Depends(get_current_user)):
    require_role(user, "admin")
    employees = supabase.table("profiles").select("*").eq("role", "employee").execute()
    rows = []
    for emp in employees.data:
        goals = supabase.table("goals").select("*").eq("employee_id", emp["id"]).execute()
        for g in goals.data:
            quarters = ["Q1", "Q2", "Q3", "Q4"]
            for q in quarters:
                checkin = supabase.table("checkins").select("*").eq("goal_id", g["id"]).eq("quarter", q).execute()
                c = checkin.data[0] if checkin.data else None
                achievement = c["actual_achievement"] if c else None
                score = compute_score(g["uom_type"], g["target"] or 0, achievement, c["completion_date"] if c else None, g["deadline"]) if c else None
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
