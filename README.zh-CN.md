<div align="center">

<img src="docs/assets/banner.svg" alt="Typbook — 本地优先学术书籍翻译与出版排版引擎" width="100%"/>

<br/>

[![CI](https://github.com/BlandaLin/typbook/actions/workflows/ci.yml/badge.svg)](https://github.com/BlandaLin/typbook/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-141414?style=flat-square&labelColor=F2F0E8)](pyproject.toml)
[![Version 1.0.0](https://img.shields.io/badge/release-v1.0.0-C84B31?style=flat-square&labelColor=F2F0E8)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-141414?style=flat-square&labelColor=F2F0E8)](LICENSE)
[![Core Deps: 5](https://img.shields.io/badge/%E6%A0%B8%E5%BF%83%E4%BE%9D%E8%B5%96-5%E4%B8%AA-141414?style=flat-square&labelColor=F2F0E8)](pyproject.toml)
[![Outputs: Typst PDF & EPUB 3](https://img.shields.io/badge/%E5%87%BA%E7%89%88%E8%BE%93%E5%87%BA-Typst%20PDF%20%7C%20EPUB%203-141414?style=flat-square&labelColor=F2F0E8)](#排版主题与封面)
[![Web UI: Zero-Build](https://img.shields.io/badge/%E5%B7%A5%E4%BD%9C%E5%8F%B0-%E9%9B%B6%E6%9E%84%E5%BB%BA%20Web%20UI-C84B31?style=flat-square&labelColor=F2F0E8)](#swiss-editorial-web-工作台)

[English](README.md) · **简体中文**

[30 秒上手](#30-秒上手) · [核心亮点](#为什么选择-typbook) · [五轨输入](#五轨底本与多语种支持) · [模型矩阵](#提供商与模型矩阵) · [命令速查](#命令速查) · [架构说明](docs/ARCHITECTURE.md)

</div>

---

**Typbook** 用**一份便携的本地 SQLite 数据库**完成严肃学术与人文书籍的解析、翻译、校对与出版级排版。支持原生 PDF、扫描件 PDF（OCR）、EPUB 2/3、DOCX 与 Markdown 五轨导入，按章段保存检查点随时断点续跑，并一键导出出版级 **Typst PDF**、**EPUB 3** 与 **Markdown** 成书。

## 为什么选择 Typbook

| 特性 | 说明 |
| --- | --- |
| **单库即整书（SQLite IR）** | 原文、初译、润色稿、注释、已核准术语、费用账单与内嵌图片 `BLOB` 全部收纳于单个 `.db` 文件，随时断点续跑或按段重做。 |
| **图书全要素保全** | 原生保留配图、矢量图表快照、学术三线表、诗歌分行、代码/公式原样块、侧栏知识框、历史块引文与双向跳转尾注。 |
| **前缀缓存 + 跨厂商异构润色** | 字节级冻结书/章静态前缀吃满 DeepSeek、OpenAI 与原生 Anthropic 90% 缓存；`literary` 预设支持快模型初译 + 另一家旗舰模型分语域润色。 |
| **五轨输入与多语种出版** | 零新依赖原生支持 PDF / 扫描 OCR / EPUB / DOCX / Markdown，覆盖英/法/德/俄/日/中互译，支持简体中文、繁体中文与英文学术版输出。 |
| **零 AI 质检 + 丛书共享记忆** | 离线检测原文残留、`[^n]` 注号错漏、OCR 粘连年份与跨章译名分裂；支持跨卷共享术语库与轻量模糊翻译记忆（可选 0 Token 精确复用）。 |
| **Swiss Editorial 本地工作台** | 可选零构建 `typbook ui`（无 `node_modules`、仅监听 `127.0.0.1`、会话令牌鉴权、密钥绝不落盘），提供 SSE 实时遥测、原图预览、快捷键校样与真实 Typst PDF 样张。 |

## 30 秒上手

准备好 **Python 3.11+** 与 [`uv`](https://docs.astral.sh/uv/)，在仓库根目录直接用随库附带的样本 PDF 跑通全流程：

```sh
uv sync --extra ui
uv run typbook parse tests/fixtures/continuation.pdf --db work/book.db
uv run typbook estimate work/book.db
uv run typbook render work/book.db --format epub --allow-partial --output work/proof.epub
uv run typbook doctor
uv run typbook ui --workspace work --db work/book.db
```

- 用任意 EPUB 阅读器打开 `work/proof.epub` 即可查看样书（`--allow-partial` 将尚未翻译段落以原文占位排入）。
- 最后一条命令会打印带会话令牌的本机 `127.0.0.1` 地址并在浏览器打开工作台，终端按 `Ctrl+C` 停止。

<details>
<summary>离线 / 已有本地 uv 缓存环境安装</summary>

```sh
uv sync --locked --offline --extra ui
uv run --no-sync --offline typbook doctor
```

</details>

## 五层架构概览

```mermaid
flowchart TD
    A["CLI 与 Swiss Editorial Web 工作台"] --> B["五轨导入 · 原生 PDF / 扫描 OCR / EPUB / DOCX / Markdown"]
    B --> C[("本地 SQLite IR · 章节 / 段落 / 注释 / 图片资产 / 术语 / 账单")]
    C <--> D["翻译与质检 · 备课 / 初译 / 异构润色 / 审计 / 一致性 / 翻译记忆"]
    C --> E["出版导出 · Typst PDF / EPUB 3 / Markdown（3 主题 × 3 封面）"]
```

`src/typbook/` 下全部 Python 模块均受自动化 AST 层级门禁与 **`<= 340` 行/模块上限**守卫，详见 [架构设计文档](docs/ARCHITECTURE.md)。

## 五轨底本与多语种支持

| 输入格式 | 解析与保全能力 |
| --- | --- |
| **原生 PDF** | PyMuPDF 几何提取，合并前先剥离高频 DRM 水印与空白页，跨页续段拼接，空间屏蔽罩防图表数字混入正文，双轨表格（规整表入结构 / 复杂表转 PNG 快照）。 |
| **扫描 PDF** | 按页栅格化与断点续跑 OCR（DeepSeek Tools / Mistral OCR / OpenAI Vision），主线程安全裁图入库 `assets`，安全语境 Unicode 上标转 `[^n]`。 |
| **EPUB 2 / 3** | 纯标准库解析 OPF 书脊、`nav.xhtml`/`toc.ncx` 目录、行内强调、脚注/尾注、表格与内嵌图片，内置 ZIP-slip 路径穿越与 DRM 加密校验。 |
| **DOCX** | 纯标准库解析 Word 文档属性、标题样式、行内强调、`footnotes.xml`/`endnotes.xml`、表格与 `word/media/*` 嵌入图。 |
| **Markdown** | 读取 UTF-8 稿件与 OCR 转录稿，保留标题层级、管道表/HTML 表、诗节、代码/公式块、侧栏、本地配图与 `<!-- typbook:page 12 -->` 页码锚点。 |

- **`--source-lang`**：支持 `en`、`fr`、`de`、`ru`、`ja`、`zh`、`zh-Hans`、`zh-Hant`（EPUB/DOCX 自动读取元数据语言）。
- **`--target-lang`**：支持 `zh-Hans`（简体中文，默认）、`zh-Hant`（繁体中文版式、繁中字体回退与直角引号「」『』）与 `en`（中文 → 英文学术版反向出版）。

```sh
typbook parse source.epub --db work/traditional.db --source-lang ru --target-lang zh-Hant
typbook parse manuscript.docx --db work/english.db --source-lang zh --target-lang en
typbook ocr scan.pdf --db work/scan.db --pages 1-5 --api-style deepseek-tools --dry-run
```

## 提供商与模型矩阵

翻译支持 `--provider auto`、`openai`（Chat Completions 协议）与 `anthropic`（原生 `/v1/messages` 协议）。未收录的第三方或本地模型直接按 `$0.00` 记账放行，可通过 `--pricing <rates.json>` 自定义费率。

| 服务 | 协议或默认地址 | 模型 / OCR 配置示例 | 密钥环境变量 |
| --- | --- | --- | --- |
| **DeepSeek** | `https://api.deepseek.com`（默认） | `deepseek-chat`、`deepseek-reasoner`、`deepseek-flash` | `DEEPSEEK_API_KEY` |
| **Anthropic** | 原生 `--provider anthropic`，`https://api.anthropic.com` | `claude-sonnet-4-5`、`claude-opus-4-5`、`claude-haiku-4-5`（显式 ephemeral 缓存断点） | `ANTHROPIC_API_KEY` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini`、`gpt-4o` | `OPENAI_API_KEY` |
| **Gemini** | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-flash`、`gemini-2.5-pro` | CLI 用 `TYPBOOK_API_KEY`（工作台另支持 `GEMINI_API_KEY`） |
| **OpenRouter** | `https://openrouter.ai/api/v1` | 如 `openai/gpt-4o-mini`、`anthropic/claude-sonnet-4-5` | `TYPBOOK_API_KEY` |
| **Ollama / LM Studio / vLLM** | `http://localhost:11434/v1` | 任意本地模型如 `qwen2.5:14b`（自动剥离 `<think>` 块） | 本机回环免 Key |
| **DeepSeek Tools OCR** | `--api-style deepseek-tools`，`https://api.deepseek.com/v1/tools/ocr` | `--purpose rich_layout_recognition` | `DEEPSEEK_API_KEY` |
| **Mistral OCR** | `--api-style mistral-ocr`，`https://api.mistral.ai/v1/ocr` | `mistral-ocr-latest` | `MISTRAL_API_KEY` |
| **兼容视觉 OCR** | `--api-style openai-vision`，如 `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-OCR` 或兼容视觉模型 | `TYPBOOK_OCR_API_KEY`（回环免 Key） |

### 翻译预设与跨厂商异构润色

| 预设 | 处理流程 |
| --- | --- |
| `eco` | 快速模型短提示词直译，适合快速通读。 |
| `balanced` *（默认）* | 全书风格卡与术语初抽 → 分章摘要 → 带静态前缀缓存的批量初译。 |
| `literary` | 在初译之上叠加分语域出版级润色（区分 `body` 学术论证与 `blockquote` 原著引文，默认跳过 `endnote`/`reference` 省费），支持单独配置异构润色厂商与模型。 |

付费前先离线预演 DeepSeek 初译 + Anthropic 原生缓存润色路线：

```sh
typbook translate work/book.db \
  --preset literary \
  --provider openai --fast-model deepseek-chat \
  --polish-provider anthropic --polish-model claude-sonnet-4-5 \
  --max-cost-usd 5 --dry-run
```

## 命令速查

| 命令 | 用途 | 示例 |
| --- | --- | --- |
| `parse` | 导入 PDF / EPUB / DOCX / Markdown 至 SQLite 书库 | `typbook parse book.epub --db work/book.db` |
| `ocr` | 扫描件 PDF 逐页 OCR 断点采掘与入库 | `typbook ocr scan.pdf --db work/scan.db --pages 1-10 --dry-run` |
| `estimate` | `$0` 离线比较三档预设请求数、token 与预估费用 | `typbook estimate work/book.db --preset literary` |
| `translate` | 并发断点翻译、异构润色与美元预算保险丝 | `typbook translate work/book.db --chapters 1-3 --max-cost-usd 3` |
| `glossary` | 高频专名聚类、CSV/JSON 交换、跨章一致性与原子统一 | `typbook glossary consistency work/book.db` |
| `memory` | 跨卷丛书共享术语库与模糊翻译记忆 | `typbook memory push work/vol1.db --series history --include-tm` |
| `audit` | 零 AI 规则质检与按规则码精准重排（`--requeue-code`） | `typbook audit work/book.db --json-out work/audit.json` |
| `render` | 导出 Typst PDF / EPUB 3 / Typst 源稿 / Markdown | `typbook render work/book.db --format epub --colophon` |
| `ui` | 启动本地 Swiss Editorial Web 工作台 | `typbook ui --workspace work --db work/book.db` |
| `doctor` | 一键体检 Python、依赖、Typst、中文字体、密钥与书库 | `typbook doctor` |

使用 `typbook chapters work/book.db` 查看章号与段落 ID 区间，使用 `typbook status work/book.db` 查看进度与缓存命中率。

## Swiss Editorial Web 工作台

```sh
typbook ui --workspace work --db work/book.db
```

1. **01 建书与预算**：拖入或选择 PDF / EPUB / DOCX / Markdown，自动预跳过前/后辅文，查看保全图表统计并实时对比离线预算。
2. **02 翻译与术语**：一键扫描全书高频专名、CSV/JSON 批量导入导出、挂载丛书共享词库、配置独立润色槽位，并通过 SSE 实时观测 `W1..Wn` 通道、缓存命中率与花费。
3. **03 校样与出书**：按规则码与跨章译名一致性筛选问题、全书关键词检索、浏览原图缩略图与表格，使用 `Ctrl+Enter` / `Cmd+Enter` 保存并跳下一条、`Alt+↑/↓` 快速翻段；本机装有 Typst 时可直接编译查看真实 PDF 分页样张。

工作台配置抽屉中填入的临时密钥仅保存在当前进程内存中，绝不落盘或回传。完整本地安全设计参见 [SECURITY.md](SECURITY.md)。

## 排版主题与封面

| 主题（`--theme`） | 版式特点 |
| --- | --- |
| `academic-a5` *（默认）* | 经典 A5 紧凑学术专著版式，居中章扉、传统书眉与三线表。 |
| `editorial-b5` | 现代 B5 疏朗人文版式，左对齐章扉，图表与三线表留白更舒展。 |
| `bilingual-spread` | 搭配 `--mode bilingual` 输出 B5 左右双栏双语对照精读版（宽屏 EPUB 同样双栏对照，窄屏自动优雅堆叠）。 |

三套主题均可自由搭配 `--cover-style classic | swiss | illustrated`（支持 `--cover-image`、`--subtitle`、`--translator`、`--series-name`）以及 `--toc`、`--recto`（奇数右页起章）、`--latin-font` 与 `--colophon`（目标语种译本说明与版权页）：

```sh
typbook render work/book.db --format epub --theme bilingual-spread --mode bilingual --cover-style swiss --colophon --output work/parallel.epub
typbook render work/book.db --format pdf --theme academic-a5 --font-path fonts --toc --recto --colophon --output work/book.pdf
```

## 参与贡献、安全与许可

- 开发环境、架构门禁与 PR 规范见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 本地安全模型与漏洞披露流程见 [SECURITY.md](SECURITY.md)。
- 完整 `v0.1.0` – `v1.0.0` 演进记录见 [CHANGELOG.md](CHANGELOG.md)。
- 本项目采用 [MIT 许可证](LICENSE)。
