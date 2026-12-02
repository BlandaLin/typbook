"""Edition notes shared by the print and EPUB front matter."""

from dataclasses import dataclass
from datetime import date

from typbook.domain.languages import normalize_target_language, publication_labels
from typbook.domain.models import BookRecord

_SIMPLIFIED_RULES = (
    "本版系依据原著文本自动解析、机器辅助翻译并经结构化排版生成之中文阅读校样，仅供个人学习、学术查考与内部审校使用。",
    "原著之章节层级、引文、脚注、尾注、文献著录及图表编号均力求依原版体例保留；正文与注释间的上标编号与原著一一对应。",
    "专有名词、历史人名、机构与核心学术概念以全书统一术语表为准；首次出现或存在译名分歧处，得于括注中保留原文以备核查。",
    "译文虽经分阶段审校与规则质检，仍难免存在疏漏或未尽之处；引用原著观点、史料与数据，请以原版文献为准。",
)
_TRADITIONAL_RULES = (
    "本版依據原著文本解析、機器輔助翻譯與排版製成，僅供個人研讀、學術查考及內部校閱。",
    "章節層級、引文、腳註、尾註、參考文獻及圖表編號均依循原版體例。正文中的上標編號對應原著註釋。",
    "人名、機構名稱與學術術語依全書術語表統一。首次出現或有不同譯名時，於括號內附原文供查考。",
    "譯文雖經分階段校閱，仍可能有疏漏。引用原著觀點、史料或數據時，請核對原版文獻。",
)
_ENGLISH_RULES = (
    "This machine-assisted English translation was prepared for personal study and scholarly review.",
    "Chapter divisions, quotations, notes, references, and figure and table numbers follow the source edition.",
    "Names and technical terms follow the book’s glossary. Original terms may appear in parentheses.",
    "Verify quotations, historical evidence, and numerical data against the original edition before citing them.",
)
_COPY = {
    "zh-Hans": (
        ("中文书名", "原著书名", "著者", "制本日期"), _SIMPLIFIED_RULES,
        "本电子书由 Typbook 学术排版管线制作",
    ),
    "zh-Hant": (
        ("中文書名", "原著書名", "著者", "製本日期"), _TRADITIONAL_RULES,
        "本電子書由 Typbook 學術排版系統製作",
    ),
    "en": (
        ("English title", "Original title", "Author", "Edition date"), _ENGLISH_RULES,
        publication_labels("en").imprint,
    ),
}


@dataclass(frozen=True)
class Colophon:
    title: str
    metadata: tuple[tuple[str, str], ...]
    rules: tuple[str, ...]
    footer: str


def edition_colophon(book: BookRecord, title: str, edition_date: str | None) -> Colophon:
    lang = normalize_target_language(book.target_language)
    fields, rules, footer = _COPY[lang]
    if edition_date is None:
        today = date.today()
        edition_date = today.isoformat()[:7] if lang == "en" else f"{today.year} 年 {today.month} 月"
    title, original = title.strip(), book.title.strip()
    values = (title, original if original != title else "", book.author.strip(), edition_date.strip())
    metadata = tuple((key, value) for key, value in zip(fields, values, strict=True) if value)
    return Colophon(publication_labels(lang).colophon_title, metadata, rules, footer)
