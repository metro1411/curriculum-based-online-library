"""
routes/ai.py
------------
The Biblion AI space: the chat page, the JSON ask/regenerate endpoints and
conversation management. Students get learning modes grounded in their own
curriculum; lecturers get teaching modes grounded only in the modules they
are approved to teach. Retrieval, prompting and the provider call live in
biblion.ai; this module wires them to the signed-in user and the database.

Every JSON endpoint answers with JSON, including on provider or database
failures, so the chat never shows a server error page.
"""

import json
import logging

from flask import (
    Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, stream_with_context, url_for,
)
from flask_login import current_user, login_required

from biblion.ai import curriculum_context
from biblion.ai import engine as ai_engine
from biblion.curriculum import student_context as academic_context
from biblion.extensions import db
from biblion.learning.activity import is_academic_question
from biblion.learning.insights import record_learning_event
from biblion.models import (
    AIAnswerFeedback, AIConversation, AIMessage, LecturerAssignment, Module, Resource, Semester,
    StudentPreference, Topic, utcnow,
)
from biblion.permissions import lecturer_teaches_module

ai_bp = Blueprint("ai", __name__, url_prefix="/ai")
logger = logging.getLogger("biblion.routes.ai")

MAX_QUESTION_CHARS = 4000


@ai_bp.before_request
@login_required
def require_student_role():
    """Students and lecturers use the AI space; other roles do not."""
    if not (current_user.is_student or current_user.is_lecturer):
        abort(403)


def _audience():
    return "lecturer" if current_user.is_lecturer else "student"


def _error(message, status):
    return jsonify(ok=False, error=message), status


# ---------------------------------------------------------------------------
# Scope: which modules and resources the signed-in user may ground answers in
# ---------------------------------------------------------------------------

def _taught_modules():
    assignments = (LecturerAssignment.query.filter_by(lecturer_id=current_user.id, status="approved")
                   .order_by(LecturerAssignment.id).all())
    return [a.module for a in assignments if a.module is not None and a.module.is_active]


def _student_modules():
    registered = academic_context.registered_modules(current_user)
    if registered:
        return sorted(registered, key=lambda m: (m.module_type != "core", m.display_order))
    if current_user.programme_id:
        modules = (Module.query.join(Semester).filter(
            Semester.nta_level.has(programme_id=current_user.programme_id),
            Module.is_active.is_(True),
            Module.publication_status == "published",
        ).order_by(Module.display_order).all())
        return [
            module for module in modules
            if (not current_user.semester_id or module.semester_id == current_user.semester_id)
            and (
                not current_user.academic_year_id
                or not module.academic_year_id
                or module.academic_year_id == current_user.academic_year_id
            )
        ]
    active_semester = Semester.query.filter_by(is_active=True).first()
    return sorted(active_semester.modules, key=lambda m: m.display_order) if active_semester else []


def _active_modules():
    return _taught_modules() if current_user.is_lecturer else _student_modules()


def _student_can_use_module(module):
    """A student's AI context stays inside their own programme and semester."""
    if not module:
        return False
    if academic_context.is_registered(current_user, module):
        return True
    if current_user.programme_id:
        return (
            module.is_published
            and module.semester.nta_level.programme_id == current_user.programme_id
            and (not current_user.semester_id or module.semester_id == current_user.semester_id)
            and (
                not current_user.academic_year_id
                or not module.academic_year_id
                or module.academic_year_id == current_user.academic_year_id
            )
        )
    return bool(current_user.semester_id and module.semester_id == current_user.semester_id)


def _can_use_module(module):
    if module is None:
        return False
    if current_user.is_lecturer:
        return bool(module.is_active) and lecturer_teaches_module(current_user, module.id)
    return _student_can_use_module(module)


def _can_use_resource(resource):
    if resource is None:
        return False
    if current_user.is_lecturer:
        return _can_use_module(resource.module)
    return resource.is_verified and _student_can_use_module(resource.module)


def _modes():
    return ai_engine.modes_for(_audience())


def _resource_mode():
    return "summarize_resource" if current_user.is_lecturer else "ask_resource"


def _to_int(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _own_conversation(conversation_id):
    if not conversation_id:
        return None
    return AIConversation.query.filter_by(id=conversation_id, student_id=current_user.id).first()


# ---------------------------------------------------------------------------
# Payloads
# ---------------------------------------------------------------------------

def _resource_url(resource_id):
    if current_user.is_lecturer:
        return url_for("lecturer.manage_resources")
    return url_for("student.resource_view", resource_id=resource_id)


def _sources_payload(sources):
    return [
        {"id": r.id, "title": r.title, "type": r.type_label, "verified": r.is_verified, "url": _resource_url(r.id)}
        for r in sources
    ]


def _web_sources_payload(sources):
    return [{"title": s["title"], "url": s["url"]} for s in (sources or []) if s.get("title") and s.get("url")]


def _answer_payload(result, message_id):
    return {
        "ok": True,
        "answer_html": result["answer_html"],
        "message_id": message_id,
        "mode": result.get("mode"),
        "sources": _sources_payload(result["sources"]),
        "web_sources": _web_sources_payload(result.get("web_sources")),
        "general_guidance": result["general_guidance"],
        "web_grounded": result.get("web_grounded", False),
        "followups": result.get("followups", []),
        "context_label": result.get("context_label"),
        "context_label_text": result.get("context_label_text"),
        "curriculum_context": result.get("curriculum_context"),
        "curriculum_sources": result.get("curriculum_sources", []),
        "prospectus_sources": result.get("prospectus_sources", []),
        "transcript": result.get("transcript") or "",
    }


def _stored_sources_json(result):
    return ai_engine.sources_to_json(result["sources"], result.get("web_sources"),
                                     result.get("prospectus_sources"), result.get("curriculum_sources"))


def _make_title(question):
    question = " ".join(question.split())
    if len(question) <= 60:
        return question
    return question[:60].rsplit(" ", 1)[0] + "…"


def _example_prompts(audience, modules, selected_module):
    """Starter prompts built from the user's real modules and topics (never invented)."""
    module = selected_module or (modules[0] if modules else None)
    topics = []
    if module is not None:
        topics = (Topic.query.filter_by(module_id=module.id, is_published=True)
                  .order_by(Topic.display_order, Topic.id).limit(2).all())
    subject = topics[0].title if topics else (module.name if module else None)
    if audience == "lecturer":
        if module is None:
            return [
                {"mode": "lesson_plan", "title": "Plan a lesson", "text": "Plan a 2-hour practical lesson on Ohm's law."},
                {"mode": "objectives", "title": "Learning objectives", "text": "Write learning objectives for an introductory lab session."},
                {"mode": "assessment", "title": "Assessment", "text": "Set a 20-mark test with a marking scheme on basic circuit theory."},
            ]
        return [
            {"mode": "lesson_plan", "title": "Plan a lesson", "text": f"Plan a 2-hour lesson on {subject}."},
            {"mode": "objectives", "title": "Learning objectives", "text": f"Write learning objectives for {subject}."},
            {"mode": "assessment", "title": "Assessment", "text": f"Set a 20-mark test on {module.name} with a marking scheme."},
            {"mode": "explain_students", "title": "Explain for students", "text": f"Explain {subject} for my students."},
        ]
    # Students: three short actions. With a module they send at once; without
    # one they start the sentence in the composer for the student to finish.
    explain = ({"mode": "explain", "title": "Explain a topic", "text": f"Explain {subject} step by step."}
               if module is not None else {"mode": "explain", "title": "Explain a topic", "prefill": "Explain "})
    quiz = ({"mode": "quiz", "title": "Quiz me", "text": f"Quiz me on {module.name}."}
            if module is not None else {"mode": "quiz", "title": "Quiz me", "prefill": "Quiz me on "})
    return [explain, {"mode": "solve", "title": "Check my working", "prefill": "Check my working: "}, quiz]


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

@ai_bp.route("")
def assistant():
    audience = _audience()
    modes = _modes()
    modules = _active_modules()
    conversations = (AIConversation.query.filter_by(student_id=current_user.id)
                     .order_by(AIConversation.updated_at.desc()).limit(200).all())

    active_conversation = _own_conversation(request.args.get("conversation_id", type=int))
    selected_module = selected_resource = None
    selected_mode = request.args.get("mode") or ai_engine.default_mode_for(audience)

    if active_conversation:
        if active_conversation.module is not None and _can_use_module(active_conversation.module):
            selected_module = active_conversation.module
        selected_mode = active_conversation.mode
    else:
        module_id = request.args.get("module_id", type=int)
        resource_id = request.args.get("resource_id", type=int)
        if resource_id:
            resource = db.session.get(Resource, resource_id)
            if _can_use_resource(resource):
                selected_resource = resource
                selected_module = resource.module
                selected_mode = _resource_mode()
        elif module_id:
            module = db.session.get(Module, module_id)
            selected_module = module if _can_use_module(module) else None

    if selected_mode not in modes:
        selected_mode = ai_engine.default_mode_for(audience)

    chat_messages = []
    if active_conversation:
        for m in active_conversation.messages:
            archive_sources, web_sources = ai_engine.split_sources(m.sources_json)
            for source in archive_sources:
                source["url"] = _resource_url(source["id"])
            chat_messages.append({
                "id": m.id,
                "role": m.role,
                "content_html": m.content_html or ai_engine.render_markdown(m.content),
                "content": m.content,
                "sources": archive_sources,
                "web_sources": web_sources,
                "prospectus_sources": ai_engine.prospectus_sources_from_json(m.sources_json),
                "curriculum_sources": ai_engine.curriculum_sources_from_json(m.sources_json),
                "general_guidance": m.general_guidance,
                "context_label": m.context_label,
                "context_label_text": curriculum_context.CONTEXT_LABELS.get(m.context_label or ""),
            })

    response_style = "guided"
    if audience == "student":
        preference = StudentPreference.query.filter_by(student_id=current_user.id).first()
        if preference is None:
            preference = StudentPreference(student_id=current_user.id)
            db.session.add(preference)
            try:
                db.session.commit()
            except Exception:  # noqa: BLE001 - preferences are optional
                db.session.rollback()
        response_style = preference.response_style or "guided"
        curriculum = curriculum_context.build_context(student=current_user, module=selected_module)
    else:
        curriculum = curriculum_context.build_lecturer_context(current_user, selected_module)

    return render_template(
        "student/ai_assistant.html",
        audience=audience,
        ai_available=ai_engine.is_available(),
        modules=modules,
        modes=modes,
        conversations=conversations,
        active_conversation=active_conversation,
        selected_module=selected_module,
        selected_resource=selected_resource,
        selected_mode=selected_mode,
        resource_mode=_resource_mode(),
        chat_messages=chat_messages,
        response_style=response_style,
        curriculum=curriculum,
        example_prompts=_example_prompts(audience, modules, selected_module),
    )


# ---------------------------------------------------------------------------
# Ask / regenerate
# ---------------------------------------------------------------------------

def _validated_mode(raw):
    """(mode, error_response). Each role may only use its own modes."""
    audience = _audience()
    mode = raw or ai_engine.default_mode_for(audience)
    if mode in _modes():
        return mode, None
    if mode in ai_engine.ALL_MODE_LABELS:
        who = "lecturers" if audience == "student" else "students"
        return None, _error(f"That mode is only available to {who}.", 403)
    return ai_engine.default_mode_for(audience), None


def _response_style(raw):
    return raw if raw in ai_engine.RESPONSE_STYLES else "guided"


class _Problem(Exception):
    """A request that cannot be answered; carries the JSON error response."""

    def __init__(self, message, status):
        super().__init__(message)
        self.response = _error(message, status)


def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _resource_url_for_user(resource_id):
    try:
        return _resource_url(resource_id)
    except Exception:  # noqa: BLE001
        return None


def _parse_ask(data):
    """Validate an ask request. Returns the engine arguments plus what saving needs."""
    question = data.get("message") if isinstance(data.get("message"), str) else ""
    question = question.strip()
    mode, problem = _validated_mode(data.get("mode"))
    if problem:
        raise _Problem(problem[0].get_json()["error"], problem[1])
    response_style = _response_style(data.get("response_style"))

    attachment = None
    if data.get("attachment"):
        try:
            attachment = ai_engine.read_attachment(data["attachment"])
        except ValueError as error:
            raise _Problem(str(error), 400) from None
        if not question:
            question = ("Answer the question in this voice recording." if ai_engine.is_audio_attachment(attachment)
                        else "Explain this attachment.")
    if not question:
        raise _Problem("Please type a question or request first.", 400)
    if len(question) > MAX_QUESTION_CHARS:
        raise _Problem("That message is too long. Please shorten it.", 400)

    module_id, resource_id = _to_int(data.get("module_id")), _to_int(data.get("resource_id"))
    module = db.session.get(Module, module_id) if module_id else None
    resource = db.session.get(Resource, resource_id) if resource_id else None
    if module_id and module is None:
        raise _Problem("That module was not found.", 404)
    if resource_id and (resource is None or not _can_use_resource(resource)):
        raise _Problem("That resource is not available to you.", 404)
    if resource and module is None:
        module = resource.module
    if resource and module and resource.module_id != module.id:
        raise _Problem("The selected resource does not belong to this module.", 400)
    if module and not _can_use_module(module):
        if current_user.is_lecturer:
            raise _Problem("Choose one of the modules you are approved to teach.", 403)
        raise _Problem("Choose a module from your current academic semester.", 403)

    conversation = _own_conversation(_to_int(data.get("conversation_id")))
    history = [{"role": m.role, "content": m.content} for m in conversation.messages] if conversation else []

    if current_user.is_student:
        preference = StudentPreference.query.filter_by(student_id=current_user.id).first()
        if preference is None:
            preference = StudentPreference(student_id=current_user.id)
            db.session.add(preference)
        preference.response_style = response_style

    typed = question if not (attachment and question in (
        "Answer the question in this voice recording.", "Explain this attachment.")) else ""
    return {
        "engine": dict(mode=mode, question=question, module=module, resource=resource, history=history,
                       student=current_user, response_style=response_style, attachment=attachment,
                       resource_url=_resource_url_for_user),
        "conversation": conversation, "module": module, "mode": mode, "question": question,
        "typed": typed, "attachment": attachment,
    }


def _stored_question(parsed, result):
    attachment = parsed["attachment"]
    if attachment is None:
        return parsed["question"]
    if ai_engine.is_audio_attachment(attachment):
        heard = (result.get("transcript") or "").strip()
        spoken = f"Voice question: {heard}" if heard else "Voice question"
        return f"{parsed['typed']}\n\n{spoken}".strip() if parsed["typed"] else spoken
    return f"{parsed['question']}\n\n[Attached: {attachment[2]}]"


def _save_new_answer(parsed, result):
    """Store the question and answer. Returns the JSON payload; raises _Problem."""
    conversation, module, mode = parsed["conversation"], parsed["module"], parsed["mode"]
    stored_question = _stored_question(parsed, result)
    try:
        if conversation is None:
            conversation = AIConversation(student_id=current_user.id, module_id=module.id if module else None,
                                          title=_make_title(stored_question), mode=mode)
            db.session.add(conversation)
            db.session.flush()
        else:
            conversation.mode = mode
            conversation.updated_at = utcnow()
            if module is not None:
                conversation.module_id = module.id

        db.session.add(AIMessage(conversation_id=conversation.id, role="user", content=stored_question))
        assistant_message = AIMessage(
            conversation_id=conversation.id, role="assistant",
            content=result["answer_text"], content_html=result["answer_html"],
            sources_json=_stored_sources_json(result),
            general_guidance=result["general_guidance"],
            context_label=result.get("context_label"),
        )
        db.session.add(assistant_message)
        if current_user.is_student:
            spoken = (result.get("transcript") or "").strip()
            _record_question(parsed["typed"] or spoken or parsed["question"], module)
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Could not save the AI conversation")
        raise _Problem("The answer could not be saved. Please try again.", 503) from None

    payload = _answer_payload(result, assistant_message.id)
    payload.update(conversation_id=conversation.id, conversation_title=conversation.title,
                   user_text=stored_question)
    return payload


def _parse_regenerate(data):
    response_style = _response_style(data.get("response_style"))
    conversation = _own_conversation(_to_int(data.get("conversation_id")))
    if conversation is None:
        raise _Problem("That conversation was not found.", 404)
    messages = list(conversation.messages)
    if len(messages) < 2 or messages[-1].role != "assistant":
        raise _Problem("There is no answer to regenerate.", 400)
    user_index = next((i for i in range(len(messages) - 2, -1, -1) if messages[i].role == "user"), None)
    if user_index is None:
        raise _Problem("The original question could not be found.", 400)
    module = conversation.module
    if module and not _can_use_module(module):
        raise _Problem("This conversation is outside your current modules.", 403)
    mode = conversation.mode if conversation.mode in _modes() else ai_engine.default_mode_for(_audience())
    question = messages[user_index].content
    history = [{"role": m.role, "content": m.content} for m in messages[:user_index]]
    return {
        "engine": dict(mode=mode, question=question, module=module, history=history, student=current_user,
                       response_style=response_style, resource_url=_resource_url_for_user),
        "conversation": conversation, "assistant_message": messages[-1],
    }


def _save_regenerated(parsed, result):
    conversation, assistant_message = parsed["conversation"], parsed["assistant_message"]
    try:
        AIAnswerFeedback.query.filter_by(message_id=assistant_message.id).delete()
        assistant_message.content = result["answer_text"]
        assistant_message.content_html = result["answer_html"]
        assistant_message.sources_json = _stored_sources_json(result)
        assistant_message.general_guidance = result["general_guidance"]
        assistant_message.context_label = result.get("context_label")
        conversation.updated_at = utcnow()
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Could not save the regenerated answer")
        raise _Problem("The answer could not be saved. Please try again.", 503) from None
    return _answer_payload(result, assistant_message.id)


def _blocking(parse, save, label):
    if not ai_engine.is_available():
        return _error(ai_engine.UNAVAILABLE_MESSAGE, 503)
    try:
        parsed = parse(_json_body())
    except _Problem as problem:
        db.session.rollback()
        return problem.response
    try:
        result = ai_engine.ask(**parsed["engine"])
    except Exception:  # noqa: BLE001 - ai_engine.ask should never raise; belt and braces
        logger.exception("AI %s failed", label)
        result = {"ok": False, "error": ai_engine.GENERIC_ERROR_MESSAGE}
    if not result.get("ok"):
        db.session.rollback()
        return _error(result.get("error") or ai_engine.GENERIC_ERROR_MESSAGE, 503)
    try:
        return jsonify(save(parsed, result))
    except _Problem as problem:
        return problem.response


@ai_bp.route("/ask", methods=["POST"])
def ask():
    return _blocking(_parse_ask, _save_new_answer, "ask")


@ai_bp.route("/regenerate", methods=["POST"])
def regenerate():
    """Replace the most recent answer without duplicating the user's prompt."""
    return _blocking(_parse_regenerate, _save_regenerated, "regenerate")


def _ndjson(event):
    return json.dumps(event, ensure_ascii=False) + "\n"


@ai_bp.route("/stream", methods=["POST"])
def stream():
    """Ask (or regenerate with ``"regenerate": true``) and stream the answer.

    Validation errors come back as ordinary JSON with a 4xx/503 status. Once
    streaming starts the body is newline-delimited JSON: ``{"type": "delta",
    "text": ...}`` lines, then one ``{"type": "done", ...answer payload}`` or
    ``{"type": "error", "error": ...}`` line. Nothing is saved for an answer
    that fails or is stopped.
    """
    if not ai_engine.is_available():
        return _error(ai_engine.UNAVAILABLE_MESSAGE, 503)
    data = _json_body()
    regenerating = data.get("regenerate") is True
    parse, save = (_parse_regenerate, _save_regenerated) if regenerating else (_parse_ask, _save_new_answer)
    try:
        parse(data)
    except _Problem as problem:
        db.session.rollback()
        return problem.response
    db.session.commit()

    def events():
        try:
            # stream_with_context runs this in a fresh app context (and database
            # session), so the request is parsed again here: objects loaded above
            # are detached by now, including the signed-in user.
            user = current_user._get_current_object()
            if user not in db.session:
                db.session.add(user)
            parsed = parse(data)
            for event in ai_engine.ask_stream(**parsed["engine"]):
                if event["type"] == "delta":
                    yield _ndjson(event)
                elif event["type"] == "error":
                    db.session.rollback()
                    yield _ndjson({"type": "error", "error": event["error"]})
                    return
                else:
                    try:
                        payload = save(parsed, event["result"])
                    except _Problem as problem:
                        yield _ndjson({"type": "error", "error": str(problem)})
                        return
                    yield _ndjson({"type": "done", **payload})
                    return
            yield _ndjson({"type": "error", "error": ai_engine.GENERIC_ERROR_MESSAGE})
        except Exception:  # noqa: BLE001 - a broken stream still ends with a JSON line
            db.session.rollback()
            logger.exception("AI stream failed")
            yield _ndjson({"type": "error", "error": ai_engine.GENERIC_ERROR_MESSAGE})

    return Response(stream_with_context(events()), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"})


def _record_question(question, module):
    event_module = module or next(iter(_student_modules()), None)
    if event_module and is_academic_question(question, has_module_context=bool(module)):
        record_learning_event(
            current_user.id, event_module.id, "academic_ai_question", duration_minutes=0,
            detail=f"Private academic question · {module.name}" if module else "Private general academic question",
            qualifies_for_streak=True,
        )



# ---------------------------------------------------------------------------
# Conversations and feedback
# ---------------------------------------------------------------------------

@ai_bp.route("/conversations/<int:conversation_id>/rename", methods=["POST"])
def rename_conversation(conversation_id):
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    title = " ".join(str(data.get("title") or "").split())
    if not 3 <= len(title) <= 100:
        return _error("Use a title between 3 and 100 characters.", 400)
    conversation = AIConversation.query.filter_by(id=conversation_id, student_id=current_user.id).first_or_404()
    conversation.title = title
    db.session.commit()
    return jsonify(ok=True, title=conversation.title)


@ai_bp.route("/feedback", methods=["POST"])
def feedback():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    message_id = _to_int(data.get("message_id"))
    rating = _to_int(data.get("rating")) if data.get("rating") is not None else None
    has_issue_flag = "is_unclear" in data
    unclear = data.get("is_unclear") is True
    note = str(data.get("note") or "").strip()[:1000]
    message = db.session.get(AIMessage, message_id) if message_id else None
    if message is None:
        abort(404)
    if message.conversation.student_id != current_user.id or message.role != "assistant":
        abort(403)
    if rating not in (None, 1, 2, 3, 4, 5):
        return _error("Rating must be between 1 and 5.", 400)
    if rating is None and not has_issue_flag:
        return _error("Choose a rating or describe an answer issue.", 400)
    answer_feedback = (AIAnswerFeedback.query.filter_by(message_id=message.id, student_id=current_user.id)
                       .order_by(AIAnswerFeedback.id.desc()).first())
    if answer_feedback is None:
        answer_feedback = AIAnswerFeedback(message_id=message.id, student_id=current_user.id)
        db.session.add(answer_feedback)
    if rating is not None:
        answer_feedback.rating = rating
    if has_issue_flag:
        answer_feedback.is_unclear = unclear
        answer_feedback.note = note or None
    db.session.commit()
    return jsonify(ok=True, message="Report sent. Thank you." if unclear else "Thanks for the feedback.")


@ai_bp.route("/conversations/<int:conversation_id>/delete", methods=["POST"])
def delete_conversation(conversation_id):
    conversation = AIConversation.query.filter_by(id=conversation_id, student_id=current_user.id).first_or_404()
    message_ids = [m.id for m in conversation.messages]
    if message_ids:
        AIAnswerFeedback.query.filter(AIAnswerFeedback.message_id.in_(message_ids)).delete(synchronize_session=False)
    db.session.delete(conversation)
    db.session.commit()
    if request.is_json or request.accept_mimetypes.best == "application/json":
        return jsonify(ok=True)
    flash("Conversation deleted.", "info")
    return redirect(url_for("ai.assistant"))
