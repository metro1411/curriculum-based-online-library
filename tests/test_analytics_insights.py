"""Student coverage, lecturer per-file stats and question topics, with empty states."""

import re

import pytest

from biblion.extensions import db
from biblion.learning.insights import lecturer_file_stats, lecturer_insights, student_insights
from biblion.models import (
    AcademicQuestion, AIConversation, AIMessage, Download, LearningEvent, LecturerAssignment, Module, Resource,
    ResourceView, Topic, User,
)
from conftest import LECTURER, STUDENT

GIMMICKS = ("streak", "momentum", "unlock", "readiness", "mastery", "achievement", "badge")


def _ids(app):
    with app.app_context():
        return (User.query.filter_by(email=STUDENT[0]).one().id,
                User.query.filter_by(email=LECTURER[0]).one().id)


def _main(html):
    """The page content, without the shared shell (sidebar, palette)."""
    match = re.search(r"<main\b.*?</main>", html, re.S)
    return match.group(0) if match else html


@pytest.fixture
def studied_module(app, hod_module_id):
    """A fresh module with three topics; the student opened one file in topic 1."""
    student_id, lecturer_id = _ids(app)
    with app.app_context():
        topics = [Topic(module_id=hod_module_id, title=f"Analytics topic {n}", display_order=n, is_published=True)
                  for n in (1, 2, 3)]
        db.session.add_all(topics)
        db.session.flush()
        resource = Resource(module_id=hod_module_id, topic_id=topics[0].id, title="Analytics notes week 1",
                            resource_type="notes", uploaded_by_id=lecturer_id, verification_status="verified")
        db.session.add(resource)
        db.session.flush()
        db.session.add(ResourceView(student_id=student_id, resource_id=resource.id))
        db.session.commit()
        return {"module_id": hod_module_id, "topic_ids": [t.id for t in topics], "resource_id": resource.id}


def test_student_sees_plain_topic_coverage(student, studied_module):
    html = student.get(f"/learning-insights?module_id={studied_module['module_id']}").get_data(as_text=True)
    assert "opened 1 of 3 topics in this module." in html
    assert "Analytics topic 2" in html and "Not opened" in html
    main = _main(html).lower()
    for word in GIMMICKS:
        assert word not in main, word


def test_student_insights_counts_only_recorded_data(app, studied_module):
    student_id, _ = _ids(app)
    with app.app_context():
        module = db.session.get(Module, studied_module["module_id"])
        data = student_insights(student_id, module)
    assert data["topics_total"] == 3 and data["topics_opened"] == 1
    assert data["files_total"] == 1 and data["files_opened"] == 1
    assert data["downloads"] == 0 and data["questions"] == 0 and data["minutes"] == 0
    assert data["activity_total"] == 1 and len(data["activity"]) == 28
    assert data["next_topic"].title == "Analytics topic 2"


def test_student_empty_module_shows_empty_states(student, hod_module_id):
    html = student.get(f"/learning-insights?module_id={hod_module_id}").get_data(as_text=True)
    assert "has not added topics or files to this module yet" in html
    assert "No activity in this module in the last 28 days." in html
    assert "No topics published for this module yet." in html


@pytest.fixture
def shared_module_files(app, approved_lecturer, seeded):
    """Two files in one module: one by the demo lecturer, one by another approved lecturer."""
    student_id, lecturer_id = _ids(app)
    module_id = seeded["teaching_module_id"]
    with app.app_context():
        mine = Resource(module_id=module_id, title="Own analytics file", resource_type="notes",
                        uploaded_by_id=lecturer_id, verification_status="verified")
        theirs = Resource(module_id=module_id, title="Colleague analytics file", resource_type="notes",
                          uploaded_by_id=approved_lecturer.user_id, verification_status="verified")
        db.session.add_all([mine, theirs])
        db.session.flush()
        db.session.add_all([ResourceView(student_id=student_id, resource_id=mine.id) for _ in range(3)])
        db.session.add_all([Download(student_id=student_id, resource_id=mine.id) for _ in range(2)])
        db.session.add(ResourceView(student_id=student_id, resource_id=theirs.id))
        db.session.commit()
        ids = {"module_id": module_id, "mine": mine.id, "theirs": theirs.id}
    yield ids
    with app.app_context():
        for key in ("mine", "theirs"):
            db.session.delete(db.session.get(Resource, ids[key]))
        db.session.commit()


def test_lecturer_file_stats_cover_only_their_own_files(app, shared_module_files):
    _, lecturer_id = _ids(app)
    with app.app_context():
        stats = lecturer_file_stats(lecturer_id, [shared_module_files["module_id"]])
        module = db.session.get(Module, shared_module_files["module_id"])
        data = lecturer_insights(module, lecturer_id=lecturer_id, days=30)
    assert shared_module_files["theirs"] not in stats
    assert stats[shared_module_files["mine"]] == {"views": 3, "viewers": 1, "downloads": 2}
    titles = [row["resource"].title for row in data["files"]]
    assert "Own analytics file" in titles and "Colleague analytics file" not in titles


def test_lecturer_insights_page_lists_own_file_stats(lecturer, shared_module_files):
    html = lecturer.get(f"/lecturer/module/{shared_module_files['module_id']}/insights").get_data(as_text=True)
    files = html.split('id="files-title"', 1)[1].split("</section>", 1)[0]
    assert "Own analytics file" in files and "Colleague analytics file" not in files
    row = files.split("Own analytics file", 1)[1].split("</tr>", 1)[0]
    assert re.findall(r">(\d+)</td>", row) == ["3", "1", "2"]


def test_resource_rows_show_counts_only_on_own_files(lecturer, shared_module_files):
    html = lecturer.get(f"/lecturer/resources?module_id={shared_module_files['module_id']}").get_data(as_text=True)
    own_row = html.split("Own analytics file", 1)[1].split("</li>", 1)[0]
    other_row = html.split("Colleague analytics file", 1)[1].split("</li>", 1)[0]
    assert "3 views · 2 downloads" in own_row
    assert "data-file-stats" not in other_row


def test_lecturer_sees_question_topics_but_never_ai_chats(app, lecturer, seeded):
    student_id, lecturer_id = _ids(app)
    module_id = seeded["teaching_module_id"]
    secret = "PRIVATE-CHAT-TEXT-7731"
    with app.app_context():
        topic = Topic(module_id=module_id, title="Analytics asked topic", is_published=True)
        db.session.add(topic)
        db.session.flush()
        for n in range(2):
            db.session.add(AcademicQuestion(student_id=student_id, module_id=module_id, topic_id=topic.id,
                                            lecturer_id=lecturer_id, subject=f"Subject {n}", body="Body"))
        conversation = AIConversation(student_id=student_id, module_id=module_id, title=secret)
        db.session.add(conversation)
        db.session.flush()
        db.session.add(AIMessage(conversation_id=conversation.id, role="user", content=secret))
        db.session.add(LearningEvent(student_id=student_id, module_id=module_id, event_type="academic_ai_question",
                                     detail="Private academic question"))
        db.session.commit()
        topic_id, conversation_id = topic.id, conversation.id
    try:
        html = lecturer.get(f"/lecturer/module/{module_id}/insights").get_data(as_text=True)
        asked = html.split('id="asked-title"', 1)[1].split("</section>", 1)[0]
        assert "Analytics asked topic" in asked
        assert re.search(r"to the study assistant about this module", asked)
        assert secret not in html
    finally:
        with app.app_context():
            AcademicQuestion.query.filter_by(topic_id=topic_id).delete()
            AIMessage.query.filter_by(conversation_id=conversation_id).delete()
            db.session.delete(db.session.get(AIConversation, conversation_id))
            db.session.delete(db.session.get(Topic, topic_id))
            db.session.commit()


def test_lecturer_empty_module_shows_empty_states(app, lecturer, hod_module_id):
    _, lecturer_id = _ids(app)
    with app.app_context():
        db.session.add(LecturerAssignment(lecturer_id=lecturer_id, module_id=hod_module_id, status="approved"))
        db.session.commit()
    html = lecturer.get(f"/lecturer/module/{hod_module_id}/insights?days=7").get_data(as_text=True)
    assert "No student activity in this module in the last 7 days." in html
    assert "You have not uploaded files to this module." in html
    assert "No questions sent to you in this period." in html
    assert "No published topics." in html
    for word in GIMMICKS:
        assert word not in _main(html).lower(), word


def test_lecturer_period_falls_back_and_weeks_group_long_ranges(app, lecturer, seeded):
    module_id = seeded["teaching_module_id"]
    assert lecturer.get(f"/lecturer/module/{module_id}/insights?days=abc").status_code == 200
    assert lecturer.get(f"/lecturer/module/{module_id}/insights?days=5000").status_code == 200
    with app.app_context():
        data = lecturer_insights(db.session.get(Module, module_id), days=90)
    assert len(data["activity"]) == 13
