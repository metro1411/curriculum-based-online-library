"""Biblion AI round 2: writing rules, output filter, streaming, voice attachments and PII stripping."""

import base64
import json
import re
from types import SimpleNamespace

import pytest

from biblion.ai import privacy, prompts
from biblion.ai import engine as ai_engine
from biblion.ai.rendering import strip_filler
from biblion.models import AIMessage, User
from conftest import STUDENT, db


class _Models:
    """Fake Gemini: plays back one answer, whole or in chunks, and records every request."""

    def __init__(self, answer, chunks=None, error=None):
        self.answer = answer
        self.chunks = chunks
        self.error = error
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append({"contents": contents, "config": config})
        if self.error:
            raise self.error
        return SimpleNamespace(text=self.answer, candidates=[])

    def generate_content_stream(self, model, contents, config):
        self.calls.append({"contents": contents, "config": config})
        if self.error:
            raise self.error
        pieces = self.chunks or [self.answer[i:i + 7] for i in range(0, len(self.answer), 7)]
        for piece in pieces:
            yield SimpleNamespace(text=piece, candidates=[])


@pytest.fixture
def gemini(monkeypatch):
    def install(answer="An answer.", chunks=None, error=None):
        models = _Models(answer, chunks, error)
        monkeypatch.setattr(ai_engine, "is_available", lambda: True)
        monkeypatch.setattr(ai_engine, "_get_client", lambda: SimpleNamespace(models=models))
        monkeypatch.setattr(ai_engine, "_sleep", lambda seconds: None)
        return models
    return install


def _events(response):
    return [json.loads(line) for line in response.get_data(as_text=True).splitlines() if line.strip()]


def _sent_text(call):
    return json.dumps([[part.get("text", "") for part in turn["parts"]] for turn in call["contents"]])


# --- Writing rules (plan 1.1-1.4) ------------------------------------------------------

def test_system_prompt_keeps_the_writing_rules(app):
    with app.app_context():
        prompt = prompts.build_system_prompt("student")
    for word in ("delve", "crucial", "pivotal", "seamless", "robust", "leverage", "unlock", "elevate",
                 "empower", "journey", "landscape", "tapestry", "testament", "foster", "showcase"):
        assert word in prompts.BANNED_WORDS and word in prompt
    for rule in ("The first sentence answers the question", "Never open with praise",
                 "Never close with an offer", "Never use em dashes", "not just X but Y",
                 "training data", "Headings only when the answer runs past about 250 words",
                 "sentence case", "Never start bullets with a bold label", "study tip",
                 "Cite material inline by its title and number", prompts.NOT_IN_MATERIALS,
                 prompts.OUTSIDE_SYLLABUS, "I'm not certain", "teach before solving",
                 "a table for comparisons", "numbered steps for procedures", "fenced code blocks"):
        assert rule in prompt, rule
    assert "—" not in prompt
    assert "## Tip" not in prompts.MODE_INSTRUCTIONS["flashcards"]


@pytest.mark.parametrize("raw, expected", [
    ("Great question! Ohm's law says V = IR.", "Ohm's law says V = IR."),
    ("Certainly! Resistance opposes current.", "Resistance opposes current."),
    ("Sure, here is a summary of feedback:\nFeedback opposes the input.", "Feedback opposes the input."),
    ("V = IR.\n\nLet me know if you want more examples!", "V = IR."),
    ("V = IR. I hope this helps!", "V = IR."),
    ("V = IR.\n\nWould you like a quiz on this?", "V = IR."),
    ("Surely the current falls. Feel free to ask more.", "Surely the current falls."),
    ("Current falls.\n\n```python\nprint('let me know')\n```", "Current falls.\n\n```python\nprint('let me know')\n```"),
])
def test_output_filter_strips_praise_openers_and_trailing_offers(raw, expected):
    assert strip_filler(raw) == expected


def test_answers_are_filtered_and_labelled_with_mode_and_sources(student, seeded, gemini):
    gemini("Great question! Negative feedback compares output with the reference [1].\n\n"
           "Let me know if you need more.\n---FOLLOWUPS---\n- Quiz me")
    data = student.post("/ai/ask", json={
        "message": "Explain closed-loop feedback and the transfer function stability",
        "module_id": seeded["module_id"]}).get_json()
    assert data["ok"], data
    html = data["answer_html"]
    assert "Great question" not in html and "Let me know" not in html
    count = len(data["sources"])
    assert count and f"Explanation · {count} lecturer file" in html
    assert 'class="ai-cite"' in html and 'href="/' in html


def test_uncovered_questions_start_with_the_plain_statement(student, gemini, monkeypatch):
    from biblion.ai import curriculum_context
    monkeypatch.setattr(curriculum_context, "classify", lambda *args: "general_academic")
    gemini("Photosynthesis turns light into chemical energy.")
    data = student.post("/ai/ask", json={"message": "Explain how photosynthesis works in plants"}).get_json()
    assert data["ok"]
    assert "<p>This isn&#x27;t in your course materials.</p>" in data["answer_html"] or \
        "<p>This isn't in your course materials.</p>" in data["answer_html"]
    assert "Explanation · general knowledge" in data["answer_html"]
    gemini(prompts.NOT_IN_MATERIALS + " Photosynthesis turns light into energy.")
    again = student.post("/ai/ask", json={"message": "Explain how photosynthesis works in plants"}).get_json()
    assert again["answer_html"].count("course materials") == 1


def test_tutor_line_gives_hints_first_and_the_full_solution_on_request():
    hint = prompts.tutor_line("solve", "Find the current through a 4 ohm resistor at 12 V")
    assert "hint" in hint and "do not give the full solution" in hint
    assert "full solution allowed" in prompts.tutor_line("solve", "Show me the full solution please")
    assert "full solution allowed" in prompts.tutor_line("solve", "I got 3 A, is this right?")
    history = [{"role": "user", "content": "Find the current through a 4 ohm resistor at 12 V"},
               {"role": "assistant", "content": "Hint: use Ohm's law."}]
    assert "full solution allowed" in prompts.tutor_line(
        "solve", "Find the current through a 4 ohm resistor at 12 V", history)


def test_low_confidence_retrieval_asks_for_one_hedge():
    assert "low" in prompts.confidence_line({"chunks": [object()], "has_good_match": False})
    assert prompts.confidence_line({"chunks": [object()], "has_good_match": True}) == ""


# --- Privacy (plan 6.2) ---------------------------------------------------------------

def test_redact_removes_names_registration_numbers_and_emails():
    user = SimpleNamespace(full_name="Asha Juma Mwakyusa", email="asha@dit.ac.tz", registration_number="2403123456")
    text = ("I am Asha Mwakyusa, reg 2403 123 456, email asha@dit.ac.tz or a.b@gmail.com, phone +255 712 345 678. "
            "For 2024/2025, V = 12.5 V and R = 1000 ohms.")
    clean = privacy.redact(text, user)
    for secret in ("Asha", "Mwakyusa", "2403", "asha@dit", "gmail", "712 345"):
        assert secret not in clean
    assert "2024/2025" in clean and "12.5 V" in clean and "1000 ohms" in clean


def test_personal_details_never_reach_gemini(app, student, gemini):
    with app.app_context():
        user = User.query.filter_by(email=STUDENT[0]).one()
        name, reg = user.full_name, user.registration_number
    models = gemini("Answer one.")
    first = student.post("/ai/ask", json={
        "message": f"My name is {name}, registration {reg}, email {STUDENT[0]}. Explain Ohm's law."}).get_json()
    assert first["ok"]
    student.post("/ai/ask", json={"message": "And Kirchhoff's law? Mail me at someone@example.com",
                                  "conversation_id": first["conversation_id"]})
    sent = " ".join(_sent_text(call) for call in models.calls)
    assert STUDENT[0] not in sent and "someone@example.com" not in sent
    assert reg not in sent
    for part in name.split():
        if len(part) >= 3:
            assert not re.search(rf"\b{re.escape(part)}\b", sent), part
    assert "[name]" in sent and "[email]" in sent
    with app.app_context():  # the student's own history keeps what they typed
        stored = AIMessage.query.filter_by(conversation_id=first["conversation_id"], role="user").first()
        assert STUDENT[0] in stored.content


# --- Streaming ---------------------------------------------------------------------------

def test_stream_sends_deltas_then_a_saved_answer(app, student, gemini):
    models = gemini(chunks=["Great question!\n", "Ohm's law: V = I", " × R [1].\n\n", "Current rises with voltage.",
                            "\n---FOLL", "OWUPS---\n- Quiz me\n- Show an example\n- Why?"])
    response = student.post("/ai/stream", json={"message": "Explain Ohm's law"})
    assert response.status_code == 200 and response.mimetype == "application/x-ndjson"
    events = _events(response)
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert deltas.startswith("Ohm's law") or deltas.startswith(prompts.NOT_IN_MATERIALS)
    assert "FOLL" not in deltas and "Great question" not in deltas
    done = events[-1]
    assert done["type"] == "done" and done["followups"] == ["Quiz me", "Show an example", "Why?"]
    assert "ai-answer-document" in done["answer_html"] and done["conversation_id"]
    assert all(e["type"] == "delta" for e in events[:-1])
    with app.app_context():
        saved = db.session.get(AIMessage, done["message_id"])
        assert saved.role == "assistant" and "Current rises" in saved.content
    assert "generate_content_stream" and models.calls


def test_stream_regenerates_the_last_answer(app, student, gemini):
    gemini("First answer.")
    first = student.post("/ai/ask", json={"message": "Explain resistance"}).get_json()
    gemini(chunks=["Second ", "answer, rewritten."])
    events = _events(student.post("/ai/stream", json={"regenerate": True,
                                                      "conversation_id": first["conversation_id"]}))
    assert events[-1]["type"] == "done" and events[-1]["message_id"] == first["message_id"]
    with app.app_context():
        assert "rewritten" in db.session.get(AIMessage, first["message_id"]).content


def test_stream_provider_failure_ends_with_an_error_line(student, gemini):
    gemini(error=RuntimeError("401 UNAUTHENTICATED: API key not valid"))
    events = _events(student.post("/ai/stream", json={"message": "Explain resistance"}))
    assert events == [{"type": "error", "error": ai_engine._provider_error_message(
        RuntimeError("401 UNAUTHENTICATED"))}]


def test_stream_validation_errors_are_plain_json(student, gemini):
    gemini()
    response = student.post("/ai/stream", json={"message": ""})
    assert response.status_code == 400 and response.get_json()["ok"] is False
    assert student.post("/ai/stream", json={"regenerate": True, "conversation_id": 999999}).status_code == 404


def test_stream_needs_ai_and_a_signed_in_student(client, student, monkeypatch):
    monkeypatch.setattr(ai_engine, "is_available", lambda: False)
    response = student.post("/ai/stream", json={"message": "hi"})
    assert response.status_code == 503 and response.is_json


# --- Voice and camera attachments -----------------------------------------------------------

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
OGG = b"OggS" + b"\x00" * 64
WAV = b"RIFF\x00\x00\x00\x00WAVEfmt " + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 64


def _payload(data, mime, name="voice.webm"):
    return {"data": base64.b64encode(data).decode(), "mime": mime, "name": name}


@pytest.mark.parametrize("data, mime, stored", [
    (WEBM, "audio/webm;codecs=opus", "audio/webm"), (OGG, "audio/ogg", "audio/ogg"),
    (WAV, "audio/wav", "audio/wav"), (MP4, "audio/mp4", "audio/mp4"), (MP4, "audio/x-m4a", "audio/mp4"),
])
def test_supported_recordings_are_accepted(data, mime, stored):
    raw, kind, _ = ai_engine.read_attachment(_payload(data, mime))
    assert raw == data and kind == stored and ai_engine.is_audio_attachment((raw, kind, "x"))


@pytest.mark.parametrize("payload, message", [
    (_payload(OGG, "audio/webm"), "do not match"),
    (_payload(WEBM, "audio/flac"), "recording format"),
    (_payload(b"", "audio/webm"), "recording is empty"),
    ({"data": "A" * (ai_engine.MAX_ATTACHMENT_BYTES * 4 // 3 + 64), "mime": "audio/webm"}, "8 MB"),
    (_payload(WEBM + b"\x00" * ai_engine.MAX_ATTACHMENT_BYTES, "audio/webm"), "8 MB"),
    (_payload(WEBM, "video/mp4"), "voice recording"),
])
def test_bad_recordings_are_rejected(payload, message):
    with pytest.raises(ValueError, match=message):
        ai_engine.read_attachment(payload)


def test_voice_question_is_sent_inline_and_only_the_transcript_is_kept(app, student, gemini):
    models = gemini('HEARD: "Sheria ya Ohm ni nini?"\nSheria ya Ohm inasema V = I × R.')
    data = student.post("/ai/ask", json={"message": "", "attachment": _payload(WEBM, "audio/webm")}).get_json()
    assert data["ok"], data
    assert data["transcript"] == "Sheria ya Ohm ni nini?"
    assert "HEARD" not in data["answer_html"] and "Sheria ya Ohm inasema" in data["answer_html"]
    parts = models.calls[0]["contents"][-1]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "audio/webm" and parts[1]["inline_data"]["data"] == WEBM
    assert "VOICE QUESTION" in parts[0]["text"]
    assert data["user_text"] == "Voice question: Sheria ya Ohm ni nini?"
    with app.app_context():
        stored = AIMessage.query.filter_by(conversation_id=data["conversation_id"], role="user").one()
        assert stored.content == "Voice question: Sheria ya Ohm ni nini?"
        assert base64.b64encode(WEBM).decode()[:12] not in stored.content


def test_voice_stream_holds_back_the_transcript_line(student, gemini):
    gemini(chunks=["HEARD: What is ", "resistance?\n", "Resistance opposes current."])
    events = _events(student.post("/ai/stream", json={"attachment": _payload(MP4, "audio/mp4")}))
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "HEARD" not in deltas and "Resistance opposes current." in deltas
    assert events[-1]["transcript"] == "What is resistance?"


def test_safari_recordings_use_the_documented_gemini_type(student, gemini):
    models = gemini("HEARD: hi\nHello.")
    student.post("/ai/ask", json={"attachment": _payload(MP4, "audio/mp4")})
    assert models.calls[0]["contents"][-1]["parts"][1]["inline_data"]["mime_type"] == "audio/m4a"


def test_camera_photo_uses_the_image_path(student, gemini):
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    models = gemini("The circuit has two resistors in series.")
    data = student.post("/ai/ask", json={"message": "Check my working",
                                         "attachment": _payload(jpeg, "image/jpeg", "photo.jpg")}).get_json()
    assert data["ok"] and models.calls[0]["contents"][-1]["parts"][1]["inline_data"]["mime_type"] == "image/jpeg"
    assert "full solution allowed" in models.calls[0]["contents"][-1]["parts"][0]["text"]


def test_permissions_policy_allows_own_camera_and_microphone(client):
    policy = client.get("/login").headers.get("Permissions-Policy", "")
    assert "camera=(self)" in policy and "microphone=(self)" in policy and "geolocation=()" in policy
