"""Round-2 experience work: privacy page, self-service export and deletion,
file sizes, WhatsApp sharing, the student home, notifications and offline copies."""

import json
import re
from datetime import timedelta
from urllib.parse import unquote

from conftest import STUDENT, db, sign_in
from biblion.models import (
    AcademicQuestion, AuditLog, LecturerAssignment, Module, NtaLevel, Resource, ResourceView,
    SavedItem, Semester, StudentPreference, User, utcnow,
)


# --- Privacy notice -----------------------------------------------------------

def test_privacy_page_is_public_and_linked_from_footer_and_sign_up(client):
    page = client.get("/privacy")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "Gemini" in text and "outside" in text
    assert "Download my data" in text and "Delete account" in text
    for path in ("/", "/login", "/register"):
        assert 'href="/privacy"' in client.get(path).get_data(as_text=True), path


# --- Export -------------------------------------------------------------------

def test_export_contains_only_the_users_own_data(app, new_student, seeded):
    new_student.get(f"/resource/{seeded['resource_id']}")
    new_student.post(f"/resource/{seeded['resource_id']}/save")
    response = new_student.get("/profile/export")
    assert response.status_code == 200
    assert response.mimetype == "application/json"
    assert "attachment" in response.headers["Content-Disposition"]
    assert "no-store" in response.headers["Cache-Control"]
    data = json.loads(response.data)
    number = new_student.registration_number
    assert data["account"]["registration_number"] == number
    assert data["files_opened"] and data["saved"]
    raw = response.get_data(as_text=True)
    assert STUDENT[0] not in raw  # another student's identity never appears
    assert "password" not in raw
    with app.app_context():
        me = User.query.filter_by(registration_number=number).one()
        mine = ResourceView.query.filter_by(student_id=me.id).count()
    assert len(data["files_opened"]) == mine


# --- Deletion -----------------------------------------------------------------

def test_deletion_needs_the_password_then_anonymises_and_signs_out(app, new_student, seeded):
    number = new_student.registration_number
    new_student.get(f"/resource/{seeded['resource_id']}")
    new_student.post(f"/resource/{seeded['resource_id']}/save")
    with app.app_context():
        me = User.query.filter_by(registration_number=number).one()
        lecturer_id = User.query.filter_by(email="lecturer@dit.ac.tz").one().id
        question = AcademicQuestion(student_id=me.id, module_id=seeded["module_id"], lecturer_id=lecturer_id,
                                    subject="Gain margin", body="How is the gain margin read off a Bode plot?")
        db.session.add(question)
        db.session.commit()
        my_id, question_id = me.id, question.id

    wrong = new_student.post("/profile/delete", data={"password": "not-my-password"})
    assert wrong.status_code == 302
    with app.app_context():
        assert db.session.get(User, my_id).is_active

    response = new_student.post("/profile/delete", data={"password": "StudentPass@123"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
    assert "cache" in response.headers.get("Clear-Site-Data", "")
    # Signed out: protected pages bounce to the login.
    assert "/login" in new_student.get("/dashboard").headers["Location"]

    with app.app_context():
        user = db.session.get(User, my_id)
        assert user.full_name == "Deleted user"
        assert user.registration_number is None and user.email.endswith(".invalid")
        assert not user.is_active and user.account_status == "deleted"
        assert ResourceView.query.filter_by(student_id=my_id).count() == 0
        assert SavedItem.query.filter_by(student_id=my_id).count() == 0
        assert StudentPreference.query.filter_by(student_id=my_id).count() == 0
        # The answered-question record stays, pointing at the anonymised row.
        assert db.session.get(AcademicQuestion, question_id).student_id == my_id
        assert AuditLog.query.filter_by(action="account.deleted", target_id=str(my_id)).count() == 1
    old = app.test_client().post("/login", data={"identifier": number, "password": "StudentPass@123"})
    assert old.status_code == 200  # sign-in refused


def test_lecturer_deletion_keeps_published_files(app, approved_lecturer, seeded):
    with app.app_context():
        resource = Resource(module_id=seeded["teaching_module_id"], title="Kept notes", resource_type="notes",
                            uploaded_by_id=approved_lecturer.user_id, verification_status="verified",
                            external_url="https://example.org/notes")
        db.session.add(resource)
        db.session.commit()
        resource_id = resource.id
    number, password = approved_lecturer.credentials
    assert approved_lecturer.post("/profile/delete", data={"password": password}).status_code == 302
    with app.app_context():
        kept = db.session.get(Resource, resource_id)
        assert kept is not None and kept.uploaded_by.full_name == "Deleted user"
        assert LecturerAssignment.query.filter_by(lecturer_id=approved_lecturer.user_id).count() == 0


def test_last_head_of_department_cannot_self_delete(app, hod):
    response = hod.post("/profile/delete", data={"password": "DepartmentHead@123"})
    assert response.status_code == 302
    with app.app_context():
        head = User.query.filter_by(registration_number="50000001").one()
        assert head.is_active and head.full_name != "Deleted user"


# --- Finding things, phones and data ----------------------------------------------

def test_file_sizes_and_whatsapp_links_on_module_and_resource_pages(app, student, seeded):
    with app.app_context():
        resource = db.session.get(Resource, seeded["resource_id"])
        size = resource.file_size_bytes
    from biblion.utils import human_filesize
    for path, target in ((f"/module/{seeded['module_id']}", f"/module/{seeded['module_id']}"),
                         (f"/resource/{seeded['resource_id']}", f"/resource/{seeded['resource_id']}")):
        html = student.get(path).get_data(as_text=True)
        if size:
            assert f"Download · {human_filesize(size)}" in html
        links = re.findall(r'href="(https://wa\.me/\?text=[^"]+)"', html)
        assert links and target in unquote(links[0]), path
    module_html = student.get(f"/module/{seeded['module_id']}").get_data(as_text=True)
    assert "Approved for this module" in module_html
    assert "AI Help" not in module_html and "DIT Verified" not in module_html


def test_home_lists_only_current_modules_and_no_gamification(app, student):
    with app.app_context():
        me = User.query.filter_by(email=STUDENT[0]).one()
        other = (Module.query.join(Semester).join(NtaLevel)
                 .filter(NtaLevel.programme_id == me.programme_id, Module.semester_id != me.semester_id,
                         Module.publication_status == "published", Module.is_active.is_(True)).first())
        other_id = other.id if other else None
    html = student.get("/dashboard").get_data(as_text=True)
    main = html[html.index('id="main-content"'):]
    assert "Your modules" in main
    if other_id:
        assert f'href="/module/{other_id}"' not in main
    lowered = main.lower()
    for word in ("streak", "achievement", "momentum", "unlock", "badge-award"):
        assert word not in lowered, word


def test_module_page_shows_plain_topic_coverage(app, student, seeded):
    from biblion.models import Topic
    with app.app_context():
        total = Topic.query.filter_by(module_id=seeded["module_id"], is_published=True).count()
    html = student.get(f"/module/{seeded['module_id']}").get_data(as_text=True)
    if total:
        assert re.search(r"You've opened \d+ of %d topic" % total, html)


# --- Notifications: real events only --------------------------------------------------

def test_new_file_summary_only_when_something_is_new(app, seeded):
    from biblion.messaging.notifications import new_files_summary
    with app.app_context():
        me = User.query.filter_by(email=STUDENT[0]).one()
        assert new_files_summary(me, utcnow() + timedelta(days=1)) is None
        modules = [m.id for m in me.semester.modules if m.is_published]
        newest = (Resource.query.filter(Resource.module_id.in_(modules), Resource.verification_status == "verified")
                  .order_by(Resource.created_at.desc()).first())
        if newest:
            title, body = new_files_summary(me, newest.created_at - timedelta(seconds=1))
            assert "new file" in title and newest.title in body
            assert "miss" not in (title + body).lower()


# --- Offline copies --------------------------------------------------------------------

def test_offline_cache_is_tied_to_one_account_and_cleared_on_logout(client, app):
    anonymous = client.get("/").get_data(as_text=True)
    assert '<meta name="offline-owner" content="">' in anonymous
    worker = client.get("/sw.js").get_data(as_text=True)
    assert "USER_CACHE" in worker and "setOwner" in worker
    signed_in = sign_in(app.test_client(), *STUDENT)
    assert re.search(r'<meta name="offline-owner" content="u\d+">', signed_in.get("/dashboard").get_data(as_text=True))
    logout = signed_in.get("/logout")
    assert "cache" in logout.headers.get("Clear-Site-Data", "")


def test_landing_counts_come_from_the_database(app, client):
    with app.app_context():
        count = Module.query.filter(Module.is_active.is_(True), Module.publication_status == "published").count()
    html = client.get("/").get_data(as_text=True)
    if count:
        assert f"{count:,} module" in html
    assert "One library" not in html


def test_titles_use_a_pipe_separator(student, seeded):
    for path in ("/dashboard", f"/module/{seeded['module_id']}", f"/resource/{seeded['resource_id']}", "/archive"):
        title = re.search(r"<title>(.*?)</title>", student.get(path).get_data(as_text=True), re.S).group(1)
        assert " | " in title and "—" not in title, path

