from pydantic import BaseModel
from typing import Optional, List
from datetime import date

class GoalCreate(BaseModel):
    thrust_area: str
    title: str
    description: Optional[str] = None
    uom_type: str
    target: float
    deadline: Optional[date] = None
    weightage: float

class GoalUpdate(BaseModel):
    thrust_area: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    uom_type: Optional[str] = None
    target: Optional[float] = None
    deadline: Optional[date] = None
    weightage: Optional[float] = None

class CheckinCreate(BaseModel):
    goal_id: str
    quarter: str
    actual_achievement: Optional[float] = None
    completion_date: Optional[date] = None
    progress_status: str

class CheckinCommentUpdate(BaseModel):
    comment: str

class ReworkRequest(BaseModel):
    reason: str

class ShareGoalRequest(BaseModel):
    thrust_area: str
    title: str
    description: Optional[str] = None
    uom_type: str
    target: float
    deadline: Optional[date] = None
    weightage: float
    employee_ids: List[str]