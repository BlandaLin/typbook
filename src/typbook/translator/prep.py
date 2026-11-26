"""Bounded source evidence and idempotent book/chapter preparation."""

import json
from dataclasses import dataclass

from typbook.domain.errors import TypbookError
from typbook.domain.models import BookProfile, GlossaryTerm, ParagraphStatus, RunStage
from typbook.translator.batcher import unfence
from typbook.translator.client import ChatMessage
from typbook.translator.prompts import CHAPTER_SUMMARY_PROMPT, PREP_BOOK_BRIEF_PROMPT


def chapter_samples(repo, chapter_id):
    rows = [p for p in repo.paragraphs(chapter_id) if p.status != ParagraphStatus.SKIPPED]
    if not rows:
        return []
    return [
        {"id": rows[i].id, "text": rows[i].source_text[:1800]}
        for i in dict.fromkeys((0, len(rows) // 2, len(rows) - 1))
    ]


def book_samples(repo, book_id):
    samples = []
    chapters = 0
    for chapter in repo.chapters(book_id):
        units = chapter_samples(repo, chapter.id)
        if units:
            chapters += 1
            samples.extend(units)
        if chapters == 20 or len(samples) >= 40:
            break
    return samples[:40]


@dataclass
class PrepTask:
    stage: RunStage
    target_id: str
    title: str
    samples: list

    def messages(self):
        prompt = (
            PREP_BOOK_BRIEF_PROMPT if self.stage == RunStage.GLOSSARY else CHAPTER_SUMMARY_PROMPT
        )
        evidence = json.dumps({"title": self.title, "samples": self.samples}, ensure_ascii=False)
        return [ChatMessage("system", prompt), ChatMessage("user", evidence)]

    def save(self, repo, book_id, content, auto_approve=False):
        if self.stage == RunStage.SUMMARY:
            value = unfence(content).strip()
            if not value:
                raise ValueError("Empty chapter summary")
            repo.update_chapter_summary(self.target_id, value[:200])
            return
        data = json.loads(unfence(content))
        if not isinstance(data, dict) or not isinstance(data.get("terms"), list):
            raise TypbookError("Book brief must contain a profile and a terms array")
        profile = BookProfile.model_validate(data.get("profile"))
        terms = []
        sources = [p["text"].casefold() for p in self.samples]
        existing = {(t.term_src, t.local_context) for t in repo.list_glossary_terms(book_id)}
        for item in data["terms"][:60]:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("term_src", "term_tgt")
            ):
                raise ValueError("Invalid glossary candidate")
            term = GlossaryTerm(
                book_id=book_id,
                term_src=item["term_src"].strip(),
                term_tgt=item["term_tgt"].strip(),
                local_context=item.get("local_context", ""),
                approved=auto_approve,
            )
            if (term.term_src, term.local_context) not in existing and any(
                term.term_src.casefold() in sample for sample in sources
            ):
                terms.append(term)
        title = data.get("translated_title") or None
        if title is not None and not isinstance(title, str):
            raise ValueError("Invalid translated title")
        with repo.atomic():
            book = repo.get_book(book_id)
            existing_fields = {k: v for k, v in book.profile.model_dump().items() if v.strip()}
            repo.update_book_profile(
                book_id,
                profile.model_copy(update=existing_fields),
                None if book.approved_title else title,
                prepared=True,
            )
            repo.upsert_glossary_terms(book_id, terms)


def prep_tasks(repo, book_id, work):
    if not work:
        return
    book = repo.get_book(book_id)
    legacy_brief = book.profile != BookProfile() and bool(repo.list_glossary_terms(book_id))
    if not book.brief_prepared and not legacy_brief:
        yield PrepTask(RunStage.GLOSSARY, book_id, book.title, book_samples(repo, book_id))
    for target in work:
        chapter = target.chapter
        if not chapter.summary.strip():
            yield PrepTask(
                RunStage.SUMMARY, chapter.id, chapter.title, chapter_samples(repo, chapter.id)
            )
