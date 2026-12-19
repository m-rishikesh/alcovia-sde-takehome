import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app, ACTIONS

client = TestClient(app)


def call(tool, caller, role, args):
    return client.post(f"/tools/{tool}", json={"caller_id": caller, "role": role, "args": args})


def setup_function():
    client.post("/reset")


def test_tools_catalog_has_eight_schemas():
    response = client.get("/tools")
    assert response.status_code == 200
    tools = response.json()["tools"]
    assert len(tools) == 8
    assert all(t["name"] and t["description"] and t["parameters"]["type"] == "object" for t in tools)


def test_parent_can_only_see_linked_students():
    own = call("list_students", "P004", "parent", {})
    assert own.status_code == 200
    assert {x["student_id"] for x in own.json()["data"]["students"]} == {"ST005", "ST006"}
    denied = call("get_roadmap", "P004", "parent", {"student_id":"ST001"})
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"


def test_teen_cannot_impersonate_another_student():
    response = call("get_progress", "ST001", "teen", {"student_id":"ST002"})
    assert response.status_code == 403


def test_coach_can_access_assigned_students_only():
    assert call("get_roadmap", "C01", "coach", {"student_id":"ST001"}).status_code == 200
    assert call("get_roadmap", "C01", "coach", {"student_id":"ST003"}).status_code == 403


def test_progress_normalizes_ids_dates_and_sorts():
    response = call("get_progress", "ST003", "teen", {"student_id":"ST003"})
    assert response.status_code == 200
    logs = response.json()["data"]["logs"]
    assert all(x["student_id"] == "ST003" for x in logs)
    assert [x["date"] for x in logs] == sorted(x["date"] for x in logs)


def test_faq_search_hides_internal_and_prefers_new_policy():
    parent = call("search_faqs", "P001", "parent", {"query":"reschedule session notice"}).json()["data"]["faqs"]
    assert all(x["faq_id"] != "F020" and x["faq_id"] != "F021" for x in parent)
    assert parent[0]["faq_id"] == "F017"
    coach = call("search_faqs", "C01", "coach", {"query":"internal escalation SLA"}).json()["data"]["faqs"]
    assert any(x["faq_id"] == "F021" for x in coach)


def test_session_internal_notes_not_exposed_to_parent_or_teen():
    parent = call("list_sessions", "P001", "parent", {"student_id":"ST001"}).json()["data"]["sessions"]
    assert all("internal_note" not in x for x in parent)
    coach = call("list_sessions", "C01", "coach", {"student_id":"ST001"}).json()["data"]["sessions"]
    assert all("internal_note" in x for x in coach)


def test_reschedule_is_persisted_and_resettable():
    body = {"session_id":"S005", "new_datetime":"2026-12-28T17:30:00+05:30"}
    result = call("reschedule_session", "P014", "parent", body)
    assert result.status_code == 200
    later = call("list_sessions", "P014", "parent", {"student_id":"ST014"}).json()["data"]["sessions"]
    moved = next(x for x in later if x["session_id"] == "S005")
    assert moved["start"] == "2026-12-28T17:30:00+05:30"
    assert ACTIONS.read_text().strip()
    client.post("/reset")
    original = call("list_sessions", "P014", "parent", {"student_id":"ST014"}).json()["data"]["sessions"]
    moved = next(x for x in original if x["session_id"] == "S005")
    assert moved["start"] == "2026-12-29T16:30:00+05:30"
    assert ACTIONS.read_text() == ""


def test_escalation_and_feedback_append_action_log():
    a = call("escalate_to_coach", "P009", "parent", {"student_id":"ST009","reason":"mentor_change","summary":"Please discuss a mentor change."})
    b = call("log_feedback", "ST010", "teen", {"student_id":"ST010","text":"The session was helpful."})
    assert a.status_code == b.status_code == 200
    actions = [json.loads(x) for x in ACTIONS.read_text().splitlines()]
    assert {x["action"] for x in actions} == {"escalate_to_coach", "log_feedback"}


def test_invalid_payload_and_unknown_tool():
    assert client.post("/tools/not_a_tool", json={}).status_code == 404
    assert client.post("/tools/list_students", json={"role":"parent","args":{}}).status_code == 400
