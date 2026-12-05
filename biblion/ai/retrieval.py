"""Retrieval for Biblion AI: BM25 over lecturer resource chunks, exact module
code lookup, passage de-duplication and a token budget for the prompt.

Deliberately dependency-free (no embeddings or vector store): the corpus is a
single institution's lecturer material and prospectus, where lexical ranking
with sensible boosts is accurate, explainable and cheap.
"""

from __future__ import annotations

import math
import re
from collections import Counter

_STOPWORDS = set("""
a an the is are was were be been being of in on at to for with and or but
if then else than so such this that these those it its as by from into
about over under above below more most some any no not do does did can
could should would may might will shall i you he she we they them his her
their our your my me us what which who whom where when why how
""".split())

_SUFFIXES = ("ments", "ment", "tion", "ions", "ing", "ers", "er", "ed", "es", "s")


def tokenize(text):
    """Lower-case content words with a compact stemmer ("controllers" ~ "controller")."""
    tokens = []
    for word in re.findall(r"[a-zA-Z0-9]+", (text or "").lower()):
        if len(word) <= 2 or word in _STOPWORDS:
            continue
        for suffix in _SUFFIXES:
            if word.endswith(suffix) and len(word) - len(suffix) >= 4:
                word = word[:-len(suffix)]
                break
        tokens.append(word)
    return tokens


# ---------------------------------------------------------------------------
# Module codes ("ETU 07101", "EEU-08203", "eet07102")
# ---------------------------------------------------------------------------

_CODE_PATTERN = re.compile(r"\b([A-Za-z]{2,5})[\s\-_]?(\d{4,6}[A-Za-z]?)\b")


def normalise_code(code):
    return re.sub(r"[\s\-_]", "", code or "").upper()


_NOT_CODE_PREFIXES = {"for", "and", "the", "in", "on", "at", "of", "to", "by", "from", "since", "until",
                      "year", "years", "level", "nta", "sem", "page", "room", "lab", "ref", "no", "id", "tel"}


def detect_module_codes(text):
    """Module-code-shaped strings in a question, normalised (``ETU07101``)."""
    seen = []
    for letters, digits in _CODE_PATTERN.findall(text or ""):
        if letters.lower() in _NOT_CODE_PREFIXES:
            continue
        code = (letters + digits).upper()
        if code not in seen:
            seen.append(code)
    return seen[:6]


def modules_by_code(text):
    """Live module records whose code appears in the question, in question order."""
    codes = detect_module_codes(text)
    if not codes:
        return []
    from sqlalchemy import func
    from biblion.models import Module

    normalised = func.upper(func.replace(func.replace(func.replace(Module.code, " ", ""), "-", ""), "_", ""))
    rows = (Module.query.filter(normalised.in_(codes), Module.publication_status == "published",
                                Module.is_active.is_(True)).limit(12).all())
    rows.sort(key=lambda m: codes.index(normalise_code(m.code)) if normalise_code(m.code) in codes else 99)
    return rows


# ---------------------------------------------------------------------------
# BM25 over lecturer resource chunks
# ---------------------------------------------------------------------------

BM25_K1 = 1.4
BM25_B = 0.75


def _resource_metadata_text(r):
    topic_title = r.topic.title if getattr(r, "topic", None) is not None else ""
    return " ".join(part for part in (
        r.title, r.description or "", getattr(r, "learning_objectives", None) or "", topic_title,
    ) if part)


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def collect_candidates(module=None, resource=None, extra_resources=None, context=None, allowed=None,
                       owner_id=None):
    """Resources to search, with a weight each.

    ``allowed`` (a set of module ids) limits the scope, e.g. to the modules a
    lecturer teaches. Unverified material is only searched when it belongs to
    ``owner_id`` (a lecturer working with their own drafts).
    """
    candidates, weights = [], {}

    def usable(r):
        if r is None or r in candidates:
            return False
        if allowed is not None and r.module_id not in allowed:
            return False
        return r.is_verified or (owner_id is not None and r.uploaded_by_id == owner_id)

    def add(r, weight):
        if usable(r):
            candidates.append(r)
            weights[r.id] = weight

    if resource is not None:
        add(resource, 1.0)
    if module is not None:
        for r in module.resources:
            add(r, 1.0)
    for r in extra_resources or []:
        add(r, 0.85)
    if context is not None:
        # The user's other current modules. Without a selected module they are
        # the natural scope, so they are not down-weighted.
        secondary_weight = 0.85 if module is not None else 1.0
        for other in context.modules:
            if module is not None and other.id == module.id:
                continue
            for r in other.resources:
                add(r, secondary_weight)
    return candidates, weights


def rank_chunks(query, candidates, weights, resource=None, top_k=4, per_resource=2):
    """BM25-rank every chunk of ``candidates`` and return the best distinct passages.

    Returns ``(chunks, has_good_match)`` where chunks are
    ``{"resource", "chunk", "score", "terms"}`` dicts.
    """
    query_tokens = tokenize(query)
    query_set = set(query_tokens)
    if not query_set or not candidates:
        return [], False

    pairs = [(r, c) for r in candidates for c in r.chunks]
    if not pairs:
        return [], False

    term_counts, lengths, doc_freq = [], [], Counter()
    for _, c in pairs:
        counts = Counter(tokenize(c.content))
        term_counts.append(counts)
        lengths.append(sum(counts.values()) or 1)
        for term in query_set & counts.keys():
            doc_freq[term] += 1
    n_docs = len(pairs)
    avg_len = sum(lengths) / n_docs

    def idf(term):
        return math.log(1 + (n_docs - doc_freq[term] + 0.5) / (doc_freq[term] + 0.5))

    metadata = {r.id: set(tokenize(_resource_metadata_text(r))) for r in candidates}
    total_idf = sum(idf(t) for t in query_set) or 1.0

    scored = []
    for (r, c), counts, length in zip(pairs, term_counts, lengths):
        matched = query_set & counts.keys()
        if not matched:
            continue
        score = 0.0
        for term in matched:
            tf = counts[term]
            score += idf(term) * tf * (BM25_K1 + 1) / (tf + BM25_K1 * (1 - BM25_B + BM25_B * length / avg_len))
        # A match in a resource title, description, learning objectives or
        # topic is a strong signal in a short academic corpus.
        title_terms = query_set & metadata[r.id]
        score += 0.6 * sum(idf(t) for t in title_terms)
        coverage = sum(idf(t) for t in matched | title_terms) / total_idf
        if resource is not None and r.id == resource.id:
            score *= 1.5
        score *= weights.get(r.id, 1.0)
        scored.append({"resource": r, "chunk": c, "score": score, "terms": len(matched | title_terms),
                       "coverage": coverage, "tokens": set(counts)})

    scored.sort(key=lambda item: item["score"], reverse=True)

    picked, per = [], Counter()
    for item in scored:
        if per[item["resource"].id] >= per_resource:
            continue
        # Near-identical passages (re-uploads, overlapping chunks) add nothing.
        if any(_jaccard(item["tokens"], other["tokens"]) >= 0.8 for other in picked):
            continue
        picked.append(item)
        per[item["resource"].id] += 1
        if len(picked) >= top_k:
            break

    # Confidence: several query words, or most of a short query's meaning,
    # must be present. One coincidental shared word is not enough evidence to
    # call the answer grounded in lecturer material.
    best = picked[0] if picked else None
    has_good_match = bool(best) and (
        (best["terms"] >= 2 and best["coverage"] >= 0.3) or (best["terms"] >= 1 and best["coverage"] >= 0.6)
    )
    chunks = [{"resource": item["resource"], "chunk": item["chunk"], "score": round(item["score"], 2),
               "terms": item["terms"]} for item in picked]
    return chunks, has_good_match


def unique_sources(chunks_out, limit=3):
    seen, sources = set(), []
    for item in chunks_out:
        r = item["resource"]
        if r.id in seen:
            continue
        seen.add(r.id)
        sources.append(r)
        if len(sources) >= limit:
            break
    return sources


# ---------------------------------------------------------------------------
# Token budget
# ---------------------------------------------------------------------------

def estimate_tokens(text):
    """Rough token count (about four characters per token for English text)."""
    return max(1, len(text or "") // 4)


class Budget:
    """Spend a fixed token allowance on prompt sections in priority order."""

    def __init__(self, tokens):
        self.remaining = max(0, int(tokens))

    def take(self, text, minimum=40):
        """Return ``text`` (trimmed on a line boundary if needed) or "" when spent."""
        if not text:
            return ""
        cost = estimate_tokens(text)
        if cost <= self.remaining:
            self.remaining -= cost
            return text
        if self.remaining < minimum:
            return ""
        allowed_chars = self.remaining * 4
        cut = text[:allowed_chars]
        newline = cut.rfind("\n")
        if newline > allowed_chars // 2:
            cut = cut[:newline]
        self.remaining = 0
        return cut.rstrip() + "\n[…trimmed]"
