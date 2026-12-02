"""XHTML and styles for figures and structured tables in an EPUB chapter."""

from collections.abc import Callable

from typbook.domain.models import AssetRecord
from typbook.domain.tables import TableGrid
from typbook.renderer.book_elements import asset_filename

ELEMENT_STYLES = """\
.book-figure { margin: 1.2em 0; text-align: center; break-inside: avoid; }
.book-figure img { max-width: 100%; height: auto; }
.book-figure figcaption, .book-table caption { margin: .4em 0; font-size: .9em; }
.book-figure p, .verse-block p, .callout-block p { text-indent: 0; }
.table-wrap { max-width: 100%; overflow-x: auto; margin: 1em 0; }
.book-table { width: 100%; border-collapse: collapse; border-top: 1pt solid; border-bottom: 1pt solid; }
.book-table thead { border-bottom: .5pt solid; }
.book-table th, .book-table td { padding: .3em .55em; text-align: left; vertical-align: top; }
.verse-block { margin: .8em 0 .8em 2em; line-height: 1.9; }
.verbatim-block { padding: .65em; background: #f8f8f8; border: 1px solid #ddd; overflow-x: auto; }
.verbatim-block code { font-family: monospace; }
.callout-block { margin: .85em 0; padding: .6em .9em; background: #f8f8f8; border-left: 2px solid #999; }
"""

THEME_STYLES = """\
.theme-editorial-b5, .theme-bilingual-spread {
  max-width: 44em; margin: 1.8em auto; padding: 0 5%; line-height: 1.85;
}
.theme-editorial-b5 h1, .theme-bilingual-spread h1 {
  text-align: left; padding-bottom: .5em; border-bottom: 1px solid #aaa;
  font-family: "Noto Sans CJK SC", "Source Han Sans SC", sans-serif;
}
html[lang="zh-Hant"] .theme-editorial-b5 h1, html[lang="zh-Hant"] .theme-bilingual-spread h1 {
  font-family: "Source Han Sans TC", "Noto Sans CJK TC", sans-serif;
}
html[lang="en"] .theme-editorial-b5 h1, html[lang="en"] .theme-bilingual-spread h1 {
  font-family: "Source Sans 3", Arial, sans-serif;
}
.theme-editorial-b5 .book-figure, .theme-bilingual-spread .book-figure { margin: 1.8em 0; }
.theme-editorial-b5 .table-wrap, .theme-bilingual-spread .table-wrap { margin: 1.6em 0; }
.theme-editorial-b5 .book-table th, .theme-editorial-b5 .book-table td,
.theme-bilingual-spread .book-table th, .theme-bilingual-spread .book-table td { padding: .55em .65em; }
.theme-bilingual-spread .bilingual-pair { margin: .75em 0; }
.theme-bilingual-spread .bilingual-pair p { margin: .25em 0; text-indent: 0; overflow-wrap: anywhere; }
.theme-bilingual-spread .bilingual-pair .bilingual-src { font-size: .865em; line-height: 1.65; }
@media (min-width: 48em) {
  .theme-bilingual-spread .bilingual-pair {
    display: grid; grid-template-columns: minmax(0, .92fr) minmax(0, 1.08fr); column-gap: 1.4em;
  }
  .theme-bilingual-spread .bilingual-pair > p + p { position: relative; }
  .theme-bilingual-spread .bilingual-pair > p + p::before {
    content: ""; position: absolute; top: 0; bottom: 0; left: -.7em; border-left: 1px solid #ccc;
  }
}
"""


def figure(asset: AssetRecord, caption: str, alt: str) -> str:
    image = f'<img src="../images/{asset_filename(asset)}" alt="{alt}"/>'
    label = f"<figcaption>{caption}</figcaption>" if caption else ""
    return f'<figure class="book-figure">{image}{label}</figure>'


def _row(cells: tuple[str, ...], format_text: Callable[[str], str], *, header: bool = False) -> str:
    tag, scope = ('th', ' scope="col"') if header else ('td', '')
    content = "".join(f"<{tag}{scope}>{format_text(cell)}</{tag}>" for cell in cells)
    return f"<tr>{content}</tr>"


def table(grid: TableGrid, format_text: Callable[[str], str]) -> str:
    caption = f"<caption>{format_text(grid.caption)}</caption>" if grid.caption else ""
    header = f"<thead>{_row(grid.headers, format_text, header=True)}</thead>" if grid.headers else ""
    rows = "".join(_row(row, format_text) for row in grid.rows)
    return f'<div class="table-wrap"><table class="book-table">{caption}{header}<tbody>{rows}</tbody></table></div>'
