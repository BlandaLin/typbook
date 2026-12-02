"""Deterministic checks of translations stored in the local book IR."""

import json
from collections.abc import Collection
from dataclasses import asdict, dataclass

from typbook.domain.languages import language_key
from typbook.domain.models import ParagraphRole, ParagraphStatus
from typbook.domain.tables import CAPTION_CELL, TableGrid, load_table_meta
from typbook.storage.repository import BookRepository
from typbook.translator.audit_checks import AuditSeverity, _find_issues, _term_pattern
from typbook.translator.tables import translatable_cell

RULE_CODES = (
    "untranslated_or_english_leak",
    "note_ref_mismatch",
    "number_year_mismatch",
    "ocr_fused_year_suspect",
    "glossary_drift",
    "table_structure_mismatch",
)


@dataclass(frozen=True)
class AuditIssue:
    severity: AuditSeverity
    code: str
    chapter_seq: int
    paragraph_id: str | None
    detail: str
    src_excerpt: str
    tgt_excerpt: str


@dataclass(frozen=True)
class AuditReport:
    book_id: str
    chapters_checked: int
    paragraphs_checked: int
    titles_checked: int
    issues: tuple[AuditIssue, ...]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


def _excerpt(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def audit_book(
    repo: BookRepository, book_id: str, *, chapter_seqs: Collection[int] | None = None
) -> AuditReport:
    """Scan the chosen chapters using the repository's resolved final translations."""
    book = repo.get_book(book_id)
    source_language = language_key(book.source_language)
    target_language = language_key(book.target_language, target=True)
    approved = []
    glossary = []
    for term in repo.approved_terms(book_id):
        pattern = _term_pattern(term.term_src)
        approved.append(pattern)
        if not term.local_context.strip() and len(term.term_src.split()) < 4:
            glossary.append((pattern, term.term_src, term.term_tgt))

    issues = []
    chapters_checked = paragraphs_checked = titles_checked = 0

    def check(chapter_seq: int, paragraph_id: str | None, source: str, target: str) -> None:
        for severity, code, detail in _find_issues(
            source, target, source_language=source_language, target_language=target_language,
            ocr=book.source_type == "ocr",
            approved=approved, glossary=glossary,
        ):
            issues.append(AuditIssue(
                severity, code, chapter_seq, paragraph_id, detail, _excerpt(source), _excerpt(target)
            ))

    def check_table(seq, row):
        meta = load_table_meta(row.meta_json)
        source = TableGrid.from_mapping(meta)
        translated = TableGrid.from_mapping(meta.get("translated"))
        if source is None or translated is None or not source.same_shape(translated):
            issues.append(AuditIssue(
                AuditSeverity.HIGH, "table_structure_mismatch", seq, row.id,
                "Translated headers or rows do not match the source table dimensions.",
                _excerpt(row.source_text), _excerpt(row.text_final),
            ))
            return
        targets = dict(translated.cells())
        for coord, original in source.cells():
            target = targets[coord]
            if translatable_cell(original) and not target.strip():
                label = "Table caption" if coord == CAPTION_CELL else f"Cell r={coord[0]} c={coord[1]}"
                issues.append(AuditIssue(
                    AuditSeverity.HIGH, "untranslated_or_english_leak", seq, row.id,
                    f"{label} is missing its translation.", _excerpt(original), "",
                ))
            elif original or target:
                check(seq, row.id, original, target)

    for seq, chapter in enumerate(repo.chapters(book_id), 1):
        if chapter_seqs is not None and seq not in chapter_seqs:
            continue
        rows = repo.paragraphs(chapter.id)
        active = [p for p in rows if p.status != ParagraphStatus.SKIPPED]
        if rows and not active:
            continue
        chapters_checked += 1
        if chapter.title_tgt.strip():
            titles_checked += 1
            check(seq, None, chapter.title, chapter.title_tgt)
        for row in active:
            if row.translation_exempt or row.role == ParagraphRole.REFERENCE:
                continue
            if row.status not in (ParagraphStatus.DRAFTED, ParagraphStatus.POLISHED):
                continue
            if row.role == ParagraphRole.TABLE:
                paragraphs_checked += 1
                check_table(seq, row)
            elif row.text_final.strip():
                paragraphs_checked += 1
                check(seq, row.id, row.source_text, row.text_final)
    return AuditReport(book_id, chapters_checked, paragraphs_checked, titles_checked, tuple(issues))


def validate_requeue_codes(codes: Collection[str]) -> None:
    unknown = sorted(set(codes).difference(RULE_CODES))
    if unknown:
        names = ", ".join(repr(code) for code in unknown)
        raise ValueError(f"Unknown --requeue-code {names}. Legal rule codes: {', '.join(RULE_CODES)}")


def requeue_audited_paragraphs(
    repo: BookRepository,
    report: AuditReport,
    min_severity: AuditSeverity | str = AuditSeverity.HIGH,
    codes: Collection[str] | None = None,
) -> list[str]:
    """Reset flagged paragraphs by code, or by severity when no codes are given."""
    minimum = AuditSeverity(min_severity) if codes is None else None
    if codes is not None:
        validate_requeue_codes(codes)
    ids = list(dict.fromkeys(
        issue.paragraph_id for issue in report.issues
        if issue.paragraph_id is not None
        and (issue.code in codes if codes is not None else (
            minimum == AuditSeverity.MEDIUM or issue.severity == AuditSeverity.HIGH
        ))
    ))
    if ids:
        repo.reset_paragraphs(paragraph_ids=ids)
    return ids
