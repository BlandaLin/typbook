"""Audit cross-chapter term usage and repair selected translations offline."""

import json
from collections import defaultdict
from collections.abc import Collection
from dataclasses import asdict, dataclass
from functools import cached_property

from typbook.domain.models import ParagraphRecord, ParagraphRole, ParagraphStatus
from typbook.domain.tables import TableGrid, load_table_meta
from typbook.storage.glossary import GlossaryEntry
from typbook.storage.repository import BookRepository
from typbook.translator.consistency_text import (
    bindings,
    cooccurring_labels,
    replace_text,
    replacement_pattern,
    term_pattern,
    visible_text,
)
from typbook.translator.term_cluster import scan_book_terms
from typbook.translator.terms import TermEvidence, normalize_term


@dataclass(frozen=True)
class TermVariant:
    text: str
    count: int
    chapter_seqs: tuple[int, ...]
    paragraph_ids: tuple[str, ...]
    sample: str


@dataclass(frozen=True)
class ConsistencyFinding:
    kind: str
    term_src: str
    canonical_tgt: str | None
    variants: tuple[TermVariant, ...]
    affected_paragraph_ids: tuple[str, ...]
    chapter_count: int


@dataclass(frozen=True)
class ConsistencyReport:
    book_id: str
    chapters_checked: int
    terms_checked: int
    findings: tuple[ConsistencyFinding, ...]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


@dataclass(frozen=True)
class _Row:
    seq: int
    paragraph: ParagraphRecord

    @cached_property
    def normalized(self):
        return normalize_term(self.paragraph.source_text)

    @cached_property
    def evidence(self):
        return TermEvidence((self.paragraph.source_text,))

    @cached_property
    def target(self):
        return visible_text(self.paragraph.text_final)

    @cached_property
    def bound(self):
        return bindings(self.target)


def _scope(repo, book_id, chapter_seqs):
    repo.get_book(book_id)
    selected = None if chapter_seqs is None else sorted(set(chapter_seqs))
    chapters = repo.selected_chapters(book_id, selected)
    seqs = range(1, len(chapters) + 1) if selected is None else selected
    rows = [
        _Row(seq, p) for seq, chapter in zip(seqs, chapters, strict=True)
        for p in repo.paragraphs(chapter.id)
        if p.status in (ParagraphStatus.DRAFTED, ParagraphStatus.POLISHED)
        and p.text_final.strip() and not p.translation_exempt and p.role != ParagraphRole.REFERENCE
    ]
    return len(chapters), rows


def _variant(text, rows):
    target = rows[0].paragraph.text_final
    start = max(0, target.find(text) - 40)
    sample = " ".join(target[start:start + 160].split())
    return TermVariant(
        text, len(rows), tuple(sorted({row.seq for row in rows})),
        tuple(row.paragraph.id for row in rows), sample,
    )


def _finding(kind, term_src, canonical, groups, rows):
    variants = tuple(
        _variant(text, groups[text]) for text in sorted(groups, key=lambda t: (not t, -len(groups[t]), t))
    )
    affected = {pid for variant in variants for pid in variant.paragraph_ids}
    return ConsistencyFinding(
        kind, term_src, canonical, variants,
        tuple(row.paragraph.id for row in rows if row.paragraph.id in affected),
        len({seq for variant in variants for seq in variant.chapter_seqs}),
    )


def _approved_findings(rows, approved):
    contexts = defaultdict(list)
    for term in approved:
        if term.local_context.strip():
            pattern = term_pattern(normalize_term(term.local_context.strip()))
            contexts[normalize_term(term.term_src)].append((pattern, term.term_tgt))
    for term in approved:
        key = normalize_term(term.term_src)
        context = term.local_context.strip()
        scope = term_pattern(normalize_term(context)) if context else None
        missing = defaultdict(list)
        for row in rows:
            if term.term_tgt in row.target or (scope and not scope.search(row.normalized)):
                continue
            if not context and any(
                target in row.target and pattern.search(row.normalized) for pattern, target in contexts[key]
            ):
                continue
            if spelling := row.evidence.match(term.term_src):
                names = row.bound.get(key, set()) | row.bound.get(normalize_term(spelling), set())
                for name in names or {""}:
                    missing[name].append(row)
        if missing:
            yield _finding("approved_drift", term.term_src, term.term_tgt, missing, rows)


def _split_groups(key, hits, controls):
    labels = {label for row in hits for label in row.bound.get(key, ())}
    if len(labels) >= 2:
        groups = defaultdict(list)
        for row in hits:
            names = row.bound.get(key) or {label for label in labels if label in row.target}
            for name in names:
                groups[name].append(row)
        return groups
    chapters = defaultdict(list)
    for row in hits:
        chapters[row.seq].append(row.target)
    return {
        label: [row for row in hits if label in row.target]
        for label in cooccurring_labels(chapters, controls)
    }


def scan_term_consistency(
    repo: BookRepository, book_id: str, *, chapter_seqs: Collection[int] | None = None,
    min_chapters: int = 2,
) -> ConsistencyReport:
    """Find locked-term omissions and corroborated splits in completed translations."""
    if min_chapters < 1:
        raise ValueError("Minimum chapter count must be positive")
    chapters_checked, rows = _scope(repo, book_id, chapter_seqs)
    approved = repo.approved_terms(book_id)
    findings = list(_approved_findings(rows, approved))
    terms_checked = len(approved)
    if chapters_checked >= min_chapters and rows:
        candidates = {
            normalize_term(candidate.term_src): candidate.term_src
            for candidate in scan_book_terms(
                repo, book_id, min_freq=max(2, min_chapters),
                sources=tuple((row.paragraph.source_text, True) for row in rows),
            )
        }
        locked = {normalize_term(term.term_src) for term in approved}
        # Explicit bindings can corroborate names that occur only at sentence starts.
        for row in rows:
            for key in row.bound.keys() - locked - candidates.keys():
                if term_pattern(key).search(row.normalized):
                    spelling = row.evidence.match(key) or key
                    if spelling[0].isupper():
                        candidates[key] = spelling
        for key, term_src in sorted(candidates.items()):
            if key in locked:
                continue
            pattern = term_pattern(key)
            hits, controls = [], []
            for row in rows:
                if pattern.search(row.normalized):
                    hits.append(row)
                else:
                    controls.append(row.target)
            if len({row.seq for row in hits}) >= min_chapters:
                terms_checked += 1
                if groups := _split_groups(key, hits, controls):
                    findings.append(_finding("unapproved_split", term_src, None, groups, hits))
    findings.sort(key=lambda f: (-len(f.affected_paragraph_ids), f.term_src.casefold(), f.kind, f.canonical_tgt or ""))
    return ConsistencyReport(book_id, chapters_checked, terms_checked, tuple(findings))


def _replace_row(repo, p, pattern, canonical):
    stored = repo.db.execute(
        "SELECT text_polished,translation FROM paragraphs WHERE id=?", (p.id,),
    ).fetchone()
    final, final_count = replace_text(p.text_final, pattern, canonical)
    polished, polished_count = replace_text(stored["text_polished"], pattern, canonical)
    translation, translation_count = replace_text(stored["translation"], pattern, canonical)
    metadata = p.meta_json
    cell_count = 0
    if p.role == ParagraphRole.TABLE:
        meta = load_table_meta(metadata)
        if grid := TableGrid.from_mapping(meta.get("translated")):
            values = {}
            for coord, cell in grid.cells():
                values[coord], count = replace_text(cell, pattern, canonical)
                cell_count += count
            if cell_count:
                meta["translated"] = grid.replace_cells(values).to_dict()
                metadata = json.dumps(meta, ensure_ascii=False)
    changes = max(final_count, polished_count, translation_count, cell_count)
    if changes:
        repo.db.execute(
            """UPDATE paragraphs SET text_final=?,text_polished=?,translation=?,meta_json=?,
               status='polished',error_message='' WHERE id=?""",
            (final, polished or final, translation or final, metadata, p.id),
        )
    return changes


def unify_term(
    repo: BookRepository, book_id: str, term_src: str, term_tgt: str, *, mode: str = "requeue",
    replace_variants: Collection[str] | None = None, paragraph_ids: Collection[str] | None = None,
    chapter_seqs: Collection[int] | None = None,
) -> dict:
    """Lock the glossary entry and update only eligible matching paragraphs in one transaction."""
    term_src, term_tgt = term_src.strip(), term_tgt.strip()
    if not term_src or not term_tgt:
        raise ValueError("Source term and canonical translation are required")
    if mode not in {"replace", "requeue"}:
        raise ValueError("Repair mode must be replace or requeue")
    variants = {v.strip() for v in replace_variants or () if v.strip()}
    if mode == "replace" and not variants:
        raise ValueError("Replace mode requires at least one nonempty variant")
    requested = None if paragraph_ids is None else set(paragraph_ids)
    ids, replacements = [], 0
    with repo.atomic():
        _, rows = _scope(repo, book_id, chapter_seqs)
        matches = [
            row for row in rows
            if (requested is None or row.paragraph.id in requested) and row.evidence.match(term_src)
        ]
        repo.import_glossary_terms(book_id, [GlossaryEntry(term_src, term_tgt)], approve=True)
        if mode == "requeue":
            ids = [row.paragraph.id for row in matches if term_tgt not in row.target]
            if ids:
                repo.reset_paragraphs(paragraph_ids=ids)
        else:
            pattern = replacement_pattern(variants, term_tgt)
            for row in matches:
                if count := _replace_row(repo, row.paragraph, pattern, term_tgt):
                    ids.append(row.paragraph.id)
                    replacements += count
    return {
        "term_src": term_src, "term_tgt": term_tgt, "mode": mode, "updated_paragraphs": len(ids),
        "replacements": replacements, "paragraph_ids": ids,
    }
