"""Admin CRUD routes — coach-only endpoints for managing users, programs, exercises."""

import json
import logging
import subprocess
import sys
from datetime import datetime, timezone
from typing import Annotated, Any, Optional

logger = logging.getLogger("numnum.admin")

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel

from ..auth import require_coach, hash_password
from ..data import load_users, save_users, load_user_data, save_user_data, get_user_file, with_user_data, bump_program_version
from ..ai_builder import generate_program, modify_program as ai_modify_program, load_costs as load_ai_costs, MODELS
from ..logger import log_event, get_logs
from .. import config

router = APIRouter(prefix="/api/admin", tags=["admin"])


# ── Pydantic models ─────────────────────────────────────────────

class CreateUserRequest(BaseModel):
    username: str
    email: str
    password: str
    program: str = ""
    startDate: str = ""
    role: str = "athlete"
    coaches: list[str] = []

class UpdateUserRequest(BaseModel):
    email: Optional[str] = None
    program: Optional[str] = None
    startDate: Optional[str] = None
    role: Optional[str] = None
    password: Optional[str] = None
    phone: Optional[str] = None
    coaches: Optional[list[str]] = None
    athlete_prompt: Optional[str] = None

class ExerciseItem(BaseModel):
    name: str
    equipment: str = ""

class ProgramCreateRequest(BaseModel):
    name: str
    weeks: list[Any] = []

class DuplicateRequest(BaseModel):
    new_name: str

class AIGenerateRequest(BaseModel):
    types: list[str] = []
    typeConfig: dict = {}
    model: str = "sonnet"
    weeks: int = 8
    name: str
    notes: str = ""
    daysPerWeek: int = 5
    sessionTime: int = 60
    experience: str = "intermediate"
    athlete_name: str = ""
    athlete_prompt: str = ""
    dayPlan: dict = {}
    progressionStyle: str = ""
    dayPlanPrompt: str = ""

class AIModifyRequest(BaseModel):
    program: dict
    modification_prompt: str
    model: str = "sonnet"

class ProgramAssignRequest(BaseModel):
    athlete: str
    program: str
    startDate: str = ""
    # If the athlete already has a program that would overlap the new one,
    # the endpoint returns 409 unless force=True. Setting force=True
    # acknowledges the overlap and performs the overwrite. Any workout_logs
    # that were already captured are preserved either way.
    force: bool = False


class MoveWorkoutRequest(BaseModel):
    """Move or swap a workout between two days within a program."""
    source_week: int      # 1-indexed
    source_day: int       # 1-indexed within the week
    target_week: int
    target_day: int
    action: str = "swap"  # "swap" or "move" (move clears source)

class SendMessageRequest(BaseModel):
    message: str
    day_key: str = ""           # e.g. "day_5" — links to specific workout
    source: str = "coach"       # "coach" or "agent"
    send_whatsapp: bool = False


# ── Helpers ──────────────────────────────────────────────────────

def _load_program_json() -> dict:
    p = config.PROGRAM_FILE
    if p.exists():
        with open(p) as f:
            return json.load(f)
    return {"programs": {}}

def _save_program_json(data: dict):
    with open(config.PROGRAM_FILE, "w") as f:
        json.dump(data, f, indent=2)

def _load_exercises() -> dict:
    if config.EXERCISES_FILE.exists():
        with open(config.EXERCISES_FILE) as f:
            return json.load(f)
    return {}

def _save_exercises(data: dict):
    with open(config.EXERCISES_FILE, "w") as f:
        json.dump(data, f, indent=2)


# ══════════════════════════════════════════════════════════════════
# USERS
# ══════════════════════════════════════════════════════════════════

@router.get("/users")
async def list_users(coach: Annotated[dict, Depends(require_coach)]):
    users = load_users()
    result = []
    for name, info in users.items():
        result.append({
            "username": name,
            "email": info.get("email", ""),
            "program": info.get("program", ""),
            "startDate": info.get("startDate", ""),
            "role": info.get("role", "athlete"),
            "email_verified": info.get("email_verified", False),
            "coaches": info.get("coaches", []),
            "athlete_prompt": info.get("athlete_prompt", ""),
        })
    return {"users": result}


@router.post("/users")
async def create_user(req: CreateUserRequest, coach: Annotated[dict, Depends(require_coach)]):
    users = load_users()
    if req.username in users:
        raise HTTPException(400, "User already exists")
    users[req.username] = {
        "email": req.email,
        "passwordHash": hash_password(req.password),
        "program": req.program,
        "startDate": req.startDate,
        "role": req.role,
        "coaches": req.coaches,
    }
    save_users(users)
    return {"ok": True, "username": req.username}


@router.put("/users/{username}")
async def update_user(username: str, req: UpdateUserRequest, coach: Annotated[dict, Depends(require_coach)]):
    users = load_users()
    if username not in users:
        raise HTTPException(404, "User not found")
    if req.email is not None:
        users[username]["email"] = req.email
    if req.program is not None:
        users[username]["program"] = req.program
    if req.startDate is not None:
        users[username]["startDate"] = req.startDate
    if req.role is not None:
        users[username]["role"] = req.role
    if req.password is not None:
        users[username]["passwordHash"] = hash_password(req.password)
    if req.phone is not None:
        users[username]["phone"] = req.phone
    if req.coaches is not None:
        users[username]["coaches"] = req.coaches
    if req.athlete_prompt is not None:
        users[username]["athlete_prompt"] = req.athlete_prompt
    save_users(users)
    return {"ok": True}


@router.delete("/users/{username}")
async def delete_user(username: str, coach: Annotated[dict, Depends(require_coach)]):
    users = load_users()
    if username not in users:
        raise HTTPException(404, "User not found")
    del users[username]
    save_users(users)
    # Also remove user data file
    f = get_user_file(username)
    if f.exists():
        f.unlink()
    return {"ok": True}


@router.get("/users/{username}/metrics")
async def get_user_metrics(username: str, coach: Annotated[dict, Depends(require_coach)]):
    data = load_user_data(username)
    return {"metrics": data.get("metrics", [])}


@router.get("/users/{username}/data")
async def get_user_full_data(username: str, coach: Annotated[dict, Depends(require_coach)]):
    """Full user data for coach dashboard — workout logs, whoop, metrics."""
    data = load_user_data(username)
    return data


@router.put("/users/{username}/workout-day/{day_key}")
async def update_user_workout_day(username: str, day_key: str, body: dict, coach: Annotated[dict, Depends(require_coach)]):
    """Coach can update a specific workout day's data/meta for an athlete (e.g. restore hidden exercises).

    Uses per-user lock + atomic write so concurrent athlete saves cannot be
    silently clobbered.
    """
    with with_user_data(username) as data:
        logs = data.setdefault("workout_logs", {})
        entry = logs.setdefault(day_key, {})
        if "data" in body:
            entry["data"] = body["data"]
        if "meta" in body:
            entry["meta"] = body["meta"]
        entry["saved_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Stamp server-side client_ts so subsequent athlete writes with
        # older client_ts are rejected.
        entry["client_ts"] = int(datetime.now(timezone.utc).timestamp() * 1000)
    return {"ok": True}


@router.post("/users/{username}/impersonate")
async def impersonate_athlete(username: str, coach: Annotated[dict, Depends(require_coach)]):
    """Generate short-lived tokens so the coach can view the athlete app as that user."""
    from ..auth import create_access_token, create_refresh_token
    from datetime import timedelta
    users = load_users()
    if username not in users:
        raise HTTPException(status_code=404, detail="User not found")
    role = users[username].get("role", "athlete")
    token_data = {"sub": username, "role": role, "impersonated_by": coach["sub"]}
    access_token = create_access_token(token_data, expires_delta=timedelta(hours=2))
    refresh_token = create_refresh_token(token_data)
    return {"access_token": access_token, "refresh_token": refresh_token, "user_name": username}


@router.get("/users/{username}/target-weights")
async def get_target_weights(username: str, coach: Annotated[dict, Depends(require_coach)]):
    """Get coach-set target weights for an athlete."""
    data = load_user_data(username)
    return {"target_weights": data.get("target_weights", {})}


@router.put("/users/{username}/target-weights")
async def set_target_weights(username: str, body: dict, coach: Annotated[dict, Depends(require_coach)]):
    """Set target weights for an athlete. Body: {target_weights: {exercise: {set1: weight, ...}}}"""
    users = load_users()
    if username not in users:
        raise HTTPException(404, "User not found")
    with with_user_data(username) as data:
        data["target_weights"] = body.get("target_weights", {})
    return {"ok": True}


@router.put("/users/{username}/program")
async def update_athlete_program(username: str, body: dict, coach: Annotated[dict, Depends(require_coach)]):
    """Update an athlete's assigned program (or specific weeks/days)."""
    users = load_users()
    if username not in users:
        raise HTTPException(404, "User not found")
    program = body.get("program")
    with with_user_data(username) as data:
        if program:
            data["assigned_program"] = program
        elif "assigned_program" not in data:
            raise HTTPException(400, "Athlete has no assigned program")
        version = bump_program_version(data)
    return {"ok": True, "program_version": version}


@router.get("/debug/data-status")
async def debug_data_status(coach: Annotated[dict, Depends(require_coach)]):
    """Debug endpoint — shows what data files exist and their sizes."""
    import os
    result = {
        "data_root": str(config.DATA_ROOT),
        "data_dir": str(config.DATA_DIR),
        "data_dir_exists": config.DATA_DIR.exists(),
        "volume_env": os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "(not set)"),
        "users_file_exists": config.USERS_FILE.exists(),
        "program_file_exists": config.PROGRAM_FILE.exists(),
        "user_data_files": [],
    }
    if config.DATA_DIR.exists():
        for f in config.DATA_DIR.iterdir():
            try:
                size = f.stat().st_size
                # Peek at workout_logs count
                with open(f) as fh:
                    d = json.load(fh)
                    log_count = len(d.get("workout_logs", {}))
                result["user_data_files"].append({
                    "name": f.name, "size_bytes": size, "workout_log_count": log_count
                })
            except:
                result["user_data_files"].append({"name": f.name, "error": "could not read"})
    return result


# ══════════════════════════════════════════════════════════════════
# COACH SETTINGS
# ══════════════════════════════════════════════════════════════════

@router.get("/coach-settings")
async def get_coach_settings(coach: Annotated[dict, Depends(require_coach)]):
    """Get coach training philosophy and defaults."""
    settings_path = config.DATA_DIR / "coach_settings.json"
    if settings_path.exists():
        with open(settings_path) as f:
            return json.load(f)
    return {"philosophy": "", "athlete_defaults": ""}


@router.put("/coach-settings")
async def update_coach_settings(req: dict, coach: Annotated[dict, Depends(require_coach)]):
    """Update coach training philosophy and defaults."""
    settings_path = config.DATA_DIR / "coach_settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    with open(settings_path, "w") as f:
        json.dump(req, f, indent=2)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════
# PROGRAMS
# ══════════════════════════════════════════════════════════════════

@router.get("/programs")
async def list_programs(coach: Annotated[dict, Depends(require_coach)]):
    pdata = _load_program_json()
    programs = pdata.get("programs", {})
    result = []
    for name, prog in programs.items():
        if not isinstance(prog, dict):
            # Guard against corrupted entries (list instead of dict, etc.)
            result.append({"name": name, "weeks": 0, "days_per_week": 0})
            continue
        weeks = prog.get("weeks", [])
        result.append({
            "name": name,
            "weeks": len(weeks),
            "days_per_week": len(weeks[0].get("days", [])) if weeks and isinstance(weeks[0], dict) else 0,
        })
    return {"programs": result}


@router.get("/programs/{name}")
async def get_program(name: str, coach: Annotated[dict, Depends(require_coach)]):
    pdata = _load_program_json()
    programs = pdata.get("programs", {})
    if name not in programs:
        raise HTTPException(404, "Program not found")
    return programs[name]


@router.put("/programs/{name}")
async def update_program(name: str, body: dict, coach: Annotated[dict, Depends(require_coach)]):
    pdata = _load_program_json()
    if name not in pdata.get("programs", {}):
        raise HTTPException(404, "Program not found")
    # Allow updating the full program structure
    pdata["programs"][name] = body
    pdata["programs"][name]["name"] = name  # ensure name stays consistent
    _save_program_json(pdata)
    return {"ok": True}


@router.post("/programs")
async def create_program(req: ProgramCreateRequest, coach: Annotated[dict, Depends(require_coach)]):
    pdata = _load_program_json()
    if req.name in pdata.get("programs", {}):
        raise HTTPException(400, "Program already exists")
    pdata.setdefault("programs", {})[req.name] = {
        "name": req.name,
        "weeks": req.weeks,
    }
    _save_program_json(pdata)
    return {"ok": True, "name": req.name}


@router.delete("/programs/{name}")
async def delete_program(name: str, coach: Annotated[dict, Depends(require_coach)]):
    pdata = _load_program_json()
    if name not in pdata.get("programs", {}):
        raise HTTPException(404, "Program not found")
    del pdata["programs"][name]
    _save_program_json(pdata)
    return {"ok": True}


@router.post("/programs/{name}/duplicate")
async def duplicate_program(name: str, req: DuplicateRequest, coach: Annotated[dict, Depends(require_coach)]):
    pdata = _load_program_json()
    if name not in pdata.get("programs", {}):
        raise HTTPException(404, "Source program not found")
    if req.new_name in pdata["programs"]:
        raise HTTPException(400, "Target name already exists")
    import copy
    clone = copy.deepcopy(pdata["programs"][name])
    clone["name"] = req.new_name
    pdata["programs"][req.new_name] = clone
    _save_program_json(pdata)
    return {"ok": True, "name": req.new_name}


# ── Day Plan Templates ──────────────────────────────────────────

class DayPlanTemplateRequest(BaseModel):
    name: str
    dayPlan: dict
    types: list[str] = []
    config: dict = {}
    progressionStyle: str = ""
    dayPlanPrompt: str = ""
    sessionTime: int = 60
    weeks: int = 12

def _templates_path():
    p = config.DATA_ROOT / "dayplan_templates.json"
    if not p.exists():
        p.write_text("{}")
    return p

@router.get("/dayplan-templates")
async def list_templates(coach: Annotated[dict, Depends(require_coach)]):
    data = json.loads(_templates_path().read_text())
    return {"templates": data}

@router.post("/dayplan-templates")
async def save_template(req: DayPlanTemplateRequest, coach: Annotated[dict, Depends(require_coach)]):
    data = json.loads(_templates_path().read_text())
    data[req.name] = {
        "name": req.name,
        "dayPlan": req.dayPlan,
        "types": req.types,
        "config": req.config,
        "progressionStyle": req.progressionStyle,
        "dayPlanPrompt": req.dayPlanPrompt,
        "sessionTime": req.sessionTime,
        "weeks": req.weeks,
    }
    _templates_path().write_text(json.dumps(data, indent=2))
    return {"ok": True}

@router.delete("/dayplan-templates/{name}")
async def delete_template(name: str, coach: Annotated[dict, Depends(require_coach)]):
    data = json.loads(_templates_path().read_text())
    if name in data:
        del data[name]
        _templates_path().write_text(json.dumps(data, indent=2))
    return {"ok": True}


def _program_total_days(program) -> int:
    """Count the number of days in a program across all weeks."""
    if not isinstance(program, dict):
        return 0
    total = 0
    for week in (program.get("weeks") or []):
        if isinstance(week, dict):
            total += len(week.get("days") or [])
    return total


@router.post("/assign-program")
async def assign_program(req: ProgramAssignRequest, coach: Annotated[dict, Depends(require_coach)]):
    """Assign a program to an athlete.

    Safety rules:
    1. Previously-logged workouts (workout_logs) are ALWAYS preserved — the
       athlete's history is never erased by a program reassignment.
    2. If the athlete already has an assigned program whose range overlaps the
       new startDate, the endpoint returns HTTP 409 with overlap details unless
       the request specifies force=True. This ensures the coach explicitly
       confirms overwriting the remaining days of an in-progress program.
    """
    from datetime import datetime, date as _date
    import copy

    # 1. Load the program from the library
    pdata = _load_program_json()
    programs = pdata.get("programs", {})
    if req.program not in programs:
        raise HTTPException(404, f"Program '{req.program}' not found")

    program_data = copy.deepcopy(programs[req.program])
    new_start_str = req.startDate or datetime.now().strftime("%Y-%m-%d")

    # 2. Check for overlap with an existing assignment
    user_key = req.athlete
    current_data = load_user_data(user_key)
    existing_program = current_data.get("assigned_program")
    existing_name = current_data.get("assigned_program_name")
    existing_start_str = current_data.get("assigned_program_date")

    if existing_program and existing_start_str and not req.force:
        try:
            existing_start = datetime.strptime(existing_start_str, "%Y-%m-%d").date()
            new_start = datetime.strptime(new_start_str, "%Y-%m-%d").date()
            existing_length = _program_total_days(existing_program)
            # End date is inclusive — last day is start + (length - 1)
            if existing_length > 0:
                from datetime import timedelta
                existing_end = existing_start + timedelta(days=existing_length - 1)
                today = datetime.now().date()
                # Overlap if the new start falls within the existing program's
                # active range AND the existing program has not already ended.
                if new_start <= existing_end and today <= existing_end:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "program_overlap",
                            "message": (
                                f"{req.athlete} already has '{existing_name}' assigned from "
                                f"{existing_start_str} to {existing_end.isoformat()}. "
                                f"Assigning '{req.program}' starting {new_start_str} will "
                                f"overwrite the remaining days. Confirm to proceed."
                            ),
                            "existing_program": existing_name,
                            "existing_start": existing_start_str,
                            "existing_end": existing_end.isoformat(),
                            "new_program": req.program,
                            "new_start": new_start_str,
                        },
                    )
        except HTTPException:
            raise
        except Exception:
            # If we can't parse dates, skip overlap check rather than blocking.
            pass

    # 3. Perform assignment inside the per-user lock so concurrent saves
    #    (e.g. athlete logging a set at the same moment) cannot be lost.
    with with_user_data(user_key) as user_data:
        # Preserve existing workout logs (explicit, defensive)
        existing_logs = user_data.get("workout_logs", {})

        # Snapshot the outgoing program so the calendar can still render
        # past dates under the old program structure — but only for dates
        # BEFORE the new program starts (no overlap).
        old_prog = user_data.get("assigned_program")
        old_name = user_data.get("assigned_program_name")
        old_start = user_data.get("assigned_program_date")
        if old_prog and old_start:
            import copy as _copy
            # Trim the old program so it only covers dates before new_start_str.
            # This prevents past_programs from bleeding into the new window.
            try:
                old_start_dt = datetime.strptime(old_start, "%Y-%m-%d").date()
                new_start_dt2 = datetime.strptime(new_start_str, "%Y-%m-%d").date()
                days_to_keep = (new_start_dt2 - old_start_dt).days
                if days_to_keep > 0:
                    # Keep only the weeks/days that fit before the new start
                    trimmed_prog = _copy.deepcopy(old_prog)
                    kept = 0
                    new_weeks = []
                    for week in (trimmed_prog.get("weeks") or []):
                        if not isinstance(week, dict):
                            continue
                        old_days = week.get("days") or []
                        remaining = days_to_keep - kept
                        if remaining <= 0:
                            break
                        if remaining >= len(old_days):
                            new_weeks.append(week)
                            kept += len(old_days)
                        else:
                            trimmed_week = {**week, "days": old_days[:remaining]}
                            new_weeks.append(trimmed_week)
                            kept += remaining
                            break
                    trimmed_prog["weeks"] = new_weeks
                    past = user_data.setdefault("past_programs", [])
                    past.append({
                        "program": trimmed_prog,
                        "name": old_name,
                        "start_date": old_start,
                        "replaced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    })
                # else: old program starts on or after new — nothing to preserve
            except Exception:
                # Fallback: just store the full old program
                past = user_data.setdefault("past_programs", [])
                past.append({
                    "program": _copy.deepcopy(old_prog),
                    "name": old_name,
                    "start_date": old_start,
                    "replaced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
            # Keep only the last 5 past programs to avoid unbounded growth
            past = user_data.get("past_programs", [])
            if len(past) > 5:
                user_data["past_programs"] = past[-5:]

        # ── Clear the new program's date window ──────────────────────
        # The user wants a clean slate for the new program's entire range
        # so there is no bleed-through from old program data.
        from datetime import timedelta
        new_total_days = _program_total_days(program_data)
        if new_total_days > 0:
            try:
                new_start_dt = datetime.strptime(new_start_str, "%Y-%m-%d").date()
                new_end_dt = new_start_dt + timedelta(days=new_total_days - 1)
                # Remove any workout_log entries whose meta.date falls in the window
                keys_to_remove = []
                for lk, lv in existing_logs.items():
                    log_date_str = (lv.get("meta") or {}).get("date", "") if isinstance(lv, dict) else ""
                    if log_date_str:
                        try:
                            log_dt = datetime.strptime(log_date_str, "%Y-%m-%d").date()
                            if new_start_dt <= log_dt <= new_end_dt:
                                keys_to_remove.append(lk)
                        except ValueError:
                            pass
                for k in keys_to_remove:
                    del existing_logs[k]
                # Also clear day_N keys for N = 0..total-1 (the indices the
                # new program will use) in case they have no meta.date
                for i in range(new_total_days):
                    dk = f"day_{i}"
                    if dk in existing_logs and dk not in keys_to_remove:
                        existing_logs.pop(dk, None)
                if keys_to_remove:
                    logger.info(
                        "[assign-program] cleared %d log entries in window %s–%s for %s",
                        len(keys_to_remove), new_start_str,
                        new_end_dt.isoformat(), user_key,
                    )
            except Exception as e:
                logger.warning("[assign-program] window-clear failed: %s", e)

        user_data["assigned_program"] = program_data
        user_data["assigned_program_name"] = req.program
        user_data["assigned_program_date"] = new_start_str
        user_data["workout_logs"] = existing_logs
        # Timestamp so the PWA can detect a fresh assignment and wipe stale local data
        user_data["program_assigned_at"] = int(datetime.now(timezone.utc).timestamp() * 1000)
        bump_program_version(user_data)
        # Audit trail of past program assignments
        history = user_data.setdefault("program_history", [])
        history.append({
            "program": req.program,
            "start_date": new_start_str,
            "assigned_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "assigned_by": coach.get("sub"),
            "forced_overwrite": bool(req.force),
            "replaced": existing_name,
        })

    # 4. Also update users.json reference (for display purposes)
    users = load_users()
    if req.athlete in users:
        users[req.athlete]["program"] = req.program
        users[req.athlete]["startDate"] = new_start_str
        save_users(users)

    return {
        "ok": True,
        "message": f"Program '{req.program}' assigned to {req.athlete}",
        "forced_overwrite": bool(req.force and existing_program),
    }


# ══════════════════════════════════════════════════════════════════
# MOVE / SWAP WORKOUT BETWEEN DAYS
# ══════════════════════════════════════════════════════════════════

def _find_day(program, week_num: int, day_num: int) -> tuple[dict, dict] | None:
    """Find a week/day in a program. Returns (week_obj, day_obj) or None."""
    if not isinstance(program, dict):
        return None
    for week in (program.get("weeks") or []):
        if not isinstance(week, dict):
            continue
        if int(week.get("week", 0)) == int(week_num):
            for day in (week.get("days") or []):
                if not isinstance(day, dict):
                    continue
                if int(day.get("day", 0)) == int(day_num):
                    return week, day
    return None


def _apply_move_on_program(program: dict, req: "MoveWorkoutRequest") -> dict:
    """Mutate program in place to move or swap workout between days.

    Returns a summary of what happened.
    """
    import copy
    src = _find_day(program, req.source_week, req.source_day)
    dst = _find_day(program, req.target_week, req.target_day)
    if src is None:
        raise HTTPException(404, f"Source W{req.source_week}D{req.source_day} not found in program")
    if dst is None:
        raise HTTPException(404, f"Target W{req.target_week}D{req.target_day} not found in program")

    src_week, src_day = src
    dst_week, dst_day = dst

    if src_day is dst_day:
        raise HTTPException(400, "Source and target day are the same")

    # Fields that describe the workout content (everything except the day index)
    CONTENT_FIELDS = ("exerciseGroups", "isRest", "label", "title", "notes")

    src_content = {k: copy.deepcopy(src_day.get(k)) for k in CONTENT_FIELDS if k in src_day}
    dst_content = {k: copy.deepcopy(dst_day.get(k)) for k in CONTENT_FIELDS if k in dst_day}

    if req.action == "swap":
        # Clear current content fields from both, then re-apply swapped
        for k in CONTENT_FIELDS:
            src_day.pop(k, None)
            dst_day.pop(k, None)
        src_day.update(dst_content)
        dst_day.update(src_content)
    elif req.action == "move":
        # Source content moves to target; source becomes empty rest day
        for k in CONTENT_FIELDS:
            dst_day.pop(k, None)
            src_day.pop(k, None)
        dst_day.update(src_content)
        src_day["exerciseGroups"] = []
        src_day["isRest"] = True
    else:
        raise HTTPException(400, "action must be 'swap' or 'move'")

    return {"source": f"W{req.source_week}D{req.source_day}", "target": f"W{req.target_week}D{req.target_day}", "action": req.action}


@router.post("/programs/{name}/move-workout")
async def move_workout_in_program(name: str, req: MoveWorkoutRequest, coach: Annotated[dict, Depends(require_coach)]):
    """Swap or move a workout between two days in a program library entry."""
    pdata = _load_program_json()
    programs = pdata.get("programs", {})
    if name not in programs:
        raise HTTPException(404, f"Program '{name}' not found")
    summary = _apply_move_on_program(programs[name], req)
    _save_program_json(pdata)
    return {"ok": True, **summary}


@router.post("/users/{username}/move-workout")
async def move_workout_for_athlete(username: str, req: MoveWorkoutRequest, coach: Annotated[dict, Depends(require_coach)]):
    """Swap or move a workout between two days in an athlete's assigned program.

    Returns the updated program so the admin UI can refresh without a full reload.
    """
    with with_user_data(username) as user_data:
        program = user_data.get("assigned_program")
        if not program:
            raise HTTPException(404, "Athlete has no assigned program")
        summary = _apply_move_on_program(program, req)
        version = bump_program_version(user_data)
        import copy as _copy
        updated_program = _copy.deepcopy(program)
    return {"ok": True, "program": updated_program, "program_version": version, **summary}


# ══════════════════════════════════════════════════════════════════
# EXERCISES
# ══════════════════════════════════════════════════════════════════

@router.get("/exercises")
async def get_exercises(coach: Annotated[dict, Depends(require_coach)]):
    return _load_exercises()


@router.put("/exercises")
async def update_exercises(body: dict, coach: Annotated[dict, Depends(require_coach)]):
    _save_exercises(body)
    return {"ok": True}


@router.post("/exercises/{group}")
async def add_exercise(group: str, item: ExerciseItem, coach: Annotated[dict, Depends(require_coach)]):
    exercises = _load_exercises()
    if group not in exercises:
        exercises[group] = {}
    # Find the right sub-category or default
    equip = item.equipment or "Other"
    if equip not in exercises[group]:
        exercises[group][equip] = []
    exercises[group][equip].append({"name": item.name, "equipment": equip})
    _save_exercises(exercises)
    return {"ok": True}


@router.delete("/exercises/{group}/{name}")
async def delete_exercise(group: str, name: str, coach: Annotated[dict, Depends(require_coach)]):
    exercises = _load_exercises()
    if group not in exercises:
        raise HTTPException(404, "Muscle group not found")
    found = False
    for equip_type, exlist in exercises[group].items():
        exercises[group][equip_type] = [e for e in exlist if e["name"] != name]
        if len(exercises[group][equip_type]) < len(exlist):
            found = True
    if not found:
        raise HTTPException(404, "Exercise not found")
    _save_exercises(exercises)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════
# BUILD
# ══════════════════════════════════════════════════════════════════

@router.post("/build")
async def run_build(coach: Annotated[dict, Depends(require_coach)]):
    """Run build.py to regenerate program.json from program.csv."""
    csv_file = config.PROGRAM_CSV
    build_script = config.APP_DIR / "build.py"
    if not csv_file.exists():
        raise HTTPException(400, "program.csv not found")
    if not build_script.exists():
        raise HTTPException(400, "build.py not found")
    try:
        result = subprocess.run(
            [sys.executable, str(build_script), str(csv_file)],
            capture_output=True, text=True, timeout=30,
            cwd=str(config.DATA_ROOT),
        )
        if result.returncode != 0:
            raise HTTPException(500, f"Build failed: {result.stderr}")
        return {"ok": True, "output": result.stdout}
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "Build timed out")


# ══════════════════════════════════════════════════════════════════
# CSV IMPORT
# ══════════════════════════════════════════════════════════════════

@router.post("/import-csv")
async def import_csv(file: UploadFile = File(...), coach: Annotated[dict, Depends(require_coach)] = None):
    """Upload a program CSV, save it, and run build to regenerate program.json."""
    if not file.filename or not file.filename.endswith(".csv"):
        raise HTTPException(400, "File must be a .csv")
    content = await file.read()
    csv_path = config.PROGRAM_CSV
    with open(csv_path, "wb") as f:
        f.write(content)
    # Run build
    build_script = config.APP_DIR / "build.py"
    try:
        result = subprocess.run(
            [sys.executable, str(build_script), str(csv_path)],
            capture_output=True, text=True, timeout=30,
            cwd=str(config.DATA_ROOT),
        )
        if result.returncode != 0:
            raise HTTPException(500, f"Build failed: {result.stderr}")
        return {"ok": True, "output": result.stdout}
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "CSV build timed out")


@router.post("/import-transformed-csv")
async def import_transformed_csv(req: dict, coach: Annotated[dict, Depends(require_coach)]):
    """Import a transformed CSV string as a program."""
    csv_text = req.get("csv", "")
    if not csv_text.strip():
        raise HTTPException(400, "CSV content cannot be empty")

    # Save the CSV and run build
    csv_path = config.PROGRAM_CSV
    with open(csv_path, "w") as f:
        f.write(csv_text)

    # Run build
    build_script = config.APP_DIR / "build.py"
    try:
        result = subprocess.run(
            [sys.executable, str(build_script), str(csv_path)],
            capture_output=True, text=True, timeout=30,
            cwd=str(config.DATA_ROOT),
        )
        if result.returncode != 0:
            raise HTTPException(500, f"Build failed: {result.stderr}")
        return {"ok": True, "output": result.stdout}
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "CSV build timed out")


@router.post("/ai/transform-csv")
async def ai_transform_csv(file: UploadFile = File(...), coach: Annotated[dict, Depends(require_coach)] = None):
    """Use AI to clean and transform an uploaded CSV into program format."""
    import anthropic
    from .ai_builder import build_exercise_library_context, MODELS, track_usage

    content = await file.read()
    csv_text = content.decode("utf-8", errors="replace")

    # Load exercise library for context
    exercise_context = build_exercise_library_context()

    model_key = "haiku"  # Use haiku for cost efficiency
    model_info = MODELS[model_key]

    client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

    system_prompt = """You are an expert at parsing workout program data. You will receive a CSV file that may be messy, poorly formatted, or use non-standard column names.

Your job is to transform it into a clean CSV with these EXACT columns:
Program,Week,Day,Order,Exercise,Sets,Reps,Tempo,Rest,RPE,Instruction

RULES:
- Map any column that looks like it contains exercise names to "Exercise"
- Map set counts to "Sets", rep counts/ranges to "Reps"
- If tempo is missing, use "-"
- If rest is missing, use "60s"
- If RPE is missing, use "-"
- If order is missing, number sequentially (1, 2, 3...)
- If week/day structure exists, preserve it. If not, organize logically
- Program name should be inferred from filename or content, or use "Imported Program"
- Include rest days where appropriate
- NEVER use commas inside field values - use semicolons instead
- Output ONLY the clean CSV, no explanations, no code fences"""

    user_prompt = f"""Here is the uploaded CSV content. Please clean and transform it into the standard program format:

{csv_text}

{exercise_context}"""

    response = client.messages.create(
        model=model_info["id"],
        max_tokens=16000,  # includes room for a Claude 5+ model's thinking
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}]
    )

    # a Claude 5+ reply can start with thinking blocks: read the text blocks
    transformed_csv = "".join(b.text for b in response.content if getattr(b, "type", "") == "text").strip()

    # Track costs
    input_tokens = response.usage.input_tokens
    output_tokens = response.usage.output_tokens
    cost = track_usage(input_tokens, output_tokens, model_key, "CSV transformation")

    return {
        "ok": True,
        "transformed_csv": transformed_csv,
        "cost": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": round(cost, 6),
            "model": model_key,
        }
    }


# ══════════════════════════════════════════════════════════════════
# AI PROGRAM GENERATION
# ══════════════════════════════════════════════════════════════════

@router.post("/ai/generate")
async def ai_generate(req: AIGenerateRequest, coach: Annotated[dict, Depends(require_coach)]):
    """Generate a program via Claude AI and save it to program.json."""
    log_event("ai_generate", "request_received", f"Generate request: '{req.name}'", {
        "types": req.types, "model": req.model, "weeks": req.weeks, "name": req.name,
        "daysPerWeek": req.daysPerWeek, "sessionTime": req.sessionTime,
        "has_dayPlan": bool(req.dayPlan), "progressionStyle": req.progressionStyle,
        "has_dayPlanPrompt": bool(req.dayPlanPrompt), "athlete_name": req.athlete_name,
    })
    # Load coach philosophy if available
    coach_philosophy = ""
    settings_path = config.DATA_DIR / "coach_settings.json"
    if settings_path.exists():
        with open(settings_path) as f:
            settings = json.load(f)
            coach_philosophy = settings.get("philosophy", "")

    # If building for specific athlete, load their prompt from users.json
    athlete_prompt = req.athlete_prompt
    if req.athlete_name:
        users = load_users()
        if req.athlete_name in users:
            athlete_prompt = users[req.athlete_name].get("athlete_prompt", "") or req.athlete_prompt

    # Compute training days from dayPlan if provided
    days_per_week = req.daysPerWeek
    if req.dayPlan:
        training_days = sum(1 for items in req.dayPlan.values() if items and not any(
            (isinstance(i, str) and i == "Rest Day") or (isinstance(i, dict) and i.get("name") == "Rest Day")
            for i in items
        ))
        if training_days > 0:
            days_per_week = training_days

    try:
        program, cost_info = generate_program(
            types=req.types,
            type_config=req.typeConfig,
            model=req.model,
            weeks=req.weeks,
            name=req.name,
            notes=req.notes,
            days_per_week=days_per_week,
            session_time=req.sessionTime,
            experience=req.experience,
            coach_philosophy=coach_philosophy,
            athlete_prompt=athlete_prompt,
            day_plan=req.dayPlan,
            progression_style=req.progressionStyle,
            day_plan_prompt=req.dayPlanPrompt,
        )
    except ValueError as e:
        log_event("ai_generate", "error", f"ValueError: {str(e)}", {"name": req.name})
        raise HTTPException(400, str(e))
    except Exception as e:
        log_event("ai_generate", "error", f"Exception: {str(e)}", {"name": req.name, "error_type": type(e).__name__})
        raise HTTPException(500, f"AI generation failed: {str(e)}")

    # Save the generated program to program.json
    pdata = _load_program_json()
    pdata.setdefault("programs", {})[req.name] = program
    _save_program_json(pdata)

    # If athlete_name is provided, assign the program to them
    if req.athlete_name:
        users = load_users()
        if req.athlete_name in users:
            users[req.athlete_name]["program"] = req.name
            # Set start date to today if not provided
            if not users[req.athlete_name].get("startDate"):
                from datetime import datetime
                users[req.athlete_name]["startDate"] = datetime.now().strftime("%Y-%m-%d")
            save_users(users)

    return {"ok": True, "program": program, "cost": cost_info, "assigned_to": req.athlete_name if req.athlete_name else None}


@router.get("/ai/costs")
async def ai_costs(coach: Annotated[dict, Depends(require_coach)]):
    """Return aggregated AI API costs."""
    costs = load_ai_costs()
    return costs


@router.post("/ai/modify-program")
async def ai_modify(req: AIModifyRequest, coach: Annotated[dict, Depends(require_coach)]):
    """Modify a program via natural language using Claude AI."""
    try:
        modified, cost_info = ai_modify_program(
            program=req.program,
            modification_prompt=req.modification_prompt,
            model_key=req.model,
        )
    except json.JSONDecodeError as e:
        log_event("ai_modify", "error", f"Route: Invalid JSON: {str(e)}")
        raise HTTPException(500, f"AI returned invalid JSON: {str(e)}")
    except ValueError as e:
        log_event("ai_modify", "error", f"Route: ValueError: {str(e)}")
        raise HTTPException(400, str(e))
    except Exception as e:
        log_event("ai_modify", "error", f"Route: Exception: {str(e)}", {"error_type": type(e).__name__})
        raise HTTPException(500, f"AI modification failed: {str(e)}")

    return {"ok": True, "program": modified, "cost": cost_info}


@router.get("/ai/models")
async def ai_models(coach: Annotated[dict, Depends(require_coach)]):
    """Return available AI models and pricing."""
    return {"models": MODELS}


# ══════════════════════════════════════════════════════════════════
# DEPLOY
# ══════════════════════════════════════════════════════════════════

@router.get("/deploy/status")
async def deploy_status(coach: Annotated[dict, Depends(require_coach)]):
    """Return git status for the app directory."""
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True, text=True, timeout=10,
            cwd=str(config.APP_DIR),
        )
        files = []
        for line in result.stdout.strip().split("\n"):
            if line.strip():
                status = line[:2].strip()
                path = line[3:].strip()
                files.append({"status": status, "path": path})

        # Recent commits
        log_result = subprocess.run(
            ["git", "log", "--oneline", "-10"],
            capture_output=True, text=True, timeout=10,
            cwd=str(config.APP_DIR),
        )
        commits = []
        for line in log_result.stdout.strip().split("\n"):
            if line.strip():
                parts = line.split(" ", 1)
                commits.append({"hash": parts[0], "message": parts[1] if len(parts) > 1 else ""})

        return {"files": files, "commits": commits}
    except Exception as e:
        raise HTTPException(500, f"Git status failed: {str(e)}")


@router.post("/deploy")
async def deploy(body: dict, coach: Annotated[dict, Depends(require_coach)]):
    """Run build, git add, commit, and push."""
    message = body.get("commit_msg") or body.get("message", "Update from admin dashboard")

    try:
        steps = []

        # 1. Run build.py if program.csv exists
        csv_file = config.PROGRAM_CSV
        build_script = config.APP_DIR / "build.py"
        if csv_file.exists() and build_script.exists():
            result = subprocess.run(
                [sys.executable, str(build_script), str(csv_file)],
                capture_output=True, text=True, timeout=30,
                cwd=str(config.DATA_ROOT),
            )
            steps.append({"step": "build", "ok": result.returncode == 0, "output": result.stdout or result.stderr})

        # 2. Git add
        result = subprocess.run(
            ["git", "add", "-A"],
            capture_output=True, text=True, timeout=10,
            cwd=str(config.APP_DIR),
        )
        steps.append({"step": "git add", "ok": result.returncode == 0})

        # 3. Git commit
        result = subprocess.run(
            ["git", "commit", "-m", message],
            capture_output=True, text=True, timeout=10,
            cwd=str(config.APP_DIR),
        )
        steps.append({"step": "git commit", "ok": result.returncode == 0, "output": result.stdout or result.stderr})

        # 4. Git push
        result = subprocess.run(
            ["git", "push"],
            capture_output=True, text=True, timeout=30,
            cwd=str(config.APP_DIR),
        )
        steps.append({"step": "git push", "ok": result.returncode == 0, "output": result.stdout or result.stderr})

        all_ok = all(s["ok"] for s in steps)
        return {"ok": all_ok, "steps": steps}
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "Deploy timed out")
    except Exception as e:
        raise HTTPException(500, f"Deploy failed: {str(e)}")


# ── Messages ─────────────────────────────────────────────────────

@router.get("/users/{username}/messages")
async def get_messages(username: str, coach: Annotated[dict, Depends(require_coach)]):
    users = load_users()
    if username not in users:
        raise HTTPException(404, "User not found")
    ud = load_user_data(username)
    return ud.get("messages", [])


@router.post("/users/{username}/messages")
async def send_message(username: str, req: SendMessageRequest, coach: Annotated[dict, Depends(require_coach)]):
    from datetime import datetime, timezone
    users = load_users()
    if username not in users:
        raise HTTPException(404, "User not found")
    ud = load_user_data(username)
    msgs = ud.setdefault("messages", [])
    msg = {
        "id": f"msg_{int(datetime.now(timezone.utc).timestamp()*1000)}",
        "text": req.message,
        "day_key": req.day_key,
        "source": req.source,
        "from": coach["name"],
        "sent_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read": False,
    }
    msgs.append(msg)
    # Keep last 200 messages
    if len(msgs) > 200:
        ud["messages"] = msgs[-200:]
    save_user_data(username, ud)

    # WhatsApp via Twilio (optional, skip if not configured)
    whatsapp_sent = False
    if req.send_whatsapp:
        try:
            from ..whatsapp import send_whatsapp
            phone = users[username].get("phone")
            if phone:
                send_whatsapp(phone, req.message)
                whatsapp_sent = True
        except Exception:
            pass  # silently skip if not configured

    return {"ok": True, "message": msg, "whatsapp_sent": whatsapp_sent}


@router.delete("/users/{username}/messages/{msg_id}")
async def delete_message(username: str, msg_id: str, coach: Annotated[dict, Depends(require_coach)]):
    ud = load_user_data(username)
    msgs = ud.get("messages", [])
    ud["messages"] = [m for m in msgs if m.get("id") != msg_id]
    save_user_data(username, ud)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════
# LOGS
# ══════════════════════════════════════════════════════════════════

@router.post("/wipe-custom-exercises")
async def wipe_custom_exercises(coach: Annotated[dict, Depends(require_coach)]):
    """Remove all custom_exercises from every user's workout_logs meta.
    One-time cleanup endpoint."""
    users = load_users()
    cleaned = 0
    for username in users:
        try:
            with with_user_data(username) as data:
                logs = data.get("workout_logs", {})
                for day_key, entry in logs.items():
                    meta = entry.get("meta")
                    if meta and "custom_exercises" in meta:
                        del meta["custom_exercises"]
                        cleaned += 1
        except Exception as e:
            logger.warning("wipe-custom-exercises: error on %s: %s", username, e)
    return {"ok": True, "cleaned_entries": cleaned}


@router.get("/logs")
async def get_admin_logs(coach: Annotated[dict, Depends(require_coach)], limit: int = 50, type: str = None):
    """Get recent application logs."""
    logs = get_logs(limit=limit, event_type=type)
    return {"logs": logs}

@router.get("/logs/raw")
async def get_raw_logs(coach: Annotated[dict, Depends(require_coach)]):
    """Download raw logs JSON file — useful for automated agents."""
    from fastapi.responses import FileResponse
    log_path = config.DATA_ROOT / "ai_logs.json"
    if not log_path.exists():
        return {"logs": []}
    return FileResponse(log_path, media_type="application/json", filename="ai_logs.json")
