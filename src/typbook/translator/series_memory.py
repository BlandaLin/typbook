"""Book-scoped glossary and translation-memory planning for opt-in series runs."""

from dataclasses import dataclass

from typbook.domain.models import GlossaryTerm, ParagraphStatus
from typbook.storage.memory import MemoryStore
from typbook.translator.batcher import ISOLATED_ROLES
from typbook.translator.memory_match import TMMatch, note_markers
from typbook.translator.planning import ChapterWork


@dataclass
class MemoryPlan:
    remaining: list[ChapterWork]
    references: dict[str, TMMatch]
    reused: dict[str, str]
    imported_terms: list[GlossaryTerm]

    def save_reused(self, repo, book_id, preset, *, retranslate, retry_failed):
        if not self.reused:
            return
        ids = list(self.reused)
        with repo.atomic():
            if retranslate:
                repo.reset_paragraphs(paragraph_ids=ids, preset=preset)
            elif retry_failed:
                repo.queue_for_polish(book_id, paragraph_ids=ids, retry_failed=True)
            for pid, translation in self.reused.items():
                repo.save_memory_result(pid, translation, preset=preset)


def _can_reuse(paragraph, match):
    if paragraph.status != ParagraphStatus.PENDING or not match.exact or match.score != 1.0:
        return False
    markers = note_markers(paragraph.source_text)
    return markers == note_markers(match.source_text) == note_markers(match.target_text)


def plan_series_memory(
    repo, book_id, work, series, memory_db, threshold, reuse_exact, *, pull=False, cache=None,
    check_cancel=None,
):
    if not 0 <= threshold <= 1:
        raise ValueError("Translation memory threshold must be between 0 and 1")
    book = repo.get_book(book_id)
    query_cache = {} if cache is None else cache
    plan = MemoryPlan([], {}, {}, [])
    with MemoryStore(memory_db) as store:
        def best_match(p):
            # Tables and verse use cell/line-aware translation and recovery contracts.
            if p.role in ISOLATED_ROLES:
                return None
            if p.source_text not in query_cache:
                candidates = store.query_tm_candidates(
                    p.source_text, series_name=series, source_language=book.source_language,
                    target_language=book.target_language, threshold=threshold, limit=1,
                )
                query_cache[p.source_text] = candidates[0] if candidates else None
            return query_cache[p.source_text]

        if pull:
            store.pull_series_to_book(repo, book_id, series)
        else:
            plan.imported_terms = store.series_terms_for_pull(repo, book_id, series)
        for chapter in work:
            remaining = []
            for p in chapter.paragraphs:
                if check_cancel is not None:
                    check_cancel()
                if match := best_match(p):
                    if reuse_exact and _can_reuse(p, match):
                        plan.reused[p.id] = match.target_text
                        continue
                    plan.references[p.id] = match
                remaining.append(p)
            plan.remaining.append(ChapterWork(chapter.chapter, remaining))
    return plan
