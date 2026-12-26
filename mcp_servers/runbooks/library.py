"""Runbooks and postmortems, read from markdown files.

Runbooks live in RUNBOOKS_DIR (default: runbooks/ in the project). Postmortems live in
POSTMORTEMS_DIR (default: the postmortems folder inside it); an evaluation run points that at a
fresh copy of that folder, so postmortems written during one run cannot give away the answer to
the next.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger(__name__)


def runbooks_dir() -> Path:
    return Path(os.environ.get("RUNBOOKS_DIR") or ROOT / "runbooks").resolve()


def postmortems_dir() -> Path:
    return Path(os.environ.get("POSTMORTEMS_DIR") or runbooks_dir() / "postmortems").resolve()


@dataclass(frozen=True)
class Doc:
    name: str  # the file name without .md: "high-error-rate", "2026-10-03-orders-disk-full"
    kind: str  # "runbook" or "postmortem"
    category: str  # the folder: "alerts", "services", "postmortems"
    title: str
    text: str  # markdown without the front matter
    meta: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Section:
    doc: Doc
    heading: str
    text: str


def split_front_matter(raw: str) -> tuple[dict[str, str], str]:
    """YAML between --- lines at the top of a file, and the rest. Front matter that is not valid
    YAML (a hand-written 'title: Payments: timeouts') is ignored, so one bad file cannot break
    every tool; the document is still served, titled by its heading."""
    if raw.startswith("---"):
        end = raw.find("\n---", 3)
        if end != -1:
            try:
                data = yaml.safe_load(raw[3:end]) or {}
            except yaml.YAMLError as exc:
                log.warning("ignoring front matter that is not valid YAML: %s", str(exc).splitlines()[0])
                data = {}
            meta = {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
            return meta, raw[end + 4 :]
    return {}, raw


def _doc(path: Path, kind: str, category: str) -> Doc:
    meta, body = split_front_matter(path.read_text(encoding="utf-8-sig"))  # -sig: Windows editors add a BOM
    heading = re.search(r"^# +(.+)$", body, flags=re.M)
    title = heading.group(1).strip() if heading else meta.get("title", path.stem)
    return Doc(name=path.stem, kind=kind, category=category, title=title, text=body.strip(), meta=meta)


def load() -> list[Doc]:
    """Every runbook and postmortem, read fresh (there are only a few dozen small files)."""
    books, posts = runbooks_dir(), postmortems_dir()
    # The postmortems folder inside the runbooks never holds runbooks, even when POSTMORTEMS_DIR
    # points elsewhere: an evaluation run reads its postmortems from a copy of that folder.
    skip = (books / "postmortems", posts)
    docs: list[Doc] = []
    if books.exists():
        for path in sorted(books.rglob("*.md")):
            if any(path.is_relative_to(folder) for folder in skip):
                continue
            docs.append(_doc(path, "runbook", path.parent.name if path.parent != books else "general"))
    if posts.exists():
        docs += [_doc(path, "postmortem", "postmortems") for path in sorted(posts.glob("*.md"))]
    return docs


def sections(doc: Doc) -> list[Section]:
    """A document cut at its ## headings. The text before the first one is the 'overview'."""
    parts = re.split(r"^## +(.+)$", doc.text, flags=re.M)
    intro = re.sub(r"^# +.+$", "", parts[0], count=1, flags=re.M).strip()
    out = [Section(doc, "overview", intro)] if intro else []
    out += [Section(doc, heading.strip(), body.strip()) for heading, body in zip(parts[1::2], parts[2::2], strict=True)]
    return [s for s in out if s.text]


def canonical(name: str) -> str:
    """Accept 'high-error-rate', 'alerts/high-error-rate.md' or the alert name 'HighErrorRate'."""
    stem = name.strip().replace("\\", "/").split("/")[-1].removesuffix(".md")
    stem = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", stem)
    return re.sub(r"[\s_]+", "-", stem).lower()


def slug(text: str, limit: int = 60) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = "-".join(words)[:limit].strip("-")
    return out or "incident"


def save_postmortem(
    title: str,
    services: list[str],
    severity: str,
    summary: str,
    timeline: str,
    root_cause: str,
    remediation: str,
    lessons: str,
    today: datetime | None = None,
) -> Path:
    """Write a new postmortem file; never overwrite an existing one."""
    day = (today or datetime.now(UTC)).strftime("%Y-%m-%d")
    folder = postmortems_dir()
    folder.mkdir(parents=True, exist_ok=True)
    base = f"{day}-{slug(title)}"
    ident, n = base, 2
    while (folder / f"{ident}.md").exists():
        ident, n = f"{base}-{n}", n + 1
    meta = {"id": ident, "date": day, "title": title, "services": ", ".join(services), "severity": severity}
    body = [
        "---",
        yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip(),
        "---",
        "",
        f"# {title}",
        "",
        "## Summary",
        "",
        summary.strip(),
        "",
        "## Timeline (UTC)",
        "",
        timeline.strip(),
        "",
        "## Root cause",
        "",
        root_cause.strip(),
        "",
        "## What we did",
        "",
        remediation.strip(),
        "",
        "## Lessons",
        "",
        lessons.strip(),
        "",
    ]
    path = folder / f"{ident}.md"
    path.write_text("\n".join(body), encoding="utf-8")
    return path
