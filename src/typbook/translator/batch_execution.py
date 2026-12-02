"""Network batch responses, protected-content recovery and parallel dispatch."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from queue import SimpleQueue

from typbook.domain.errors import BatchAlignmentError
from typbook.domain.models import ParagraphRecord, ParagraphRole
from typbook.domain.tables import TableGrid
from typbook.translator.batcher import (
    batch_prompt,
    parse_batch,
    parse_cells,
    parse_single,
    table_prompt,
)
from typbook.translator.client import ChatMessage, FatalLLMError, LLMResponse
from typbook.translator.tables import draft_grid, source_grid, translation_cells


@dataclass(frozen=True)
class BatchResponse:
    response: LLMResponse | None
    translations: tuple[tuple[ParagraphRecord, str | TableGrid], ...] = ()
    failure: tuple[ParagraphRecord, str] | None = None


def batch_responses(
    chat, model, system, group, polish, terms, anchor, stop_retries, aborted, stopping,
    tm_matches=None, *, target_language="zh-Hans",
):
    def request(prompt):
        if stopping():
            return None
        try:
            return chat([system, ChatMessage("user", prompt)], model=model)
        except FatalLLMError:
            aborted.set()
            raise

    def prose_prompt(paragraphs):
        return batch_prompt(paragraphs, polish=polish, terms=terms, anchor=anchor,
                            tm_matches=tm_matches, target_language=target_language)

    if group[0].role == ParagraphRole.TABLE:
        yield from _table_responses(group[0], request, polish, terms, anchor, stop_retries, target_language)
        return
    if group[0].role == ParagraphRole.VERSE:
        yield from _verse_responses(group[0], request, prose_prompt, stop_retries, polish)
        return

    multiple = len(group) > 1
    if multiple:
        response = request(prose_prompt(group))
        if response is None:
            return
        try:
            values = parse_batch(response.content, [p.id for p in group])
        except BatchAlignmentError:
            yield BatchResponse(response)
        else:
            yield BatchResponse(response, tuple((p, values[p.id]) for p in group))
            return

    for paragraph in group:
        for attempt in range(2):
            if (multiple or attempt) and stop_retries.is_set():
                return
            response = request(prose_prompt([paragraph]))
            if response is None:
                return
            try:
                tagged = polish or (tm_matches and paragraph.id in tm_matches)
                value = parse_single(response.content, paragraph.id if tagged else None)
            except BatchAlignmentError as exc:
                failure = (paragraph, str(exc)) if attempt else None
                yield BatchResponse(response, failure=failure)
            else:
                yield BatchResponse(response, ((paragraph, value),))
                break


def _recover_units(paragraph, keys, request, prompt, parse, assemble, stop_retries):
    values = {}
    for key in keys:
        for attempt in range(2):
            if stop_retries.is_set():
                return
            response = request(prompt(key))
            if response is None:
                return
            try:
                values[key] = parse(response.content, key)
            except BatchAlignmentError as exc:
                failure = (paragraph, str(exc)) if attempt else None
                yield BatchResponse(response, failure=failure)
                if failure:
                    return
            else:
                complete = ((paragraph, assemble(values)),) if len(values) == len(keys) else ()
                yield BatchResponse(response, complete)
                break


def _table_responses(paragraph, request, polish, terms, anchor, stop_retries, target_language):
    source = source_grid(paragraph)
    if source is None:
        yield BatchResponse(None, failure=(paragraph, "Invalid source table grid"))
        return
    cells = translation_cells(source)
    if not cells:
        yield BatchResponse(None, ((paragraph, source),))
        return
    draft = draft_grid(paragraph, source) if polish else None
    drafts = dict(draft.cells()) if draft is not None else None

    def prompt(selected):
        return table_prompt(selected, drafts=drafts, polish=polish, terms=terms, anchor=anchor,
                            target_language=target_language)

    response = request(prompt(cells))
    if response is None:
        return
    try:
        values = parse_cells(response.content, cells)
    except BatchAlignmentError:
        yield BatchResponse(response)
    else:
        yield BatchResponse(response, ((paragraph, source.replace_cells(values)),))
        return
    yield from _recover_units(
        paragraph, cells, request, lambda key: prompt({key: cells[key]}),
        lambda value, key: parse_cells(value, [key])[key], source.replace_cells, stop_retries,
    )


def _lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _aligned_verse(content, source, paragraph_id):
    lines = _lines(parse_single(content, paragraph_id))
    if [bool(line.strip()) for line in lines] != [bool(line.strip()) for line in source]:
        raise BatchAlignmentError("Verse translation must preserve line and stanza breaks")
    return "\n".join(lines)


def _verse_responses(paragraph, request, prose_prompt, stop_retries, polish):
    source = _lines(paragraph.source_text)
    paragraph_id = paragraph.id if polish else None
    response = request(prose_prompt([paragraph]))
    if response is None:
        return
    try:
        value = _aligned_verse(response.content, source, paragraph_id)
    except BatchAlignmentError:
        yield BatchResponse(response)
    else:
        yield BatchResponse(response, ((paragraph, value),))
        return
    draft = _lines(paragraph.text_draft)

    def prompt(index):
        unit = paragraph.model_copy(update={
            "source_text": source[index],
            "text_draft": draft[index] if len(draft) == len(source) else "",
        })
        return prose_prompt([unit])

    yield from _recover_units(
        paragraph, [i for i, line in enumerate(source) if line.strip()], request, prompt,
        lambda value, i: _aligned_verse(value, [source[i]], paragraph_id),
        lambda values: "\n".join(values.get(i, line) for i, line in enumerate(source)),
        stop_retries,
    )


def _collect_batch_responses(responses):
    # Retain responses already received if a later isolation request fails.
    collected = []
    try:
        collected.extend(responses)
    except BaseException as exc:  # noqa: BLE001 - re-raised after paid responses are saved
        return collected, exc
    return collected, None


def translate_parallel(session, stage, prefix, rate, groups, responses, concurrency):
    completed = SimpleQueue()
    pending = set()
    error = None
    fatal = None
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        def submit():
            group = next(groups, None)
            if group is None:
                return False
            future = executor.submit(_collect_batch_responses, responses(group))
            pending.add(future)
            future.add_done_callback(completed.put)
            return True

        while True:
            while (
                error is None
                and not session.stopping()
                and not session.result.budget_reached
                and len(pending) < concurrency
                and completed.empty()
            ):
                if not submit():
                    break
            if not pending:
                break
            future = completed.get()
            pending.remove(future)
            if future.cancelled():
                continue
            results, worker_error = future.result()
            if session.stopping():
                for outstanding in pending:
                    outstanding.cancel()
            for result in results:
                try:
                    session.save_batch_response(stage, prefix, rate, result)
                except Exception as exc:  # noqa: BLE001 - defer failure until the pool drains
                    error = error or exc
            if isinstance(worker_error, FatalLLMError):
                fatal = fatal or worker_error
            else:
                error = error or worker_error
    if fatal is not None and (error is None or isinstance(error, Exception)):
        raise fatal
    if error is not None:
        raise error
