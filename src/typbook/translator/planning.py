"""Scope and state transitions shared by execution and offline estimates."""

from dataclasses import dataclass

from typbook.domain.errors import StorageError
from typbook.domain.models import (
    ChapterRecord,
    ParagraphRecord,
    ParagraphRole,
    ParagraphStatus,
    PresetName,
)


@dataclass
class ChapterWork:
    chapter: ChapterRecord
    paragraphs: list[ParagraphRecord]

    def for_stage(self, polish=False):
        state = ParagraphStatus.DRAFTED if polish else ParagraphStatus.PENDING
        return [p for p in self.paragraphs if p.status == state]


def plan_work(
    repo,
    book_id,
    preset,
    chapter_seq_indices=None,
    paragraph_ids=None,
    *,
    retry_failed=False,
    retranslate=False,
    translate_references=False,
):
    """Select translatable work for both the scheduler and the offline estimator."""
    selected = None if paragraph_ids is None else set(paragraph_ids)
    if selected is not None:
        known = set(repo.ordered_paragraph_ids(book_id))
        if selected - known:
            raise StorageError("Unknown paragraph ID for this book")
    result = []
    for chapter in repo.selected_chapters(book_id, chapter_seq_indices):
        rows = []
        has_selected_content = False
        for p in repo.paragraphs(chapter.id):
            if (
                (selected is not None and p.id not in selected)
                or p.status == ParagraphStatus.SKIPPED
                or p.role == ParagraphRole.DIVIDER
                or (not translate_references and p.role == ParagraphRole.REFERENCE)
            ):
                continue
            has_selected_content = True
            if retranslate:
                p = p.model_copy(update={"status": ParagraphStatus.PENDING, "text_draft": ""})
            elif p.status == ParagraphStatus.FAILED and retry_failed:
                state = ParagraphStatus.DRAFTED if p.text_draft else ParagraphStatus.PENDING
                p = p.model_copy(update={"status": state})
            elif (
                p.status == ParagraphStatus.PENDING
                and p.text_draft
                and preset == PresetName.LITERARY
            ):
                p = p.model_copy(update={"status": ParagraphStatus.DRAFTED})
            if p.status == ParagraphStatus.PENDING or (
                p.status == ParagraphStatus.DRAFTED and preset == PresetName.LITERARY
            ):
                rows.append(p)
        if rows or (has_selected_content and chapter.needs_title_translation):
            result.append(ChapterWork(chapter, rows))
    return result
