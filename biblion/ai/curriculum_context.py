"""Curriculum context for Biblion AI.

Builds what the assistant knows about a user's place in the institution's
curriculum, retrieves structured curriculum and published prospectus text,
and classifies each question so answers are honestly labelled:

    lecturer_content    a lecturer-approved resource answers it
    dit_curriculum      it matches structured curriculum / published prospectus
    general_academic    related to the user's modules, but not in institution material
    outside_curriculum  not identified as part of the student's current curriculum

The goal is context, not restriction: every category is still answered.
Retrieval priority used by ai_engine (highest first):

    1. lecturer-approved resources for the selected/current module
    2. structured curriculum data (any live module or whole programme outline)
    3. the live prospectus text (rules, regulations, programme descriptions)
    4. other approved resources in the student's current modules
    5. general knowledge (optionally web-grounded), always labelled
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field

_LABEL_TEMPLATES = {
    "lecturer_content": "Lecturer-approved {short} learning content",
    "dit_curriculum": "{short} curriculum information",
    "general_academic": "General academic knowledge — related to your modules but not found in {short} materials",
    "outside_curriculum": "General information — not identified as part of your current {short} curriculum.",
}

_GUIDANCE_TEMPLATES = {
    "lecturer_content": (
        "Lecturer-approved {short} material covers this. Base the answer on the lecturer excerpts first and "
        "cite them."
    ),
    "dit_curriculum": (
        "This matches the {short} curriculum records or prospectus, but no lecturer resource covers it in "
        "detail. State what the records say, then teach the concept with general knowledge, keeping the two "
        "clearly separate."
    ),
    "general_academic": (
        "This relates to the user's modules but is not covered by {short} material. Answer with general "
        "academic knowledge and say plainly that it was not found in {short} lecturer materials."
    ),
    "outside_curriculum": (
        "This was NOT identified as part of the user's current {short} curriculum. Answer helpfully as "
        "general information; do not present it as a {short} curriculum topic or link it to a module unless "
        "the user did."
    ),
}


class _InstitutionText(Mapping):
    """Label text with the configured institution's short name filled in.

    The keys (stored on AIMessage.context_label) never change; only the text
    shown to people follows ``Config.INSTITUTION``.
    """

    def __init__(self, templates):
        self._templates = templates

    def __getitem__(self, key):
        from biblion.ai.institution import institution
        return self._templates[key].format(short=institution()["short_name"])

    def __iter__(self):
        return iter(self._templates)

    def __len__(self):
        return len(self._templates)


CONTEXT_LABELS = _InstitutionText(_LABEL_TEMPLATES)
PROMPT_GUIDANCE = _InstitutionText(_GUIDANCE_TEMPLATES)


@dataclass
class CurriculumContext:
    student_id: int | None = None
    department: str | None = None
    programme: str | None = None
    level: str | None = None
    semester: str | None = None
    academic_year: str | None = None
    modules: list = field(default_factory=list)
    modules_from_registration: bool = False
    selected_module: object = None
    curriculum_versions: list = field(default_factory=list)
    source_label: str | None = None
    missing: list = field(default_factory=list)

    @property
    def is_known(self):
        return bool(self.programme and self.modules)

    def summary(self):
        """JSON-safe summary for API responses and the UI."""
        return {
            "programme": self.programme,
            "level": self.level,
            "semester": self.semester,
            "academic_year": self.academic_year,
            "module": self.selected_module.name if self.selected_module is not None else None,
            "module_code": getattr(self.selected_module, "code", None),
            "curriculum_versions": self.curriculum_versions,
            "source": self.source_label,
            "missing": self.missing,
        }


def build_context(student=None, module=None):
    """Assemble curriculum context; never raises (missing data is reported)."""
    from biblion.curriculum import student_context as academic_context
    ctx = CurriculumContext(selected_module=module)
    if student is not None and getattr(student, "is_student", False):
        details = academic_context.describe_context(student)
        ctx.student_id = student.id
        ctx.department = details["department"].name if details["department"] else None
        ctx.programme = details["programme"].name if details["programme"] else None
        ctx.level = details["level"].display_label if details["level"] else None
        ctx.semester = details["semester"].label if details["semester"] else None
        ctx.academic_year = details["academic_year"].label if details["academic_year"] else None
        ctx.modules = list(details["modules"])
        ctx.modules_from_registration = details["modules_from_registration"]
        ctx.curriculum_versions = details["curriculum_versions"]
        ctx.source_label = details["source_label"]
        ctx.missing = details["missing"]
    if module is not None:
        if module not in ctx.modules:
            ctx.modules.append(module)
        semester = module.semester
        level = semester.nta_level if semester else None
        programme = level.programme if level else None
        ctx.programme = ctx.programme or (programme.name if programme else None)
        ctx.department = ctx.department or (programme.department.name if programme else None)
        ctx.level = ctx.level or (level.display_label if level else None)
        ctx.semester = ctx.semester or (semester.label if semester else None)
    return ctx


def build_lecturer_context(lecturer, module=None):
    """Teaching context: only the modules the lecturer is approved to teach."""
    from biblion.models import LecturerAssignment
    ctx = CurriculumContext(selected_module=module)
    if lecturer is None or not getattr(lecturer, "is_lecturer", False):
        return ctx
    assignments = (LecturerAssignment.query.filter_by(lecturer_id=lecturer.id, status="approved")
                   .order_by(LecturerAssignment.id).all())
    ctx.modules = [a.module for a in assignments if a.module is not None and a.module.is_active]
    department = getattr(lecturer, "department", None)
    ctx.department = department.name if department else None
    if module is not None and module in ctx.modules:
        semester = module.semester
        level = semester.nta_level if semester else None
        programme = level.programme if level else None
        ctx.programme = programme.name if programme else None
        ctx.department = ctx.department or (programme.department.name if programme else None)
        ctx.level = level.display_label if level else None
        ctx.semester = semester.label if semester else None
    return ctx


def module_profile_text(module):
    """Structured curriculum facts for one module, as plain text."""
    from biblion.models import Topic

    lines = [f"Module: {module.name}" + (f" ({module.code})" if module.code else "")]
    semester = module.semester
    if semester is not None:
        level = semester.nta_level
        lines.append(f"Placement: {level.programme.name} · {level.display_label} · {semester.label}")
    if module.academic_year is not None:
        lines.append(f"Academic year: {module.academic_year.label}")
    lines.append(f"Type: {module.type_label}")
    if module.credits_label:
        lines.append(f"Credits: {module.credits_label}")
    if module.description:
        lines.append(f"Description: {module.description}")
    prerequisites = module.prerequisites
    if prerequisites:
        lines.append("Prerequisites: " + ", ".join(
            f"{p.name}" + (f" ({p.code})" if p.code else "") for p in prerequisites))
    topics = Topic.query.filter_by(module_id=module.id, is_published=True).order_by(Topic.display_order, Topic.id).all()
    for topic in topics:
        outcome = f" — {topic.learning_outcome}" if topic.learning_outcome else ""
        lines.append(f"Topic: {topic.title}{outcome}")
    if module.provenance == "legacy_seed":
        from biblion.ai.institution import institution
        lines.append("Note: this module record has not yet been verified against the official "
                     f"{institution()['short_name']} prospectus.")
    return "\n".join(lines)


def module_search_text(module):
    """Only curriculum content (no field labels), so words such as "module",
    "year" or "credits" in a question do not count as curriculum matches."""
    from biblion.models import Topic

    parts = [module.name, module.code or "", module.description or ""]
    for topic in Topic.query.filter_by(module_id=module.id, is_published=True):
        parts.extend([topic.title, topic.learning_outcome or "", topic.description or ""])
    return " ".join(parts)


def retrieve_curriculum(query_tokens, ctx, tokenize):
    """Score live module records against the query (priority 2).

    The student's own modules are searched in full; every other live module
    in the prospectus is searched by name and code, so questions about any
    live module can be answered from the record.
    """
    from biblion.models import Module

    matches = []
    query = set(query_tokens)
    if not query:
        return matches
    own = {module.id for module in ctx.modules}
    others = Module.query.filter(Module.publication_status == "published", Module.is_active.is_(True),
                                 Module.id.notin_(own or [0])).limit(2000).all()
    for module in list(ctx.modules) + others:
        mine = module.id in own
        name_tokens = set(tokenize(f"{module.name} {module.code or ''}"))
        tokens = set(tokenize(module_search_text(module))) if mine else name_tokens
        overlap = query & tokens
        if not overlap or (not mine and len(query & name_tokens) < min(2, len(name_tokens))):
            continue
        score = len(overlap) + 1.5 * len(query & name_tokens)
        if ctx.selected_module is not None and module.id == ctx.selected_module.id:
            score *= 1.2
        elif ctx.programme and _programme_name(module) == ctx.programme:
            # Same programme as the user: a likelier meaning of a shared word.
            score *= 1.1
        if not mine:
            score *= 0.8
        matches.append({"kind": "curriculum", "module": module, "text": module_profile_text(module),
                        "score": round(score, 2), "terms": len(overlap)})
    matches.sort(key=lambda item: item["score"], reverse=True)
    return matches[:4]


def _programme_name(module):
    semester = getattr(module, "semester", None)
    level = semester.nta_level if semester is not None else None
    return level.programme.name if level is not None and level.programme is not None else None


# Words shared by most programme names; they cannot identify one programme.
_PROGRAMME_CUES = (
    "module modules course courses subject subjects programme programmes program curriculum offered study "
    "studies semester level diploma certificate bachelor master degree award syllabus taught"
)
_GENERIC_PROGRAMME_WORDS = (
    "diploma ordinary bachelor certificate degree programme program engineering technology "
    "science higher basic technician master studies national"
)


def retrieve_programmes(query_tokens, tokenize, limit=2):
    """Whole live programme outlines when a question names a programme."""
    from biblion.models import Programme

    query = set(query_tokens)
    if not query:
        return []
    asks_for_modules = bool(query & set(tokenize(_PROGRAMME_CUES)))
    generic = set(tokenize(_GENERIC_PROGRAMME_WORDS))
    scored = []
    for programme in Programme.query.filter_by(is_active=True).all():
        words = set(tokenize(programme.name))
        name = (words - generic) or words
        overlap = query & name
        if not overlap or len(overlap) / len(name) < 0.5:
            continue
        if not asks_for_modules and len(query & words) < 2:
            continue
        score = len(overlap) / len(name) + 0.25 * len(query & set(tokenize(programme.department.name)))
        scored.append({"kind": "programme", "programme": programme, "score": round(score, 2)})
    scored.sort(key=lambda item: item["score"], reverse=True)
    for item in scored[:limit]:
        item["text"] = programme_outline_text(item["programme"], levels=_named_levels(item["programme"], query, tokenize))
    return [item for item in scored[:limit] if item["text"]]


def _named_levels(programme, query, tokenize):
    """Levels whose award the question names ("ordinary diploma", "bachelor"), most specific first."""
    best, levels = 0, None
    for level in programme.nta_levels:
        words = set(tokenize(level.year_label or ""))
        if words and words <= query:
            if len(words) > best:
                best, levels = len(words), {level.level_number}
            elif len(words) == best:
                levels.add(level.level_number)
    return levels


def programme_outline_text(programme, max_modules=160, levels=None):
    """Every live module of a programme (or of the given NTA levels), by level and semester, as plain text."""
    from biblion.models import Module, NtaLevel, Semester

    query = (Module.query.join(Semester).join(NtaLevel)
             .filter(NtaLevel.programme_id == programme.id, Module.publication_status == "published",
                     Module.is_active.is_(True)))
    if levels:
        query = query.filter(NtaLevel.level_number.in_(levels))
    modules = (query.order_by(NtaLevel.level_number, Semester.semester_number, Module.display_order)
               .limit(max_modules).all())
    if not modules:
        return ""
    lines = [f"Programme: {programme.name} · Department: {programme.department.name}"]
    current = None
    for module in modules:
        semester = module.semester
        heading = f"{semester.nta_level.display_label} · {semester.label}"
        if heading != current:
            lines.append(heading + ":")
            current = heading
        facts = [module.type_label]
        if module.credits_label:
            facts.append(f"{module.credits_label} credits")
        if module.prerequisites:
            facts.append("prerequisites " + ", ".join(p.code or p.name for p in module.prerequisites))
        lines.append(f"- {module.code + ' ' if module.code else ''}{module.name} ({'; '.join(facts)})")
    return "\n".join(lines)


# Everyday words students use for what the regulations call something else.
_RULE_SYNONYMS = {
    "miss": "absent absence", "skip": "absent absence", "late": "postponement absence",
    "fail": "supplementary repeat discontinued", "cheat": "irregularities penalties",
    "gpa": "grade point average", "pay": "fee fees", "money": "fee fees", "cost": "fee fees",
}


def retrieve_prospectus(query_tokens, ctx, tokenize, top_k=4):
    """Search the live prospectus text (priority 3): rules, regulations and
    programme descriptions as printed. Stopped or replaced uploads are never used.

    Rare words count for more than common ones (IDF), and a word in a
    passage's heading line (chapter, section, programme) counts double.
    """
    from biblion.models import CurriculumVersion, ProspectusChunk

    query = set(query_tokens)
    if not query:
        return []
    for word, related in _RULE_SYNONYMS.items():
        if query & set(tokenize(word)):
            query |= set(tokenize(related))
    documents = {v.prospectus_document_id for v in CurriculumVersion.query.filter(
        CurriculumVersion.status == "published", CurriculumVersion.prospectus_document_id.isnot(None))}
    if not documents:
        return []
    chunks = ProspectusChunk.query.filter(ProspectusChunk.document_id.in_(documents)).limit(3000).all()
    tokenised = []
    frequency = Counter()
    for chunk in chunks:
        heading, _, _ = chunk.content.partition("\n")
        words = set(tokenize(chunk.content)) & query
        heading_words = set(tokenize(heading)) & query if heading.startswith("[") else set()
        tokenised.append((chunk, words, heading_words))
        frequency.update(words)
    minimum = 1 if len(set(query_tokens)) == 1 else 2
    scored = []
    for chunk, words, heading_words in tokenised:
        if len(words) < minimum:
            continue
        score = sum(math.log(1 + len(chunks) / frequency[w]) * (2 if w in heading_words else 1) for w in words)
        scored.append({"kind": "prospectus", "chunk": chunk, "text": chunk.content,
                       "title": chunk.document.title, "score": round(score, 3), "terms": len(words)})
    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:top_k]


def curriculum_vocabulary(ctx, tokenize):
    words = set()
    for module in ctx.modules:
        words |= set(tokenize(module_search_text(module)))
    return words


def classify(query_tokens, ctx, retrieved, tokenize):
    """Return one of CONTEXT_LABELS keys. Pure function of the evidence."""
    if retrieved.get("has_good_match"):
        return "lecturer_content"
    if retrieved.get("code_matches"):
        return "dit_curriculum"
    curriculum = retrieved.get("curriculum_matches") or []
    prospectus = retrieved.get("prospectus_matches") or []
    if retrieved.get("programme_matches"):
        return "dit_curriculum"
    if curriculum and (curriculum[0]["terms"] >= 2 or curriculum[0]["score"] >= 2.5):
        return "dit_curriculum"
    if prospectus and prospectus[0]["terms"] >= 3:
        return "dit_curriculum"
    if not ctx.modules:
        return "outside_curriculum"
    vocabulary = curriculum_vocabulary(ctx, tokenize)
    if set(query_tokens) & vocabulary:
        return "general_academic"
    return "outside_curriculum"
