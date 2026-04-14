"""
知乎用户内容抓取 + Skill 生成一体化入口

流程：
  Step 1: zhihu_crawler.py —— 抓取用户回答/文章/想法
  Step 2: build_skill.py   —— 分析内容，生成 AI Persona Skill 文件

用法：
  python run.py --user chen-ze-xin-49-22
  python run.py --user chen-ze-xin-49-22 --skip-login
  python run.py --user chen-ze-xin-49-22 --skip-crawl          # 跳过抓取，直接生成 Skill
  python run.py --user chen-ze-xin-49-22 --force-extract        # 强制重新提取（忽略缓存）
"""

import argparse
import logging
import subprocess
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

PYTHON = sys.executable
BASE_DIR = Path(__file__).parent


def run_step(cmd: list[str], step_name: str) -> None:
    """执行子进程命令，失败时记录错误并终止程序。

    Args:
        cmd:       传递给 subprocess.run 的命令列表。
        step_name: 步骤名称，用于日志和错误消息。
    """
    logger.info("\n%s", "=" * 55)
    logger.info("▶ %s", step_name)
    logger.info("%s", "=" * 55)
    result = subprocess.run(cmd, cwd=str(BASE_DIR))
    if result.returncode != 0:
        logger.error(
            "[✗] %s 失败（exit code %d），流程终止",
            step_name,
            result.returncode,
        )
        raise SystemExit(result.returncode)


def main() -> None:
    """命令行入口：依次运行爬虫和 Skill 生成器，组成完整工作流。"""
    parser = argparse.ArgumentParser(
        description="知乎用户内容抓取 + Skill 生成一体化流程"
    )
    parser.add_argument("--user", required=True, help="知乎用户 URL token")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    parser.add_argument(
        "--skip-crawl",
        action="store_true",
        help="跳过抓取步骤，直接使用已有数据生成 Skill",
    )
    parser.add_argument(
        "--skip-login",
        action="store_true",
        help="爬虫跳过 Cookie 有效性检测（透传给 zhihu_crawler.py）",
    )
    parser.add_argument(
        "--force-extract",
        action="store_true",
        help="强制重新提取内容特征，忽略已有缓存（透传给 build_skill.py）",
    )
    args = parser.parse_args()

    # ----------------------------------------------------------------
    # Step 1: 抓取数据
    # ----------------------------------------------------------------
    if not args.skip_crawl:
        crawl_cmd = [
            PYTHON, "zhihu_crawler.py",
            "--user", args.user,
            "--config", args.config,
        ]
        if args.skip_login:
            crawl_cmd.append("--skip-login")
        run_step(crawl_cmd, "Step 1 / 2  抓取知乎内容")
    else:
        logger.info("[i] --skip-crawl：跳过抓取步骤")

    # ----------------------------------------------------------------
    # Step 2: 生成 Skill
    # ----------------------------------------------------------------
    skill_cmd = [
        PYTHON, "build_skill.py",
        "--user", args.user,
        "--config", args.config,
    ]
    if args.force_extract:
        skill_cmd.append("--force-extract")
    run_step(skill_cmd, "Step 2 / 2  生成 AI Persona Skill")

    logger.info("\n%s", "=" * 55)
    logger.info("[✓] 全流程完成！")
    logger.info("%s", "=" * 55)


if __name__ == "__main__":
    main()
