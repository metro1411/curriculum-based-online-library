"""Lecturers use Biblion AI with teaching modes, grounded only in modules they teach."""

from types import SimpleNamespace

import pytest

from biblion.ai import curriculum_context
from biblion.ai import engine as ai_engine
from biblion.models import AIConversation, LecturerAssignment, Module, Resource, User
from conftest import db


class _Models:
    def __init__(self):
        self.prompts = []

    def generate_content(self, model, contents, config):
        self.prompts.append(contents[-1]["parts"][0]["text"])
        return SimpleNamespace(text="## Lesson plan\n\nDraft.", candidates=[])


@pytest.fixture
def fake_gemini(monkeypatch):
    fake = SimpleNamespace(models=_Models())
    monkeypatch.setattr(ai_engine, "is_available", lambda: True)
    monkeypatch.setattr(ai_engine, "_get_client", lambda: fake)
    return fake.models


def _other_module_id(app, lecturer_id, seeded):
    with app.app_context():
        taught = {a.module_id for a in LecturerAssignment.query.filter_by(lecturer_id=lecturer_id, status="approved")}
        module = (Module.query.filter(Module.id.notin_(taught), Module.is_active.is_(True),
                                      Module.semester_id == seeded["semester_id"]).first())
        return module.id


def test_lecturer_page_shows_teaching_modes(approved_lecturer, fake_gemini):
    page = approved_lecturer.get("/ai")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Lesson plan" in html and "Assessment &amp; marking scheme" in html
    assert 'data-mode-pill="flashcards"' not in html


def test_lecturer_menu_links_to_biblion_ai(approved_lecturer):
    html = approved_lecturer.get("/ai").get_data(as_text=True)
    assert 'href="/ai"' in html


def test_lecturer_asks_with_a_taught_module(app, approved_lecturer, seeded, fake_gemini):
    response = approved_lecturer.post("/ai/ask", json={
        "message": "Plan a two hour lesson on feedback", "mode": "lesson_plan",
        "module_id": seeded["teaching_module_id"],
    })
    data = response.get_json()
    assert response.status_code == 200, data
    prompt = fake_gemini.prompts[-1]
    assert "LECTURER CONTEXT" in prompt and "Modules you are approved to teach" in prompt
    assert "MODE: Lesson plan" in prompt
    with app.app_context():
        conversation = db.session.get(AIConversation, data["conversation_id"])
        assert conversation.student_id == approved_lecturer.user_id and conversation.mode == "lesson_plan"
    assert approved_lecturer.get(f"/ai?conversation_id={data['conversation_id']}").status_code == 200


def test_lecturer_cannot_ground_answers_in_modules_they_do_not_teach(app, approved_lecturer, seeded, fake_gemini):
    other = _other_module_id(app, approved_lecturer.user_id, seeded)
    response = approved_lecturer.post("/ai/ask", json={"message": "Plan a lesson", "mode": "lesson_plan",
                                                       "module_id": other})
    assert response.status_code == 403 and response.get_json()["ok"] is False
    with app.app_context():
        resource = Resource.query.filter_by(module_id=other).first()
    if resource is not None:
        refused = approved_lecturer.post("/ai/ask", json={"message": "Summarise", "mode": "summarize_resource",
                                                          "resource_id": resource.id})
        assert refused.status_code == 404


def test_lecturer_retrieval_is_limited_to_taught_modules(app, approved_lecturer, seeded):
    with app.app_context():
        lecturer = db.session.get(User, approved_lecturer.user_id)
        ctx = curriculum_context.build_lecturer_context(lecturer)
        allowed = {m.id for m in ctx.modules}
        assert allowed == {seeded["teaching_module_id"]}
        retrieved = ai_engine.retrieve_context(query="Explain the fetch decode execute cycle of a microprocessor",
                                               context=ctx, allowed_module_ids=allowed,
                                               owner_id=lecturer.id)
        assert all(item["resource"].module_id in allowed for item in retrieved["chunks"])


def test_students_cannot_use_lecturer_modes(student, fake_gemini):
    response = student.post("/ai/ask", json={"message": "Plan a lesson", "mode": "lesson_plan"})
    assert response.status_code == 403
    assert "lecturers" in response.get_json()["error"]
    assert not fake_gemini.prompts


def test_lecturers_cannot_use_student_modes(approved_lecturer, fake_gemini):
    response = approved_lecturer.post("/ai/ask", json={"message": "Make flashcards", "mode": "flashcards"})
    assert response.status_code == 403


def test_other_roles_stay_out(hod, admin):
    assert hod.get("/ai").status_code == 403
    assert admin.get("/ai").status_code == 403
