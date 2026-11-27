// Chinese reading edition. Font files are supplied by the environment.
#let serif = ("Source Han Serif SC", "Noto Serif CJK SC")
#let sans = ("Source Han Sans SC", "Noto Sans CJK SC")
#let kai = ("LXGW WenKai GB", ..serif)
#let running-chapter = state("typbook.running-chapter", [])
#let reading-mode = state("typbook.reading-mode", "monolingual")
#let author-notes = counter("typbook.author-notes")
#let translator-notes = counter("typbook.translator-notes")

#let book(title: "", author: "", running-title: auto, subtitle: none,
  original-title: none, mode: "monolingual", body) = {
  set document(title: title, author: author)
  set text(font: serif, size: 12pt, lang: "zh", region: "CN",
    cjk-latin-spacing: auto, hyphenate: false)
  set par(justify: true, first-line-indent: (amount: 2em, all: true),
    leading: 0.84em, spacing: 0.84em)
  set page(paper: "a5", margin: (top: 18mm, x: 18mm, bottom: 20mm))
  set heading(numbering: none)
  show heading: set text(font: sans, weight: "bold")
  show heading: set par(first-line-indent: 0pt, justify: false)
  show heading.where(level: 1): set align(center)
  show heading.where(level: 1): set text(size: 22pt)
  show heading.where(level: 1): set block(above: 0pt, below: 18pt)
  show heading.where(level: 2): set text(size: 16pt)
  show heading.where(level: 3): set text(size: 14pt)
  show heading.where(level: 4): set text(size: 12pt)
  show quote.where(block: true): it => {
    set text(font: kai)
    set par(first-line-indent: 0pt)
    show strong: set text(font: serif, weight: "bold")
    block(inset: (x: 1em), above: 0.8em, below: 0.8em, it.body)
  }
  show footnote.entry: set par(first-line-indent: 0pt)

  // Unnumbered title leaf, followed by an independent logical page sequence.
  page(header: none, footer: none, align(center, {
    set par(first-line-indent: 0pt, justify: false)
    v(0.35fr)
    block(text(font: sans, size: 28pt, weight: "bold", title))
    block(above: 1.2em, below: 1.15em, line(length: 36%, stroke: 0.5pt + luma(120)))
    if subtitle != none { block(text(size: 15pt, fill: luma(55), subtitle)) }
    if author != "" { block(above: 1.15em, text(size: 12pt, author)) }
    v(1fr)
    if original-title != none {
      block(below: 0.7em, text(size: 9.5pt, fill: luma(95), original-title))
    }
    block(text(size: 8pt, fill: luma(115))[中文排版 · Typbook])
    v(0.12fr)
  }))
  let even-title = if running-title == auto { title } else { running-title }
  set page(
    numbering: "1",
    header: context {
      let p = counter(page).get().first()
      let physical = here().page()
      let opening = query(<typbook-chapter-start>).any(h => h.location().page() == physical)
      if p > 1 and not opening {
        set text(size: 8pt, fill: luma(75))
        set par(first-line-indent: 0pt)
        if calc.odd(p) { align(right, running-chapter.get()) } else { align(left, even-title) }
      }
    },
    footer: context {
      let p = counter(page).get().first()
      set text(size: 9pt)
      set par(first-line-indent: 0pt)
      align(if calc.odd(p) { right } else { left }, str(p))
    },
  )
  counter(page).update(1)
  reading-mode.update(mode)
  body
}

#let chapter(title, short-title: auto) = {
  pagebreak(weak: true)
  running-chapter.update(if short-title == auto { title } else { short-title })
  counter(footnote).update(0)
  author-notes.update(0)
  translator-notes.update(0)
  [#heading(level: 1, title) <typbook-chapter-start>]
}

#let bilingual-pair(src, tgt) = {
  context if reading-mode.get() == "bilingual" {
    block(below: 0.35em, {
      set text(size: 0.82em, fill: luma(90), weight: "regular")
      set par(first-line-indent: 0pt, justify: false)
      src
    })
  }
  // A literal target outside the context also supplies the PDF bookmark text.
  tgt
}

#let caption(body) = block(above: 0.4em, below: 0.8em, {
  set text(size: 10pt)
  set par(first-line-indent: 0pt, justify: false)
  body
})

#let page-note(body, sequence, pattern) = {
  sequence.step()
  context {
    let mark = numbering(pattern, sequence.get().first())
    footnote(numbering: _ => mark, text(size: 9pt, body))
  }
}
#let fn(body) = page-note(body, author-notes, "a")
#let trnote(body) = page-note(body, translator-notes, "*")

#let noteref(body) = super(typographic: true, size: 0.72em, body)

#let notes-group(body) = block(above: 0.85em, below: 0.85em, inset: (left: 1em), {
  line(length: 26%, stroke: 0.4pt + luma(180))
  v(0.55em)
  body
})

#let note-block(body) = block(above: 0.35em, below: 0.35em, {
  set text(size: 9.5pt)
  set par(first-line-indent: 0pt, justify: false, leading: 0.55em)
  body
})

#let bib-entry(body, source: none) = block(above: 0.45em, below: 0.45em, {
  set text(size: 10.5pt)
  let hanging(copy) = par(first-line-indent: 0pt, hanging-indent: 2em,
    justify: false, spacing: 0.45em, copy)
  if source != none {
    block(below: 0.35em, {
      set text(size: 0.9em, fill: luma(90))
      hanging(source)
    })
  }
  hanging(body)
})

// Items carry their original printed label, including gaps and nonnumeric labels.
#let endnotes(items) = {
  set text(size: 10pt)
  set par(first-line-indent: 0pt, justify: false)
  block(above: 2em, below: 0.7em, sticky: true, text(font: sans, weight: "bold")[注释])
  grid(columns: (auto, 1fr), column-gutter: 0.75em, row-gutter: 0.6em,
    align: (right, left), ..items.map(item => (item.n, item.body)).flatten())
}
