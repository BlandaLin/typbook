"""Find recurring names in source text without calling a translation provider."""

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise

from typbook.domain.languages import language_key
from typbook.domain.models import GlossaryTerm
from typbook.storage.repository import BookRepository
from typbook.translator.terms import normalize_term

_WORD = re.compile(r"[^\W\d_]+(?:[-‑'’][^\W\d_]+)*")
_POSSESSIVE = re.compile(r"['’]s\Z", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?…。！？]")
_ROMAN = re.compile(r"[IVXLCDM]+\Z")
_CONNECTORS = frozenset({"da", "de", "del", "della", "di", "du", "des", "la", "le", "of", "the", "van", "von", "zu"})
_STOP = frozenset({
    "a", "about", "above", "across", "actually", "after", "again", "against", "all", "almost", "alone",
    "along", "already", "also", "although", "always", "am", "among", "an", "and", "another", "any",
    "anything", "appeared", "appendices", "appendix", "apr", "april", "are", "around", "as", "at", "aug",
    "august", "away", "back", "be", "became", "because", "become", "been", "before", "began", "being",
    "below", "beneath", "besides", "better", "between", "beyond", "book", "books", "both", "brought",
    "but", "by", "called", "came", "can", "cannot", "certain", "chapter", "chapters", "clearly", "come",
    "comes", "coming", "completely", "conclusion", "consequently", "consider", "could", "currently",
    "dear", "dec", "december", "decided", "despite", "did", "different", "do", "does", "doing", "done",
    "down", "during", "each", "early", "either", "else", "end", "enough", "especially", "even", "every",
    "everybody", "everyone", "everything", "except", "far", "feb", "february", "few", "figure",
    "figures", "finally", "first", "following", "for", "formerly", "found", "frequently", "fri",
    "friday", "from", "fully", "further", "furthermore", "gave", "generally", "get", "give", "given",
    "go", "going", "gone", "good", "got", "great", "had", "hardly", "has", "have", "having", "he",
    "held", "hence", "her", "here", "herself", "high", "him", "himself", "his", "how", "however", "i",
    "if", "immediately", "important", "in", "including", "indeed", "instead", "into", "introduction",
    "is", "it", "its", "itself", "jan", "january", "jul", "july", "jun", "june", "just", "kept", "known",
    "last", "later", "least", "led", "left", "less", "let", "likely", "little", "long", "look", "low",
    "made", "make", "making", "many", "mar", "march", "may", "me", "meanwhile", "merely", "met", "might",
    "mon", "monday", "moreover", "most", "much", "must", "my", "myself", "namely", "near", "necessarily",
    "neither", "never", "nevertheless", "new", "next", "no", "none", "nor", "normally", "not", "nothing",
    "nov", "november", "now", "obviously", "oct", "october", "of", "off", "often", "old", "on", "once",
    "one", "only", "onto", "or", "other", "others", "otherwise", "ought", "our", "ourselves", "out",
    "over", "own", "part", "particularly", "parts", "perhaps", "please", "present", "probably",
    "proceeds", "provided", "put", "quite", "rather", "reached", "really", "recent", "recently",
    "remained", "returned", "right", "said", "same", "sat", "saturday", "saw", "say", "saying", "second",
    "section", "sections", "see", "seems", "seen", "sep", "sept", "september", "several", "shall", "she",
    "shortly", "should", "significantly", "since", "so", "some", "somebody", "someone", "something",
    "soon", "still", "such", "suddenly", "sun", "sunday", "sure", "table", "tables", "take", "taken",
    "tell", "than", "that", "the", "their", "them", "themselves", "then", "there", "thereby",
    "therefore", "these", "they", "third", "this", "those", "though", "through", "thu", "thurs",
    "thursday", "thus", "till", "to", "today", "together", "too", "took", "toward", "towards", "true",
    "tue", "tues", "tuesday", "turned", "two", "under", "unless", "until", "up", "upon", "us", "used",
    "very", "via", "was", "we", "wed", "wednesday", "well", "went", "were", "what", "whatever", "when",
    "whenever", "where", "whether", "which", "while", "who", "whoever", "whom", "whose", "why", "will",
    "with", "within", "without", "would", "yet", "you", "your", "yours", "yourself",
})
_ORDINALS = {"first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"}
_NAME_MODIFIERS = _ORDINALS | {"great", "little", "lower", "new", "old", "upper"}
_HONORIFICS = {"dr", "mr", "mrs", "ms", "prof", "rev", "sr", "jr"}
_STOPS_BY_LANGUAGE = {
    "fr": {
        "le", "la", "les", "l", "d", "un", "une", "des", "du", "de", "ce", "cet", "cette", "ces",
        "il", "ils", "elle", "elles", "nous", "vous", "on", "mais", "en", "et", "ou", "où", "dans",
        "par", "pour", "sur", "puis", "selon", "au", "aux", "après", "alors", "comme",
    },
    "de": {
        "der", "die", "das", "dem", "den", "des", "ein", "eine", "einer", "einem", "einen", "eines",
        "im", "in", "ins", "am", "an", "auf", "aus", "bei", "bis", "mit", "nach", "für", "über",
        "und", "oder", "als", "aber", "auch", "es", "er", "sie", "wir", "man", "zu", "zum", "zur",
        "von", "vor", "seine", "ihre", "dieser", "diesem", "diese", "dieses", "dabei", "dann", "jedoch",
    },
    "ru": {
        "и", "в", "во", "на", "у", "к", "ко", "из", "по", "с", "со", "о", "об", "от", "до", "за",
        "без", "над", "при", "под", "но", "или", "не", "как", "а", "этот", "эта", "это", "эти",
        "он", "она", "они", "мы", "вы", "его", "её", "ее", "их", "когда", "после", "затем", "однако",
    },
}
_GERMAN_TITLES = {"dr", "prof", "herr", "frau", "professor", "professorin"}
_GERMAN_REPORTING = {"sagt", "sagte", "sagen", "schreibt", "schrieb", "erklärte",
                     "erwiderte", "betonte", "argumentierte", "antwortete", "meinte"}
_REPORTING_VERBS = {
    "added", "argued", "arrived", "asserted", "declared", "died", "explained", "joined", "left", "lived",
    "met", "opposed", "replied", "resigned", "responded", "said", "spoke", "testified", "visited", "voted", "wrote",
}
_MAX_WORDS = 7


@lru_cache(maxsize=16384)
def _normalized_word(word: str, language: str) -> str:
    word = _POSSESSIVE.sub("", normalize_term(word)).replace("’", "'").replace("‑", "-")
    if language != "en":
        return word
    if word.endswith("ies") and len(word) >= 7:
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes", "zzes")):
        return word[:-2]
    if len(word) >= 5 and word.endswith("s") and not word.endswith(("ss", "us", "is", "as", "os")):
        return word[:-1]
    return word


def _term_key(term: str, language: str) -> tuple[str, ...]:
    return tuple(_normalized_word(m[0], language) for m in _WORD.finditer(unicodedata.normalize("NFC", term)))


def _title_word(word: str, language: str) -> bool:
    if len(word) <= 1 or not word[0].isupper() or _ROMAN.fullmatch(word):
        return False
    lower = word.lower().replace("’", "'")
    stem = lower.partition("'")[0]
    if language in _STOPS_BY_LANGUAGE:
        return stem not in _STOPS_BY_LANGUAGE[language] and stem not in (_GERMAN_TITLES | _HONORIFICS)
    if lower.endswith("n't") and (stem[:-1] in _STOP or lower in {"don't", "won't", "shan't"}):
        return False
    return stem not in _HONORIFICS and (stem not in _STOP or stem in _NAME_MODIFIERS)


def _abuts(text: str, left: re.Match[str], right: re.Match[str]) -> bool:
    return text[left.end():right.start()].isspace()


def _mostly_upper(text: str) -> bool:
    upper = sum(char.isupper() for char in text)
    return upper > 0 and upper >= 9 * sum(char.islower() for char in text)


def _has_name_evidence(text: str, tokens: list[re.Match[str]], i: int, language: str) -> bool:
    first = tokens[i]
    if language == "de":
        # German capitalizes common nouns too. A title, reporting verb or acronym
        # is stronger evidence for a single-word name than capitalization alone.
        previous = tokens[i - 1][0].lower() if i else ""
        following = tokens[i + 1][0].lower() if i + 1 < len(tokens) else ""
        return (first[0].isupper() or previous in _GERMAN_TITLES
                or (following in _GERMAN_REPORTING and _abuts(text, first, tokens[i + 1]))
                or (previous in _GERMAN_REPORTING and _abuts(text, tokens[i - 1], first)))
    if i and (tokens[i - 1][0].lower() in _HONORIFICS
              or not _SENTENCE_END.search(text[tokens[i - 1].end():first.start()])):
        return True
    word = first[0]
    person = (
        i + 1 < len(tokens) and not word.lower().endswith(("ly", "ing", "ed"))
        and tokens[i + 1][0] in _REPORTING_VERBS and _abuts(text, first, tokens[i + 1])
    )
    return person or word.isupper() or bool(_POSSESSIVE.search(word)) or any(
        not char.isascii() and char.isalpha() for char in word
    )


def _title_spans(text: str, tokens: list[re.Match[str]], language: str):
    for i, first in enumerate(tokens):
        if not _title_word(first[0], language):
            continue
        if first[0].lower() not in _NAME_MODIFIERS and _has_name_evidence(text, tokens, i, language):
            yield i, i + 1
        connectors = 0
        for j in range(i + 1, min(i + _MAX_WORDS, len(tokens))):
            word = tokens[j][0]
            if not _abuts(text, tokens[j - 1], tokens[j]):
                break
            if _title_word(word, language) and word.lower() not in _ORDINALS:
                connectors = 0
                yield i, j + 1
            elif word in _CONNECTORS and connectors < 2:
                connectors += 1
            else:
                break


@dataclass(frozen=True)
class TermCandidate:
    term_src: str
    frequency: int
    paragraph_count: int
    translated_paragraph_count: int
    context: str


@dataclass
class _Counts:
    total_frequency: int = 0
    non_initial_cap: int = 0
    paragraphs: int = 0
    translated: int = 0
    context: str = ""
    cap_starts: set[int] = field(default_factory=set)  # Token positions across the book.
    spellings: Counter[str] = field(default_factory=Counter)

    @property
    def cap_frequency(self) -> int:
        return len(self.cap_starts)


def _excerpt(text: str, start: int, end: int) -> str:
    left, right = max(0, start - 52), min(len(text), end + 65)
    sample = " ".join(text[left:right].split())
    if len(sample) > 160:
        sample = sample[:160].rstrip() + "…"
    return ("…" if left else "") + sample + ("…" if right < len(text) and not sample.endswith("…") else "")


def _discover(sources: Iterable[tuple[str, bool]], language: str) -> set[tuple[str, ...]]:
    keys = set()
    for source, _ in sources:
        if _mostly_upper(source):
            continue
        text = unicodedata.normalize("NFC", source)
        tokens = list(_WORD.finditer(text))
        for i, j in _title_spans(text, tokens, language):
            keys.add(tuple(_normalized_word(token[0], language) for token in tokens[i:j]))
    return keys


def _count_occurrences(sources, keys, language):
    sizes = defaultdict(set)
    counts = {key: _Counts() for key in keys}
    for key in keys:
        sizes[key[0]].add(len(key))
    token_offset = 0
    for source, translated in sources:
        count_capitals = not _mostly_upper(source)
        text = unicodedata.normalize("NFC", source)
        tokens = list(_WORD.finditer(text))
        words = [_normalized_word(token[0], language) for token in tokens]
        spaces = [_abuts(text, left, right) for left, right in pairwise(tokens)]
        seen = set()
        for i, word in enumerate(words):
            for size in sizes.get(word, ()):
                stop = i + size
                key = tuple(words[i:stop])
                if len(key) != size or key not in counts or not all(spaces[i:stop - 1]):
                    continue
                matches = counts[key]
                matches.total_frequency += 1
                if count_capitals and tokens[i][0][0].isupper() and tokens[stop - 1][0][0].isupper():
                    matches.cap_starts.add(token_offset + i)
                    if size == 1 and _has_name_evidence(text, tokens, i, language):
                        matches.non_initial_cap += 1
                    spelling = " ".join(token[0] for token in tokens[i:stop])
                    matches.spellings[_POSSESSIVE.sub("", spelling)] += 1
                if key not in seen:
                    if not matches.context or (translated and not matches.translated):
                        matches.context = _excerpt(text, tokens[i].start(), tokens[stop - 1].end())
                    matches.paragraphs += 1
                    matches.translated += translated
                    seen.add(key)
        token_offset += len(tokens)
    return counts


def _covered_subterms(qualified, counts):
    covered = set()
    for key in (key for key in qualified if len(key) > 1):
        starts = counts[key].cap_starts
        offsets = defaultdict(list)
        for start in range(len(key)):
            for stop in range(start + 1, len(key) + 1):
                subterm = key[start:stop]
                if subterm != key and subterm in qualified and subterm not in covered:
                    offsets[subterm].append(start)
        for subterm, positions in offsets.items():
            other = counts[subterm]
            if 10 * len(starts) * len(positions) < 7 * other.cap_frequency:
                continue
            inside = {start + offset for start in starts for offset in positions}
            if 10 * len(inside & other.cap_starts) >= 7 * other.cap_frequency:
                covered.add(subterm)
    return covered


def scan_book_terms(
    repo: BookRepository, book_id: str, *, min_freq: int = 3, limit: int = 150,
    sources: tuple[tuple[str, bool], ...] | None = None,
) -> list[TermCandidate]:
    """Rank names by capitalized frequency and report total matching occurrences."""
    if min_freq < 1 or limit < 1:
        raise ValueError("Minimum frequency and limit must be positive")
    language = language_key(repo.get_book(book_id).source_language)
    keys = _discover(repo.glossary_scan_sources(book_id) if sources is None else sources, language)
    counts = _count_occurrences(repo.glossary_scan_sources(book_id) if sources is None else sources, keys, language)
    qualified = {
        key for key, matches in counts.items()
        if matches.cap_frequency >= min_freq and (language != "de" or matches.paragraphs >= 2)
        and (len(key) > 1 or (
            matches.non_initial_cap and 100 * matches.cap_frequency >= 55 * matches.total_frequency
        ))
    }
    excluded = _covered_subterms(qualified, counts)
    excluded.update(_term_key(t.term_src, language) for t in repo.approved_terms(book_id))
    results = []
    for key in qualified - excluded:
        matches = counts[key]
        representative = matches.spellings.most_common(1)[0][0]
        candidate = TermCandidate(
            representative, matches.total_frequency, matches.paragraphs, matches.translated, matches.context,
        )
        results.append((matches.cap_frequency, candidate))
    results.sort(key=lambda row: (-row[0], row[1].term_src.casefold(), row[1].term_src))
    return [candidate for _, candidate in results[:limit]]


def add_pending_terms(repo: BookRepository, book_id: str, candidates: Iterable[TermCandidate]) -> int:
    """Add unreviewed names without replacing existing entries or guessing translations."""
    with repo.atomic():
        language = language_key(repo.get_book(book_id).source_language)
        existing = {_term_key(t.term_src, language) for t in repo.list_glossary_terms(book_id)}
        added = 0
        for candidate in candidates:
            key = _term_key(candidate.term_src, language)
            if key not in existing:
                repo.save_term(GlossaryTerm(
                    book_id=book_id, term_src=candidate.term_src, term_tgt="", note=candidate.context,
                ))
                existing.add(key)
                added += 1
        return added
