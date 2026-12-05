"""Biblion AI harness: institution-aware prompt, retrieval, budgets and provider failures."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from biblion.ai import curriculum_context, prompts, retrieval
from biblion.ai import engine as ai_engine
from biblion.models import Module, User
from conftest import STUDENT, db

AI_PACKAGE = Path(__file__).resolve().parents[1] / "biblion" / "ai"


class _Models:
    """A fake Gemini client: plays back a script of exceptions and answers."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append({"contents": contents, "config": config})
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return SimpleNamespace(text=step, candidates=[])


@pytest.fixture
def provider(monkeypatch):
    def install(*script):
        fake = SimpleNamespace(models=_Models(script))
        monkeypatch.setattr(ai_engine, "is_available", lambda: True)
        monkeypatch.setattr(ai_engine, "_get_client", lambda: fake)
        monkeypatch.setattr(ai_engine, "_sleep", lambda seconds: None)
        return fake.models
    return install


def _prompt_of(call):
    return call["contents"][-1]["parts"][0]["text"]


# --- Institution-aware prompt -------------------------------------------------------

def test_system_prompt_is_built_from_the_configured_institution(app):
    with app.app_context():
        institution = app.config["INSTITUTION"]
        prompt = prompts.build_system_prompt("student")
        for value in (institution["name"], institution["short_name"], institution["regulator"],
                      institution["level_name"], app.config["AI_NAME"]):
            assert value in prompt
        assert "Never invent module names or codes" in prompt
        assert ai_engine.prompts.FOLLOWUP_MARKER in prompt
        assert "lecturers prepare teaching" in prompts.build_system_prompt("lecturer")


def test_another_institution_needs_only_configuration(app):
    original = app.config["INSTITUTION"]
    app.config["INSTITUTION"] = {"name": "Example Polytechnic", "short_name": "EXP", "country": "Kenya",
                                 "regulator": "TVETA", "level_name": "KNQF Level"}
    try:
        with app.app_context():
            prompt = prompts.build_system_prompt("student")
            assert "Example Polytechnic (EXP), Kenya" in prompt and "TVETA" in prompt and "KNQF Level" in prompt
            assert original["short_name"] not in prompt and original["name"] not in prompt
            assert curriculum_context.CONTEXT_LABELS["dit_curriculum"] == "EXP curriculum information"
            assert "EXP" in curriculum_context.PROMPT_GUIDANCE["outside_curriculum"]
    finally:
        app.config["INSTITUTION"] = original


def test_no_institution_is_hard_coded_in_the_ai_package():
    for path in AI_PACKAGE.glob("*.py"):
        code = path.read_text(encoding="utf-8").replace("dit_curriculum", "")
        assert not re.search(r"\bDIT\b|Dar es Salaam", code), path.name


# --- Retrieval -------------------------------------------------------------------------

def test_module_codes_are_detected_in_any_spelling():
    assert retrieval.detect_module_codes("Compare ETU 07101, eet-07102 and EEU08203a please") == [
        "ETU07101", "EET07102", "EEU08203A"]
    assert retrieval.detect_module_codes("Explain Ohm's law for 2024 exams") == []


def test_module_code_in_a_question_maps_to_the_exact_record(app, seeded, hod_module_id):
    with app.app_context():
        module = db.session.get(Module, hod_module_id)
        module.code = "ZXQ 07101"
        db.session.flush()
        student = User.query.filter_by(email=STUDENT[0]).one()
        question = "What is zxq-07101 about and how many credits is it?"
        ctx = curriculum_context.build_context(student=student)
        retrieved = ai_engine.retrieve_context(query=question, context=ctx)
        assert retrieved["code_matches"][0]["module"].id == module.id
        assert retrieved["curriculum_matches"][0]["module"].id == module.id
        scope = curriculum_context.classify(ai_engine._tokenize(question), ctx, retrieved, ai_engine._tokenize)
        assert scope == "dit_curriculum"
        prompt = ai_engine._build_current_turn("explain", student, None, None, retrieved, question,
                                               context=ctx, scope=scope,
                                               answer_format="programme")
        assert "MODULE RECORDS FOR THE CODES IN THE QUESTION" in prompt
        assert "Module: Academic Workflow Verification (ZXQ 07101)" in prompt
        assert "MODE: Programmes & rules" in prompt
        db.session.rollback()


def _fake_resource(rid, text, title="Notes"):
    return SimpleNamespace(id=rid, module_id=1, title=title, description="", learning_objectives="", topic=None,
                           is_verified=True, uploaded_by_id=None,
                           chunks=[SimpleNamespace(content=text)])


def test_ranking_prefers_rare_terms_and_drops_duplicate_passages():
    passage = "Closed-loop feedback compares output with the reference to reduce steady state error."
    a, b = _fake_resource(1, passage), _fake_resource(2, passage)
    c = _fake_resource(3, "General introduction to the course and its assessment.")
    chunks, good = retrieval.rank_chunks("closed-loop feedback steady state error", [a, b, c], {})
    assert good and len(chunks) == 1 and chunks[0]["resource"].id == 1
    none, weak = retrieval.rank_chunks("football world cup", [a, b, c], {})
    assert none == [] and not weak


def test_budget_trims_long_sections():
    budget = retrieval.Budget(50)
    text = "\n".join(f"line {i} " + "x" * 40 for i in range(40))
    taken = budget.take(text)
    assert taken.endswith("[…trimmed]") and len(taken) < len(text)
    assert budget.take("more context") == ""


# --- Provider calls ---------------------------------------------------------------------

def test_answers_carry_model_followups_and_hide_the_marker(student, seeded, provider):
    models = provider("Feedback opposes the input.\n\n---FOLLOWUPS---\n- Give an example\n- Quiz me\n- Why?")
    data = student.post("/ai/ask", json={"message": "Explain negative feedback", "module_id": seeded["module_id"]}).get_json()
    assert data["ok"] and data["followups"] == ["Give an example", "Quiz me", "Why?"]
    assert "FOLLOWUPS" not in data["answer_html"]
    config = models.calls[0]["config"]
    assert config.http_options.timeout <= ai_engine.DEFAULT_TIMEOUT_SECONDS * 1000
    assert "Biblion AI" in config.system_instruction


def test_transient_provider_errors_are_retried(student, provider):
    models = provider(RuntimeError("503 UNAVAILABLE: overloaded"), "Recovered answer")
    response = student.post("/ai/ask", json={"message": "Explain resistance"})
    assert response.status_code == 200 and response.get_json()["ok"]
    assert len(models.calls) == 2


def test_provider_failure_returns_json_not_a_server_error(student, provider):
    models = provider(RuntimeError("500 INTERNAL"))
    response = student.post("/ai/ask", json={"message": "Explain resistance"})
    assert response.status_code == 503 and response.is_json
    assert response.get_json() == {"ok": False, "error": ai_engine.GENERIC_ERROR_MESSAGE}
    assert len(models.calls) == ai_engine.MAX_ATTEMPTS


def test_credential_errors_are_not_retried(student, provider):
    models = provider(RuntimeError("401 UNAUTHENTICATED: API key not valid"))
    data = student.post("/ai/ask", json={"message": "Explain resistance"}).get_json()
    assert "credentials" in data["error"] and len(models.calls) == 1


def test_timeouts_get_a_clear_message(student, provider):
    provider(TimeoutError("timed out"))
    data = student.post("/ai/ask", json={"message": "Explain resistance"}).get_json()
    assert data["error"] == ai_engine.TIMEOUT_MESSAGE


def test_unexpected_engine_faults_never_500(student, provider, monkeypatch):
    provider("unused")
    monkeypatch.setattr(prompts, "build_current_turn", lambda *a, **k: 1 / 0)
    response = student.post("/ai/ask", json={"message": "Explain resistance"})
    assert response.status_code == 503 and response.get_json()["ok"] is False


@pytest.mark.parametrize("body", [[1, 2], {"message": 5}, {"message": "hi", "module_id": "abc"},
                                  {"message": "hi", "conversation_id": {"x": 1}}])
def test_malformed_requests_get_json_errors(student, provider, body):
    provider("Answer")
    response = student.post("/ai/ask", json=body)
    assert response.is_json and response.status_code in (200, 400)
