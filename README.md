# 知乎用户内容爬虫 & AI Persona Skill 生成器

从知乎指定用户的公开回答、文章、想法中提取内容，并通过 LLM 分析生成可集成到 Claude Code / Cursor 的 AI Persona Skill 文件。

---

## 功能概览

- **爬取**：登录后通过官方 API 批量获取回答、文章、想法，保存为带 YAML frontmatter 的 Markdown 文件
- **反爬**：Playwright 浏览器自动化 + 多层反检测脚本（JS 注入、Chromium 启动参数、预热浏览历史）
- **图片本地化**：可选下载知乎 CDN 图片至本地，替换为相对路径，防止链接失效
- **断点续传**：记录已爬取条目 ID，中断后从断点继续
- **Skill 生成**：三阶段 LLM 分析流水线，输出符合 Claude Code 规范的 `.skill.md`

---

## 目录结构

```
Crawler/
├── run.py                  # 一体化入口（爬取 → Skill 生成）
├── zhihu_crawler.py        # 爬虫模块
├── build_skill.py          # Skill 生成模块
├── config.yaml             # 运行时配置（从 config.example.yaml 复制）
├── config.example.yaml     # 配置模板
├── requirements.txt        # Python 依赖
├── LICENSE
├── .gitignore
├── output/                 # 爬取输出（.gitignore 已排除）
│   └── {url_token}/
│       ├── answers/        # 回答 Markdown 文件
│       ├── articles/       # 文章 Markdown 文件
│       ├── pins/           # 想法 Markdown 文件
│       ├── images/         # 本地化图片（可选）
│       ├── index.md        # 内容索引
│       └── progress.json   # 断点续传记录
└── skills/                 # Skill 输出（.gitignore 已排除）
    └── {url_token}/
        ├── {url_token}.skill.md          # 最终 Skill 文件
        └── references/research/
            ├── item_extractions.json     # 第一阶段缓存
            ├── mental_models.md
            ├── decision_heuristics.md
            ├── expression_dna.md
            ├── values_antipatterns.md
            └── honest_limits.md
```

---

## 安装

```bash
# 1. 安装 Python 依赖
pip install -r requirements.txt

# 2. 安装 Playwright Chromium 内核
playwright install chromium

# 3. 复制配置模板并填入实际值
cp config.example.yaml config.yaml
```

### 配置说明（config.yaml）

| 字段 | 说明 |
|------|------|
| `users` | 目标用户 URL token 列表（知乎主页 URL 末尾的标识符） |
| `crawl.download_images` | 是否下载图片到本地（默认 false） |
| `rate.base_delay` | 请求间隔基准秒数（建议 ≥ 2.0） |
| `llm.base_url` | OpenAI 兼容接口地址 |
| `llm.api_key` | API Key |
| `llm.model` | 使用的模型名称 |
| `llm.concurrency` | 第一阶段并发提取线程数（建议 2-5） |

---

## 用法

### 完整流程（推荐）

```bash
python run.py --user <url_token>
```

首次运行会自动打开 Chromium 浏览器，在 `login_timeout`（默认 300 秒）内完成知乎扫码/密码登录。

### 单独爬取

```bash
python zhihu_crawler.py --user <url_token>
```

### 单独生成 Skill（已有爬取数据）

```bash
python build_skill.py --user <url_token>
```

### 常用选项

| 选项 | 说明 |
|------|------|
| `--skip-login` | 跳过 Cookie 有效性检测，直接使用本地缓存（已登录时加速启动） |
| `--skip-crawl` | 跳过爬取，直接对已有数据生成 Skill |
| `--force-extract` | 清除第一阶段缓存，强制重新提取 |
| `--config <path>` | 指定配置文件路径（默认 config.yaml） |

---

## Skill 生成流水线

```
第一阶段（ItemExtractor）
  ↓  逐篇调用 LLM，提取：话题、核心观点、推理路径、价值信号、代表性引用
  ↓  结果缓存至 item_extractions.json（支持断点续传）

第二阶段（PersonaSynthesizer）
  ↓  串行执行五项专项分析（避免 TPM 速率限制）：
  ↓    - 核心心智模型
  ↓    - 决策启发式
  ↓    - 表达风格 DNA
  ↓    - 价值观与反模式
  ↓    - 诚实边界
  ↓  各报告写入 references/research/

第三阶段（SkillWriter）
  ↓  整合所有研究报告，生成 {username}.skill.md
  ↓  含 YAML frontmatter（触发词、描述）+ 正文七个章节
```

### Skill 文件章节

1. **角色扮演规则** — 激活后如何行为（语气、节奏、退出指令）
2. **身份卡** — 第一人称自我介绍
3. **核心心智模型** — 反复使用的思维框架（含原文引用）
4. **决策启发式** — 遇到问题时的经验法则
5. **表达 DNA** — 句式、词汇、论证风格规则
6. **价值观与反模式** — 追求的与拒绝的
7. **诚实边界** — 数据覆盖范围、偏差说明

---

## 集成到 Claude Code / Cursor

```bash
# Claude Code（项目级）
cp skills/<url_token>/<url_token>.skill.md /your/project/CLAUDE.md

# Cursor
cp skills/<url_token>/<url_token>.skill.md /your/project/.cursorrules
```

Skill 文件的 YAML `description` 字段包含触发词，Claude Code 会在用户提到
「用 {username} 的方式」「{username} 视角」等短语时自动激活。

---

## 注意事项

- **合规使用**：本工具仅用于爬取**公开**内容，请勿用于商业目的，遵守知乎用户协议
- **速率限制**：建议保持 `base_delay ≥ 2.0`，避免账号被限制
- **LLM 费用**：内容越多、模型越大，API 费用越高；`concurrency` 建议从 2 开始
- **Cookie 安全**：`cookies.json` 包含登录凭据，已加入 `.gitignore`，请勿提交到版本库

---

## 故障排查

**登录时出现 10001 错误**
→ 通常是反爬检测触发。尝试删除 `~/.zhihu_crawler_profile/` 目录后重新运行。

**429 速率限制**
→ 增大 `rate.base_delay`，或降低 `llm.concurrency`。LLM 429 会自动等待 60 秒重试。

**Cookie 已过期**
→ 删除 `cookies.json`，重新运行触发浏览器登录。

**图片下载失败**
→ 知乎 CDN 图片有防盗链，失败时会保留原始链接，不影响文本内容。

---

## 依赖

见 `requirements.txt`：`requests`, `playwright`, `playwright-stealth`, `markdownify`, `tqdm`, `PyYAML`, `openai`

---

## License

MIT
