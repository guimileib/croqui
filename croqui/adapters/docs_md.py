"""Documentation repositories: which document cites which label, and which points at which.

A docs repository has no API to map, but it has a graph nobody wrote down: markdown
links between documents, and labels (``D-12``, ``ADR-3``) defined once — in the first
cell of a table row — and cited everywhere else. This scanner makes that graph
explicit, so the map answers "who cites this decision" and "which one replaced it".
Only markdown is read; nothing is executed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..model import Graph
from ..tables import TableRegistry
from ._common import iter_files, read
from ._common import rel as rel_of
from .structure import SUFFIXES as CODE_SUFFIXES

DOC_SUFFIXES = (".md", ".markdown")
# Below this many documents a repository is a code project with a README, not docs.
MIN_DOCS = 5
SUMMARY_CHARS = 240
MAX_SECTIONS = 30
MAX_WARNED = 8
ROOT_GROUP = "(raiz)"

# A label: one to four capitals, a hyphen, a number. `D-12`, `ADR-3`, `DP-4`; not
# `P8`, `E2-01`, `UTF-8` (an undefined prefix is never a label).
LABEL = r"[A-Z]{1,4}-\d{1,4}"
LABEL_RE = re.compile(rf"(?<![\w-])({LABEL})(?![\w-])")
# Where a label is defined: the first cell of a table row, bold or not.
DEFINITION_RE = re.compile(rf"^\s*\|\s*\**\s*({LABEL})\s*\**\s*\|(.*)$")
# Said inside a label's own row. Full replacement makes the old label void; "superado
# pelo" is how the docs say a part of it was (a name, a bucket), so it stays in force.
REPLACED_BY_RE = re.compile(rf"(?i:substitu[ií]d[oa]s?\s+pel[oa]s?|superseded\s+by)\s+({LABEL})")
REPLACES_RE = re.compile(rf"(?i:\bsubstitui\s+(?:[ao]s?\s+)?|\bsupersedes\s+)({LABEL})")
PARTLY_BY_RE = re.compile(rf"(?i:superad[oa]s?\s+pel[oa]s?)\s+({LABEL})")

HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
LINK_RE = re.compile(r'(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
EXTERNAL_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|/)", re.IGNORECASE)
DATE_BY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*·\s*(.+)$")
BOLD_START_RE = re.compile(r"^\*\*(.+?)\*\*")
MD_LINK_TEXT_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")

LINK = "link"
CITES = "cita"
REPLACES = "substitui"


def label_key(label: str) -> str:
    """``D-05`` and ``D-5`` are the same label."""
    prefix, _, number = label.partition("-")
    return f"{prefix}-{int(number)}"


def _plain(text: str) -> str:
    """Markdown down to readable text, on one line."""
    text = MD_LINK_TEXT_RE.sub(r"\1", text)
    text = text.replace("**", "").replace("`", "")
    return " ".join(text.split())


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass
class Definition:
    label: str
    line: int
    cells: list[str]
    section: str | None


@dataclass
class Doc:
    path: Path
    rel: str
    title: str
    summary: str
    lines: list[tuple[int, str]]          # (line number, text) outside code fences
    total_lines: int
    sections: list[str] = field(default_factory=list)
    definitions: list[Definition] = field(default_factory=list)


class DocsScanner:
    """Markdown documents and the labels they define and cite."""

    def __init__(self, root: Path, graph: Graph, registry: TableRegistry, openapi: str | None = None) -> None:
        self.root = root
        self.graph = graph
        self.registry = registry
        self.warnings: list[str] = []

    @staticmethod
    def detect(root: Path) -> bool:
        """True when markdown outnumbers code: a documentation repository."""
        docs = [p for p in iter_files(root, DOC_SUFFIXES) if not p.is_symlink()]
        return len(docs) >= MIN_DOCS and len(docs) > len(iter_files(root, CODE_SUFFIXES))

    # ------------------------------------------------------------------ reading

    def _files(self) -> list[Path]:
        # A symlink (AGENTS.md -> CLAUDE.md) is the same document twice; dot-folders
        # (.github, .claude) are tooling, not documentation.
        return [
            p for p in iter_files(self.root, DOC_SUFFIXES)
            if not p.is_symlink()
            and not any(part.startswith(".") for part in p.relative_to(self.root).parts[:-1])
        ]

    def _read(self, path: Path) -> Doc:
        text = read(path)
        kept: list[tuple[int, str]] = []
        sections: list[str] = []
        definitions: list[Definition] = []
        title = None
        section = None
        fenced = False
        for number, line in enumerate(text.splitlines(), 1):
            if FENCE_RE.match(line):
                fenced = not fenced
                continue
            if fenced:
                continue
            kept.append((number, line))
            heading = HEADING_RE.match(line)
            if heading:
                level, name = len(heading.group(1)), _plain(heading.group(2))
                if level == 1 and title is None:
                    title = name
                elif level <= 3:
                    section = name
                    if level == 2 and len(sections) < MAX_SECTIONS:
                        sections.append(name)
                continue
            found = DEFINITION_RE.match(line)
            if found:
                cells = [c.strip() for c in found.group(2).split("|")]
                definitions.append(Definition(found.group(1), number, [c for c in cells if c], section))
        return Doc(
            path=path,
            rel=rel_of(self.root, path),
            title=title or path.stem,
            summary=_first_paragraph(kept),
            lines=kept,
            total_lines=text.count("\n") + 1,
            sections=sections,
            definitions=definitions,
        )

    # ---------------------------------------------------------------- scanning

    def scan(self) -> None:
        docs = [self._read(p) for p in self._files()]
        by_rel = {d.rel: d for d in docs}
        owners = _owners(docs)

        for doc in docs:
            top = doc.rel.split("/")[0] if "/" in doc.rel else ROOT_GROUP
            self.graph.add_node(
                _doc_id(doc.rel), "doc", doc.title, group=top,
                source=doc.rel, path=doc.rel, summary=doc.summary or None,
                lines=doc.total_lines, sections=doc.sections or None,
            )

        # One node per label, from the document that owns its series.
        canonical: dict[str, tuple[Doc, Definition]] = {}
        for doc in docs:
            for definition in doc.definitions:
                key = label_key(definition.label)
                prefix = definition.label.split("-")[0]
                if owners.get(prefix) == doc.rel and key not in canonical:
                    canonical[key] = (doc, definition)
        for key, (doc, definition) in canonical.items():
            self._add_label(doc, definition)

        prefixes = {key.split("-")[0] for key in canonical}
        undefined: dict[str, str] = {}
        for doc in docs:
            # Rows that define a label: what they cite, the label cites, not the document.
            own_rows = {
                d.line: d for d in doc.definitions
                if canonical.get(label_key(d.label), (None, None))[1] is d
            }
            for number, line in doc.lines:
                where = f"{doc.rel}:{number}"
                row = own_rows.get(number)
                source = _label_id(row.label) if row else _doc_id(doc.rel)
                for found in LABEL_RE.finditer(line):
                    key = label_key(found.group(1))
                    if key not in canonical:
                        if found.group(1).split("-")[0] in prefixes:
                            undefined.setdefault(found.group(1), where)
                        continue
                    target = _label_id(canonical[key][1].label)
                    if target != source:
                        self.graph.add_edge(source, target, CITES, ops=[CITES], evidence=where)
                if row:
                    self._replacements(row, line, where, canonical)
                self._links(doc, line, where, by_rel)

        if undefined:
            shown = ", ".join(f"{label} ({where})" for label, where in list(undefined.items())[:MAX_WARNED])
            more = f" e mais {len(undefined) - MAX_WARNED}" if len(undefined) > MAX_WARNED else ""
            said = "rótulo citado e não definido" if len(undefined) == 1 else "rótulos citados e não definidos"
            self.warnings.append(f"{len(undefined)} {said}: {shown}{more}")

    def _add_label(self, doc: Doc, definition: Definition) -> None:
        date = who = None
        content: list[str] = []
        for cell in definition.cells:
            dated = DATE_BY_RE.match(_plain(cell))
            if dated and date is None:
                date, who = dated.group(1), dated.group(2)
            else:
                content.append(cell)
        first = content[0] if content else ""
        # The bold opening of a row is its title; "(Substituída pela D-n.)" sits inside it.
        bold = BOLD_START_RE.match(first)
        summary = _plain(bold.group(1)) if bold else _clip(_plain(first), 160)
        self.graph.add_node(
            _label_id(definition.label), "label", definition.label, group=definition.label.split("-")[0],
            source=f"{doc.rel}:{definition.line}", summary=summary or None,
            description="\n\n".join(content) or None,
            date=date, who=who, section=definition.section,
        )

    def _replacements(self, row: Definition, line: str, where: str, canonical: dict) -> None:
        """Edges for "Substitui a D-n" / "Substituída pela D-n" written in a label's own row."""
        me = _label_id(row.label)

        def other(match: re.Match) -> str | None:
            found = canonical.get(label_key(match.group(1)))
            return _label_id(found[1].label) if found else None

        for match in REPLACED_BY_RE.finditer(line):
            newer = other(match)
            if newer and newer != me:
                self.graph.add_edge(newer, me, REPLACES, ops=[REPLACES], evidence=where)
                self._mark_replaced(me, newer)
        for match in REPLACES_RE.finditer(line):
            older = other(match)
            if older and older != me:
                self.graph.add_edge(me, older, REPLACES, ops=[REPLACES], evidence=where)
                self._mark_replaced(older, me)
        for match in PARTLY_BY_RE.finditer(line):
            newer = other(match)
            if newer and newer != me:
                self.graph.add_edge(newer, me, REPLACES, ops=["parcial"], evidence=where)
                meta = self.graph.nodes[me]["meta"]
                meta.setdefault("partly_replaced_by", [])
                if self.graph.nodes[newer]["label"] not in meta["partly_replaced_by"]:
                    meta["partly_replaced_by"].append(self.graph.nodes[newer]["label"])

    def _mark_replaced(self, old_id: str, new_id: str) -> None:
        meta = self.graph.nodes[old_id]["meta"]
        meta["superseded"] = True
        meta.setdefault("superseded_by", [])
        name = self.graph.nodes[new_id]["label"]
        if name not in meta["superseded_by"]:
            meta["superseded_by"].append(name)

    def _links(self, doc: Doc, line: str, where: str, by_rel: dict[str, Doc]) -> None:
        """Markdown links to another document, and document paths named in `code`."""
        for match in LINK_RE.finditer(CODE_SPAN_RE.sub("", line)):
            target = self._resolve(doc.path.parent, match.group(1).split("#")[0], by_rel)
            if target and target != doc.rel:
                self.graph.add_edge(_doc_id(doc.rel), _doc_id(target), LINK, ops=[LINK], evidence=where)
        for match in CODE_SPAN_RE.finditer(line):
            name = match.group(1).strip().split("#")[0]
            # A bare `README.md` or `CLAUDE.md` is usually another repository's: only a path counts.
            if "/" not in name or not name.endswith(DOC_SUFFIXES):
                continue
            # A path in prose is written from the repository's root; a relative one, from the file.
            target = self._resolve(self.root, name, by_rel) or self._resolve(doc.path.parent, name, by_rel)
            if target and target != doc.rel:
                self.graph.add_edge(_doc_id(doc.rel), _doc_id(target), LINK, ops=["menciona"], evidence=where)

    def _resolve(self, base: Path, ref: str, by_rel: dict[str, Doc]) -> str | None:
        if not ref or EXTERNAL_RE.match(ref):
            return None
        try:
            path = (base / ref).resolve()
            rel = path.relative_to(self.root.resolve()).as_posix()
        except (OSError, ValueError):
            return None
        if rel in by_rel:
            return rel
        readme = f"{rel}/README.md" if rel != "." else "README.md"
        return readme if path.is_dir() and readme in by_rel else None


def _doc_id(rel: str) -> str:
    return f"doc:{rel}"


def _label_id(label: str) -> str:
    return f"label:{label}"


def _owners(docs: list[Doc]) -> dict[str, str]:
    """For each label series, the document that defines most of it.

    A review quoting three decisions in a table of its own does not get to own them:
    the decision log, which defines a hundred, does.
    """
    tally: dict[str, dict[str, int]] = {}
    for doc in docs:
        for definition in doc.definitions:
            prefix = definition.label.split("-")[0]
            per = tally.setdefault(prefix, {})
            per[doc.rel] = per.get(doc.rel, 0) + 1
    return {prefix: min(per, key=lambda rel: (-per[rel], rel)) for prefix, per in tally.items()}


def _first_paragraph(lines: list[tuple[int, str]]) -> str:
    """The first run of prose: no heading, table, HTML, quote or rule."""
    para: list[str] = []
    for _, line in lines:
        text = line.strip()
        if not text:
            if para:
                break
            continue
        if text.startswith(("#", "|", "<", "---", "***", ">")):
            if para:
                break
            continue
        para.append(text)
    return _clip(_plain(" ".join(para)), SUMMARY_CHARS)
