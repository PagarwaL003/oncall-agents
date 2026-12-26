"""BM25 search over runbook and postmortem sections. No dependencies, no embeddings: the corpus is
a few dozen sections, and the words an on-call engineer searches for (service names, error
messages, alert names) are exact words in the text."""

from __future__ import annotations

import math
import re
from collections import Counter

from .library import Doc, Section, sections

K1 = 1.5
B = 0.75
MAX_PER_DOC = 2

_TOKEN = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")
_STOP = frozenset(
    "a an and are as at be by can do does for from has have how if in into is it its no not of on or "
    "so that the then there this to was were what when where which who why will with you your".split()
)


def stem(word: str) -> str:
    """Crude suffix stripping so 'timeouts', 'restarting' and 'failed' match 'timeout', 'restart'
    and 'fail'. It runs on both the query and the text, so its mistakes cancel out."""
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 4:
        return word[:-1]
    return word


def tokens(text: str) -> list[str]:
    out = []
    for token in _TOKEN.findall(text.lower()):
        if "_" in token:  # PAYMENT_PROVIDER_TIMEOUT_MS matches itself and its words
            out.append(token)
            out += [part for part in token.split("_") if len(part) > 1 and part not in _STOP]
        elif len(token) > 1 and token not in _STOP:
            out.append(token)
    return [stem(t) for t in out]


class Index:
    def __init__(self, docs: list[Doc]) -> None:
        self.sections: list[Section] = [s for doc in docs for s in sections(doc)]
        # The title counts twice and the heading once more, so a runbook about 'redis' ranks
        # above a passing mention of redis elsewhere.
        self.counts = [
            Counter(tokens(f"{s.doc.name} {s.doc.title} {s.doc.title} {s.heading} {s.text}")) for s in self.sections
        ]
        self.lengths = [sum(c.values()) for c in self.counts]
        self.avg_length = (sum(self.lengths) / len(self.lengths)) if self.lengths else 1.0
        self.df = Counter(term for c in self.counts for term in c)

    def search(self, query: str, limit: int) -> list[tuple[float, Section]]:
        terms = set(tokens(query))
        n = len(self.sections)
        scored = []
        for i, counts in enumerate(self.counts):
            score = 0.0
            for term in terms:
                f = counts.get(term)
                if not f:
                    continue
                idf = math.log(1 + (n - self.df[term] + 0.5) / (self.df[term] + 0.5))
                score += idf * f * (K1 + 1) / (f + K1 * (1 - B + B * self.lengths[i] / self.avg_length))
            if score > 0:
                scored.append((score, i))
        scored.sort(key=lambda item: (-item[0], item[1]))
        out: list[tuple[float, Section]] = []
        per_doc: Counter[str] = Counter()
        for score, i in scored:
            section = self.sections[i]
            if per_doc[section.doc.name] >= MAX_PER_DOC:
                continue
            per_doc[section.doc.name] += 1
            out.append((score, section))
            if len(out) >= limit:
                break
        return out


def snippet(text: str, query: str, width: int = 280) -> str:
    """A window of the text around the first query word it contains."""
    # Tables flatten to their cells: drop the pipes and the |---|---| separator rows.
    flat = " ".join(re.sub(r"(?m)^\|?[\s|:-]*-{3,}[\s|:-]*$", " ", text).replace("|", " ").split())
    lowered = flat.lower()
    hits = [lowered.find(word) for word in re.findall(r"[a-z0-9_]{3,}", query.lower())]
    first = min((h for h in hits if h >= 0), default=0)
    start = max(0, first - width // 4)
    piece = flat[start : start + width]
    return ("..." if start else "") + piece + ("..." if start + width < len(flat) else "")
