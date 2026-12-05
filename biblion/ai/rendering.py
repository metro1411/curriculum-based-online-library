"""Sanitised rendering of Biblion AI answers: Markdown, readable maths,
quiz answer keys, marking schemes, flashcards and suggested follow-ups."""

from __future__ import annotations

import html
import re

import bleach
import markdown as md_lib

from biblion.ai.prompts import (
    ALL_MODE_LABELS, ANSWER_LABELS, ANSWER_MARKER, DEFAULT_MODE, FOLLOWUP_MARKER, OUTSIDE_SYLLABUS,
)

_ALLOWED_TAGS = [
    "p", "br", "strong", "em", "ul", "ol", "li", "h1", "h2", "h3", "h4",
    "blockquote", "code", "pre", "a", "details", "summary", "table",
    "thead", "tbody", "tr", "th", "td", "hr", "span", "sup", "sub", "div",
]
def _code_class(tag, name, value):
    """Keep only the fenced-code language class so code blocks can show their language."""
    return name == "class" and bool(re.fullmatch(r"language-[A-Za-z0-9_+\-]{1,30}", value or ""))


_ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "code": _code_class,
    "span": ["class"],
    "div": ["class"],
    "details": ["class"],
    "summary": ["class"],
}

_MATH_REPLACEMENTS = {
    r"\cdot": "×", r"\times": "×", r"\div": "÷", r"\pm": "±",
    r"\leq": "≤", r"\le": "≤", r"\geq": "≥", r"\ge": "≥",
    r"\neq": "≠", r"\approx": "≈", r"\lt": "<", r"\gt": ">",
    r"\infty": "∞", r"\theta": "θ", r"\omega": "ω", r"\alpha": "α",
    r"\beta": "β", r"\gamma": "γ", r"\delta": "δ", r"\lambda": "λ",
    r"\mu": "μ", r"\pi": "π", r"\phi": "φ", r"\sigma": "σ",
    r"\Delta": "Δ", r"\Sigma": "Σ", r"\sum": "∑", r"\int": "∫",
    r"\rightarrow": "→", r"\to": "→", r"\Rightarrow": "⇒",
    r"\degree": "°",
}


def _math_html(expression, block=False):
    """Safely format a broad, readable subset of lecturer/AI LaTex.

    This intentionally prioritises legibility over pretending to be a full
    TeX engine. Unsupported commands are converted to plain readable text,
    rather than leaking raw LaTex into a student's answer.
    """
    raw_value = (expression or "").strip()
    matrices = {}

    def render_matrix(match):
        matrix_type = match.group(1)
        rows = [row.strip() for row in re.split(r"\\\\", match.group(2)) if row.strip()]
        if not rows or len(rows) > 12:
            return match.group(0)
        cells = [row.split("&") for row in rows]
        if max((len(row) for row in cells), default=0) > 12:
            return match.group(0)
        token = f"BIBLIONMATRIX{len(matrices)}TOKEN"
        rendered_rows = []
        for row in cells:
            rendered_cells = "".join(
                f'<span class="math-matrix__cell">{_math_html(cell.strip())}</span>'
                for cell in row
            )
            rendered_rows.append(f'<span class="math-matrix__row">{rendered_cells}</span>')
        matrices[token] = (
            f'<span class="math-matrix math-matrix--{matrix_type}" role="math">'
            + "".join(rendered_rows)
            + "</span>"
        )
        return token

    raw_value = re.sub(
        r"\\begin\{(bmatrix|pmatrix|matrix)\}(.+?)\\end\{\1\}",
        render_matrix,
        raw_value,
        flags=re.S,
    )
    value = html.escape(raw_value)
    for source, target in _MATH_REPLACEMENTS.items():
        value = value.replace(source, target)

    # Resolve simple fractions and square roots repeatedly so common nested
    # forms remain readable instead of exposing the original command.
    def read_group(text, start):
        if start >= len(text) or text[start] != "{":
            return None, start
        depth = 0
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    return text[start + 1:index], index + 1
        return None, start

    def replace_fractions(text):
        output = []
        index = 0
        while index < len(text):
            match = re.search(r"\\d?frac", text[index:])
            if not match:
                output.append(text[index:])
                break
            command_start = index + match.start()
            command_end = index + match.end()
            numerator, after_numerator = read_group(text, command_end)
            denominator, after_denominator = read_group(text, after_numerator)
            if numerator is None or denominator is None:
                output.append(text[index:command_end])
                index = command_end
                continue
            output.append(text[index:command_start])
            output.append(
                '<span class="fraction"><span>' + numerator + "</span><span>" + denominator + "</span></span>"
            )
            index = after_denominator
        return "".join(output)

    root_pattern = re.compile(r"\\sqrt(?:\[([^\]]+)\])?\{([^{}]+)\}")
    for _ in range(4):
        updated = replace_fractions(value)
        updated = root_pattern.sub(
            lambda match: ("<sup>" + match.group(1) + "</sup>√(" + match.group(2) + ")")
            if match.group(1) else "√(" + match.group(2) + ")", updated
        )
        if updated == value:
            break
        value = updated

    value = re.sub(r"\\(?:text|mathrm|operatorname)\{([^{}]*)\}", r"\1", value)
    script_base = r"([A-Za-z0-9Σ∑∫)])"
    # Handle a base with both scripts before inserting tags, otherwise the
    # first tag would separate the base from its second script.
    value = re.sub(
        script_base + r"_\{([^{}]+)\}\^\{([^{}]+)\}",
        r"\1<sub>\2</sub><sup>\3</sup>",
        value,
    )
    value = re.sub(
        script_base + r"\^\{([^{}]+)\}_\{([^{}]+)\}",
        r"\1<sup>\2</sup><sub>\3</sub>",
        value,
    )
    value = re.sub(script_base + r"\^\{([^{}]+)\}", r"\1<sup>\2</sup>", value)
    value = re.sub(script_base + r"_\{([^{}]+)\}", r"\1<sub>\2</sub>", value)
    value = re.sub(script_base + r"\^([A-Za-z0-9+\-=]+)", r"\1<sup>\2</sup>", value)
    value = re.sub(script_base + r"_([A-Za-z0-9+\-=]+)", r"\1<sub>\2</sub>", value)
    value = value.replace("\\left", "").replace("\\right", "")
    value = value.replace("{", "").replace("}", "")
    value = re.sub(r"\\([A-Za-z]+)", r"\1", value)
    for token, matrix_html in matrices.items():
        value = value.replace(token, matrix_html)
    tag = "div" if block else "span"
    class_name = "math-expression math-expression--block" if block else "math-expression"
    return f'<{tag} class="{class_name}">{value}</{tag}>'


def _replace_math(text):
    def replace_outside_code(section):
        section = re.sub(r"\$\$(.+?)\$\$", lambda m: _math_html(m.group(1), block=True), section, flags=re.S)
        section = re.sub(r"\\\[(.+?)\\\]", lambda m: _math_html(m.group(1), block=True), section, flags=re.S)
        section = re.sub(r"\\\((.+?)\\\)", lambda m: _math_html(m.group(1)), section, flags=re.S)
        section = re.sub(r"(?<!\\)\$([^$\n]+)\$", lambda m: _math_html(m.group(1)), section)
        # If a model omits delimiters around legacy TeX, convert the most
        # common educational forms instead of showing commands to students.
        section = re.sub(
            r"\\begin\{(?:bmatrix|pmatrix|matrix)\}.+?\\end\{(?:bmatrix|pmatrix|matrix)\}",
            lambda m: _math_html(m.group(0), block=True),
            section,
            flags=re.S,
        )
        section = re.sub(
            r"\\(?:d?frac)\{[^{}\n]+\}\{[^{}\n]+\}|\\sqrt(?:\[[^\]]+\])?\{[^{}\n]+\}",
            lambda m: _math_html(m.group(0)),
            section,
        )
        for source, target in _MATH_REPLACEMENTS.items():
            section = section.replace(source, target)
        return section

    parts = re.split(r"(```.*?```)", text or "", flags=re.S)
    return "".join(part if part.startswith("```") else replace_outside_code(part) for part in parts)


_CITE = re.compile(r"\[(P?\d{1,2})\]")
_CITE_TOKEN = "BIBLIONCITE{}X"


def _mark_citations(text):
    """Swap [1] / [P1] outside code for tokens that survive Markdown and sanitising."""
    parts = re.split(r"(```.*?```|`[^`\n]+`)", text or "", flags=re.S)
    return "".join(part if part.startswith("`") else _CITE.sub(lambda m: _CITE_TOKEN.format(m.group(1)), part)
                   for part in parts)


def _cite_html(ref, citations):
    info = (citations or {}).get(ref) or {}
    title = html.escape(info.get("title") or ("Prospectus" if ref.startswith("P") else f"Source {ref}"), quote=True)
    label = html.escape(ref)
    url = info.get("url") or ""
    if url.startswith("/") and not url.startswith("//"):
        return (f'<a class="ai-cite" href="{html.escape(url, quote=True)}" title="{title}" '
                f'target="_blank" rel="noopener">{label}</a>')
    return f'<span class="ai-cite" title="{title}">{label}</span>'


def render_markdown(text, citations=None):
    html_text = md_lib.markdown(_replace_math(_mark_citations(text or "")),
                                extensions=["fenced_code", "tables", "nl2br"])
    clean = bleach.clean(html_text, tags=_ALLOWED_TAGS, attributes=_ALLOWED_ATTRS, strip=True)
    clean = re.sub(r"BIBLIONCITE(P?\d{1,2})X", lambda m: _cite_html(m.group(1), citations), clean)
    clean = re.sub(r"<p>(?:<(?:strong|em)>)?" + re.escape(html.escape(OUTSIDE_SYLLABUS)) + r"(?:</(?:strong|em)>)?</p>",
                   f'<p class="ai-aside-label">{html.escape(OUTSIDE_SYLLABUS)}</p>', clean)
    return clean.replace("<table>", '<div class="ai-table"><table>').replace("</table>", "</table></div>")


# ---------------------------------------------------------------------------
# Output filter: the writing rules, enforced when the model slips
# ---------------------------------------------------------------------------

_PRAISE_OPENER = re.compile(
    r"^\s*(?:(?:what\s+an?\s+|a\s+)?(?:great|good|excellent|interesting|nice|fantastic|brilliant)\s+"
    r"(?:question|point|idea|choice)\b[^.!?\n]*[.!?]+"
    r"|(?:certainly|sure(?:\s+thing)?|of\s+course|absolutely|okay|ok|great|swali\s+zuri)\s*[!.,:]+"
    r"|(?:i'?d\s+be\s+)?(?:happy|glad)\s+to\s+help[^.!?\n]*[.!?]+)\s*",
    re.I,
)
_HERE_IS_LINE = re.compile(r"^\s*here(?:'s|\s+is|\s+are)\b[^\n]{0,160}:\s*\n", re.I)
_OFFER = re.compile(
    r"(?:let\s+me\s+know|would\s+you\s+like|do\s+you\s+want|want\s+me\s+to|shall\s+i|should\s+i|"
    r"i\s+hope\s+(?:this|that)|hope\s+(?:this|that)\s+helps|feel\s+free|if\s+you\s+(?:have|need|want)\s+"
    r"(?:any|more|further|help|me)|happy\s+(?:studying|learning)|good\s+luck|don'?t\s+hesitate)",
    re.I,
)


def strip_filler(text):
    """Remove a leading praise/preamble line and trailing offers. Leaves code untouched."""
    value = (text or "").strip()
    for _ in range(2):
        updated = _HERE_IS_LINE.sub("", _PRAISE_OPENER.sub("", value, count=1), count=1).lstrip()
        if updated == value:
            break
        value = updated
    if value[:1].islower():
        value = value[0].upper() + value[1:]
    lines = value.split("\n")
    while lines:
        last = lines[-1].strip()
        if not last or last in ("---", "***"):
            lines.pop()
            continue
        if last.startswith("```") or last.startswith("|"):
            break
        bare = re.sub(r"^[>*_\-\s]+", "", last)
        if _OFFER.match(bare):
            lines.pop()
            continue
        sentences = re.split(r"(?<=[.!?])\s+", last)
        if len(sentences) > 1 and _OFFER.match(re.sub(r"^[*_]+", "", sentences[-1])):
            lines[-1] = lines[-1][: lines[-1].rstrip().rfind(sentences[-1])].rstrip()
            continue
        break
    return "\n".join(lines).strip()


def split_followups(raw_text):
    """Separate the model's suggested follow-ups from the answer body.

    Returns ``(answer_text, followups)``; followups is [] when none were given.
    """
    text = raw_text or ""
    if FOLLOWUP_MARKER not in text:
        return text.strip(), []
    body, _, tail = text.rpartition(FOLLOWUP_MARKER)
    followups = []
    for line in tail.splitlines():
        item = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip().strip('"')
        item = re.sub(r"[*_`]", "", item)
        if 4 <= len(item) <= 160 and item not in followups:
            followups.append(item)
    return body.strip(), followups[:3]


_KEY_TITLES = {"assessment": "Marking scheme", "quiz": "Answer key", "practice": "Answer key"}


def _answer_document(content_html, mode, format_label=None, source_note=None):
    """Wrap sanitised content in a consistent answer document labelled "<kind> · <sources>"."""
    safe_mode = mode if mode in ALL_MODE_LABELS else DEFAULT_MODE
    kind = format_label or ANSWER_LABELS.get(safe_mode) or ALL_MODE_LABELS[safe_mode]
    label = html.escape(f"{kind} · {source_note}" if source_note else kind)
    return (
        f'<article class="ai-answer-document ai-answer-document--{safe_mode}">'
        f'<header class="ai-answer-document__header"><span>{label}</span></header>'
        f'<div class="ai-answer-document__content">{content_html}</div>'
        "</article>"
    )


def _flashcards_html(raw_text):
    pattern = re.compile(
        r"\*\*Front:\*\*\s*(.+?)\s*\n+\s*\*\*Back:\*\*\s*(.+?)"
        r"(?=\n+\s*(?:#{1,4}\s*Card\s*\d+\s*)?\*\*Front:\*\*|\n+\s*#{1,4}\s|\Z)",
        flags=re.S | re.I,
    )
    cards = pattern.findall(raw_text or "")
    if not cards:
        return None
    rendered = ['<div class="study-flashcard-deck" data-flashcard-deck>']
    for index, (front, back) in enumerate(cards, start=1):
        rendered.append(
            '<article class="study-flashcard" data-flashcard>'
            '<button type="button" class="study-flashcard__surface" data-flashcard-toggle aria-expanded="false">'
            f'<span class="study-flashcard__counter">Card {index} of {len(cards)}</span>'
            '<span class="study-flashcard__face study-flashcard__front">'
            f"{render_markdown(front.strip())}"
            '<span class="study-flashcard__hint">Tap to reveal</span></span>'
            '<span class="study-flashcard__face study-flashcard__back">'
            f"{render_markdown(back.strip())}"
            '<span class="study-flashcard__hint">Tap to flip back</span></span>'
            "</button></article>"
        )
    rendered.append("</div>")
    return "".join(rendered)


def render_ai_answer(raw_text, mode, format_label=None, source_note=None, citations=None):
    """Render a model answer for display. Never returns unsanitised HTML."""
    safe_mode = mode if mode in ALL_MODE_LABELS else DEFAULT_MODE
    text, _ = split_followups(raw_text)
    if safe_mode in _KEY_TITLES and ANSWER_MARKER in text:
        before, after = text.split(ANSWER_MARKER, 1)
        body = render_markdown(before.strip(), citations)
        body += (
            '<details class="answer-key">'
            f"<summary>{_KEY_TITLES[safe_mode]}</summary>"
            f'<div class="answer-key-body">{render_markdown(after.strip(), citations)}</div>'
            "</details>"
        )
        return _answer_document(body, safe_mode, format_label, source_note)
    if safe_mode == "flashcards":
        deck = _flashcards_html(text)
        if deck:
            return _answer_document(deck, safe_mode, format_label, source_note)
    return _answer_document(render_markdown(text, citations), safe_mode, format_label, source_note)
