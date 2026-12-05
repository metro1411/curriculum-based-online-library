"""Learning analytics from first-party records only.

Every figure comes from rows the application recorded: resource views,
downloads, learning events and questions sent to lecturers. Nothing is
estimated or scored. Queries use grouped counts so pages stay fast with
hundreds of modules. Private study-assistant chats are never read here:
lecturers see only a count of study-assistant questions per module.
"""

from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, exists, func

from biblion.extensions import db
from biblion.models import (
    utcnow_naive, LearningEvent, ResourceView, Download, Topic, AcademicQuestion, Resource, User,
    Module, Semester, NtaLevel, Programme, Department, LecturerAssignment,
)

QUESTION_EVENTS = ("academic_ai_question", "lecturer_question")


def utcnow():
    # SQLite returns naive datetimes for this project, so analytics uses the
    # same representation for safe comparisons.
    return utcnow_naive()


def record_learning_event(student_id, module_id, event_type, *, topic_id=None,
                          duration_minutes=0, detail=None, qualifies_for_streak=False):
    """Store one intentional learning action.  Callers commit with their action."""
    if not student_id or not module_id:
        return None
    event = LearningEvent(
        student_id=student_id,
        module_id=module_id,
        topic_id=topic_id,
        event_type=event_type,
        duration_minutes=max(0, int(duration_minutes or 0)),
        detail=(detail or "")[:240] or None,
        qualifies_for_streak=bool(qualifies_for_streak),
    )
    db.session.add(event)
    return event


def _day_key(value):
    return value.astimezone(timezone.utc).date().isoformat() if value.tzinfo else value.date().isoformat()


def _date_key(value):
    """Normalise ``func.date()`` output: a string on SQLite, a date on Postgres."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return str(value or "")[:10]


def _since(days):
    today = utcnow().date()
    return today, datetime.combine(today - timedelta(days=days - 1), datetime.min.time())


def activity_series(per_day, days, *, today=None):
    """Turn ``{"YYYY-MM-DD": count}`` into chart points.

    Up to 31 days: one point per day. Longer periods: one point per week
    (seven days ending on the label date), so a phone still shows readable
    columns.
    """
    today = today or utcnow().date()
    dates = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
    if days <= 31:
        return [{"label": d.strftime("%d %b"), "value": per_day.get(d.isoformat(), 0)} for d in dates]
    points = []
    # Group from the most recent day backwards so the last column is complete.
    for end in range(len(dates), 0, -7):
        chunk = dates[max(0, end - 7):end]
        points.append({
            "label": f"{chunk[0].strftime('%d %b')} – {chunk[-1].strftime('%d %b')}",
            "value": sum(per_day.get(d.isoformat(), 0) for d in chunk),
        })
    return list(reversed(points))


# ---------------------------------------------------------------------------
# Student: plain coverage of one module
# ---------------------------------------------------------------------------

def student_insights(student_id, module, *, days=28):
    """What one student has opened in one module, and their recent activity."""
    today, start = _since(days)
    topics = (Topic.query.filter_by(module_id=module.id, is_published=True)
              .order_by(Topic.display_order, Topic.id).all())
    topic_ids = [topic.id for topic in topics]

    topic_actions = Counter()
    if topic_ids:
        topic_actions.update(dict(
            db.session.query(LearningEvent.topic_id, func.count(LearningEvent.id))
            .filter(LearningEvent.student_id == student_id, LearningEvent.module_id == module.id,
                    LearningEvent.topic_id.in_(topic_ids))
            .group_by(LearningEvent.topic_id).all()))
        topic_actions.update(dict(
            db.session.query(Resource.topic_id, func.count(ResourceView.id))
            .join(ResourceView, ResourceView.resource_id == Resource.id)
            .filter(ResourceView.student_id == student_id, Resource.topic_id.in_(topic_ids))
            .group_by(Resource.topic_id).all()))
    topic_rows = [{"topic": t, "actions": topic_actions.get(t.id, 0),
                   "opened": topic_actions.get(t.id, 0) > 0} for t in topics]

    files_total = (Resource.query.filter_by(module_id=module.id, verification_status="verified").count())
    files_opened = (db.session.query(func.count(func.distinct(ResourceView.resource_id)))
                    .join(Resource, Resource.id == ResourceView.resource_id)
                    .filter(ResourceView.student_id == student_id, Resource.module_id == module.id,
                            Resource.verification_status == "verified")
                    .scalar() or 0)
    downloads = (db.session.query(func.count(Download.id))
                 .join(Resource, Resource.id == Download.resource_id)
                 .filter(Download.student_id == student_id, Resource.module_id == module.id)
                 .scalar() or 0)
    questions, minutes = (db.session.query(
        func.coalesce(func.sum(case((LearningEvent.event_type.in_(QUESTION_EVENTS), 1), else_=0)), 0),
        func.coalesce(func.sum(LearningEvent.duration_minutes), 0),
    ).filter(LearningEvent.student_id == student_id, LearningEvent.module_id == module.id).one())

    per_day = Counter()
    for day, count in (db.session.query(func.date(LearningEvent.created_at), func.count(LearningEvent.id))
                       .filter(LearningEvent.student_id == student_id, LearningEvent.module_id == module.id,
                               LearningEvent.created_at >= start)
                       .group_by(func.date(LearningEvent.created_at)).all()):
        per_day[_date_key(day)] += count
    for day, count in (db.session.query(func.date(ResourceView.viewed_at), func.count(ResourceView.id))
                       .join(Resource, Resource.id == ResourceView.resource_id)
                       .filter(ResourceView.student_id == student_id, Resource.module_id == module.id,
                               ResourceView.viewed_at >= start)
                       .group_by(func.date(ResourceView.viewed_at)).all()):
        per_day[_date_key(day)] += count

    return {
        "days": days,
        "topic_rows": topic_rows,
        "topics_total": len(topics),
        "topics_opened": sum(1 for row in topic_rows if row["opened"]),
        "next_topic": next((row["topic"] for row in topic_rows if not row["opened"]), None),
        "files_total": files_total,
        "files_opened": min(files_opened, files_total),
        "downloads": downloads,
        "questions": int(questions or 0),
        "minutes": int(minutes or 0),
        "activity": activity_series(per_day, days, today=today),
        "activity_total": sum(per_day.values()),
        "active_days": sum(1 for value in per_day.values() if value),
    }


# ---------------------------------------------------------------------------
# Lecturer: their module and their own files
# ---------------------------------------------------------------------------

def file_stats(resource_ids, *, since=None):
    """Views, distinct viewers and downloads per resource, in three grouped queries."""
    stats = {rid: {"views": 0, "viewers": 0, "downloads": 0} for rid in resource_ids}
    if not resource_ids:
        return stats
    views = (db.session.query(ResourceView.resource_id, func.count(ResourceView.id),
                              func.count(func.distinct(ResourceView.student_id)))
             .filter(ResourceView.resource_id.in_(resource_ids)))
    downloads = (db.session.query(Download.resource_id, func.count(Download.id))
                 .filter(Download.resource_id.in_(resource_ids)))
    if since is not None:
        views = views.filter(ResourceView.viewed_at >= since)
        downloads = downloads.filter(Download.downloaded_at >= since)
    for rid, count, viewers in views.group_by(ResourceView.resource_id).all():
        stats[rid].update(views=count, viewers=viewers)
    for rid, count in downloads.group_by(Download.resource_id).all():
        stats[rid]["downloads"] = count
    return stats


def lecturer_file_stats(lecturer_id, module_ids=None, *, since=None):
    """``file_stats`` for files this lecturer uploaded (never anyone else's)."""
    query = db.session.query(Resource.id).filter(Resource.uploaded_by_id == lecturer_id)
    if module_ids is not None:
        query = query.filter(Resource.module_id.in_(list(module_ids) or [-1]))
    return file_stats([row[0] for row in query.all()], since=since)


def lecturer_insights(module, *, lecturer_id=None, days=30):
    """Aggregate, privacy-safe activity for one module a lecturer teaches."""
    today, since = _since(days)
    enrolled_ids = {row[0] for row in db.session.query(User.id).filter(
        User.role == "student", User.semester_id == module.semester_id, User.is_active_account.is_(True))}

    # Distinct students per day, from learning events and resource views.
    daily_students = defaultdict(set)
    for day, student_id in (db.session.query(func.date(LearningEvent.created_at), LearningEvent.student_id)
                            .filter(LearningEvent.module_id == module.id, LearningEvent.created_at >= since)
                            .distinct().all()):
        daily_students[_date_key(day)].add(student_id)
    for day, student_id in (db.session.query(func.date(ResourceView.viewed_at), ResourceView.student_id)
                            .join(Resource, Resource.id == ResourceView.resource_id)
                            .filter(Resource.module_id == module.id, ResourceView.viewed_at >= since)
                            .distinct().all()):
        daily_students[_date_key(day)].add(student_id)
    active_ids = set().union(*daily_students.values()) if daily_students else set()
    if enrolled_ids:
        active_ids &= enrolled_ids
    enrolled = len(enrolled_ids)

    topics = (Topic.query.filter_by(module_id=module.id, is_published=True)
              .order_by(Topic.display_order, Topic.id).all())
    topic_actions = Counter(dict(
        db.session.query(LearningEvent.topic_id, func.count(LearningEvent.id))
        .filter(LearningEvent.module_id == module.id, LearningEvent.topic_id.isnot(None),
                LearningEvent.created_at >= since)
        .group_by(LearningEvent.topic_id).all()))
    topic_actions.update(dict(
        db.session.query(Resource.topic_id, func.count(ResourceView.id))
        .join(ResourceView, ResourceView.resource_id == Resource.id)
        .filter(Resource.module_id == module.id, Resource.topic_id.isnot(None),
                ResourceView.viewed_at >= since)
        .group_by(Resource.topic_id).all()))
    topic_rows = [{"topic": t, "actions": topic_actions.get(t.id, 0)} for t in topics]

    # Questions deliberately sent to this lecturer, grouped by topic (or the
    # subject line when no topic was chosen). Study-assistant chats are only
    # counted, never read.
    label = func.coalesce(Topic.title, AcademicQuestion.subject)
    question_query = (db.session.query(label, func.count(AcademicQuestion.id))
                      .select_from(AcademicQuestion)
                      .outerjoin(Topic, Topic.id == AcademicQuestion.topic_id)
                      .filter(AcademicQuestion.module_id == module.id, AcademicQuestion.created_at >= since))
    if lecturer_id:
        question_query = question_query.filter(AcademicQuestion.lecturer_id == lecturer_id)
    asked = question_query.group_by(label).order_by(func.count(AcademicQuestion.id).desc(), label).all()
    assistant_questions = (db.session.query(func.count(LearningEvent.id))
                           .filter(LearningEvent.module_id == module.id,
                                   LearningEvent.event_type == "academic_ai_question",
                                   LearningEvent.created_at >= since).scalar() or 0)

    files = []
    if lecturer_id:
        own = (Resource.query.filter_by(module_id=module.id, uploaded_by_id=lecturer_id)
               .order_by(Resource.created_at.desc()).all())
        stats = file_stats([r.id for r in own], since=since)
        files = sorted(({"resource": r, **stats[r.id]} for r in own),
                       key=lambda row: (-row["views"], -row["downloads"], row["resource"].title.lower()))

    per_day = {day: len(ids) for day, ids in daily_students.items()}
    return {
        "days": days,
        "enrolled": enrolled,
        "active": len(active_ids),
        "not_active": max(0, enrolled - len(active_ids)),
        "engagement_rate": round(len(active_ids) / enrolled * 100) if enrolled else 0,
        "activity": activity_series(per_day, days, today=today),
        "has_activity": bool(per_day),
        "topic_rows": topic_rows,
        "topics_total": len(topics),
        "topics_opened": sum(1 for row in topic_rows if row["actions"]),
        "active_topics": [(row["topic"].title, row["actions"]) for row in
                          sorted(topic_rows, key=lambda x: -x["actions"]) if row["actions"]],
        "most_studied": sorted(topic_rows, key=lambda x: -x["actions"])[:4],
        "least_studied": sorted(topic_rows, key=lambda x: x["actions"])[:4],
        "repeated_questions": asked[:6],
        "questions": sum(count for _, count in asked),
        "assistant_questions": assistant_questions,
        "files": files,
        "file_views": sum(row["views"] for row in files),
        "file_downloads": sum(row["downloads"] for row in files),
    }


# ---------------------------------------------------------------------------
# Coverage for Heads of Department and the Curriculum Administrator
# ---------------------------------------------------------------------------

def _taught():
    return exists().where(LecturerAssignment.module_id == Module.id, LecturerAssignment.status == "approved")


def _stocked():
    return exists().where(Resource.module_id == Module.id)


def _live_modules(query, department_id=None):
    query = (query.select_from(Module)
             .join(Semester, Semester.id == Module.semester_id)
             .join(NtaLevel, NtaLevel.id == Semester.nta_level_id)
             .join(Programme, Programme.id == NtaLevel.programme_id)
             .filter(Module.publication_status == "published"))
    if department_id is not None:
        query = query.filter(Programme.department_id == department_id)
    return query


def coverage_summary(*, department_id=None, by="programme"):
    """Live modules, with a lecturer and with files, grouped by programme or department."""
    key, name = (Programme.id, Programme.name) if by == "programme" else (Department.id, Department.name)
    query = db.session.query(
        key, name, func.count(Module.id),
        func.coalesce(func.sum(case((_taught(), 1), else_=0)), 0),
        func.coalesce(func.sum(case((_stocked(), 1), else_=0)), 0),
    )
    query = _live_modules(query, department_id)
    if by != "programme":
        query = query.join(Department, Department.id == Programme.department_id)
    rows = query.group_by(key, name).order_by(name).all()
    return [{"id": rid, "label": label, "modules": int(total), "with_lecturer": int(taught),
             "with_files": int(stocked)} for rid, label, total, taught, stocked in rows]


def coverage_rows(*, department_id=None):
    """One row per live module for the CSV export: four queries in total."""
    modules = (_live_modules(db.session.query(
        Module.id, Module.code, Module.name, Module.updated_at, Programme.name, NtaLevel.level_number,
        Semester.semester_number, Department.name), department_id)
        .join(Department, Department.id == Programme.department_id)
        .order_by(Department.name, Programme.name, NtaLevel.level_number, Semester.semester_number,
                  Module.display_order, Module.code, Module.id).all())
    ids = [row[0] for row in modules]
    lecturers = defaultdict(list)
    resources, latest = {}, {}
    if ids:
        for module_id, full_name in (db.session.query(LecturerAssignment.module_id, User.full_name)
                                     .join(User, User.id == LecturerAssignment.lecturer_id)
                                     .filter(LecturerAssignment.module_id.in_(ids),
                                             LecturerAssignment.status == "approved")
                                     .order_by(User.full_name).all()):
            lecturers[module_id].append(full_name)
        for module_id, count, newest in (db.session.query(Resource.module_id, func.count(Resource.id),
                                                          func.max(Resource.updated_at))
                                         .filter(Resource.module_id.in_(ids))
                                         .group_by(Resource.module_id).all()):
            resources[module_id] = count
            latest[module_id] = newest
    rows = []
    for module_id, code, name, updated, programme, level, semester, department in modules:
        stamps = [stamp for stamp in (updated, latest.get(module_id)) if isinstance(stamp, datetime)]
        rows.append({
            "department": department, "code": code or "", "name": name, "programme": programme,
            "level": level, "semester": semester, "lecturers": lecturers.get(module_id, []),
            "resources": resources.get(module_id, 0),
            "last_update": max(stamps) if stamps else None,
        })
    return rows


COVERAGE_COLUMNS = ("Module code", "Module name", "Programme", "Level", "Semester", "Lecturers",
                    "Resources", "Last update")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value):
    """Neutralise spreadsheet formulas: text starting with = + - @ (or a tab/CR) gets a leading quote."""
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def coverage_csv(rows, *, level_name, include_department=False):
    """Coverage rows as CSV text (UTF-8 with BOM so spreadsheet apps detect the encoding)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow((("Department",) if include_department else ()) + COVERAGE_COLUMNS)
    for row in rows:
        values = (
            row["code"], row["name"], row["programme"], f"{level_name} {row['level']}",
            f"Semester {row['semester']}", "; ".join(row["lecturers"]), row["resources"],
            row["last_update"].strftime("%Y-%m-%d") if row["last_update"] else "",
        )
        if include_department:
            values = (row["department"],) + values
        writer.writerow([csv_safe(value) for value in values])
    return "﻿" + buffer.getvalue()


# ---------------------------------------------------------------------------
# Older helpers kept for the student dashboard and API
# ---------------------------------------------------------------------------

def personal_recommendations(student):
    """Unseen verified resources from the student's current modules, least-studied first."""
    if not student or not student.programme_id:
        return []
    programme_modules = (Module.query.join(Semester).join(NtaLevel)
                         .filter(
                             NtaLevel.programme_id == student.programme_id,
                             Module.is_active.is_(True),
                             Module.publication_status == "published",
                         )
                         .order_by(Module.display_order).all())
    programme_modules = [
        module for module in programme_modules
        if (not student.semester_id or module.semester_id == student.semester_id)
        and (
            not student.academic_year_id
            or not module.academic_year_id
            or module.academic_year_id == student.academic_year_id
        )
    ]
    if not programme_modules:
        return []
    viewed_ids = {row[0] for row in db.session.query(ResourceView.resource_id)
                  .filter(ResourceView.student_id == student.id).distinct()}
    module_actions = dict(db.session.query(LearningEvent.module_id, func.count(LearningEvent.id))
                          .filter(LearningEvent.student_id == student.id)
                          .group_by(LearningEvent.module_id).all())
    recommendations = []
    weakest = sorted(programme_modules, key=lambda module: (module_actions.get(module.id, 0), module.display_order))
    for module in weakest:
        unseen = next((resource for resource in module.resources
                       if resource.is_verified and resource.id not in viewed_ids), None)
        if unseen:
            reason = "A verified file you have not opened yet."
            if module.semester_id == student.semester_id:
                reason = "A verified file from your current semester you have not opened yet."
            recommendations.append({"resource": unseen, "module": module, "reason": reason, "action": "Open"})
        if len(recommendations) >= 3:
            break
    if not recommendations and student.semester:
        for module in (m for m in student.semester.modules if m.is_published):
            resource = next((item for item in module.resources if item.is_verified), None)
            if resource:
                recommendations.append({
                    "resource": resource, "module": module,
                    "reason": "A verified file from your current semester.", "action": "Open",
                })
                if len(recommendations) >= 3:
                    break
    return recommendations


def student_profile_summary(student):
    """Recorded study days for a learner (kept for callers that still read it)."""
    days = sorted({_date_key(row[0]) for row in db.session.query(func.date(LearningEvent.created_at))
                   .filter(LearningEvent.student_id == student.id,
                           LearningEvent.qualifies_for_streak.is_(True)).distinct()})
    day_set = set(days)
    streak = 0
    cursor = utcnow().date()
    while cursor.isoformat() in day_set:
        streak += 1
        cursor -= timedelta(days=1)
    longest = run = 0
    previous = None
    for day_text in days:
        day = date.fromisoformat(day_text)
        run = run + 1 if previous and (day - previous).days == 1 else 1
        longest = max(longest, run)
        previous = day
    return {
        "current_streak": streak,
        "longest_streak": longest,
        "active_days": len(day_set),
        # Achievement badges were removed (plain coverage replaces them).
        "achievements": [],
    }


def department_insights(department_id, *, days=30):
    """Counts of recorded activity across one department's modules."""
    _, since = _since(days)
    module_ids = _live_modules(db.session.query(Module.id), department_id).scalar_subquery()
    students = db.session.query(func.count(User.id)).filter(
        User.role == "student", User.department_id == department_id, User.is_active_account.is_(True)).scalar()
    active = (db.session.query(func.count(func.distinct(LearningEvent.student_id)))
              .filter(LearningEvent.module_id.in_(module_ids), LearningEvent.created_at >= since).scalar())
    return {
        "students": students or 0,
        "active_students": active or 0,
        "resources": Resource.query.filter(Resource.module_id.in_(module_ids)).count(),
        "academic_questions": AcademicQuestion.query.filter(AcademicQuestion.module_id.in_(module_ids)).count(),
    }
