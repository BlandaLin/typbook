"""Bounded source evidence and idempotent book/chapter preparation."""

import json
from dataclasses import dataclass

from typbook.domain.errors import StorageError, TypbookError
from typbook.domain.languages import language_key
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
    CHAPTER_TITLE_PROMPT,
    EN_TITLE,
    HANT_STYLE,
    prep_prompt,
    with_ocr_source_context,
)
from typbook.translator.tables import paragraph_evidence
from typbook.translator.terms import TermEvidence, normalize_term


def chapter_samples(repo, chapter_id, *, translate_references=False, paragraph_ids=None):
    rows = [
        {"id": p.id, "text": text[:1800]} for p in repo.paragraphs(chapter_id)
        if p.status != ParagraphStatus.SKIPPED
        and (paragraph_ids is None or p.id in paragraph_ids)
        and (translate_references or p.role != ParagraphRole.REFERENCE)
        and (text := paragraph_evidence(p))
    ]
    if not rows:
        return []
    return [rows[i] for i in dict.fromkeys((0, len(rows) // 2, len(rows) - 1))]


def book_samples(
    repo, book_id, *, translate_references=False, chapter_seq_indices=None, paragraph_ids=None,
):
    samples = []
    chapters = 0
    if paragraph_ids is not None:
        paragraph_ids = set(paragraph_ids)
        if paragraph_ids - set(repo.ordered_paragraph_ids(book_id)):
            raise StorageError("Unknown paragraph ID for this book")
    for chapter in repo.selected_chapters(book_id, chapter_seq_indices):
        units = chapter_samples(
            repo, chapter.id, translate_references=translate_references, paragraph_ids=paragraph_ids,
        )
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
    source_type: str = "native_pdf"
    include_translated_title: bool = True
    target_language: str = "zh-Hans"

    @property
    def estimated_output_tokens(self):
        return 200 if self.stage == RunStage.SUMMARY else 350

    def messages(self):
        target = language_key(self.target_language, target=True)
        prompt = prep_prompt(target, glossary=self.stage == RunStage.GLOSSARY,
                             include_title=self.include_translated_title)
        evidence = json.dumps({"title": self.title, "samples": self.samples}, ensure_ascii=False)
        prompt = with_ocr_source_context(prompt, self.source_type, target)
        return [ChatMessage("system", prompt), ChatMessage("user", evidence)]

    def save(self, repo, book_id, content, auto_approve=False):
        value = unfence(content)
        if self.stage == RunStage.SUMMARY:
            if not value:
                raise ValueError("Empty chapter summary")
            repo.update_chapter_summary(self.target_id, value[:200])
            return
        data = json.loads(value)
        if not isinstance(data, dict) or not isinstance(data.get("terms"), list):
            raise TypbookError("Book brief must contain a profile and a terms array")
        profile = BookProfile.model_validate(data.get("profile"))
        terms = []
        evidence = TermEvidence(p["text"] for p in self.samples)
        existing = {
            (normalize_term(t.term_src), t.local_context) for t in repo.list_glossary_terms(book_id)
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
            spelling = evidence.match(term.term_src)
            if spelling is None:
                continue
            key = (normalize_term(spelling), term.local_context)
            if key not in existing:
                terms.append(term.model_copy(update={"term_src": spelling}))
                existing.add(key)
        title = (data.get("translated_title") or None) if self.include_translated_title else None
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
    target_language: str = "zh-Hans"
    stage = RunStage.SUMMARY

    @property
    def estimated_output_tokens(self):
        return max(12, len(self.title))

    def messages(self, book_prefix):
        target = language_key(self.target_language, target=True)
        prompt = EN_TITLE if target == "en" else CHAPTER_TITLE_PROMPT
        if target == "zh-Hant":
            prompt += "\n" + HANT_STYLE
        return [
            ChatMessage("system", book_prefix.book_prefix.decode()),
            ChatMessage("user", f"{prompt}\n\n{self.title}"),
        ]

    def save(self, repo, book_id, content, auto_approve=False):
        title = unfence(content)
        if not title:
            raise ValueError("Empty translated chapter title")
        repo.save_chapter_title(self.chapter_id, title, previous_title=self.previous_title)


def book_prep_task(repo, book_id, work, *, preset, translate_references=False, incoming_terms=()):
    if preset != PresetName.ECO and any(
        paragraph_evidence(p) for target in work for p in target.paragraphs
    ):
        book = repo.get_book(book_id)
        if not book.brief_prepared and not (
            book.profile != BookProfile() and (incoming_terms or repo.list_glossary_terms(book_id))
        ):
            samples = book_samples(repo, book_id, translate_references=translate_references)
            return PrepTask(RunStage.GLOSSARY, book_id, book.title, samples, book.source_type,
                            target_language=book.target_language)
    return None


def chapter_prep_tasks(repo, work, *, preset, translate_references=False):
    prepare_context = preset != PresetName.ECO
    book = None
    for target in work:
        chapter = target.chapter
        if book is None or chapter.book_id != book.id:
            book = repo.get_book(chapter.book_id)
        if chapter.needs_title_translation:
            yield ChapterTitleTask(chapter.id, chapter.title_src, chapter.title_tgt, book.target_language)
        if (
            prepare_context and not chapter.summary.strip()
            and any(paragraph_evidence(p) for p in target.paragraphs)
        ):
            samples = chapter_samples(repo, chapter.id, translate_references=translate_references)
            yield PrepTask(RunStage.SUMMARY, chapter.id, chapter.title, samples, book.source_type,
                           target_language=book.target_language)
