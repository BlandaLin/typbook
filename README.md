# Typbook

**Book translation and Chinese typesetting with a local SQLite intermediate representation**

Typbook 将带文本层的 PDF 拆成有角色的段落，按章翻译，再用 Typst 排成可印刷的 A5 中文阅读版。原文、术语表、各版译文和用量记录保存在本地 SQLite 文件里。可以中途退出、只重译一章，或用同一份译稿同时制作单语 PDF 和双语 Markdown。

```mermaid
flowchart LR
    A[带文本层的 PDF] --> P[解析层 · PyMuPDF]
    P --> DB[(SQLite IR<br/>书 / 章 / 段落 / 术语 / 用量)]
    DB <--> T[翻译层 · 准备 / 初译 / 润色]
    T <--> API[聊天补全 API]
    DB --> R[渲染层 · 单语 / 双语]
    R --> MD[Markdown]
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

## 从 PDF 到译稿

以下示例把本地的 `source.pdf` 解析到 `work/book.db`。先查看章节编号与三个预设的离线预算。内置费率对应历史 V3/R1 模型。

```powershell
uv run typbook parse .\source.pdf --db .\work\book.db
uv run typbook chapters .\work\book.db
uv run typbook estimate .\work\book.db
```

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
uv run typbook translate .\work\book.db --preset balanced @models
uv run typbook render .\work\book.db --format markdown --output .\out\book.md
```

`translate --chapters 1,3-5` 只处理指定章节。译稿中断后可用相同参数续跑。想先审阅样章，可在 `render` 后加 `--allow-partial`，缺译段落保留原文，摘要列出回退数。通过 `skip-chapter` 跳过的段落会从导出稿省略。数据库含多本书时用 `render --book <ID>` 选书。

## 预设与 DeepSeek Prefix Caching

| 预设 | 翻译步骤 | 适用场景 |
| --- | --- | --- |
| `eco` | 短提示词，快速模型初译 | 通读、筛选章节 |
| `balanced`（默认） | 准备全书文体与术语候选、生成章摘要，再由快速模型初译 | 需要跨章术语与风格一致的译稿 |
| `literary` | 在 balanced 流程上增加智能模型逐批润色 | 准备交付、需要打磨行文的译稿 |

Balanced 和 Literary 将书级规则、核定书名和已批准的全局术语按固定顺序编码，接着追加章摘要，最后放本批段落和局部术语。同书、同章的请求因此具有相同的起始内容，服务端可复用已缓存的前缀。离线估算按模型从冷缓存起算，实际命中与未命中 token 取自服务端响应并记录在 SQLite 中。通过 `typbook glossary` 可审阅候选术语。[DeepSeek 上下文缓存](https://api-docs.deepseek.com/guides/kv_cache/)

## Typst 排版与外挂字体

导出 PDF 时需要外部 Typst CLI。Windows 可运行 `winget install typst`，也可以用 `--typst` 指定可执行文件。查找顺序为 `--typst`、`TYPBOOK_TYPST`、`PATH`、项目的 `.tools/typst/`。导出 Typst 源稿和 Markdown 只需要安装 Typbook。[Typst CLI 安装指南](https://typst.app/open-source/)

正文使用 **Source Han Serif SC / Noto Serif CJK SC**，标题使用 **Source Han Sans SC / Noto Sans CJK SC**，块引文优先使用 **LXGW WenKai GB**。字体由读者安装在系统中或存放于项目外的目录。模板已用 Typst 0.15.1 实编译。严格校样时应备齐所用样式声明的家族，包括备用家族。将下例路径改为自己的字体目录，用 `typst fonts` 核对家族名。

```powershell
$env:TYPBOOK_FONT_PATH = 'D:\Fonts\SourceHan;D:\Fonts\Noto;D:\Fonts\LXGW'
typst fonts --font-path D:\Fonts\SourceHan --font-path D:\Fonts\Noto --font-path D:\Fonts\LXGW
uv run typbook render .\work\book.db --output .\out\book.pdf
uv run typbook render .\work\book.db --format typst --mode bilingual --output .\out\parallel.typ
uv run typbook render .\work\book.db --format markdown --mode bilingual --output .\out\parallel.md
```

`--font-path` 可重复，提供命令行目录后会使用这份列表。环境变量在 Windows 上用分号分隔，在 Linux 和 macOS 上用冒号分隔。默认校样要求编译成功、PDF 非空，且编译器没有报告未知字体家族，三项通过后才原子替换旧 PDF。试排时可显式加 `--allow-fallback-fonts`，摘要会保留字体警告。

Typst 书稿随附同目录的 `zh-book-v1.typ`。如果目录中已有同名的自定义模板，导出的模板文件名会附带版本摘要。将书稿和它引用的模板一同移动到其他目录，仍可独立编译。在项目根目录可重新编译上面的双语书稿。

```powershell
typst compile --root .\out --font-path D:\Fonts\SourceHan --font-path D:\Fonts\Noto --font-path D:\Fonts\LXGW .\out\parallel.typ .\out\parallel.pdf
```

Markdown 可直接交给 Typora、Obsidian 或 EPUB 转换工具。项目代码与模板使用 [MIT 许可证](LICENSE)。
