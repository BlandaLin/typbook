// Reading editions. Font files are supplied by the environment.
#let serif = ("Source Han Serif SC", "Noto Serif CJK SC")
#let sans = ("Source Han Sans SC", "Noto Sans CJK SC")
#let kai = ("LXGW WenKai GB", ..serif)
#let typefaces(lang) = {
  if lang == "zh-Hant" {
    let tc-serif = ("Source Han Serif TC", "Noto Serif CJK TC", ..serif)
    (serif: tc-serif, sans: ("Source Han Sans TC", "Noto Sans CJK TC", ..sans),
      kai: ("LXGW WenKai TC", ..tc-serif))
  } else if lang == "en" {
    let western = ("Libertinus Serif", "New Computer Modern")
    (serif: western, sans: western, kai: western)
  } else { (serif: serif, sans: sans, kai: kai) }
}
#let source-locale(lang) = {
  if lang == "en" { (lang: "en", region: "US") }
  else if lang == "zh-Hant" { (lang: "zh", region: "TW") }
  else if lang == "zh-Hans" { (lang: "zh", region: "CN") }
  else { (lang: lang, region: none) }
}
#let original-language = state("typbook.original-language", source-locale("en"))
#let edition-language = state("typbook.edition-language", "zh-Hans")
#let running-chapter = state("typbook.running-chapter", [])
#let reading-mode = state("typbook.reading-mode", "monolingual")
#let reading-theme = state("typbook.reading-theme", "academic-a5")
#let author-notes = counter("typbook.author-notes")
#let translator-notes = counter("typbook.translator-notes")

#let heading-block(reserve, body, above: 0pt, below: 0pt) = {
  // Reserve space for the next lines even when a heading's trailing gap fits by itself.
  let room = reserve + below
  block(sticky: true, breakable: false, above: above, below: below,
    inset: (bottom: room), body)
  v(-room)
}

#let heading-group(body) = heading-block(48pt, body)

#let heading-gaps = ((0pt, 18pt), (1.4em, 0.8em), (1.2em, 0.85em), (1em, 0.7em))

#let keep-heading(level, body, modern: false) = {
  let (above, below) = heading-gaps.at(calc.min(4, level) - 1)
  let printed = if modern and level == 1 {
    block(width: 100%, {
      body
      v(0.45em)
      line(length: 100%, stroke: 0.45pt + luma(155))
    })
  } else { body }
  heading-block(36pt, printed, above: above, below: below)
}

// A heading's semantic body feeds the outline and the bookmark. Show its printed copy once.
#let book-heading(level, clean, printed, chapter-start: false) = {
  show heading: it => context keep-heading(level, printed, modern: reading-theme.get() != "academic-a5")
  if chapter-start { [#heading(level: level, clean) <typbook-chapter-start>] }
  else { heading(level: level, clean) }
}

#let colophon-page(info, sans: sans) = {
  set par(first-line-indent: 0pt, justify: false, leading: 0.55em)
  v(13mm)
  block(below: 1.15em, text(font: sans, size: 18pt, weight: "bold", info.title))
  for (key, value) in info.metadata {
    block(below: 0.45em, [#strong(key)　#value])
  }
  v(1.25em)
  enum(indent: 1.2em, body-indent: 0.5em, spacing: 0.65em, ..info.rules)
  v(1fr)
  align(center, text(size: 9pt, fill: luma(90), info.footer))
}

#let book(title: "", author: "", running-title: auto, subtitle: none,
  cover-style: "classic", translator: none, series-name: none, cover-image: none,
  original-title: none, mode: "monolingual", show-toc: false, latin-font: none,
  recto: false, colophon: none, theme: "academic-a5", target-lang: "zh-Hans", source-lang: "en", body) = {
  let traditional = target-lang == "zh-Hant"
  let english = target-lang == "en"
  let original-locale = source-locale(source-lang)
  let (serif: serif, sans: sans, kai: kai) = typefaces(target-lang)
  let modern = theme != "academic-a5"
  let body-size = if modern { 11pt } else { 12pt }
  let s = body-size / 12pt
  let leading = (18pt - 8.75pt) * s
  let body-font = if latin-font == none { serif } else { (latin-font, ..serif) }
  set document(title: title, author: author)
  set text(font: body-font, size: body-size, lang: "zh", region: "CN",
    cjk-latin-spacing: auto, hyphenate: false)
  set text(lang: "zh", region: "TW") if traditional
  set text(lang: "en", region: "US", hyphenate: true) if english
  set par(justify: true, first-line-indent: (amount: 2em, all: true),
    leading: leading, spacing: leading)
  set par(first-line-indent: 1.5em) if english
  show: content => {
    if english { content } else {
      show emph: it => text(font: kai, it.body)
      show regex("[“”‘’…—–‥]"): set text(font: serif) if latin-font != none
      show regex("\\p{Latin}+(?:[’‘]\\p{Latin}+)+"): set text(lang: "en", region: "US")
      content
    }
  }
  let margins = if theme == "editorial-b5" { (top: 25mm, x: 25mm, bottom: 27mm) }
    else if modern { (top: 22mm, x: 20mm, bottom: 24mm) }
    else { (top: 18mm, x: 18mm, bottom: 20mm) }
  set page(paper: if modern { "iso-b5" } else { "a5" }, margin: margins)
  set heading(numbering: none)
  show heading: set text(font: sans, weight: "bold")
  show heading: set par(first-line-indent: 0pt, justify: false)
  show heading.where(level: 1): set align(if modern { left } else { center })
  show heading.where(level: 1): set text(size: if modern { 23pt } else { 22pt })
  show heading.where(level: 2): set text(size: 16pt)
  show heading.where(level: 3): set text(size: 14pt)
  show heading.where(level: 4): set text(size: 12pt)
  let keep-heading = keep-heading.with(modern: modern)
  show heading: it => keep-heading(it.level, it.body)
  show quote.where(block: true): it => {
    set text(font: kai)
    set par(first-line-indent: 0pt, leading: leading)
    show strong: set text(font: serif, weight: "bold")
    block(inset: (x: 1em), above: 0.8em, below: 0.8em, it.body)
  }
  show footnote.entry: set par(first-line-indent: 0pt)

  // Front matter is unnumbered. The first chapter starts its own page sequence.
  let imprint = if english { [Typeset with Typbook] } else if traditional { [繁體排版 · Typbook] }
    else { [中文排版 · Typbook] }
  let credit = if translator != none {
    if english { [Translated by #translator] } else if traditional { [#translator　譯] }
    else { [#translator　译] }
  }
  let source-title = if original-title != none {
    text(size: 9.5pt, ..original-locale, fill: luma(95), original-title)
  }
  let plate(height) = align(center, block(width: 90%, inset: 4mm, stroke: 0.4pt + luma(185),
    image(cover-image, width: 100%, height: height, fit: "contain")))
  let accent = rgb("#a53e30")
  let front = if cover-style == "classic" { align(center, {
    set par(first-line-indent: 0pt, justify: false)
    v(0.35fr)
    if series-name != none { block(below: 1em, text(size: 10pt, series-name)) }
    block(text(font: sans, size: 28pt, weight: "bold", title))
    block(above: 1.2em, below: 1.15em, line(length: 36%, stroke: 0.5pt + luma(120)))
    if subtitle != none { block(text(size: 15pt, fill: luma(55), subtitle)) }
    if author != "" { block(above: 1.15em, text(size: 12pt, author)) }
    if credit != none { block(text(size: 10pt, credit)) }
    if cover-image != none { v(5mm); plate(42mm) }
    v(1fr)
    if source-title != none { block(below: 0.7em, source-title) }
    block(text(size: 8pt, fill: luma(115), imprint))
    v(0.12fr)
  }) } else {
    set par(first-line-indent: 0pt, justify: false)
    let illustrated = cover-style == "illustrated" and cover-image != none
    let rule() = line(length: 100%, stroke: 0.4pt + luma(160))
    block(width: 100%, height: if illustrated { 1mm } else { 3mm }, fill: accent)
    if series-name != none { block(above: 2mm, text(font: sans, size: 10pt, series-name)) }
    v(if illustrated { 0.18fr } else { 0.65fr })
    block(text(font: sans, size: if illustrated { 25pt } else { 29pt }, weight: "bold", title))
    if subtitle != none { rule(); block(text(size: 14pt, fill: luma(70), subtitle)) }
    if cover-image != none {
      v(0.2fr)
      plate(if illustrated { 56mm } else { 40mm })
    }
    v(1fr)
    rule()
    grid(columns: (1fr, 1fr), column-gutter: 1em,
      text(size: 11pt, author), align(right, text(size: 10pt, credit)))
    if source-title != none { block(above: 2mm, source-title) }
    v(3mm)
    block(text(font: sans, size: 8pt, fill: luma(95), imprint))
  }
  page(header: none, footer: none, front)
  if colophon != none {
    page(header: none, footer: none, numbering: none, colophon-page(colophon, sans: sans))
  }
  if show-toc {
    page(header: none, footer: none, numbering: none, {
      set par(first-line-indent: 0pt, justify: false)
      if english or traditional {
        outline(title: if english { [Contents] } else { [目錄] }, indent: 2em, depth: 3)
      } else { outline(title: [目录], indent: 2em, depth: 3) }
    })
  }
  if recto { pagebreak(to: "odd", weak: true) }
  let even-title = if running-title == auto { title } else { running-title }
  set page(
    numbering: "1",
    header: context {
      let p = counter(page).get().first()
      let physical = here().page()
      let opening = query(<typbook-chapter-start>).any(h => h.location().page() == physical)
      if p > 1 and not opening {
        set text(size: 8pt, fill: luma(50))
        set text(fill: luma(85)) if modern
        set par(first-line-indent: 0pt)
        if calc.odd(p) { align(right, running-chapter.get()) } else { align(left, even-title) }
      }
    },
    footer: context {
      let p = counter(page).get().first()
      set text(size: 9pt, fill: luma(40))
      set text(size: 8pt, fill: luma(85)) if modern
      set par(first-line-indent: 0pt)
      align(if modern { center } else if calc.odd(p) { right } else { left }, str(p))
    },
  )
  counter(page).update(1)
  reading-theme.update(theme)
  reading-mode.update(mode)
  original-language.update(original-locale)
  edition-language.update(target-lang)
  body
}

#let chapter(title, short-title: auto, recto: false) = {
  if recto { pagebreak(to: "odd", weak: true) }
  else { pagebreak(weak: true) }
  running-chapter.update(if short-title == auto { title } else { short-title })
  counter(footnote).update(0)
  author-notes.update(0)
  translator-notes.update(0)
  if short-title == auto { [#heading(level: 1, title) <typbook-chapter-start>] }
  else { book-heading(1, short-title, title, chapter-start: true) }
}

#let stacked-pair(src, tgt) = {
  context if reading-mode.get() == "bilingual" {
    block(below: 0.35em, {
      set text(..original-language.get())
      set text(size: 0.82em, fill: luma(90), weight: "regular")
      set par(first-line-indent: 0pt, justify: false)
      src
    })
  }
  // A literal target outside the context also supplies the PDF bookmark text.
  tgt
}

#let bilingual-pair(src, tgt) = context {
  if reading-theme.get() == "bilingual-spread" and reading-mode.get() == "bilingual" {
    grid(columns: (0.92fr, 1.08fr), column-gutter: 1.4em,
      grid.vline(x: 1, stroke: 0.4pt + luma(205)),
      {
        set text(size: 9.5pt, fill: luma(80), weight: "regular", ..original-language.get())
        set par(first-line-indent: 0pt, justify: false, leading: 0.68em)
        src
      },
      grid.cell(inset: (left: 0.7em), {
        set text(size: 11pt)
        set par(first-line-indent: 0pt, justify: false, leading: 0.7em)
        tgt
      }),
    )
  } else { stacked-pair(src, tgt) }
}

#let caption(body) = block(above: 0.4em, below: 0.8em, {
  set text(size: 10pt)
  set par(first-line-indent: 0pt, justify: false)
  body
})

#let book-figure(path, caption: none) = block(breakable: false, width: 100%, {
  set par(first-line-indent: 0pt, justify: false)
  show figure.caption: set text(size: 10pt)
  context {
    let bounds = measure(image(path))
    let modern = reading-theme.get() != "academic-a5"
    let (available, height) = if modern { (126mm, 133mm) } else { (112mm, 110mm) }
    let width = calc.min(available, bounds.width, height * (bounds.width / bounds.height))
    if modern { v(0.35em) }
    figure(image(path, width: width), caption: caption, numbering: none, supplement: none)
    if modern { v(0.35em) }
  }
})

#let book-table(columns, caption: none, headers: (), rows: ()) = context {
  let modern = reading-theme.get() != "academic-a5"
  if modern { v(0.6em) }
  set text(size: 10pt)
  set par(first-line-indent: 0pt, justify: false, leading: 0.5em)
  if caption != none {
    block(sticky: true, below: 0.55em, align(center, caption))
  }
  let top = table.hline(stroke: 1pt)
  let bottom = table.hline(stroke: 1pt)
  let head = if headers.len() == 0 {
    top
  } else {
    table.header(repeat: true, top, ..headers.map(cell => strong(cell)), table.hline(stroke: 0.5pt))
  }
  let padding = if modern { (x: 6pt, y: 6pt) } else { (x: 5pt, y: 4pt) }
  table(columns: (1fr,) * columns, stroke: none, inset: padding,
    head, ..rows.flatten(), bottom)
  if modern { v(0.6em) }
}

#let verse-block(body) = context block(inset: (left: 2em), above: 0.8em, below: 0.8em, {
  set text(font: typefaces(edition-language.get()).kai)
  set par(first-line-indent: 0pt, justify: false, leading: 0.85em)
  body
})

#let verbatim-block(body) = block(width: 100%, fill: luma(248), stroke: 0.4pt + luma(215),
  inset: 8pt, above: 0.8em, below: 0.8em, {
    set par(first-line-indent: 0pt, justify: false)
    show raw: set text(size: 9pt)
    body
  })

#let callout-block(body) = block(width: 100%, fill: luma(248),
  stroke: (left: 1.2pt + luma(150)), inset: (x: 11pt, y: 8pt), above: 0.8em, below: 0.8em, {
    set par(first-line-indent: 0pt, leading: 0.65em)
    body
  })

#let scene-divider() = block(width: 100%, above: 0.9em, below: 0.9em, {
  set par(first-line-indent: 0pt, justify: false)
  align(center, text(fill: luma(120), "*  *  *"))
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
#let endnotes(items, titled: true) = {
  set text(size: 10pt)
  set par(first-line-indent: 0pt, justify: false)
  if titled {
    context {
      let lang = edition-language.get()
      let title = if lang == "en" { [Notes] } else if lang == "zh-Hant" { [註釋] } else { [注释] }
      block(above: 2em, below: 0.7em, sticky: true, text(font: typefaces(lang).sans, weight: "bold", title))
    }
  }
  grid(columns: (20pt, 1fr), column-gutter: 0.75em, row-gutter: 0.6em,
    align: (right, left), ..items.map(item => (item.n, item.body)).flatten())
}
