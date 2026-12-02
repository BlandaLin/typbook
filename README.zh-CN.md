# Typbook

[English](README.md) · 简体中文

Typbook 用一份本地 SQLite 书库完成学术书籍的翻译、校对和排版。带文本层的 PDF、扫描 PDF 经 OCR 得到的页面、EPUB、DOCX 和 Markdown 均可导入。原文、译稿、图像、术语和用量按章、段保存，中断后可以续译，也能只重做某一段。

从导入到出版，Typbook 保留配图、表格、诗节、原样文本、侧栏、块引文和注释。模型能复用书级与章级提示词前缀，初译和润色可以分别交给不同服务。命令行和 Swiss Editorial Web 工作台共用书库，支持三套出版主题，可导出 EPUB 3、PDF、Typst 源稿和校对用 Markdown。

## 30 秒上手

准备好 Python 3.11+ 和 uv 后，在源码仓库根目录运行下列命令。示例使用随仓库提供的小型 PDF。离线安装要求 uv 缓存中已有锁文件所列的软件包。首次在联网开发机上安装时，可从同步命令中去掉 `--offline` 以获取依赖。

```sh
uv sync --locked --offline --extra ui
uv run --no-sync --offline typbook parse tests/fixtures/continuation.pdf --db work/book.db
uv run --no-sync --offline typbook estimate work/book.db
uv run --no-sync --offline typbook render work/book.db --format epub --allow-partial --output work/proof.epub
uv run --no-sync --offline typbook doctor
uv run --no-sync --offline typbook ui --workspace work --db work/book.db
```

用 EPUB 阅读器打开 `work/proof.epub` 即可查看样书。`--allow-partial` 让尚未翻译的段落以原文排入样书。最后一条命令在浏览器中打开同一份书库，按 Ctrl+C 退出工作台。下文的 `typbook` 命令可在已激活的项目虚拟环境运行，也可在命令前加 `uv run --no-sync --offline`。

## 五层架构

```mermaid
flowchart TD
    A["命令行与 Web 工作台"] --> B["导入 · 原生 PDF、扫描 OCR、EPUB、DOCX、Markdown"]
    B --> C[("本地 SQLite 中间表示 · 章、段、注释、图片、术语和用量")]
    C <--> D["翻译与校对 · 准备、初译、润色、审计"]
    C --> E["出版 · EPUB 3、Typst / PDF、Markdown"]
```

## 命令速查

| 命令 | 功能 | 示例 |
| --- | --- | --- |
| `parse` | 把有文本层的 PDF、EPUB、DOCX 或 Markdown 导入书库。 | `typbook parse manuscript.md --db work/book.db` |
| `ocr` | 识别扫描 PDF，保存逐页检查点，支持重试和导出识别稿。 | `typbook ocr scan.pdf --db work/scan.db --pages 1-5 --dry-run` |
| `estimate` | 离线比较三种翻译预设的请求数、token 和成本。 | `typbook estimate work/book.db --preset literary` |
| `translate` | 准备术语、初译或润色，按章、段选择范围并续跑。 | `typbook translate work/book.db --chapters 1 --dry-run` |
| `glossary` | 扫描候选词、审核、导入导出和统一跨章译名。 | `typbook glossary consistency work/book.db` |
| `memory` | 丛书间共享已核准术语和符合条件的译段。 | `typbook memory push work/book.db --series sample --include-tm` |
| `audit` | 检查原文残留、注号变动、数字遗漏和术语偏离。 | `typbook audit work/book.db --json-out work/audit.json` |
| `render` | 导出 EPUB 3、PDF、Typst 或 Markdown。 | `typbook render work/book.db --format epub --colophon --output work/book.epub` |
| `ui` | 打开本地 Swiss Editorial Web 工作台。 | `typbook ui --workspace work --db work/book.db` |
| `doctor` | 查看 Python 组件、Typst、字体、密钥配置状态与 SQLite 健康情况。 | `typbook doctor --json` |

`typbook chapters work/book.db` 显示章号、页码和全局段落编号，`typbook status work/book.db` 汇总进度和用量。各命令都支持 `--help`。当一个书库包含多本书时，可为翻译、校对与导出等操作传入 `--book` 指定书目 ID。

## 导入底本与选择语种

| 输入 | 保留的内容与处理方式 |
| --- | --- |
| 原生 PDF | 用 PyMuPDF 读取文字和页面几何信息，清理重复页眉、页脚和边栏，拼接跨页段落。从页面中抽取配图，复杂矢量图和表格可按区域保存为快照。 |
| 扫描 PDF | 按页栅格化并发送到配置的 OCR 服务。成功页立即写入 SQLite，默认清洗识别结果并导入正文。已有转录稿可直接走 Markdown 路径。 |
| EPUB 2 / 3 | 按书脊顺序读取未加密正文，解析目录、章标题、注释、表格和图片，读取书名、作者及语言元数据。 |
| DOCX | 根据文档属性和标题样式建书，保留行内强调、引文、脚注、尾注、规整表格和内嵌配图。 |
| Markdown | 从 UTF-8 稿件读取标题、段落、块元素及本地配图。独占一行的页标记 `<!-- typbook:page 12 -->` 可记录转录内容的来源页码。 |

`--source-lang` 接受 `en`、`fr`、`de`、`ru`、`ja`、`zh`、`zh-Hans` 和 `zh-Hant`。省略时会读取 EPUB 或 DOCX 中可用的语言信息，缺省值为英语。`--target-lang` 可选简体中文 `zh-Hans`（默认）、繁体中文 `zh-Hant` 或英文 `en`。印本字体、标点约定、目录、注释页与版权页随目标语种切换。已有译稿需要制作另一种语言版本时，另建一个书库。

```sh
typbook parse source.epub --db work/traditional.db --source-lang ru --target-lang zh-Hant
typbook parse manuscript.docx --db work/english.db --source-lang zh --target-lang en
typbook parse transcript.md --db work/scan.db --title "示例稿"
```

### 扫描件与逐页恢复

先运行离线预演，核对协议、端点、目标页数与预估费用。正式识别时去掉 `--dry-run` 并配置相应服务凭据。服务将收到选中页的 JPEG 图像。需要先人工校对时，使用 `--no-ingest --export-md work/ocr.md` 导出识别稿，校订完再以 `parse` 导入新书库。

```sh
typbook ocr scan.pdf --db work/scan.db --pages 1-5 --api-style mistral-ocr --dry-run
typbook ocr scan.pdf --db work/scan.db --pages 1-5 --api-style deepseek-tools --dry-run
```

重跑会跳过成功页。`--retry-failed` 只补失败页，`--force` 可重新识别成功页。`--dpi` 和 `--color` 控制页面栅格化，`--concurrency` 控制同时处理的页数。Mistral 可用 `--usd-per-page` 设置参考费率，其余按 token 计费的 OCR 路线可用 `--input-usd-per-1m`、`--output-usd-per-1m`。

## 提供商与模型矩阵

翻译的 `--provider` 可选 `auto`、`openai`（Chat Completions 协议）与 `anthropic`（原生 Messages 协议）。用 `--base-url` 选择端点，`--fast-model` 设置初译模型。下表列出路由和模型 ID 示例，实际使用时请选择已在对应服务开通或安装的模型。凭据放在运行环境或工作台当前会话中。

| 服务 | 协议或地址 | 模型或 OCR 设置 | 密钥环境变量 |
| --- | --- | --- | --- |
| DeepSeek | 默认聊天端点 `https://api.deepseek.com` | `deepseek-chat`、`deepseek-reasoner`、`deepseek-flash`、`deepseek-v4-pro` | `DEEPSEEK_API_KEY` |
| Anthropic | 原生 `--provider anthropic`，`https://api.anthropic.com` | `claude-haiku-4-5`、`claude-sonnet-4-5`、`claude-opus-4-5`，静态 system 块使用 ephemeral 缓存断点 | `ANTHROPIC_API_KEY` |
| OpenAI | Chat Completions，`https://api.openai.com/v1` | `gpt-4o-mini`、`gpt-4o` | `OPENAI_API_KEY` |
| Gemini | OpenAI 兼容端点 `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash`、`gemini-2.5-pro` | CLI 使用 `TYPBOOK_API_KEY`。工作台也支持 `GEMINI_API_KEY` 或 `GOOGLE_API_KEY`。 |
| OpenRouter | OpenAI 兼容网关 `https://openrouter.ai/api/v1` | 含提供商前缀的 ID，如 `openai/gpt-4o-mini` | `TYPBOOK_API_KEY` |
| Ollama | 本地兼容端点 `http://localhost:11434/v1` | 已安装的模型，如 `qwen2.5:14b` | 回环地址可免 Key |
| DeepSeek Tools OCR | `--api-style deepseek-tools`，`https://api.deepseek.com/v1/tools/ocr` | `--purpose rich_layout_recognition` | `DEEPSEEK_API_KEY` |
| Mistral OCR | `--api-style mistral-ocr`，`https://api.mistral.ai/v1/ocr` | `mistral-ocr-latest` | `MISTRAL_API_KEY` |
| 兼容视觉 OCR | `--api-style openai-vision`，例如 `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-OCR` 或兼容视觉模型 | `TYPBOOK_OCR_API_KEY`，回环地址可免 Key |

主翻译连接可统一使用 `TYPBOOK_API_KEY`，OCR 连接可统一使用 `TYPBOOK_OCR_API_KEY`。设置 `TYPBOOK_BASE_URL`、`TYPBOOK_FAST_MODEL`、`TYPBOOK_SMART_MODEL` 可以复用翻译配置，OCR 的对应设置为 `TYPBOOK_OCR_BASE_URL` 和 `TYPBOOK_OCR_MODEL`。已有本机服务和模型时，以下配置可在本机完成翻译。预演只显示请求计划。

```sh
typbook translate work/book.db --base-url http://localhost:11434/v1 --fast-model qwen2.5:14b --preset eco --dry-run
```

### 预设、前缀缓存与异构润色

| 预设 | 工作方式 |
| --- | --- |
| `eco` | 快速模型用短提示词初译，适合通读。 |
| `balanced`（默认） | 准备书级文体与术语候选，生成章摘要，再按批初译。 |
| `literary` | 在初译上增加分角色润色，可为润色单独指定服务商、端点、模型和凭据。 |

书级规则、核准书名、已批准的全局术语按稳定顺序进入提示词，之后依次加入章摘要和本批段落。同阶段、同书和同章的请求因此可被服务端命中前缀缓存。Anthropic 的原生 Messages 请求为静态 system 内容设置缓存断点，分别记录返回的读取和写入用量。`estimate` 使用本地参考费率。未知模型的费用会按零记账，可用 `--pricing work/rates.json` 提供本地 JSON 费率覆盖。实际费用以服务商账单为准。

以下预演使用 DeepSeek 初译和 Anthropic 润色。正式运行时在环境中设置 `DEEPSEEK_API_KEY` 与 `TYPBOOK_POLISH_API_KEY`，然后移除 `--dry-run`。云端翻译服务将收到处理所需的段落及上下文。

```sh
typbook translate work/book.db --preset literary --provider openai --fast-model deepseek-chat --polish-provider anthropic --polish-model claude-sonnet-4-5 --max-cost-usd 5 --dry-run
```

`--polish-model` 优先于 `--smart-model`。`--polish-base-url` 可指向兼容网关或本地服务。`--polish-reasoning` 可取 `low`、`off` 或 `default`。尾注默认保留初译，可用 `--polish-endnotes` 纳入润色。参考文献默认跳过翻译，`--translate-references` 可将其纳入初译。

使用 `--chapters 1,3-5` 或 `--paragraphs` 缩小翻译范围。按原命令重跑可从书库检查点继续。翻译和 OCR 默认并发数均为 3。达到 `--max-cost-usd` 的费用阈值后，已派发请求仍会完成并保存，最终费用可能高于阈值。

## 术语、丛书记忆与校对

**建立书内术语表。** `glossary scan` 离线聚合高频专名及常见异写。导出后在 CSV 中填写 `term_zh`（也接受 `term_tgt`）再导入。`--approve` 会核准译名。CSV 和 JSON 均支持往返交换。

```sh
typbook glossary scan work/book.db --min-freq 3 --export work/candidates.csv
typbook glossary import work/book.db work/candidates.csv --approve
typbook glossary export work/book.db work/glossary.json
```

**跨卷复用。** `memory push` 将核准术语写入命名丛书，加 `--include-tm` 同时保存允许复用的译段。下一卷使用相同 `--series` 可加载同语种对的术语。模糊匹配可提供上下文。打开 `--tm-reuse-exact` 时，符合条件且注号一致的精确匹配段落可直接复用译文。`--memory-db` 或 `TYPBOOK_MEMORY_DB` 可指定共享 SQLite 库。

```sh
typbook memory push work/volume-1.db --series sample --include-tm
typbook memory list
typbook memory pull work/volume-2.db --series sample
typbook translate work/volume-2.db --series sample --tm-reuse-exact --dry-run
```

**跨章校对。** `glossary consistency` 汇总术语漂移和有跨章证据的译名分裂。`glossary unify` 接受原词、定译和 `--replace` 指定的旧译，可一次锁词并精准替换。`--requeue` 可将受影响段落重排待译。

**规则审计。** `audit` 默认只读，根据翻译方向识别原文残留，并检查注号、数字、年份和核准术语。`--json-out` 可保存报告，`--severity high` 聚焦高优先级问题。显式使用 `--requeue` 会清空命中段落的既有译文并重置待译，可以通过 `--requeue-code` 只处理特定规则，再用 `translate` 重译。

## Swiss Editorial Web 工作台

`typbook ui --workspace work` 打开工作区书库，也可传入 `--db work/book.db` 直接打开一本书。工作台默认监听 `127.0.0.1:8765`，首次访问使用终端打印的会话地址。`--no-browser` 仅打印地址，`--port` 可更改端口。工作台中的临时密钥只保存在进程内存中。

1. **建书与预算。** 从文件建立书目，选择底本和目标语种，比较离线预算。
2. **术语与翻译。** 扫描、审核和导入术语，挂载丛书词库，配置初译和独立润色服务，跟踪运行进度。
3. **校样与导出。** 双栏核对原文和译文，跨章检索，检查图表、规则报告与译名一致性。Ctrl+Enter 或 Cmd+Enter 保存并跳至下一段，Alt+↓ 和 Alt+↑ 切换相邻段落。安装本机 Typst 后可编译真实 PDF 样张。

在书库目录执行 `typbook doctor`，可以查看 Python、核心与可选 Web 包、Typst、中文字体、工作区和共享记忆库的情况。密钥仅显示配置状态。`--json` 输出结构化结果，工作台的「环境体检」也使用同一份报告。

## 排版与导出

| `--theme` | 阅读版式 |
| --- | --- |
| `academic-a5` | 默认的 A5 学术版，紧凑的书页和传统章扉。 |
| `editorial-b5` | B5 人文版，左对齐章扉和较宽的图表留白。 |
| `bilingual-spread` | 配合 `--mode bilingual` 将原文居左、译文居右，标题、图表和尾注通栏。EPUB 在窄屏上改为上下排列。 |

三套内文主题均可搭配 `classic` 居中细线封面、`swiss` 瑞士网格封面或 `illustrated` 图文封面。图文封面用 `--cover-image` 指定本地 PNG、JPEG、GIF 或 WebP，省略图片时采用瑞士网格。`--subtitle`、`--translator` 和 `--series-name` 可添加封面信息。

```sh
typbook render work/book.db --format epub --mode bilingual --theme bilingual-spread --cover-style swiss --colophon --output work/parallel.epub
typbook render work/book.db --format epub --cover-style illustrated --cover-image art/cover.png --output work/illustrated.epub
typbook render work/book.db --format typst --theme editorial-b5 --toc --output work/book.typ
typbook render work/book.db --format markdown --mode bilingual --output work/proof.md
```

EPUB 内嵌图片、导航与注释。正文注号与尾注唯一对应时，读者可以双向跳转。规整表格保留单元格，诗节保留换行，代码与原样块保留内容，块引文和侧栏独立排版。带图的 Typst 与 Markdown 导出会将图片写入输出旁的 `assets/` 目录。Typst 源稿随附模板，请保留源稿内引用的相对路径。

PDF 输出需要本机 Typst 和字体，可用 `--typst` 指定编译器，重复 `--font-path` 增加字体目录。简体正文优先使用思源宋体或 Noto Serif CJK SC，繁体优先使用相应 TC 字族，英文使用 Libertinus Serif 或 New Computer Modern。默认严格检查未知字族，试排时可用 `--allow-fallback-fonts` 接受替代字体。`--toc` 生成目录，`--recto` 从奇数页起章，`--latin-font` 指定西文字体，`--colophon` 添加目标语种的译本说明与版权页。

```sh
typbook render work/book.db --format pdf --theme academic-a5 --font-path fonts --toc --recto --colophon --output work/book.pdf
```

## 开发、发行记录与许可

```sh
uv sync --offline --dev --extra ui
uv lock --offline --check
uv run --offline ruff check src tests
uv run --offline pytest -q
uv build --offline
```

测试核对 Python 模块行数和导入边界，并检查 EPUB 3 归档的结构、图片和内部链接。Linux、Windows、macOS 的 CI 均构建 sdist 和 wheel，检验 wheel 包含 SQL 模式、Typst 模板和工作台静态文件。历次功能演进见[发行记录](CHANGELOG.md)。项目代码与模板采用 [MIT 许可证](LICENSE)。
