"""Shared Chinese edition copy and metadata for the front matter."""

from datetime import date

COLOPHON_TITLE = "译本说明与版权信息"
COLOPHON_RULES = (
    "本版系依据原著文本自动解析、机器辅助翻译并经结构化排版生成之中文阅读校样，仅供个人学习、学术查考与内部审校使用。",
    "原著之章节层级、引文、脚注、尾注、文献著录及图表编号均力求依原版体例保留；正文与注释间的上标编号与原著一一对应。",
    "专有名词、历史人名、机构与核心学术概念以全书统一术语表为准；首次出现或存在译名分歧处，得于括注中保留原文以备核查。",
    "译文虽经分阶段审校与规则质检，仍难免存在疏漏或未尽之处；引用原著观点、史料与数据，请以原版文献为准。",
)
COLOPHON_FOOTER = "本电子书由 Typbook 学术排版管线制作"


def colophon_metadata(
    title: str, original_title: str, author: str, edition_date: str | None,
) -> list[tuple[str, str]]:
    if edition_date is None:
        today = date.today()
        edition_date = f"{today.year} 年 {today.month} 月"
    title, original_title = title.strip(), original_title.strip()
    fields = (
        ("中文书名", title),
        ("原著书名", original_title if original_title != title else ""),
        ("著者", author.strip()),
        ("制本日期", edition_date.strip()),
    )
    return [(label, value) for label, value in fields if value]
