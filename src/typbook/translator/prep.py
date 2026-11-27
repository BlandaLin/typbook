"""Bounded source evidence and idempotent book/chapter preparation."""

import json
import re
from dataclasses import dataclass

from typbook.domain.errors import TypbookError
from typbook.domain.models import (
    BookProfile,
    GlossaryTerm,
    ParagraphRole,
    ParagraphStatus,
    PresetName,
    RunStage,
)
from typbook.translator.batcher import unfence
from typbook.translator.client import ChatMessage
from typbook.translator.prompts import (
    CHAPTER_SUMMARY_PROMPT,
    CHAPTER_TITLE_PROMPT,
    PREP_BOOK_BRIEF_PROMPT,
)


def chapter_samples(repo, chapter_id, *, translate_references=False):
    rows = [
        p for p in repo.paragraphs(chapter_id)
        if p.status != ParagraphStatus.SKIPPED
        and p.role != ParagraphRole.DIVIDER
        and (translate_references or p.role != ParagraphRole.REFERENCE)
    ]
    if not rows:
        return []
    return [
        {"id": rows[i].id, "text": rows[i].source_text[:1800]}
        for i in dict.fromkeys((0, len(rows) // 2, len(rows) - 1))
    ]


def book_samples(repo, book_id, *, translate_references=False):
    samples = []
    chapters = 0
    for chapter in repo.chapters(book_id):
        units = chapter_samples(repo, chapter.id, translate_references=translate_references)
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

    @property
    def estimated_output_tokens(self):
        return 200 if self.stage == RunStage.SUMMARY else 350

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
        sources = [p["text"] for p in self.samples]
        existing = {
            (t.term_src.casefold(), t.local_context) for t in repo.list_glossary_terms(book_id)
        }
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
            spelling = term.term_src
            if not any(spelling in source for source in sources):
                pattern = re.compile(re.escape(spelling), re.IGNORECASE)
                spelling = next(
                    (match[0] for source in sources if (match := pattern.search(source))), None
                )
                if spelling is None:
                    continue
            key = (spelling.casefold(), term.local_context)
            if key not in existing:
                terms.append(term.model_copy(update={"term_src": spelling}))
                existing.add(key)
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


@dataclass(frozen=True)
class ChapterTitleTask:
    chapter_id: str
    title: str
    previous_title: str
    stage = RunStage.SUMMARY

    @property
    def estimated_output_tokens(self):
        return max(12, len(self.title))

    def messages(self, book_prefix):
        return [
            ChatMessage("system", book_prefix.book_prefix.decode()),
            ChatMessage("user", f"{CHAPTER_TITLE_PROMPT}\n\n{self.title}"),
        ]

    def save(self, repo, book_id, content, auto_approve=False):
        title = unfence(content).strip()
        if not title:
            raise ValueError("Empty translated chapter title")
        repo.save_chapter_title(self.chapter_id, title, previous_title=self.previous_title)


def book_prep_task(repo, book_id, work, *, preset, translate_references=False):
    if preset != PresetName.ECO and any(target.paragraphs for target in work):
        book = repo.get_book(book_id)
        if not book.brief_prepared and not (
            book.profile != BookProfile() and repo.list_glossary_terms(book_id)
        ):
            samples = book_samples(repo, book_id, translate_references=translate_references)
            return PrepTask(RunStage.GLOSSARY, book_id, book.title, samples)
    return None


def chapter_prep_tasks(repo, work, *, preset, translate_references=False):
    prepare_context = preset != PresetName.ECO
    for target in work:
        chapter = target.chapter
        if chapter.needs_title_translation:
            yield ChapterTitleTask(chapter.id, chapter.title_src, chapter.title_tgt)
        if prepare_context and target.paragraphs and not chapter.summary.strip():
            samples = chapter_samples(repo, chapter.id, translate_references=translate_references)
            yield PrepTask(RunStage.SUMMARY, chapter.id, chapter.title, samples)
