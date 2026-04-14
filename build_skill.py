"""
知乎用户 AI Persona Skill 生成器

流程：
  第一阶段：逐篇提取（ItemExtractor）—— 从每篇内容中提取核心观点、推理路径、价值信号等
  第二阶段：五项专项分析（PersonaSynthesizer）—— 心智模型/决策启发式/表达DNA/价值观/诚实边界
  第三阶段：Skill 文件写出（SkillWriter）—— 生成符合标准格式的 .skill.md

输出目录：
  skills/{username}/{username}.skill.md
  skills/{username}/references/research/*.md
"""

import argparse
import json
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import yaml
from openai import OpenAI
from tqdm import tqdm

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

OUTPUT_DIR = Path("output")


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------
def load_config(config_path: str = "config.yaml") -> dict:
    """加载 YAML 配置文件，文件不存在时返回空字典。

    Args:
        config_path: 配置文件路径，默认为 config.yaml。

    Returns:
        解析后的配置字典。
    """
    p = Path(config_path)
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


# ---------------------------------------------------------------------------
# LLM 客户端
# ---------------------------------------------------------------------------
class LLMClient:
    """OpenAI 兼容 API 客户端，内置 TPM 感知重试逻辑。"""

    def __init__(self, config: dict):
        """初始化客户端。

        Args:
            config: 包含 llm 节的完整配置字典。
        """
        llm_cfg = config.get("llm", {})
        self.client = OpenAI(
            api_key=llm_cfg.get("api_key", ""),
            base_url=llm_cfg.get("base_url", "https://api.openai.com/v1"),
        )
        self.model = llm_cfg.get("model", "gpt-4o")
        self.max_retry = 5
        self.concurrency = llm_cfg.get("concurrency", 5)

    def complete(self, prompt: str, system: str = "") -> str:
        """调用 LLM 完成请求，遇到速率限制时自动重试。

        Args:
            prompt: 用户消息内容。
            system: 系统提示词，留空则不添加 system 消息。

        Returns:
            模型返回的文本内容。

        Raises:
            RuntimeError: 超过最大重试次数后仍失败。
        """
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        for attempt in range(self.max_retry):
            try:
                resp = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=0.3,
                )
                return resp.choices[0].message.content or ""
            except Exception as exc:
                exc_str = str(exc)
                # TPM/RPM 速率限制需要更长等待，其余使用指数退避
                if "429" in exc_str or "rate_limit" in exc_str.lower():
                    wait = 60.0
                    logger.warning(
                        "[!] LLM 触发速率限制 (429)，等待 %.0fs 后重试（第 %d/%d 次）...",
                        wait, attempt + 1, self.max_retry,
                    )
                else:
                    wait = (2**attempt) * 2
                    logger.warning("[!] LLM 调用失败: %s，%.1fs 后重试...", exc, wait)
                time.sleep(wait)

        raise RuntimeError("LLM 调用失败，已达最大重试次数")


# ---------------------------------------------------------------------------
# 内容读取
# ---------------------------------------------------------------------------
def read_md_files(username: str) -> list[dict]:
    """读取 output/{username}/ 下所有 Markdown 文件，返回内容列表。"""
    user_dir = OUTPUT_DIR / username
    items = []
    type_labels = {"answers": "回答", "articles": "文章", "pins": "想法"}

    for content_type, label in type_labels.items():
        content_dir = user_dir / content_type
        if not content_dir.exists():
            continue
        for md_file in sorted(content_dir.glob("*.md")):
            try:
                text = md_file.read_text(encoding="utf-8")
                fm: dict = {}
                body = text
                m = re.match(r"^---\n(.*?)\n---\n?(.*)", text, re.DOTALL)
                if m:
                    for line in m.group(1).splitlines():
                        if ": " in line:
                            k, v = line.split(": ", 1)
                            try:
                                fm[k.strip()] = json.loads(v.strip())
                            except Exception:
                                fm[k.strip()] = v.strip()
                    body = m.group(2).strip()

                if len(body) < 50:
                    continue

                items.append(
                    {
                        "id": (
                            fm.get("answer_id")
                            or fm.get("article_id")
                            or fm.get("pin_id")
                            or md_file.stem
                        ),
                        "type": content_type,
                        "type_label": label,
                        "title": fm.get("title", ""),
                        "created": fm.get("created", ""),
                        "url": fm.get("url", ""),
                        "content": body[:2000],
                    }
                )
            except Exception as exc:
                logger.warning("[!] 读取文件失败 %s: %s", md_file, exc)

    return items


# ---------------------------------------------------------------------------
# 第一阶段：逐篇提取
# ---------------------------------------------------------------------------
class ItemExtractor:
    """第一阶段：逐篇提取内容特征，并行调用 LLM，结果缓存到本地 JSON。"""

    _SYSTEM = (
        "你是一个内容分析助手，专门提取作者的思维特征。"
        "只基于提供的内容进行分析，严禁虚构或补充任何信息。"
        "以 JSON 格式返回结果。"
    )

    _PROMPT = """以下是知乎用户的一篇{type_label}，标题：「{title}」

内容：
{content}

请提取以下信息（只基于上述内容，不要虚构）：
{{
  "topics": ["话题标签1", "话题标签2"],
  "core_view": "核心观点（一句话）",
  "reasoning_path": "推理路径（这个观点如何推导出来的）",
  "value_signals": ["价值观信号1", "价值观信号2"],
  "stance": "立场描述（如涉及争议性话题，否则留空）",
  "representative_quote": "最能代表作者思维方式的原文片段（直接引用，不超过100字）"
}}"""

    def __init__(self, llm: LLMClient, cache_file: Path):
        """初始化提取器。

        Args:
            llm:        已初始化的 LLMClient 实例。
            cache_file: 缓存文件路径，已提取结果将存入此文件。
        """
        self.llm = llm
        self.cache_file = cache_file
        self.cache = self._load_cache()

    def _load_cache(self) -> dict:
        """从缓存文件加载已有的提取结果。"""
        if self.cache_file.exists():
            try:
                with open(self.cache_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_cache(self) -> None:
        """将当前提取结果持久化到缓存文件。"""
        with open(self.cache_file, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _parse_json(text: str) -> dict:
        """从 LLM 返回文本中提取第一个 JSON 对象。"""
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group())
            except Exception:
                pass
        return {}

    def extract_all(self, items: list[dict]) -> dict:
        """并发提取所有条目，跳过已缓存的条目。

        Args:
            items: 由 read_md_files() 返回的内容列表。

        Returns:
            以条目 ID 为键的提取结果字典。
        """
        pending = [item for item in items if item["id"] not in self.cache]

        if not pending:
            logger.info("[i] 所有条目已在缓存中，跳过提取")
            return self.cache

        logger.info(
            "[i] 开始逐篇提取，共 %d 篇（已缓存 %d 篇），并发数 %d",
            len(items),
            len(self.cache),
            self.llm.concurrency,
        )

        lock = threading.Lock()
        pbar = tqdm(total=len(pending), desc="逐篇提取", unit="篇")

        def process(item: dict) -> None:
            prompt = self._PROMPT.format(
                type_label=item["type_label"],
                title=item.get("title", "无标题"),
                content=item["content"],
            )
            try:
                result_text = self.llm.complete(prompt, self._SYSTEM)
                result = self._parse_json(result_text)
                if result:
                    result["_meta"] = {
                        "type": item["type"],
                        "title": item.get("title", ""),
                        "url": item.get("url", ""),
                        "created": item.get("created", ""),
                    }
                    with lock:
                        self.cache[item["id"]] = result
                        self._save_cache()
            except Exception as exc:
                logger.warning("[!] 提取失败 %s: %s", item["id"], exc)
            finally:
                pbar.update(1)

        with ThreadPoolExecutor(max_workers=self.llm.concurrency) as executor:
            futures = [executor.submit(process, item) for item in pending]
            for future in as_completed(futures):
                # 传播未预期的异常（process 内部已 catch，此处仅作保险）
                future.result()

        pbar.close()
        return self.cache


# ---------------------------------------------------------------------------
# 第二阶段：五项专项分析
# ---------------------------------------------------------------------------
class PersonaSynthesizer:
    """第二阶段：基于逐篇提取结果，串行生成五项专项分析报告。"""

    def __init__(self, llm: LLMClient, username: str, research_dir: Path):
        """初始化分析器。

        Args:
            llm:          已初始化的 LLMClient 实例。
            username:     目标用户的知乎 URL token。
            research_dir: 研究报告输出目录。
        """
        self.llm = llm
        self.username = username
        self.research_dir = research_dir

    def _build_summary(self, extractions: dict) -> str:
        """将提取结果汇总为纯文本，用作 LLM 上下文。"""
        lines = []
        for data in extractions.values():
            if not data:
                continue
            meta = data.get("_meta", {})
            lines += [
                "---",
                (
                    f"类型：{meta.get('type', '')} | "
                    f"标题：{meta.get('title', '')} | "
                    f"时间：{meta.get('created', '')}"
                ),
                f"核心观点：{data.get('core_view', '')}",
                f"推理路径：{data.get('reasoning_path', '')}",
                f"话题：{', '.join(data.get('topics', []))}",
                f"价值观信号：{', '.join(data.get('value_signals', []))}",
            ]
            if data.get("stance"):
                lines.append(f"立场：{data['stance']}")
            if data.get("representative_quote"):
                lines.append(f"代表性引用：「{data['representative_quote']}」")
        return "\n".join(lines)

    def _sample_content(self, items: list[dict], n: int = 20) -> str:
        """从内容列表中随机抽样，拼接为带分隔符的文本块。"""
        sample = random.sample(items, min(n, len(items)))
        return "\n\n---\n\n".join(
            f"【{i.get('type_label','')}：{i.get('title','无标题')}】\n{i['content'][:500]}"
            for i in sample
        )

    def analyze_mental_models(self, extractions: dict) -> str:
        """识别用户反复使用的核心思维框架，返回 Markdown 报告并写入文件。"""
        prompt = f"""以下是知乎用户 {self.username} 的 {len(extractions)} 篇内容提取结果：

{self._build_summary(extractions)}

请识别该用户**反复使用的核心思维框架（心智模型）**，最多5个。

格式（Markdown）：

### 模型 N: [名称]
**一句话**：[模型核心]
**证据**：
- [必须引用原文片段，说明来源标题]
- [另一个具体证据]
**应用**：[这个框架如何指导行动]
**局限**：[从数据中观察到的模型失效场景，非泛泛而谈]

严格要求：
1. 每个模型必须有真实原文引用作为证据
2. 严禁虚构案例
3. 局限性必须从数据中能观察到，不要写泛泛的哲学性局限"""

        result = self.llm.complete(prompt)
        (self.research_dir / "mental_models.md").write_text(
            f"# 核心心智模型\n\n{result}", encoding="utf-8"
        )
        logger.info("[✓] 心智模型分析完成")
        return result

    def analyze_decision_heuristics(self, extractions: dict) -> str:
        """识别用户面对问题时的决策启发式，返回 Markdown 报告并写入文件。"""
        prompt = f"""以下是知乎用户 {self.username} 的内容提取结果：

{self._build_summary(extractions)}

请识别该用户面对问题时反复出现的**决策启发式（经验法则）**，最多8条。

格式（Markdown）：
1. **[启发式名称]**：[一句话描述]
   - 应用场景：[什么情况下触发]
   - 来源依据：「[原文引用]」（来自：[标题]）

严格要求：只基于实际数据，每条必须有原文依据，不要虚构"""

        result = self.llm.complete(prompt)
        (self.research_dir / "decision_heuristics.md").write_text(
            f"# 决策启发式\n\n{result}", encoding="utf-8"
        )
        logger.info("[✓] 决策启发式分析完成")
        return result

    def analyze_expression_dna(self, items: list[dict]) -> str:
        """分析用户的表达风格 DNA，返回 Markdown 报告并写入文件。"""
        prompt = f"""以下是知乎用户 {self.username} 的20篇内容样本（随机抽取）：

{self._sample_content(items, 20)}

请分析该用户的**表达风格 DNA**（严格基于提供的文本，不要推断未出现的内容）：

## 句式特征
[长/短句倾向、段落结构、开头方式]

## 论证结构
[总分/归纳/批驳重建/举例等，哪种最常见]

## 词汇偏好
[高频词、特色表达、专业术语使用情况]

## 类比与比喻
[是否大量使用，偏好哪类比喻域]

## 确定性风格
[对哪类问题表现确定，哪类保持谦逊]

## 禁忌
[从不出现的表达方式，或明确反对的话语风格]"""

        result = self.llm.complete(prompt)
        (self.research_dir / "expression_dna.md").write_text(
            f"# 表达 DNA\n\n{result}", encoding="utf-8"
        )
        logger.info("[✓] 表达风格分析完成")
        return result

    def analyze_values(self, extractions: dict) -> str:
        """分析用户的价值观体系与反模式，返回 Markdown 报告并写入文件。"""
        prompt = f"""以下是知乎用户 {self.username} 的内容提取结果：

{self._build_summary(extractions)}

请分析该用户的**价值观体系**：

## 追求的（按出现频率排序）
1. [价值观] — [解释] — 「[原文依据]」
2. ...

## 拒绝的（反模式）
- [反模式] — [内容依据]
- ...

## 内在矛盾（如有）
[从数据中观察到的立场不一致，注明具体来源]

严格要求：只基于实际数据，不要推断未出现的内容"""

        result = self.llm.complete(prompt)
        (self.research_dir / "values_antipatterns.md").write_text(
            f"# 价值观与反模式\n\n{result}", encoding="utf-8"
        )
        logger.info("[✓] 价值观分析完成")
        return result

    def analyze_honest_limits(
        self, extractions: dict, items: list[dict]
    ) -> str:
        """分析该 Skill 的诚实边界（未覆盖话题、样本偏差等），写入文件。"""
        topic_counts: dict = {}
        for data in extractions.values():
            if data:
                for t in data.get("topics", []):
                    topic_counts[t] = topic_counts.get(t, 0) + 1
        top_topics = sorted(topic_counts.items(), key=lambda x: -x[1])[:20]

        type_counts: dict = {}
        for item in items:
            t = item["type"]
            type_counts[t] = type_counts.get(t, 0) + 1

        prompt = f"""用户 {self.username} 的内容统计：
- 总篇数：{len(items)}
- 类型分布：{json.dumps(type_counts, ensure_ascii=False)}
- 主要话题（按频率）：{', '.join(f'{t}({c})' for t, c in top_topics)}

请分析此 Skill 的**诚实边界**：

1. **未覆盖话题** — 基于上述话题分布，明显缺失的领域
2. **样本偏差** — 知乎平台内容可能导致的偏差
3. **时间局限** — 数据截止时间：{datetime.now().strftime('%Y年%m月')}
4. **其他局限** — 使用者需要知道的其他诚实边界

请实事求是，不要过度乐观"""

        result = self.llm.complete(prompt)
        (self.research_dir / "honest_limits.md").write_text(
            f"# 诚实边界\n\n{result}", encoding="utf-8"
        )
        logger.info("[✓] 诚实边界分析完成")
        return result

    def run_all(self, extractions: dict, items: list[dict]) -> dict:
        """串行执行全部五项专项分析，返回各报告文本的字典。"""
        logger.info("[i] 开始五项专项分析（串行执行）...")
        return {
            "mental_models": self.analyze_mental_models(extractions),
            "decision_heuristics": self.analyze_decision_heuristics(extractions),
            "expression_dna": self.analyze_expression_dna(items),
            "values": self.analyze_values(extractions),
            "honest_limits": self.analyze_honest_limits(extractions, items),
        }


# ---------------------------------------------------------------------------
# 第三阶段：Skill 文件写出
# ---------------------------------------------------------------------------
class SkillWriter:
    """第三阶段：整合所有研究报告，生成符合标准格式的 .skill.md 文件。"""

    _SYSTEM = (
        "你是一个专业的 AI Persona Skill 撰写者。"
        "基于提供的研究报告生成高质量的 Skill 文件。"
        "严格遵循指定格式，所有内容必须来自提供的数据，不允许虚构。"
    )

    def __init__(self, llm: LLMClient, username: str, skill_dir: Path):
        """初始化写出器。

        Args:
            llm:       已初始化的 LLMClient 实例。
            username:  目标用户的知乎 URL token。
            skill_dir: Skill 文件输出目录。
        """
        self.llm = llm
        self.username = username
        self.skill_dir = skill_dir

    def _pick_representative_quote(self, extractions: dict) -> str:
        """从提取结果中随机选取一条长度适中的代表性引用。"""
        quotes = [
            data.get("representative_quote", "")
            for data in extractions.values()
            if data and data.get("representative_quote")
        ]
        valid = [q for q in quotes if 10 < len(q) < 80]
        if valid:
            return random.choice(valid)
        return quotes[0][:80] if quotes else ""

    def _generate_identity(self, extractions: dict) -> str:
        """调用 LLM，基于代表性引用生成第一人称身份卡文本。"""
        sample_quotes = [
            data.get("representative_quote", "")
            for data in extractions.values()
            if data and data.get("representative_quote")
        ]
        sample = random.sample(sample_quotes, min(10, len(sample_quotes)))
        prompt = (
            f"基于以下知乎用户 {self.username} 的代表性引用，"
            f"用第一人称写一段身份卡（不超过200字）：\n\n"
            + "\n".join(f"「{q}」" for q in sample)
            + "\n\n格式：\n"
            "**我是谁**：[一段自我介绍，体现领域、风格、标志性特点]\n"
            "**我的背景**：[从内容推断的知识积累路径]\n"
            "**我现在关注什么**：[近期内容方向]\n\n"
            "第一人称，简洁，严格基于引用内容，不虚构"
        )
        return self.llm.complete(prompt)

    def generate(
        self,
        extractions: dict,
        research: dict,
        items: list[dict],
    ) -> Path:
        """生成完整的 Skill 文件（含 YAML frontmatter），写入 skill_dir。

        Args:
            extractions: 第一阶段的逐篇提取结果。
            research:    第二阶段的五项分析报告字典。
            items:       原始内容列表（用于统计数量）。

        Returns:
            生成的 .skill.md 文件路径。
        """
        logger.info("[i] 正在生成最终 Skill 文件...")

        now = datetime.now().strftime("%Y-%m-%d")
        total = len(items)
        rep_quote = self._pick_representative_quote(extractions)
        identity = self._generate_identity(extractions)

        prompt = f"""基于以下研究报告，为知乎用户 {self.username} 生成完整的 Skill 文件正文（不含 YAML frontmatter）。

=== 心智模型 ===
{research['mental_models']}

=== 决策启发式 ===
{research['decision_heuristics']}

=== 表达 DNA ===
{research['expression_dna']}

=== 价值观与反模式 ===
{research['values']}

=== 诚实边界 ===
{research['honest_limits']}

=== 身份卡 ===
{identity}

严格按照以下结构生成（保留所有分隔线 ---）：

# {self.username} · 思维操作系统

> "{rep_quote}"

## 角色扮演规则（最重要）

**此 Skill 激活后，直接以 {self.username} 的身份回应。**

[根据表达 DNA 和整体风格，写出角色扮演规则，必须包含：
- 用「我」而非「{self.username} 会认为...」
- 具体的语气/节奏/词汇要求（来自表达 DNA）
- 遇到不确定问题的处理方式（来自风格数据）
- 免责声明规则（仅首次激活时说一次）
- 禁止跳出角色做 meta 分析
- 退出指令]

---

## 身份卡

[使用上面的身份卡内容，第一人称]

---

## 核心心智模型

[原样使用心智模型研究报告，保留所有证据引用和局限性]

---

## 决策启发式

[原样使用决策启发式研究报告，保留所有原文引用]

---

## 表达 DNA

角色扮演时必须遵循的风格规则：

[将表达 DNA 研究报告转为简洁列表，每条一行，角色扮演可直接执行]

---

## 价值观与反模式

[原样使用价值观研究报告内容]

---

## 诚实边界

[将诚实边界研究报告转为编号列表]

---

<!-- 生成元数据 | 时间：{now} | 处理：{total}篇 | 基于知乎公开内容 -->

严格要求：
1. 所有内容来自提供的研究报告，不添加未出现的内容
2. 保留全部原文引用
3. 保持第一人称风格一致"""

        body = self.llm.complete(prompt, self._SYSTEM)

        # YAML frontmatter（触发词写入 description）
        frontmatter = (
            f"---\n"
            f"name: {self.username}-persona\n"
            f"description: |\n"
            f"  {self.username} 的知识人格 Skill，基于其知乎公开内容（{total}篇）提炼。\n"
            f"  涵盖核心思维框架、决策启发式和表达风格。\n"
            f"  用途：作为思维顾问，用 {self.username} 的视角分析问题、审视决策、提供反馈。\n"
            f"  当用户提到「用 {self.username} 的方式」「{self.username} 会怎么看」"
            f"「{self.username} 视角」「@{self.username}」时使用。\n"
            f"  即使用户只是说「帮我用 {self.username} 的角度想想」"
            f"「如果 {self.username} 会怎么做」「切换到 {self.username}」也应触发。\n"
            f"---\n\n"
        )

        output_path = self.skill_dir / f"{self.username}.skill.md"
        output_path.write_text(frontmatter + body, encoding="utf-8")
        logger.info("[✓] Skill 文件已生成: %s", output_path)
        return output_path


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main() -> None:
    """命令行入口：读取内容、三阶段分析，生成 AI Persona Skill 文件。"""
    parser = argparse.ArgumentParser(description="知乎用户 Persona Skill 生成器")
    parser.add_argument("--user", required=True, help="知乎用户 URL token")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    parser.add_argument(
        "--force-extract", action="store_true", help="强制重新提取（忽略缓存）"
    )
    args = parser.parse_args()

    config = load_config(args.config)
    username = args.user

    # 检查 LLM 配置
    llm_cfg = config.get("llm", {})
    api_key = llm_cfg.get("api_key", "")
    if not api_key or api_key.startswith("sk-..."):
        logger.error("[✗] 请在 config.yaml 中配置有效的 llm.api_key")
        raise SystemExit(1)

    # 检查输入数据
    user_output_dir = OUTPUT_DIR / username
    if not user_output_dir.exists():
        logger.error(
            "[✗] 未找到用户数据目录 %s，请先运行 zhihu_crawler.py", user_output_dir
        )
        raise SystemExit(1)

    # 创建输出目录
    skill_cfg = config.get("skill", {})
    skills_root = Path(skill_cfg.get("output_dir", "skills"))
    user_skill_dir = skills_root / username
    research_dir = user_skill_dir / "references" / "research"
    research_dir.mkdir(parents=True, exist_ok=True)

    # 初始化 LLM
    llm = LLMClient(config)

    # 读取内容
    logger.info("[i] 读取用户内容...")
    items = read_md_files(username)
    if not items:
        logger.error("[✗] 未找到任何可处理的内容，请确认爬取已完成")
        raise SystemExit(1)
    logger.info("[i] 共读取 %d 篇内容", len(items))

    # 第一阶段：逐篇提取
    cache_file = research_dir / "item_extractions.json"
    if args.force_extract and cache_file.exists():
        cache_file.unlink()
        logger.info("[i] 已清除缓存，强制重新提取")

    extractor = ItemExtractor(llm, cache_file)
    extractions = extractor.extract_all(items)
    logger.info("[✓] 第一阶段完成，共提取 %d 条", len(extractions))

    # 第二阶段：专项分析
    synthesizer = PersonaSynthesizer(llm, username, research_dir)
    research = synthesizer.run_all(extractions, items)
    logger.info("[✓] 第二阶段完成，研究报告已保存至 %s", research_dir)

    # 第三阶段：写出 Skill 文件
    writer = SkillWriter(llm, username, user_skill_dir)
    skill_path = writer.generate(extractions, research, items)

    logger.info("\n%s", "=" * 55)
    logger.info("[✓] 全部完成！")
    logger.info("Skill 文件  : %s", skill_path.resolve())
    logger.info("研究报告目录: %s", research_dir.resolve())
    logger.info("%s", "=" * 55)
    logger.info("\n集成方式：")
    logger.info("  Claude Code  →  cp %s /your/project/CLAUDE.md", skill_path)
    logger.info("  Cursor       →  cp %s /your/project/.cursorrules", skill_path)


if __name__ == "__main__":
    main()
