# Typbook

**Multilingual scholarly translation and typesetting with a local SQLite intermediate representation**

Typbook 将书籍拆成按章组织的段落，把原文、术语表、各版译文和用量记录保存在本地 SQLite。可以随时从检查点续跑，也可以只处理指定章节或段落。

- **原生 PDF 与扫描 PDF 双轨导入**。带文本层的 PDF 直接解析，扫描 PDF 支持逐页 OCR，也可导入外部工具生成的 Markdown。
- **原生 EPUB 2 / EPUB 3 导入**。离线解析原版电子书，将章节、脚注、表格、诗节与配图一并保存到 SQLite。
- **Word 稿件出版（v0.9.2）**。直接导入 DOCX 的标题层级、行内强调、注释、表格和配图。PDF、Typst 源稿和 EPUB 3 可分别选用经典、瑞士网格或图文封面。
- **三层输入抗噪**。导入时清洗物理字形，翻译时按书籍来源添加上下文并匹配术语异写，质检时标记疑似粘连的年份。
- **翻译和 OCR 受控并发**。用 `--concurrency N` 控制同时在途的请求数，默认 3。达到本次运行的费用阈值后，停止派发并保存已在途的结果。
- **多语种学术出版（v0.9.1）**。英语、法语、德语、俄语和日语底本均可译为简体或繁体中文，中文底本可反向译为学术英文。Typst 和 EPUB 3 按目标语种生成目录、注释与版权页。
- **零 AI 译文质检**。`typbook audit` 按翻译方向离线检查源文残留、注号、数字和全局术语，可定位并重新排队待修段落。
- **丛书词库与翻译记忆（v0.9.0）**。同一丛书可共享核准术语，并在本机查找已译过的引文、正文和脚注。精确复用可省去该段的模型请求。
- **三种阅读格式**。同一份译稿可导出 Typst PDF、带阅读器原生脚注的 EPUB 3，以及便于校对的 Markdown，均支持单语和双语。Typst 和 EPUB 3 共用三套排版主题。

```mermaid
flowchart LR
    A[带文本层的 PDF] --> P[解析层 · PyMuPDF]
    B[Markdown] --> M[解析层 · 确定性 Markdown]
    C[扫描 PDF] --> O[云端 OCR · 逐页保存]
    E[原版 EPUB 2 / EPUB 3] --> X[解析层 · Python 标准库]
    W[Word DOCX] --> X
    O -->|CLI 导入| M
    O -->|逐页检查点| DB
    P --> DB[(SQLite IR<br/>书 / 章 / 段落 / 图片 / 术语 / 用量)]
    M --> DB
    X --> DB
    DB <--> T[翻译层 · 准备 / 初译 / 润色]
    T <--> API[OpenAI 兼容 API 或 Anthropic Messages]
    DB --> R[渲染层 · 单语 / 双语]
    R --> MD[Markdown]
    R --> EPUB[原生 EPUB 3]
    R --> S[Typst 书稿与模板]
    S -->|Typst CLI| PDF[A5 PDF]
```

## 安装

需要 Python 3.11 或更高版本。Windows 可用 WinGet 安装 uv，其他平台见 [uv 安装指南](https://docs.astral.sh/uv/getting-started/installation/)。

```powershell
winget install --id=astral-sh.uv -e
```

在项目根目录执行以下命令。示例使用 PowerShell 7.1+，将缓存和托管 Python 放在 D 盘，项目虚拟环境为 `.venv`。

```powershell
$env:UV_CACHE_DIR = 'D:\.uv-cache'
$env:UV_PYTHON_INSTALL_DIR = 'D:\.uv-python'
uv sync --locked
uv run typbook --help
```

## Web Workbench (`typbook ui`)

安装可选 Web 组件。用 pip 安装时执行 `pip install "typbook[ui]"`。

```powershell
uv sync --extra ui
uv run typbook ui --workspace ./work
uv run typbook ui --workspace ./work --db ./previous/book.db --port 8765 --no-browser
```

工作台默认监听 `127.0.0.1:8765`，启动时打印带本次会话令牌的地址，并在浏览器打开。使用 `--no-browser` 时，可将终端打印的地址粘贴到浏览器。首次访问会写入带 `HttpOnly` 和 `SameSite=Strict` 的会话 Cookie，然后跳转到干净的地址。API 要求有效会话，并校验本机 Host 与请求 Origin。

选择或拖入 PDF、EPUB 原版电子书、DOCX 或 Markdown，也可以填写工作区内的底本路径。通过书库打开已有的数据库，用 `--db` 可另外打开工作区之外的既有书库。三屏依次完成建书与离线预算、术语核准与翻译、双栏校样与导出。校样可预览库内图片与表格，并保留诗节换行。PDF 导出需要本机 Typst，可在系统配置中设置编译器和字体目录。Typst 源文件与配套模板、图片打包为 ZIP，带图 Markdown 同样附带图片下载。

离线预算和校样审计无需模型。启动 OCR 或翻译时，所选服务会收到待处理内容。系统配置仅显示密钥来自环境、当前会话或尚未设置。临时输入的密钥留在当前进程，重启后需重新输入。`~/.typbook/config.json` 仅保留模型、编译器和字体等偏好。

### 离线环境体检

在书库目录运行 `typbook doctor` 可查看 Python、五个核心包、可选 Web 组件、本机 Typst 版本和推荐中文字体。体检只读检查工作区根目录与 `.typbook/books/` 中的书库，以及共享记忆库（默认 `~/.typbook/memory.db`）。密钥环境变量仅显示 `configured` 或 `unset`。使用 `typbook doctor --json` 可读取结构化报告。工作台系统配置底部的「环境体检」卡片可刷新同一份报告，对应的 `GET /api/doctor` 使用当前会话令牌鉴权。

## 从 PDF、EPUB 或 DOCX 到译稿

以下示例把本地的 `source.pdf` 解析到 `work/book.db`。先查看章节编号与三个预设的离线预算。内置费率涵盖部分 DeepSeek、OpenAI、Gemini 和 Claude 模型。

```powershell
uv run typbook parse .\source.pdf --db .\work\book.db
uv run typbook chapters .\work\book.db
uv run typbook estimate .\work\book.db
```

导入 EPUB 2 或 EPUB 3 时，Typbook 按书脊顺序读取正文，用书内目录划分章节，并读取书名、作者和语言。`--title`、`--author` 和 `--source-lang` 可以覆盖元数据。正文受 DRM 加密的文件无法导入。

```powershell
uv run typbook parse .\source.epub .\work\book.db
```

Word 底稿可直接导入。解析器读取文档属性中的书名与作者，按文中最高层级的标题切章，并将引用、代码段、参考文献、脚注和尾注保留为独立角色。规整表格按单元格保存；内嵌配图与相邻题注一起入库。解析只使用 Python 标准库和项目已有的中间表示。

```powershell
uv run typbook parse .\manuscript.docx .\work\book.db
```

### 选择语种与出版版式

用 `--source-lang` 指定底本语种，用 `--target-lang` 选择出版语种。源语种可取 `en`、`fr`、`de`、`ru`、`ja`、`zh`、`zh-Hans` 或 `zh-Hant`。省略源语种时，EPUB 和 DOCX 优先读取元数据中的语言，缺省为英语。Web 工作台可在系统配置中保存导入语种，也可在单次导入时覆盖。

| 目标语种 | 兼容写法 | 出版效果 |
| --- | --- | --- |
| `zh-Hans`（默认） | `zh`、`zh-CN` | 简体字形、目录与注释，沿用原有中文字体链 |
| `zh-Hant` | `zh-TW`、`zh-HK` | 繁体书体优先，嵌套引语使用「」与『』，前辅页使用繁体文案 |
| `en` | `en-US` | 英文学术译稿，西文衬线字体、英文断词与 1.5 em 正文缩进 |

```powershell
uv run typbook parse .\history.epub --db .\work\history-tc.db --source-lang ru --target-lang zh-Hant
uv run typbook parse .\monograph.md --db .\work\monograph-en.db --source-lang zh --target-lang en
uv run typbook translate .\work\monograph-en.db --source-lang zh --target-lang en --preset literary --dry-run
uv run typbook render .\work\monograph-en.db --format epub --colophon --output .\out\monograph.epub
```

翻译会沿用书库中的语种。可在首次翻译前用 `translate` 的语种参数更正它们；`--dry-run` 仅预演。已有译稿、章译名或已译术语的书籍，另建数据库即可制作另一种语言版本并保留原稿。解析、预算、质检与导出均可离线运行，翻译可连接本机模型服务。

翻译前，用服务商当前的模型名和费率做一次预演。以下为 DeepSeek 的配置示例，采用 2026 年 11 月公布的高峰费率，单位为美元／百万 token。更新本地费率后可沿用同一组参数执行翻译，服务端实际命中量可在 `typbook status` 中查看。[DeepSeek 模型与价格](https://api-docs.deepseek.com/quick_start/pricing/)

```powershell
@'
[
  {"model":"deepseek-flash","input_cache_hit_per_1m":"0.006","input_cache_miss_per_1m":"0.30","output_per_1m":"1.20"},
  {"model":"deepseek-v4-pro","input_cache_hit_per_1m":"0.044","input_cache_miss_per_1m":"1.32","output_per_1m":"3.96"}
]
'@ | Set-Content -Encoding ascii .\work\rates.json

$models = @('--fast-model', 'deepseek-flash', '--smart-model', 'deepseek-v4-pro', '--pricing', '.\work\rates.json')
uv run typbook translate .\work\book.db --preset balanced @models --dry-run
$env:DEEPSEEK_API_KEY = Read-Host 'DeepSeek API key' -MaskInput
uv run typbook translate .\work\book.db --preset balanced --concurrency 3 @models
uv run typbook render .\work\book.db --format epub --output .\out\book.epub
```

`translate --chapters 1,3-5` 只处理指定章节。译稿中断后可用相同参数续跑。想先审阅样章，可在 `render` 后加 `--allow-partial`，缺译段落保留原文，摘要列出回退数。通过 `skip-chapter` 跳过的段落会从导出稿省略。数据库含多本书时用 `render --book <ID>` 选书。

### 本地模型与第三方网关

启动本地的 OpenAI 兼容服务，将 `--fast-model` 换成服务实际暴露的模型 ID。翻译和 OCR 的回环地址默认免 Key。若本地服务开启了鉴权，可通过 `--api-key` 指定本地 Key。Ollama 的裸地址会自动补全为 `/v1/chat/completions`。

```powershell
# Ollama
uv run typbook translate .\work\book.db --base-url http://localhost:11434 --fast-model qwen2.5:14b --timeout 300
# LM Studio
uv run typbook translate .\work\book.db --base-url http://localhost:1234/v1 --fast-model qwen2.5-14b-instruct
# vLLM
uv run typbook translate .\work\book.db --base-url http://127.0.0.1:8000/v1 --fast-model Qwen/Qwen2.5-14B-Instruct
```

云端网关需要对应服务商的 Key 和模型 ID。使用 Literary 预设时，再通过 `--smart-model` 指定润色模型。也可以用 `TYPBOOK_BASE_URL`、`TYPBOOK_FAST_MODEL` 和 `TYPBOOK_SMART_MODEL` 保存会话配置。

```powershell
$env:TYPBOOK_API_KEY = Read-Host 'Gemini API key' -MaskInput
uv run typbook translate .\work\book.db --base-url https://generativelanguage.googleapis.com/v1beta/openai/ --fast-model gemini-2.5-flash

$env:TYPBOOK_API_KEY = Read-Host 'OpenRouter API key' -MaskInput
uv run typbook translate .\work\book.db --base-url https://openrouter.ai/api/v1 --fast-model openai/gpt-4o-mini
```

未配置费率的模型可直接使用，`estimate`、`translate` 和 `status` 会提示相应用量按 USD 0.00 记账。云端实际费用以服务商账单为准。用 `--pricing .\work\rates.json` 覆盖费率后，估算和后续请求按指定费率记账。翻译与 OCR 的请求超时均默认 120 秒，可通过 `--timeout` 调整。

### Anthropic 原生 Messages 与提示词缓存

默认的 `--provider auto` 在端点属于 `anthropic.com`，或未配置端点且主连接的模型名以 `claude-` 开头时，使用 `https://api.anthropic.com/v1/messages`。显式配置 OpenRouter 或本地兼容网关时，自动模式沿用 OpenAI 兼容协议。可用 `--provider anthropic`、`--provider openai` 或 `TYPBOOK_PROVIDER` 固定协议。Anthropic 主连接的密钥依次取自 `--api-key`、`TYPBOOK_API_KEY` 和 `ANTHROPIC_API_KEY`。

`--dry-run` 离线显示生效的协议和完整端点。Anthropic 请求在静态 system 内容块结尾设置 `ephemeral` 缓存断点。`--max-tokens` 默认 8192，也可用 `TYPBOOK_MAX_TOKENS` 设置。Literary 预设默认复用主连接，`--smart-model` 为润色模型。

```powershell
uv run typbook translate .\work\book.db --fast-model claude-sonnet-4-5 --dry-run
uv run typbook estimate .\work\book.db --fast-model claude-sonnet-4-5 --smart-model claude-opus-4-5
$env:ANTHROPIC_API_KEY = Read-Host 'Anthropic API key' -MaskInput
uv run typbook translate .\work\book.db --preset literary --fast-model claude-sonnet-4-5 --smart-model claude-opus-4-5
```

Sonnet 4.5、Opus 4.5 和 Haiku 4.5 的内置参考费率将缓存读取按普通输入费率的 0.1 倍计费，写入按 1.25 倍计费。自定义费率可通过 `cache_write_per_m` 指定每百万写入 token 的美元价格，省略时按普通输入费率计算。离线预算按完整 system 块的首次写入及后续复用估计，实际读写量以服务端返回为准。

### 独立润色槽位

Literary 可用 DeepSeek 初译、Anthropic Messages 润色。先通过 `--dry-run` 核对两个槽位的协议、端点与润色模型，再用相同配置执行翻译。

```powershell
$env:DEEPSEEK_API_KEY = Read-Host 'DeepSeek API key' -MaskInput
$env:TYPBOOK_POLISH_API_KEY = Read-Host 'Anthropic API key' -MaskInput
$polish = @('--polish-provider', 'anthropic', '--polish-model', 'claude-sonnet-4-5')
uv run typbook translate .\work\book.db --preset literary @polish --dry-run
uv run typbook estimate .\work\book.db --preset literary @polish
uv run typbook translate .\work\book.db --preset literary @polish --max-cost-usd 5
```

`--polish-provider`、`--polish-base-url`、`--polish-api-key`、`--polish-model` 和 `--polish-reasoning` 分别支持同名的 `TYPBOOK_POLISH_*` 环境变量。`--polish-model` 优先于 `--smart-model`。配置 Gemini 或本地润色服务时，填写其 OpenAI 兼容地址和模型。工作台可在「独立润色槽位」配置连接，密钥仅存于当前进程的内存。两个槽位按各自模型和缓存计费，共用本次运行的总费用阈值。

`--polish-reasoning` 默认 `low`，也可选 `off` 或 `default`。推理控制只发往支持该控制的模型及端点。两阶段使用相同的推理模型时，预演和工作台会提醒自审与费用风险。

## 从扫描 PDF 到译稿

**导入现有 Markdown。** 用外部工具转出 UTF-8 `.md` 或 `.markdown`，然后直接导入。同一个源文件以 SHA-256 判重，明确需要覆盖时使用 `--replace`。如转换器提供 `<!-- typbook:page 12 -->` 形式的页标记，Typbook 会将页码写入段落记录。

```powershell
uv run typbook parse .\scan.md --db .\work\book.db --title '书名' --source-lang en --target-lang zh-CN
```

**用一个 DeepSeek 密钥完成识别和翻译。** 在未配置其他 OCR 端点、密钥或聊天模型时，设置 `DEEPSEEK_API_KEY` 后，OCR 会自动使用 DeepSeek 官方 `POST /v1/tools/ocr`。同一个密钥也可用于翻译。`--dry-run` 会离线显示实际选用的协议、端点与 `purpose` 或模型。

```powershell
$env:DEEPSEEK_API_KEY = Read-Host 'DeepSeek API key' -MaskInput
uv run typbook ocr .\scan.pdf --db .\work\scan.db --pages 1-20 --dry-run
uv run typbook ocr .\scan.pdf --db .\work\scan.db --pages 1-20
uv run typbook translate .\work\scan.db --fast-model deepseek-flash --smart-model deepseek-v4-pro
```

可用 `--api-style deepseek-tools` 强制使用官方 OCR，或用 `TYPBOOK_OCR_API_STYLE` 配置协议。官方 OCR 的 `--purpose` 默认为 `rich_layout_recognition`。服务端未返回 token 用量时，该页记为 0 token。

**用 Mistral Document AI OCR。** `--api-style mistral-ocr` 选择原生 `POST /v1/ocr`，默认端点为 `https://api.mistral.ai/v1/ocr`，默认模型为 `mistral-ocr-latest`。自动模式识别 Mistral 域名或以 `mistral-ocr` 开头的模型名。密钥依次取自 `--api-key`、`TYPBOOK_OCR_API_KEY` 和 `MISTRAL_API_KEY`。正文按页序导入 `pages[].markdown`，独立的页眉与页脚字段会被略去。

```powershell
uv run typbook ocr .\scan.pdf --db .\work\scan.db --api-style mistral-ocr --pages 1-20 --dry-run
$env:MISTRAL_API_KEY = Read-Host 'Mistral API key' -MaskInput
uv run typbook ocr .\scan.pdf --db .\work\scan.db --model mistral-ocr-latest --pages 1-20
```

可用 `--usd-per-page` 设定 Mistral 的每页参考费率。估算采用待处理页数，实际记账采用响应中的 `usage_info.pages_processed`。费率未配置或响应没有页数时，相应费用记为零。

**用兼容 `/chat/completions` 的视觉服务逐页识别。** 默认模型是 `deepseek-ai/DeepSeek-OCR`。正式运行会把目标页的 JPEG 发给所选服务。

```powershell
$env:TYPBOOK_OCR_BASE_URL = 'https://api.siliconflow.cn/v1'
$env:TYPBOOK_OCR_API_KEY = Read-Host 'OCR API key' -MaskInput
uv run typbook ocr .\scan.pdf --db .\work\scan.db --pages 1-20 --dry-run
uv run typbook ocr .\scan.pdf --db .\work\scan.db --pages 1-20 --concurrency 3 --export-md .\work\ocr.md
uv run typbook status .\work\scan.db
```

每页结果即时保存，重跑会跳过成功页。用 `--retry-failed` 只补跑失败页，用 `--force` 重新识别成功页。默认将已完成页合并、清洗并导入章节和段落。`--export-md` 可保存带页码锚点的校阅稿。需要先人工校对时，加 `--no-ingest --export-md`，再用 `typbook parse` 将校订稿导入译稿库。

用 `--base-url`、`--model` 和 `--api-key` 指定本次调用的配置，优先级高于 `TYPBOOK_OCR_BASE_URL`、`TYPBOOK_OCR_MODEL` 和 `TYPBOOK_OCR_API_KEY`。密钥还支持 `SILICONFLOW_API_KEY` 与 `OPENAI_API_KEY` 回退。通用视觉模型可用 `--prompt-style generic`，也可用 `--prompt` 指定文本。栅格化默认使用 150 DPI 灰度 JPEG，`--color` 切换彩色。

对于按 token 计费的 OCR 协议，可按服务商费率设置 `--input-usd-per-1m` 和 `--output-usd-per-1m`。默认记账费率均为每百万 token 0.10 美元，离线估算按每页 1,500 输入 token 和 1,500 输出 token 计算。`--max-cost-usd` 按本次运行的已记账费用熔断。在途页仍会识别并保存，因此最终费用可能超过阈值。用 `--concurrency 1` 可逐页串行执行。

## 三层输入抗噪

1. 导入时记录来源为 `native_pdf`、`epub`、`docx`、`markdown` 或 `ocr`。物理清洗使用固定映射拆开拉丁连字、移除替换符与不可见控制字符，并合并 Markdown 和 OCR 段内符合条件的跨行断词。`1914¹` 保留上标注号。
2. OCR 书籍的静态提示词引导模型按历史或学术语境理解明显的识别误差。术语匹配使用小写和去变音符的视图，七字母及以上的单个拉丁词允许一次插入、删除、替换或相邻换位。匹配保留数据库里的原文拼写。
3. 本地审计标记疑似与注号粘连的年份，例如译文照抄 `19141` 或遗漏应恢复的 `1914`。标记为 `medium`，默认的 `audit --requeue` 只重新排队高等级问题。

v0.7.0 在 PDF 跨页拼段前清理重复边栏水印、通用下载声明和空白页提示，并将分隔页归并到所属章节。跨页引文与尾注保留原有角色，独立的全大写小节标题进入三级标题。

## 预设与 Prefix Caching

| 预设 | 翻译步骤 | 适用场景 |
| --- | --- | --- |
| `eco` | 短提示词，快速模型初译 | 通读、筛选章节 |
| `balanced`（默认） | 准备全书文体与术语候选、生成章摘要，再由快速模型初译 | 需要跨章术语与风格一致的译稿 |
| `literary` | 在 balanced 流程上增加智能模型逐批润色 | 准备交付、需要打磨行文的译稿 |

Balanced 和 Literary 将书级规则、核定书名和已批准的全局术语按固定顺序编码，接着追加章摘要，最后放本批段落。同书、同章的同阶段请求因此具有相同的起始内容，服务端可复用已缓存的前缀。离线估算按槽位和模型从冷缓存起算，实际命中与未命中 token 取自服务端响应并记录在 SQLite 中。[DeepSeek 上下文缓存](https://api-docs.deepseek.com/guides/kv_cache/)

Literary 按段落角色区分学术正文、史料引文、诗歌和图表等语域。尾注默认保留初译，有需要时可用 `--polish-endnotes` 纳入润色。参考文献始终跳过润色。检测到字母编号的附录系列时，静态提示词会锁定字母序号，例如 `Appendix I` 对应「附录 I」。

并发初译和润色时，每章先完成并保存该阶段的首批结果，为后续并发批次预热前缀缓存。用 `--concurrency 1` 可串行翻译并保留跨批尾句锚点。`--max-cost-usd` 达到阈值后，已派发的批次仍会完成并保存，最终费用可能超过阈值。

## 离线扫描与交换术语表

`typbook glossary scan` 从全书活跃段落提取高频专名和多词短语，合并常见拼写变体，并排除已锁定的词条。候选按频次排序，附覆盖段落数和原文摘录。扫描不调用翻译 API，可以在初译前运行。

```powershell
uv run typbook glossary scan .\work\book.db --min-freq 3 --limit 150 --export .\work\candidates.csv
uv run typbook glossary import .\work\book.db .\work\reviewed.csv --approve
uv run typbook glossary export .\work\book.db .\work\glossary.json
```

编辑候选表的 `term_zh` 列后可导入锁定。CSV 支持 `term_src,term_zh,category,note`，也可用 `term_tgt` 作为译名列。JSON 使用同名字段的对象数组。省略 `--approve` 可先导入待审词条。工作台第 2 步也支持扫描、导入和导出。

## 丛书级共享术语库与翻译记忆

第一卷定稿后，用 `memory push` 将核准术语回写到命名词库。加上 `--include-tm` 可同时收录已初译或已润色的正文、引文、脚注、尾注等段落，保留最终译文和来源书名。原文与译文的注号须一致。首次回写会创建词库。

```powershell
uv run typbook memory push ./work/volume-1.db --series russian-history --include-tm
uv run typbook memory list
uv run typbook memory search "The municipal council preserved the records" --series russian-history --limit 5
uv run typbook memory pull ./work/volume-2.db --series russian-history
uv run typbook estimate ./work/volume-2.db --series russian-history --tm-reuse-exact
uv run typbook translate ./work/volume-2.db --series russian-history --tm-reuse-exact
```

选用 `--series` 后，翻译会自动拉取相同源语言和目标语言的词库，保留本书已有的核准译法。单独运行 `pull` 可以提前审阅，用 `--no-approve` 导入待审词条，用 `--overwrite` 显式替换已有定译。多个书目共用一份书库时，`push` 和 `pull` 可用 `--book` 指定书目。

检索和估算均在本机完成。规范化后至少 24 个字符的段落参与模糊检索，默认相似度门槛为 0.78。每段只将最佳命中的历史译文写入动态请求的 `<tm>` 标签，书级缓存前缀沿用同一套核准术语。启用 `--tm-reuse-exact` 时，规范化原文精确匹配，且本段、历史原文与译文的注号集合一致，才会直接写入定稿。`translate --dry-run` 可预览请求数和可复用段数。

共享数据库默认位于 `~/.typbook/memory.db`。设置 `TYPBOOK_MEMORY_DB` 可更换 CLI 和工作台使用的库，单次命令可用 `--memory-db` 指定文件。工作台第 2 步的「丛书词库」可创建或选择词库，用「挂载词库」预装术语，用「回写词库与记忆」保存当前书目的术语和译文。

## 本地译文质检

### 跨章译名一致性

`typbook glossary consistency` 离线检查已译段落，汇总已锁术语的漂移，并用括注或跨段共现证据发现未锁专名的译名分裂。报告列出受影响的段落、章号和可识别的译名变体。默认要求未锁专名至少出现于两章，可用 `--min-chapters` 调整门槛，或用 `--chapters` 限定检查范围。

```powershell
uv run typbook glossary consistency .\work\book.db --json-out .\work\consistency.json
uv run typbook glossary unify .\work\book.db "Cadets" "立宪民主党" --replace "卡德党"
uv run typbook glossary unify .\work\book.db "Cadets" "立宪民主党" --requeue --chapters 1,3
```

回修会同时锁定全书定译。可重复传入 `--replace` 来替换指定变体并保留注号及 Markdown 标记，也可用 `--requeue` 将缺少定译的已译段落重置为待译。重排立即写入本地库，重新生成译文需要另行启动翻译。

工作台第 3 步可在「规则校样」与「译名一致性」之间切换。点击变体或输入自定义定译，再选择「锁定并精准替换」或「锁定并重排待译」。校样浏览可跨章检索原文和译文，并按章节、角色筛选。译文编辑框中，`Ctrl+Enter` 或 `Cmd+Enter` 保存并打开下一条，`Alt+↓` 与 `Alt+↑` 切换相邻条目。

### 规则校样

译完后运行 `typbook audit`，离线检查源文残留、注号缺失或改动、显著数字和年份缺失，以及已批准的全局术语偏离。英法德文译中检查拉丁文字，俄文译中检查西里尔文字，日文译中检查假名，中文译英检查连续汉字。括号内保留的原词可用于学术查考。报告沿用规则码 `untranslated_or_english_leak`。默认以只读方式扫描已译段落和章标题，表格最多展示 50 条。用 `--severity high` 聚焦高优先级问题，`--json-out` 仍会导出所选章节的完整报告。数据库含多本书时用 `--book <ID>` 选书。

```powershell
uv run typbook audit .\work\book.db --chapters 1,3-5 --json-out .\work\audit.json
uv run typbook audit .\work\book.db --chapters 3 --requeue
uv run typbook translate .\work\book.db --chapters 3
```

`--requeue` 会清空命中高优先级问题的段落译文与错误状态，并将段落重置为待译。加 `--requeue-severity medium` 可一并重置命中中等级别问题的段落。章标题问题需要通过报告定位处理。若只想重译指定段落，可从 JSON 取出对应的 `paragraph_id`，用逗号分隔传给 `translate --paragraphs`。

## EPUB 3、Markdown 与 Typst PDF

EPUB 3 由 Typbook 直接生成，包含封面、章节目录和阅读器原生脚注。Markdown 便于校阅，可用 Typora 或 Obsidian 打开。两种格式均只需安装 Typbook。

PDF 与 EPUB 3 均按原顺序呈现注释分节。正文注号和尾注之间存在唯一对应关系时，可双向跳转。正文标题保留上标注号，书前目录使用去除注号的标题。

v0.5.2 从原生 PDF 保全配图、矢量图表和复杂表格的高清快照，也能按 OCR 定位框从扫描页裁图。图中文字被排除在正文抽取之外，附近的图注或表题进入翻译。规整表格按单元格翻译，诗歌保留分行，代码与独立公式原样透传，侧栏单独排版。图片随书存入 SQLite。EPUB 内含图片，Typst 和 Markdown 将引用的图片写到输出旁的 `assets/`。

封面样式独立于内文主题。`--cover-style classic` 是默认的居中细线封面，`swiss` 使用顶部色带和左对齐网格，`illustrated` 在留白框内排入封面图。图文样式省略图片时采用瑞士网格。支持本地 PNG、JPEG、GIF、WebP 图片；Typst 源稿使用相对路径引用随稿导出的图片，EPUB 3 将图像登记为阅读器封面。

```powershell
uv run typbook render .\work\book.db --format epub --cover-style illustrated --cover-image .\art\river.png --subtitle "流域田野笔记" --translator "林川" --series-name "地理文库" --output .\out\river.epub
```

工作台第 3 步展开「出版封面」即可填写相同参数。封面图路径位于工作区内，真实 PDF 样张和导出共用这些设置。API 字段为 `cover_style`、`subtitle`、`translator`、`series_name` 和 `cover_image`。

`typbook render --theme` 为 PDF、Typst 源稿和 EPUB 3 选择排版。

| 选项 | 版式 |
| --- | --- |
| `academic-a5` | 默认的经典学术 A5，保留既有章扉与注释样式。 |
| `editorial-b5` | 现代人文 B5，采用左对齐章扉、细横线和更舒展的页边距与图表留白。 |
| `bilingual-spread` | 左右双语对照 B5。配合 `--mode bilingual`，原文居左、译文居右，标题、配图、表格和尾注通栏。EPUB 3 在窄屏上下堆叠，单语沿用 B5 风格。 |

```powershell
uv run typbook render .\work\book.db --format epub --mode bilingual --theme bilingual-spread --output .\out\parallel.epub
uv run typbook render .\work\book.db --format epub --colophon --output .\out\book.epub
uv run typbook render .\work\book.db --format markdown --mode bilingual --output .\out\parallel.md
```

### Typst 排版与外挂字体

导出 PDF 时需要本机 Typst CLI，可用 `--typst` 指定可执行文件。查找顺序为 `--typst`、`TYPBOOK_TYPST`、`PATH`、项目的 `.tools/typst/`。导出 Typst 源稿只需安装 Typbook。

简体版正文使用 **Source Han Serif SC / Noto Serif CJK SC**，标题使用相应的 Sans SC 字体，块引文优先使用 **LXGW WenKai GB**。繁体版正文和标题优先使用 **Source Han Serif TC / Noto Serif CJK TC** 与相应的 Sans TC 字体，楷体首选 **LXGW WenKai TC**。英文版采用 **Libertinus Serif / New Computer Modern**。字体可安装在系统中或存放于项目外的目录。模板已用 Typst 0.15.1 实编译。严格校样时应备齐所用样式声明的家族，包括备用家族。将下例路径改为自己的字体目录，用 `typst fonts` 核对家族名。

```powershell
$env:TYPBOOK_FONT_PATH = 'D:\Fonts\SourceHan;D:\Fonts\Noto;D:\Fonts\LXGW'
typst fonts --font-path D:\Fonts\SourceHan --font-path D:\Fonts\Noto --font-path D:\Fonts\LXGW
uv run typbook render .\work\book.db --theme editorial-b5 --output .\out\book.pdf
uv run typbook render .\work\book.db --toc --latin-font 'Source Serif 4' --output .\out\book.pdf
uv run typbook render .\work\book.db --toc --recto --colophon --output .\out\book.pdf
uv run typbook render .\work\book.db --format typst --mode bilingual --output .\out\parallel.typ
```

PDF 和 Typst 源稿均支持 `--toc` 和 `--latin-font`。前者在前辅页加入无页眉和页码的目录，正文从第 1 页开始。后者将已安装的西文衬线字体加入正文和注释的首选字体，中文引号、破折号和省略号仍使用中文衬线字体。

`--recto` 让 Typst 章节从奇数右页开始。`--colophon` 在封面后附一页中文译例与版权信息，适用于 PDF、Typst 源稿和 EPUB 3。两项默认关闭。工作台第 3 步在 PDF 导出区提供「奇数页起章」与「附中文译例版权页」，EPUB 3 导出也可勾选「附中文译例版权页」。

工作台第 3 步的「版式主题」同时用于样张和导出。「真实 PDF 样张」用本机 Typst 编译并逐页查看，默认取首个未跳过的章节，未译段落使用原文。找不到 Typst 时，工作台会保留「模拟版面」，仍可导出 EPUB 3 或 Markdown。

`--font-path` 可重复，提供命令行目录后会使用这份列表。环境变量在 Windows 上用分号分隔，在 Linux 和 macOS 上用冒号分隔。默认校样要求编译成功、PDF 非空，且编译器没有报告未知字体家族，三项通过后才原子替换旧 PDF。试排时可显式加 `--allow-fallback-fonts`，摘要会保留字体警告。

Typst 书稿随附同目录的 `zh-book-v1.typ`。如果目录中已有同名的自定义模板，导出的模板文件名会附带版本摘要。将书稿和它引用的模板一同移动到其他目录，仍可独立编译。在项目根目录可重新编译上面的双语书稿。

```powershell
typst compile --root .\out --font-path D:\Fonts\SourceHan --font-path D:\Fonts\Noto --font-path D:\Fonts\LXGW .\out\parallel.typ .\out\parallel.pdf
```

## Roadmap

v0.5+ 可选方向

- 按章为长书后半段动态注入局部术语。
- 轻量回嵌正文插图。

项目代码与模板使用 [MIT 许可证](LICENSE)。
