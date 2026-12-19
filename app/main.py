from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ACTIONS = DATA / "actions_log.jsonl"

app = FastAPI(title="Alcovia Internal Tools API", version="1.0.0")


def load_json(name: str) -> Any:
    with (DATA / name).open(encoding="utf-8") as f:
        return json.load(f)


def norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def parse_date(value: str) -> date:
    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Invalid date: {value}")


def now_dt() -> datetime:
    return datetime.fromisoformat(load_json("meta.json")["now"])


def load_actions() -> list[dict[str, Any]]:
    if not ACTIONS.exists():
        return []
    rows = []
    with ACTIONS.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    # Ignore a partially written final line; never crash read paths.
                    continue
    return rows


def append_action(action: dict[str, Any]) -> None:
    ACTIONS.parent.mkdir(parents=True, exist_ok=True)
    with ACTIONS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(action, ensure_ascii=False) + "\n")


def students_by_id() -> dict[str, dict[str, Any]]:
    return {norm(s["student_id"]): s for s in load_json("students.json")}


def visible_student_ids(caller_id: str, role: str) -> set[str]:
    sid = norm(caller_id)
    if role == "teen":
        return {sid} if sid in students_by_id() else set()
    if role == "parent":
        parent = next((p for p in load_json("parents.json") if norm(p["parent_id"]) == sid), None)
        return {norm(x) for x in parent["student_ids"]} if parent else set()
    if role == "coach":
        coach = next((c for c in load_json("coaches.json") if norm(c["coach_id"]) == sid), None)
        return {norm(x) for x in coach["student_ids"]} if coach else set()
    return set()


def authorize_student(caller_id: str, role: str, student_id: str) -> dict[str, Any] | None:
    student = students_by_id().get(norm(student_id))
    if not student or norm(student_id) not in visible_student_ids(caller_id, role):
        return None
    return student


def error(code: str, message: str, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": {"code": code, "message": message}})


def success(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def public_student(student: dict[str, Any]) -> dict[str, Any]:
    # Phone numbers and parent identifiers are never exposed through general tools.
    return {k: student[k] for k in ("student_id", "name", "grade", "coach_id", "status", "joined_at")}


def effective_sessions() -> list[dict[str, Any]]:
    sessions = load_json("session.json")
    latest: dict[str, dict[str, Any]] = {}
    for action in load_actions():
        if action.get("action") == "reschedule_session":
            latest[norm(action["session_id"])] = action
    for s in sessions:
        action = latest.get(norm(s["session_id"]))
        if action:
            s["start"] = action["new_datetime"]
    return sessions


def public_session(session: dict[str, Any], role: str) -> dict[str, Any]:
    fields = ("session_id", "student_id", "mentor_id", "mentor_name", "type", "start", "duration_min", "status", "summary_for_family")
    result = {k: session.get(k) for k in fields}
    if role == "coach":
        result["internal_note"] = session.get("internal_note", "")
    return result


TOOL_DEFS = [
    {"name":"list_students","description":"List students visible to the caller; optionally filter by student name.","parameters":{"type":"object","properties":{"name":{"type":"string"}},"additionalProperties":False}},
    {"name":"get_roadmap","description":"Get the authorized student's goals and milestones.","parameters":{"type":"object","properties":{"student_id":{"type":"string"}},"required":["student_id"],"additionalProperties":False}},
    {"name":"list_sessions","description":"List authorized student's sessions. status may be upcoming or past.","parameters":{"type":"object","properties":{"student_id":{"type":"string"},"status":{"type":"string","enum":["upcoming","past"]}},"required":["student_id"],"additionalProperties":False}},
    {"name":"get_progress","description":"Get authorized student's progress logs within optional inclusive date bounds.","parameters":{"type":"object","properties":{"student_id":{"type":"string"},"from":{"type":"string","format":"date"},"to":{"type":"string","format":"date"}},"required":["student_id"],"additionalProperties":False}},
    {"name":"search_faqs","description":"Search FAQs relevant to the caller's audience. Internal FAQs are coach-only.","parameters":{"type":"object","properties":{"query":{"type":"string","minLength":1}},"required":["query"],"additionalProperties":False}},
    {"name":"reschedule_session","description":"Reschedule a session belonging to an authorized student.","parameters":{"type":"object","properties":{"session_id":{"type":"string"},"new_datetime":{"type":"string","format":"date-time"}},"required":["session_id","new_datetime"],"additionalProperties":False}},
    {"name":"escalate_to_coach","description":"Create an escalation for an authorized student.","parameters":{"type":"object","properties":{"student_id":{"type":"string"},"reason":{"type":"string"},"summary":{"type":"string"}},"required":["student_id","reason","summary"],"additionalProperties":False}},
    {"name":"log_feedback","description":"Record feedback for an authorized student.","parameters":{"type":"object","properties":{"student_id":{"type":"string"},"text":{"type":"string"}},"required":["student_id","text"],"additionalProperties":False}},
]


@app.get("/tools")
def tools() -> dict[str, Any]:
    return {"tools": TOOL_DEFS}


@app.post("/reset")
def reset() -> dict[str, Any]:
    # Datasets are immutable source files. Clearing the event log restores the initial state.
    ACTIONS.write_text("", encoding="utf-8")
    return success({"message": "Dataset reset to original state; action log cleared."})


@app.post("/tools/{tool_name}")
async def invoke(tool_name: str, request: Request):
    if tool_name not in {t["name"] for t in TOOL_DEFS}:
        return error("not_found", f"Unknown tool: {tool_name}", 404)
    try:
        body = await request.json()
    except Exception:
        return error("invalid_request", "Request body must be valid JSON.")
    if not isinstance(body, dict):
        return error("invalid_request", "Request body must be a JSON object.")
    caller_id, role, args = body.get("caller_id"), body.get("role"), body.get("args")
    if not isinstance(caller_id, str) or not caller_id.strip() or role not in {"teen", "parent", "coach"} or not isinstance(args, dict):
        return error("invalid_request", "caller_id, a valid role, and an args object are required.")
    if not visible_student_ids(caller_id, role):
        return error("forbidden", "Caller identity is unknown or has no student access.", 403)
    schema = next(t["parameters"] for t in TOOL_DEFS if t["name"] == tool_name)
    allowed = set(schema.get("properties", {}))
    required = set(schema.get("required", []))
    if set(args) - allowed:
        return error("invalid_request", f"Unexpected argument(s): {', '.join(sorted(set(args) - allowed))}.")
    if required - set(args):
        return error("invalid_request", f"Missing required argument(s): {', '.join(sorted(required - set(args)))}.")
    for key, value in args.items():
        expected_type = schema.get("properties", {}).get(key, {}).get("type")
        if expected_type == "string" and not isinstance(value, str):
            return error("invalid_request", f"Argument '{key}' must be a string.")

    try:
        if tool_name == "list_students":
            name = norm(args.get("name", ""))
            rows = [public_student(s) for s in load_json("students.json")
                    if norm(s["student_id"]) in visible_student_ids(caller_id, role)
                    and (not name or name in norm(s["name"]))]
            return success({"students": rows})

        if tool_name in {"get_roadmap", "list_sessions", "get_progress", "escalate_to_coach", "log_feedback"}:
            student_id = args.get("student_id")
            if not isinstance(student_id, str) or not student_id.strip():
                return error("invalid_request", "student_id is required.")
            student = authorize_student(caller_id, role, student_id)
            if not student:
                return error("forbidden", "You are not authorized to access this student.", 403)

        if tool_name == "get_roadmap":
            roadmap = next((r for r in load_json("roadmaps.json") if norm(r["student_id"]) == norm(student_id)), None)
            if not roadmap:
                return error("not_found", "No roadmap exists for this student.", 404)
            return success(roadmap)

        if tool_name == "list_sessions":
            status = args.get("status")
            if status not in (None, "upcoming", "past"):
                return error("invalid_request", "status must be 'upcoming' or 'past'.")
            now = now_dt()
            rows = []
            for s in effective_sessions():
                if norm(s["student_id"]) != norm(student_id):
                    continue
                start = datetime.fromisoformat(s["start"])
                is_upcoming = start >= now and norm(s.get("status")) == "scheduled"
                if status == "upcoming" and not is_upcoming:
                    continue
                is_past = start < now or norm(s.get("status")) in {"completed", "cancelled"}
                if status == "past" and not is_past:
                    continue
                rows.append(public_session(s, role))
            rows.sort(key=lambda x: datetime.fromisoformat(x["start"]))
            return success({"sessions": rows})

        if tool_name == "get_progress":
            start_raw, end_raw = args.get("from"), args.get("to")
            try:
                start_date = parse_date(start_raw) if start_raw else None
                end_date = parse_date(end_raw) if end_raw else None
            except ValueError:
                return error("invalid_request", "Dates must be YYYY-MM-DD or DD/MM/YYYY.")
            if start_date and end_date and start_date > end_date:
                return error("invalid_request", "from must be on or before to.")
            rows = []
            for log in load_json("progress_logs.json"):
                if norm(log["student_id"]) != norm(student_id):
                    continue
                try:
                    log_date = parse_date(log["date"])
                except ValueError:
                    continue
                if start_date and log_date < start_date or end_date and log_date > end_date:
                    continue
                rows.append({"log_id":log["log_id"],"student_id":student["student_id"],"date":log_date.isoformat(),"text":log["text"]})
            rows.sort(key=lambda x: (x["date"], x["log_id"]))
            return success({"logs": rows})

        if tool_name == "search_faqs":
            query = norm(args.get("query"))
            if not query:
                return error("invalid_request", "query must be a non-empty string.")
            tokens = {re.sub(r"(ing|ed|es|s)$", "", t) for t in re.findall(r"[a-z0-9]+", query)}
            results = []
            for faq in load_json("faqs.json"):
                audience = norm(faq.get("audience", "all"))
                if audience == "internal" and role != "coach":
                    continue
                if audience == "parent" and role == "teen":
                    continue
                words = {re.sub(r"(ing|ed|es|s)$", "", t) for t in re.findall(r"[a-z0-9]+", norm(faq["question"] + " " + faq["answer"]))}
                score = len(tokens & words)
                if any(t.startswith("reschedul") for t in tokens) and any(t.startswith("reschedul") for t in words):
                    score += 1
                if score:
                    results.append((score, faq))
            if any(t.startswith("reschedul") for t in tokens):
                # Surface the newest policy for the rescheduling topic before superseded entries.
                results.sort(key=lambda x: (
                    -int("reschedul" in norm(x[1]["question"] + " " + x[1]["answer"])),
                    -int(x[1].get("updated_at", "0000-00-00").replace("-", "")),
                    -x[0],
                ))
            else:
                results.sort(key=lambda x: (-x[0], -int(x[1].get("updated_at", "0000-00-00").replace("-", ""))))
            return success({"faqs":[x[1] for x in results[:8]]})

        if tool_name == "reschedule_session":
            session_id, new_raw = args.get("session_id"), args.get("new_datetime")
            if not isinstance(session_id, str) or not isinstance(new_raw, str):
                return error("invalid_request", "session_id and new_datetime are required.")
            try:
                new_dt = datetime.fromisoformat(new_raw.replace("Z", "+00:00"))
            except ValueError:
                return error("invalid_request", "new_datetime must be an ISO-8601 datetime.")
            now = now_dt()
            if new_dt.tzinfo is None:
                return error("invalid_request", "new_datetime must include a timezone offset.")
            if new_dt <= now:
                return error("invalid_request", "new_datetime must be in the future.")
            sessions = effective_sessions()
            session = next((s for s in sessions if norm(s["session_id"]) == norm(session_id)), None)
            if not session:
                return error("not_found", "Session not found.", 404)
            if norm(session["student_id"]) not in visible_student_ids(caller_id, role):
                return error("forbidden", "You are not authorized to reschedule this session.", 403)
            if norm(session.get("status")) != "scheduled":
                return error("invalid_request", "Only scheduled sessions can be rescheduled.")
            original_start = datetime.fromisoformat(session["start"])
            if original_start <= now:
                return error("invalid_request", "A session that has already started cannot be rescheduled.")
            if (original_start - now).total_seconds() < 12 * 60 * 60:
                return error("invalid_request", "Rescheduling requires at least 12 hours' notice.")
            month_key = now.strftime("%Y-%m")
            monthly_count = sum(1 for a in load_actions() if a.get("action") == "reschedule_session"
                                and norm(a.get("student_id")) == norm(session["student_id"])
                                and str(a.get("created_at", "")).startswith(month_key))
            if monthly_count >= 3:
                return error("invalid_request", "The maximum of 3 reschedules per student per month has been reached.")
            action = {"action":"reschedule_session","action_id":str(uuid.uuid4()),"session_id":session["session_id"],"student_id":session["student_id"],"caller_id":caller_id,"role":role,"new_datetime":new_dt.isoformat(),"created_at":now.isoformat()}
            append_action(action)
            updated = dict(session, start=new_dt.isoformat())
            return success({"session": public_session(updated, role)})

        if tool_name == "escalate_to_coach":
            reason, summary = args.get("reason"), args.get("summary")
            if not isinstance(reason, str) or not reason.strip() or not isinstance(summary, str) or not summary.strip():
                return error("invalid_request", "reason and summary must be non-empty strings.")
            action = {"action":"escalate_to_coach","action_id":str(uuid.uuid4()),"task_id":"TASK-"+uuid.uuid4().hex[:10].upper(),"student_id":student["student_id"],"coach_id":student["coach_id"],"reason":reason.strip(),"summary":summary.strip(),"caller_id":caller_id,"role":role,"created_at":now_dt().isoformat()}
            append_action(action)
            return success({"task_id":action["task_id"],"student_id":student["student_id"],"coach_id":student["coach_id"],"status":"created"})

        if tool_name == "log_feedback":
            text_value = args.get("text")
            if not isinstance(text_value, str) or not text_value.strip():
                return error("invalid_request", "text must be a non-empty string.")
            action = {"action":"log_feedback","action_id":str(uuid.uuid4()),"feedback_id":"FDB-"+uuid.uuid4().hex[:10].upper(),"student_id":student["student_id"],"text":text_value.strip(),"caller_id":caller_id,"role":role,"created_at":now_dt().isoformat()}
            append_action(action)
            return success({"feedback_id":action["feedback_id"],"student_id":student["student_id"],"status":"recorded"})

    except (KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        return error("invalid_request", f"Unable to process request: {type(exc).__name__}.", 500)

    return error("not_found", "Tool not found.", 404)
