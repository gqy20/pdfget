#!/usr/bin/env python3
"""Command line entry point for pdfget."""

import argparse

from .cli_workflows import (
    get_primary_identifier_display,
    run_ablesci_assist_workflow,
    run_ablesci_collect_workflow,
    run_ablesci_login_workflow,
    run_ablesci_logout_workflow,
    run_ablesci_submit_workflow,
    run_resume_workflow,
    run_search_workflow,
    run_unified_input_workflow,
)
from .config import (
    DEFAULT_OUTPUT_DIR,
    DEFAULT_SEARCH_LIMIT,
    DEFAULT_SOURCE,
    NCBI_API_KEY,
    NCBI_EMAIL,
)
from .counter import PMCIDCounter
from .download_plan import build_download_plan
from .fetcher import PaperFetcher
from .formatter import StatsFormatter
from .logger import configure_logging, get_main_logger
from .manager import UnifiedDownloadManager

__all__ = [
    "build_download_plan",
    "build_parser",
    "get_primary_identifier_display",
    "main",
]


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="pdfget",
        description=(
            "PDFGet: 智能文献搜索与并发 PDF 下载（PubMed / Europe PMC / arXiv）。\n"
            "支持 CSV 与混合标识符输入；下载/搜索结果按 JSON schema 输出，\n"
            "适合作为 Agent / 自动化脚本的底层工具（schemas: paper_record.v1 /\n"
            "download_plan.v1 / download_result.v1 / run_summary.v2）"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
  # 统计 PubMed / Europe PMC 文献的 PMCID 情况
  pdfget -s "machine learning cancer" -l 5000

  # 搜索 arXiv 文献
  pdfget -s "graph neural networks" -S arxiv -l 20

  # 搜索并下载前 N 篇文献
  pdfget -s "deep learning" -l 20 -d
  pdfget -s "vision transformer" -S arxiv -l 20 -d

  # 并发下载（多线程）
  pdfget -s "cancer immunotherapy" -l 20 -d -t 5

  # 从 CSV 下载混合标识符（支持 PMCID/PMID/DOI/arXiv ID 混合）
  pdfget -m identifiers.csv -t 5
  pdfget -m pmcids.csv -c PMCID -l 100

  # 下载单个标识符
  pdfget -m "PMC10851947"
  pdfget -m "10.1016/j.cell.2020.01.021"
  pdfget -m "2301.12345"

  # 下载多个标识符（逗号分隔）
  pdfget -m "PMC123456,38238491,10.1038/xxx,2301.12345" -t 3

  # 仅生成下载计划与运行报告，不下载
  pdfget -s "vision transformer" -S all -l 30 -d --dry-run
  pdfget --resume data/pdfs/run_summary.json -t 3
        """,
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "-s",
        metavar="QUERY",
        help=(
            "搜索文献。要提高下载成功率，搜词加 'pubmed pmc[sb]' 过滤器"
            '（例如: "cancer AND pubmed pmc[sb]"）'
        ),
    )
    group.add_argument(
        "-m",
        metavar="INPUT",
        help=(
            "批量输入：CSV 路径、文献库文件（.bib/.ris）、单值标识符或逗号分隔列表，"
            "自动识别 PMCID/PMID/DOI/arXiv ID 和知网文章链接"
        ),
    )
    group.add_argument(
        "--resume",
        metavar="REPORT_OR_PLAN",
        help=(
            "续跑：传 run_summary.json 仅重试 retryable 失败项；"
            "传 download_plan.json 按计划继续并跳过已有 PDF"
        ),
    )
    group.add_argument(
        "--ablesci-login",
        action="store_true",
        help="科研通账号登录：弹出浏览器完成登录后自动提取并保存会话 Cookie",
    )
    group.add_argument(
        "--ablesci-logout",
        action="store_true",
        help="删除已保存的科研通凭据",
    )
    group.add_argument(
        "--ablesci-assist",
        action="store_true",
        help=(
            "科研通应助：扫描大厅，为可交付挂单上传文献赚取积分"
            "（守门：单次最多 3 单、间隔 20 秒、只传验证过的 PDF、跳过高额/自己的单）"
        ),
    )
    group.add_argument(
        "--ablesci-collect",
        action="store_true",
        help=(
            "科研通收货：检查已发布的求助，下载已完成交付的正文 PDF 或补充附件"
            "（配合 -o 指定输出目录；完结后文件仅保留 24 小时）"
        ),
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="与 --ablesci-collect 连用：跑完首轮后持续轮询直到全部收齐或超时（默认 30 分钟）",
    )
    parser.add_argument(
        "--ablesci-submit",
        action="store_true",
        help="与 -m 连用：把输入中的 DOI 发布为科研通文献求助（每篇消耗 10 积分），而非直接下载",
    )
    parser.add_argument(
        "--request-kind",
        choices=["paper", "supplements"],
        default="paper",
        help="科研通提交类型：正文或补充附件（默认 paper）",
    )
    parser.add_argument(
        "--supplement-note", help="附件求助说明；可补充清单，或用于只有 DOI 的输入"
    )
    parser.add_argument("--official-url", help="附件求助对应的出版社官网链接")
    parser.add_argument(
        "--assist-file-id",
        action="append",
        help="科研通附件收货选择文件候选 ID；可重复指定",
    )

    parser.add_argument(
        "-c",
        metavar="COLUMN",
        help=(
            "CSV 列名（不区分大小写；默认自动检测: ID > PMCID > doi > pmid > 第一列；"
            "示例表头: pmcid,pmid,doi,arxiv_id）"
        ),
    )
    parser.add_argument(
        "-o", metavar="DIR", default=DEFAULT_OUTPUT_DIR, help="输出目录"
    )
    parser.add_argument(
        "-l",
        metavar="N",
        type=int,
        default=DEFAULT_SEARCH_LIMIT,
        help=f"要处理的文献数量（默认: {DEFAULT_SEARCH_LIMIT}）",
    )
    parser.add_argument("-d", action="store_true", help="下载 PDF")
    parser.add_argument(
        "--cnki-format",
        choices=["auto", "pdf", "caj"],
        default="auto",
        help="知网正文格式：auto 优先 PDF、无 PDF 时选 CAJ；支持现有浏览器 profile/CDP 登录态",
    )
    parser.add_argument(
        "--with-supplements",
        action="store_true",
        help="同时下载 PMC、DOI 官网或知网增强出版附件，保存逐文件清单并支持失败续跑",
    )
    parser.add_argument(
        "--supplements-only",
        action="store_true",
        help="只发现并下载补充附件，不下载正文（支持 DOI / PMCID / 知网文章链接）",
    )
    parser.add_argument(
        "-t", metavar="N", type=int, default=3, help="并发线程数（默认: 3）"
    )
    parser.add_argument("-v", action="store_true", help="详细输出")
    parser.add_argument(
        "-S",
        choices=["pubmed", "europe_pmc", "arxiv", "openalex", "both", "all"],
        default=DEFAULT_SOURCE,
        help=f"数据源（默认: {DEFAULT_SOURCE}；openalex 为全学科语义搜索）",
    )
    parser.add_argument(
        "--format",
        choices=["console", "json", "markdown"],
        help=(
            "统计输出格式（默认: console）。json 模式下日志走 stderr，"
            "stdout 仅输出 JSON payload，便于 Agent/脚本消费"
        ),
    )
    parser.add_argument(
        "-e",
        metavar="EMAIL",
        help="NCBI API 邮箱（提高请求限制，同时用作 Unpaywall/OpenAlex 联系邮箱）",
    )
    parser.add_argument("-k", metavar="KEY", help="NCBI API 密钥（可选）")
    parser.add_argument(
        "--delay",
        metavar="SECONDS",
        type=float,
        help="下载延迟时间（秒，默认: 1.0）",
    )
    parser.add_argument(
        "--source-priority",
        metavar="LIST",
        default="pmc,europe_pmc,arxiv,direct",
        help="下载来源优先级，逗号分隔（默认: pmc,europe_pmc,arxiv,direct）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只生成搜索结果、下载计划与运行报告（不实际下载）",
    )
    parser.add_argument(
        "--log-format",
        choices=["text", "json"],
        default="text",
        help="日志输出格式（默认: text，始终写入 stderr）",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="日志级别（默认使用配置文件 LOG_LEVEL）",
    )
    parser.add_argument("--quiet", action="store_true", help="仅输出错误日志")
    return parser


def main() -> None:
    """Run the CLI."""
    parser = build_parser()
    args = parser.parse_args()
    if args.ablesci_submit and not args.m:
        parser.error("--ablesci-submit 需要 -m 输入")
    if args.request_kind == "supplements" and not args.ablesci_submit:
        parser.error("--request-kind supplements 仅用于 --ablesci-submit")
    if args.assist_file_id and not args.ablesci_collect:
        parser.error("--assist-file-id 仅用于 --ablesci-collect")
    if (args.supplement_note or args.official_url) and not (
        args.ablesci_submit and args.request_kind == "supplements"
    ):
        parser.error("--supplement-note / --official-url 需要附件求助模式")

    log_level = "DEBUG" if args.v else args.log_level
    configure_logging(
        level=log_level,
        log_format=args.log_format,
        quiet=args.quiet,
        force=True,
    )
    logger = get_main_logger()

    # 科研通独立模式：不构造 PaperFetcher，成功后提前返回
    if (
        args.ablesci_login
        or args.ablesci_logout
        or args.ablesci_collect
        or args.ablesci_assist
    ):
        try:
            if args.ablesci_login:
                run_ablesci_login_workflow(args, logger=logger)
            elif args.ablesci_logout:
                run_ablesci_logout_workflow(args, logger=logger)
            elif args.ablesci_assist:
                import requests as _requests

                from .config import OA_CONTACT_EMAIL, OA_RESOLVER_ENABLED
                from .oa_resolver import OAResolver

                oa_resolver = (
                    OAResolver(
                        _requests.Session(),
                        email=OA_CONTACT_EMAIL or args.e or NCBI_EMAIL,
                    )
                    if OA_RESOLVER_ENABLED
                    else None
                )
                run_ablesci_assist_workflow(
                    args, logger=logger, oa_resolver=oa_resolver
                )
            else:
                run_ablesci_collect_workflow(
                    args, logger=logger, wait=getattr(args, "wait", False)
                )
        except KeyboardInterrupt:
            logger.info("\n用户中断操作")
            raise SystemExit(1) from None
        except SystemExit:
            raise
        except Exception as exc:
            logger.error(f"\n发生错误: {exc}", exc_info=True)
            raise SystemExit(1) from exc
        return

    email = args.e or NCBI_EMAIL
    api_key = args.k or NCBI_API_KEY
    fetcher = PaperFetcher(
        output_dir=args.o,
        default_source=args.S,
        email=email,
        api_key=api_key,
    )

    logger.info("PDF 下载器启动")
    logger.info(f"   输出目录: {args.o}")

    try:
        if args.m and args.ablesci_submit:
            import requests as _requests

            from .config import OA_CONTACT_EMAIL, OA_RESOLVER_ENABLED
            from .oa_resolver import OAResolver

            submit_oa_resolver = (
                OAResolver(
                    _requests.Session(),
                    email=OA_CONTACT_EMAIL or email or NCBI_EMAIL,
                )
                if OA_RESOLVER_ENABLED and args.request_kind == "paper"
                else None
            )
            run_ablesci_submit_workflow(
                args, logger=logger, oa_resolver=submit_oa_resolver
            )
            return
        elif args.s:
            run_search_workflow(
                args,
                logger=logger,
                fetcher=fetcher,
                download_manager_cls=UnifiedDownloadManager,
                counter_cls=PMCIDCounter,
                stats_formatter=StatsFormatter,
            )
        elif args.m:
            run_unified_input_workflow(
                args,
                logger=logger,
                fetcher=fetcher,
                download_manager_cls=UnifiedDownloadManager,
            )
        elif args.resume:
            run_resume_workflow(
                args,
                logger=logger,
                fetcher=fetcher,
                download_manager_cls=UnifiedDownloadManager,
            )
        else:
            logger.error("请指定 -s、-m 或 --resume 参数")
            raise SystemExit(1)

    except KeyboardInterrupt:
        logger.info("\n用户中断下载")
        raise SystemExit(1) from None
    except SystemExit:
        raise
    except Exception as exc:
        logger.error(f"\n发生错误: {exc}", exc_info=True)
        raise SystemExit(1) from exc

    logger.info("\n下载完成")


if __name__ == "__main__":
    main()
