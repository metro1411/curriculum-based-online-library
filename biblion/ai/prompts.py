"""The Biblion AI prompt contract: system prompt, answer formats per mode and
the per-request context block.

Everything institution-specific (name, regulator, level naming) comes from
``Config.INSTITUTION`` through :mod:`biblion.ai.institution`.
"""

from __future__ import annotations

from biblion.ai.institution import ai_name, institution, level_range
from biblion.ai.retrieval import Budget, tokenize

ANSWER_MARKER = "---ANSWERS---"
FOLLOWUP_MARKER = "---FOLLOWUPS---"
DEFAULT_MODE = "explain"
DEFAULT_LECTURER_MODE = "lesson_plan"

# ---------------------------------------------------------------------------
# Modes: label + the FORMAT line sent with each request
# ---------------------------------------------------------------------------

_STUDENT_MODES = {
    "explain": ("Explain", (
        "Answer in the first sentence, then explain in prose the way a lecturer would at the board. Add one "
        "example if it helps. Headings only if the answer runs past about 250 words.")),
    "solve": ("Solve", (
        "Follow the TUTOR line. For a full solution: what is given, numbered steps showing every substitution "
        "with units, then **Final answer:** and a one-line check.")),
    "summarize": ("Summarise", (
        "Revision notes: the main idea in one sentence, then short bullets. Group them under sentence-case "
        "headings only when there are several distinct parts.")),
    "example": ("Worked example", (
        "One fully worked example (two only when a contrast teaches something): the problem, numbered steps, "
        "**Final answer:**, then one sentence on the most common mistake.")),
    "quiz": ("Quiz", (
        "Write a numbered 5-question quiz mixing multiple-choice and short-answer questions. Then a line "
        f"containing only {ANSWER_MARKER} followed by the answer key with a one-line reason per answer.")),
    "practice": ("Practice", (
        "Write 5 practice questions ordered from easy to hard. Then a line containing only "
        f"{ANSWER_MARKER} followed by concise worked answers.")),
    "flashcards": ("Flashcards", (
        "Write 8 flashcards. Each card is `**Front:** question` on one line and `**Back:** answer` on the "
        "next. Add nothing else.")),
    "revision": ("Revision sheet", (
        "Write a one-page revision sheet: core ideas, key equations or definitions, common mistakes and three "
        "self-check questions, each under a short sentence-case heading.")),
    "ask_resource": ("Ask this resource", (
        "Answer from the resource in focus, citing it by title and number. If the resource does not cover "
        "the question, say so in one sentence before anything else.")),
}

_LECTURER_MODES = {
    "lesson_plan": ("Lesson plan", (
        "Write a lesson plan a lecturer can teach from. Start with one line: module · topic · duration "
        "(2 hours unless given) · {level_name}. Then ## Learning outcomes (3–5, measurable), "
        "## Prior knowledge, ## Lesson flow as a table Time | Activity | Lecturer | Students, "
        "## Resources, ## Check for understanding and ## Follow-up task.")),
    "objectives": ("Learning objectives", (
        "Write 4–6 measurable learning objectives in the form \"By the end of the session, students will "
        "be able to …\", using action verbs across Bloom levels, each tagged with its Bloom level and the "
        "module topic it serves where the curriculum record names one. Then ## Evidence as a table "
        "Objective | How it is assessed.")),
    "assessment": ("Assessment & marking scheme", (
        "Write an assessment: instructions, time allowed and total marks, then numbered questions with "
        "marks in brackets mixing recall, application and analysis. Then a line containing only "
        f"{ANSWER_MARKER} followed by the marking scheme: model answers with marks per point, and "
        "method and answer marks for calculations.")),
    "explain_students": ("Explain for students", (
        "Write a student-facing explanation the lecturer can share as is, pitched at {level_name} "
        "students: ## Explanation, ## Worked example and ## Check your understanding (3 questions). "
        "Address the students, not the lecturer.")),
    "summarize_resource": ("Summarise my resource", (
        "Summarise the resource in focus (or the module's lecturer material when none is selected): "
        "## Overview (two sentences), ## Key points, ## Gaps or errors to fix and ## Suggested "
        "activities (2–3). Cite the excerpts.")),
}

MODE_LABELS = {key: label for key, (label, _) in _STUDENT_MODES.items()}
LECTURER_MODE_LABELS = {key: label for key, (label, _) in _LECTURER_MODES.items()}
ALL_MODE_LABELS = {**MODE_LABELS, **LECTURER_MODE_LABELS}
MODE_INSTRUCTIONS = {key: text for key, (_, text) in {**_STUDENT_MODES, **_LECTURER_MODES}.items()}
PROGRAMME_FORMAT_LABEL = "Programmes & rules"

# The noun shown above each answer, e.g. "Explanation · 2 lecturer files".
ANSWER_LABELS = {
    "explain": "Explanation", "solve": "Solution", "summarize": "Summary", "example": "Worked example",
    "quiz": "Quiz", "practice": "Practice", "flashcards": "Flashcards", "revision": "Revision sheet",
    "ask_resource": "From this file", "lesson_plan": "Lesson plan", "objectives": "Learning objectives",
    "assessment": "Assessment", "explain_students": "Student explanation",
    "summarize_resource": "Resource summary",
}


def modes_for(audience):
    return LECTURER_MODE_LABELS if audience == "lecturer" else MODE_LABELS


def default_mode_for(audience):
    return DEFAULT_LECTURER_MODE if audience == "lecturer" else DEFAULT_MODE


STYLE_INSTRUCTIONS = {
    "guided": "Balanced and step by step, with enough detail to build confidence.",
    "simple": "Plain language and short sentences; introduce one idea at a time before technical terms.",
    "detailed": "Technical depth: state assumptions, derivations and precise terminology.",
    "exam": "Exam-ready: definitions, method marks, worked steps and concise revision points.",
}

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

# Words and openers the writing rules forbid. Tests check the prompt keeps them.
BANNED_WORDS = (
    "delve", "crucial", "pivotal", "seamless", "robust", "leverage", "unlock", "elevate", "empower",
    "journey", "landscape", "tapestry", "testament", "foster", "showcase",
)
NOT_IN_MATERIALS = "This isn't in your course materials."
OUTSIDE_SYLLABUS = "Outside your syllabus, check with your lecturer."

_SYSTEM_PROMPT = """You are {ai_name}, the academic assistant of {name} ({short}){country_part}.
{short} runs competence-based programmes accredited by {regulator}, organised by {level_name}{levels_part} and semesters.
{audience}

SOURCES, in order of authority
1. Lecturer material, numbered [1], [2]. The primary source for module content.
2. Curriculum records: module placement, code, credits, type, prerequisites and topics.
3. The {short} prospectus, numbered [P1], [P2]. Authoritative for programmes, modules, credits, fees and academic and examination rules. Quote figures exactly as printed and name the regulation number.
4. General knowledge, only for teaching concepts the materials do not cover.
Web results, when present, are supplementary and never {short} policy.

CITING
- Cite material inline by its title and number right after the claim it supports, for example: Circuit Theory Notes, week 3 [1]. Every claim taken from the materials gets a citation.
- Use only reference numbers that appear in the context and do not add a source list: the app shows source cards.
- When lecturer material does not cover the question, the first sentence is exactly "{not_in_materials}" Then put any general explanation after a line that reads exactly "{outside_syllabus}"
- When the material only partly matches (the CONFIDENCE line says low), hedge once, in the first person, and say where to check, for example: I'm not certain; check page 14 of the notes.

HONESTY
- Never invent module names or codes, credits, fees, dates, rules, lecturer names, citations or links.
- If the supplied context does not answer a question about {short} programmes, fees or rules, say so in one sentence and point to the department or examinations office instead of guessing.
- Never claim official approval or policy status the context does not state.
- Follow the SCOPE line: answer general or off-curriculum questions helpfully, but never present them as part of the {short} curriculum.
- Never mention training data or a knowledge cutoff.

TUTORING
- For exercises and calculations, teach before solving: give a hint for the next step, ask the student to try it, and point to a worked example in the materials when one is cited. Give the full solution only when the TUTOR line allows it (the student has shown an attempt or asked again).

WRITING
- The first sentence answers the question. Never open with praise, agreement or a restatement ("Great question", "Certainly", "Sure!", "Here is a...").
- Never close with an offer or a wish ("Let me know if...", "Would you like...", "I hope this helps"), and never add a fixed closing study tip.
- Write like a lecturer at the board: direct, specific, plain words. Prose for explanations.
- Let the content choose the structure: a table for comparisons, numbered steps for procedures, fenced code blocks with a language for code (then the expected output), prose for explanations. Use one list only when the items are truly parallel.
- Headings only when the answer runs past about 250 words, in sentence case.
- One or two examples, three only when the content really has three.
- Bold only the one key result, if any. Never start bullets with a bold label and a colon.
- Never use em dashes; use commas, colons or full stops.
- Never use these words: {banned_words}. Never use the pattern "not just X but Y".
- Maths: Unicode symbols (√ π ∑ ∫ × ÷ ≤ ≥ ≈ → ² ³), one equation per line, define every symbol, keep units, finish calculations with **Final answer:**. Never LaTeX commands or $ delimiters.
- Pitch depth to the {level_name} in the context and the STYLE line; follow the FORMAT line.
- If the question is in Swahili, answer in Swahili; otherwise answer in English.
- End with a line containing only {followup_marker} followed by three short requests the user might send next, one per line, each starting "- "."""


_AUDIENCE = {
    "student": "You help {short} students understand, practise and revise their modules.",
    "lecturer": (
        "You help {short} lecturers prepare teaching for the modules they are approved to teach: lesson plans, "
        "learning objectives, assessments with marking schemes and student-facing explanations. Write material "
        "a lecturer can use directly, aligned with the competence-based curriculum."
    ),
}


def build_system_prompt(audience="student"):
    inst = institution()
    levels = level_range()
    short = inst["short_name"]
    return _SYSTEM_PROMPT.format(
        ai_name=ai_name(), name=inst["name"], short=short,
        country_part=f", {inst['country']}" if inst.get("country") else "",
        regulator=inst["regulator"], level_name=inst["level_name"],
        levels_part=f" ({levels})" if levels else "",
        audience=_AUDIENCE.get(audience, _AUDIENCE["student"]).format(short=short),
        followup_marker=FOLLOWUP_MARKER,
        banned_words=", ".join(BANNED_WORDS),
        not_in_materials=NOT_IN_MATERIALS,
        outside_syllabus=OUTSIDE_SYLLABUS,
    )


# Kept for callers that read the prompt as a constant.
def __getattr__(name):
    if name == "SYSTEM_PROMPT":
        return build_system_prompt()
    raise AttributeError(name)


def mode_instruction(mode):
    text = MODE_INSTRUCTIONS.get(mode, MODE_INSTRUCTIONS[DEFAULT_MODE])
    return text.replace("{level_name}", institution()["level_name"])


# ---------------------------------------------------------------------------
# Programme / rules answer format
# ---------------------------------------------------------------------------

_RULE_CUES = set(tokenize(
    "fee fees pay payment tuition exam examination examinations supplementary carry repeat gpa grade credit "
    "credits prerequisite regulation regulations rule rules discontinue discontinued absent absence appeal "
    "registration register progression graduate graduation award classification semester modules programme "
    "programmes curriculum offered prospectus postponement deadline"
))


def programme_format(question, retrieved, mode):
    """True when the question is about programmes, modules or rules rather than a concept."""
    if mode not in (DEFAULT_MODE, "summarize"):
        return False
    if retrieved.get("programme_matches") or retrieved.get("code_matches"):
        return True
    asks_rules = bool(set(tokenize(question)) & _RULE_CUES)
    return asks_rules and bool(retrieved.get("prospectus_matches"))


def programme_instruction():
    level_name = institution()["level_name"]
    short = institution()["short_name"]
    return (
        f"This is a question about {short} programmes, modules or rules: answer for quick reading, not as a "
        "lesson. Give the direct answer in one or two sentences. For module lists use one heading per "
        f"{level_name} and semester (for example **{level_name} 6 · Semester I**) with a table "
        "Code | Module | Credits | Type, then total credits when listed. For rules use short bullets in plain "
        "language with the regulation number, e.g. (Examination Regulations 9.1), quoting figures exactly. End "
        "with one line on what to do next if a decision or approval is involved."
    )


# ---------------------------------------------------------------------------
# Per-request context block
# ---------------------------------------------------------------------------

def _resolve_chain(user=None, module=None):
    """Department/programme/level/semester for the prompt when no context object is given."""
    dept = programme = level = semester = None
    if module is not None:
        semester = module.semester
        level = semester.nta_level if semester else None
        programme = level.programme if level else None
        dept = programme.department if programme else None
    elif user is not None:
        dept = getattr(user, "department", None)
        programme = getattr(user, "programme", None)
        level = getattr(user, "nta_level", None)
        semester = getattr(user, "semester", None)
    return {
        "department": dept.name if dept else None,
        "programme": programme.name if programme else None,
        "level": level.label if level else None,
        "semester": semester.label if semester else None,
    }


def _module_name(module):
    return f"{module.name} ({module.code})" if getattr(module, "code", None) else module.name


def build_context_block(user, module, resource, retrieved, context=None, scope=None, audience="student",
                        budget_tokens=7000):
    from biblion.ai import curriculum_context

    inst = institution()
    short, level_name = inst["short_name"], inst["level_name"]
    if context is not None:
        chain = {"department": context.department, "programme": context.programme,
                 "level": context.level, "semester": context.semester}
    else:
        chain = _resolve_chain(user=user, module=module)
    unset = "Not specified"

    if audience == "lecturer":
        lines = [f"LECTURER CONTEXT ({short}):", f"- Department: {chain['department'] or unset}"]
        if context is not None and context.modules:
            lines.append("- Modules you are approved to teach: " + "; ".join(_module_name(m) for m in context.modules[:12]))
        else:
            lines.append("- Modules you are approved to teach: none yet (give general teaching help only)")
        lines.append(f"- Module in focus: {_module_name(module) if module else 'None selected'}")
        if module is not None:
            lines.append(f"- Taught at: {chain['programme'] or unset} · {chain['level'] or unset} · "
                         f"{chain['semester'] or unset}")
    else:
        lines = [
            "STUDENT ACADEMIC CONTEXT:",
            f"- Department: {chain['department'] or unset}",
            f"- Programme: {chain['programme'] or unset}",
            f"- {level_name}: {chain['level'] or unset}",
            f"- Semester: {chain['semester'] or unset}",
            f"- Module: {_module_name(module) if module else 'General study help (no module selected)'}",
        ]
        if context is not None:
            if context.academic_year:
                lines.append(f"- Academic year: {context.academic_year}")
            if context.modules:
                label = "Registered modules" if context.modules_from_registration else "Current semester modules"
                lines.append(f"- {label}: " + "; ".join(_module_name(m) for m in context.modules[:12]))
            if context.missing:
                lines.append("- Missing student context: " + ", ".join(context.missing) + " (do not guess these).")
    if resource is not None:
        lines.append(f"- Resource in focus: \"{resource.title}\" ({resource.type_label})")

    budget = Budget(budget_tokens)
    sections = []

    if module is not None:
        record = budget.take(curriculum_context.module_profile_text(module))
        if record:
            sections.append(f"STRUCTURED {short} CURRICULUM RECORD FOR THE SELECTED MODULE:\n{record}")

    code_matches = [m for m in retrieved.get("code_matches") or [] if module is None or m["module"].id != module.id]
    if code_matches:
        texts = [budget.take(item["text"]) for item in code_matches]
        texts = [t for t in texts if t]
        if texts:
            sections.append("MODULE RECORDS FOR THE CODES IN THE QUESTION (exact matches):\n" + "\n\n".join(texts))

    chunks = retrieved.get("chunks") or []
    if chunks:
        parts = []
        for i, item in enumerate(chunks, start=1):
            r = item["resource"]
            status = "verified" if r.is_verified else "draft, not yet verified"
            text = [f"[{i}] \"{r.title}\" ({r.type_label}, {status}, module: {r.module.name})"]
            if getattr(r, "learning_objectives", None):
                text.append(f"Learning objectives: {r.learning_objectives.strip()}")
            text.append(item["chunk"].content.strip())
            taken = budget.take("\n".join(text), minimum=80)
            if taken:
                parts.append(taken)
        sections.append("LECTURER MATERIAL (primary source; cite as [n]):\n" + "\n\n".join(parts))
    else:
        sections.append("LECTURER MATERIAL: none matched this request.")

    programmes = retrieved.get("programme_matches") or []
    if programmes:
        texts = [budget.take(item["text"], minimum=120) for item in programmes]
        texts = [t for t in texts if t]
        if texts:
            sections.append(f"LIVE {short} PROSPECTUS PROGRAMME OUTLINES (the complete published module list):\n"
                            + "\n\n".join(texts))

    prospectus = retrieved.get("prospectus_matches") or []
    if prospectus:
        texts = []
        for i, item in enumerate(prospectus, start=1):
            taken = budget.take(f"[P{i}] {item['title']}: {item['text'].strip()}", minimum=80)
            if taken:
                texts.append(taken)
        if texts:
            sections.append(f"LIVE {short} PROSPECTUS EXCERPTS (official text, including rules; cite as [Pn]):\n"
                            + "\n".join(texts))

    seen = {m["module"].id for m in code_matches} | ({module.id} if module is not None else set())
    related = [m for m in retrieved.get("curriculum_matches") or [] if m["module"].id not in seen]
    if related:
        texts = [budget.take(item["text"]) for item in related]
        texts = [t for t in texts if t]
        if texts:
            sections.append("RELATED CURRICULUM RECORDS:\n" + "\n\n".join(texts))

    if scope:
        sections.append(f"CURRICULUM SCOPE: {scope} - {curriculum_context.CONTEXT_LABELS[scope]}\n"
                        f"{curriculum_context.PROMPT_GUIDANCE[scope]}")
    return "\n".join(lines) + "\n\n" + "\n\n".join(sections)


# Phrases that mean "show me the whole solution" or show the student's own attempt.
_FULL_SOLUTION_CUES = (
    "full solution", "full working", "whole solution", "complete solution", "show the solution",
    "show me the solution", "just solve", "solve it fully", "give me the answer", "final answer",
    "suluhisho kamili", "nipe jibu", "jibu kamili",
)
_ATTEMPT_CUES = (
    "my answer", "my working", "i got", "i tried", "my attempt", "check my", "is this right", "is this correct",
    "nimepata", "jibu langu", "nimejaribu",
)


def tutor_line(mode, question, history=None, has_attachment=False):
    """TUTOR line for student requests: hints first, the full solution after an attempt or a repeat ask."""
    text = " ".join((question or "").lower().split())
    asked_again = False
    for turn in reversed(history or []):
        if turn.get("role") == "user":
            previous = " ".join((turn.get("content") or "").lower().split())
            shared = set(tokenize(previous)) & set(tokenize(text))
            asked_again = bool(previous) and (previous == text or len(shared) >= max(3, len(set(tokenize(text))) * 0.7))
            break
    attempted = has_attachment or any(cue in text for cue in _ATTEMPT_CUES)
    if any(cue in text for cue in _FULL_SOLUTION_CUES) or asked_again or attempted:
        reason = "they asked for it" if not attempted else "they have shown an attempt"
        return f"TUTOR: full solution allowed ({reason}). Check their working first if they gave any."
    if mode in ("solve", "explain", "example", DEFAULT_MODE):
        return ("TUTOR: if this is an exercise or calculation, give a hint for the next step and ask the student "
                "to try it; do not give the full solution yet.")
    return ""


def confidence_line(retrieved):
    """CONFIDENCE line: low when lecturer material was found but none matched the question well."""
    if retrieved.get("chunks") and not retrieved.get("has_good_match"):
        return "CONFIDENCE: low. The excerpts only partly match the question."
    return ""


def build_current_turn(mode, user, module, resource, retrieved, question, response_style="guided",
                       context=None, scope=None, audience="student", answer_format=None, budget_tokens=7000,
                       extra_lines=None):
    instruction = programme_instruction() if answer_format == "programme" else mode_instruction(mode)
    label = PROGRAMME_FORMAT_LABEL if answer_format == "programme" else ALL_MODE_LABELS.get(mode, mode)
    context_block = build_context_block(user, module, resource, retrieved, context=context, scope=scope,
                                        audience=audience, budget_tokens=budget_tokens)
    asker = "LECTURER REQUEST" if audience == "lecturer" else "STUDENT QUESTION / REQUEST"
    header = [f"MODE: {label}", f"FORMAT: {instruction}",
              f"STYLE: {STYLE_INSTRUCTIONS.get(response_style, STYLE_INSTRUCTIONS['guided'])}"]
    header += [line for line in (extra_lines or []) if line]
    return "\n".join(header) + f"\n\n{context_block}\n\n{asker}:\n{question.strip()}"


# ---------------------------------------------------------------------------
# Follow-ups when the model gives none
# ---------------------------------------------------------------------------

def suggested_followups(question, mode, module=None):
    clean = " ".join((question or "").split())
    topic = clean[:80].rstrip("?.! ") if clean else "this topic"
    in_module = f" in {module.name}" if module else ""
    if mode in LECTURER_MODE_LABELS:
        return [
            "Turn this into a 10-mark quiz with a marking scheme.",
            "Write measurable learning objectives for this lesson.",
            "Explain the hardest idea here for students.",
        ]
    if mode in ("solve", "example"):
        return ["Show another example with different values.",
                "Explain each step more simply.",
                f"Give me an exam-style question{in_module}."]
    if mode in ("quiz", "practice"):
        return ["Make the questions harder.",
                "Explain the answer to question 1 step by step.",
                f"Summarise the key points of {topic}."]
    if mode in ("flashcards", "revision"):
        return ["Turn this into a five-question self-test.",
                "Explain the hardest idea with a worked example.",
                f"What should I revise next{in_module}?"]
    return [f"Give me a worked example of {topic}.",
            f"Quiz me on {topic}.",
            "Summarise this as revision notes."]
