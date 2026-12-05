"""Merge exact duplicate modules.

Two live modules are duplicates when they sit in the same semester with the
same code and the same name (letter case and spacing ignored). This happens
when a line is read twice or a module is added by hand after an upload.

The oldest record survives. Everything attached to the others (resources,
topics, lecturers, students, questions, announcements, study history) moves
to it, then the extras are archived, never deleted. A shared code with a
different name is a printing error in the prospectus, not a duplicate, so it
is left alone and stays visible in the upload notes.
"""

from __future__ import annotations

from collections import defaultdict

from biblion.extensions import db
from biblion.models import (
    AcademicQuestion, AIConversation, Announcement, LearningEvent, LecturerAssignment, Module,
    ModulePrerequisite, Resource, ResourceStudySession, StudentModuleRegistration, Topic,
)

# Rows that simply follow the module.
_FOLLOWERS = (Resource, Topic, Announcement, LearningEvent, AcademicQuestion, ResourceStudySession, AIConversation)


def _key(module):
    return (module.semester_id, " ".join((module.code or "").upper().split()),
            " ".join((module.name or "").lower().split()))


def find_duplicates():
    """Groups of live duplicate modules, oldest first in each group."""
    groups = defaultdict(list)
    for module in Module.query.filter(Module.is_active.is_(True)).order_by(Module.id).all():
        if module.code:
            groups[_key(module)].append(module)
    return [group for group in groups.values() if len(group) > 1]


def _move_unique(model, owner_field, survivor_id, duplicate_id):
    for row in model.query.filter_by(module_id=duplicate_id).all():
        owner = getattr(row, owner_field)
        if model.query.filter_by(module_id=survivor_id, **{owner_field: owner}).first() is None:
            row.module_id = survivor_id


def merge_duplicates():
    """Merge every duplicate group. Returns the number of modules archived."""
    archived = 0
    for survivor, *extras in find_duplicates():
        for duplicate in extras:
            for model in _FOLLOWERS:
                model.query.filter_by(module_id=duplicate.id).update(
                    {"module_id": survivor.id}, synchronize_session=False)
            _move_unique(LecturerAssignment, "lecturer_id", survivor.id, duplicate.id)
            _move_unique(StudentModuleRegistration, "student_id", survivor.id, duplicate.id)
            for link in ModulePrerequisite.query.filter_by(prerequisite_module_id=duplicate.id).all():
                exists = ModulePrerequisite.query.filter_by(
                    module_id=link.module_id, prerequisite_module_id=survivor.id).first()
                if exists is None and link.module_id != survivor.id:
                    link.prerequisite_module_id = survivor.id
            if not survivor.credits and duplicate.credits:
                survivor.credits = duplicate.credits
            if not survivor.description and duplicate.description:
                survivor.description = duplicate.description
            duplicate.is_active = False
            duplicate.publication_status = "archived"
            archived += 1
    if archived:
        db.session.flush()
    return archived
