"""CLI workflow helpers for search, download, resume, reporting, and ABLESCI assists."""

from __future__ import annotations

import contextlib
import json
import re
import time
import webbrowser
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from .ablesci import (
    MANUAL_CREATE_URL,
    AbleSciClient,
    delete_cookie,
    entry_expired,
    entry_is_active,
    load_state,
    log_point,
    point_balance,
    resolve_ablesci_cookie,
    save_cookie,
    save_state,
)
from .ablesci_browser import AbleSciLoginError, browser_login
from .bib_input import parse_bibliography_file
from .config import (
    ABLESCI_ASSIST_MAX_PER_RUN,
    ABLESCI_ASSIST_SCAN_ITEMS,
    ABLESCI_ASSIST_SCAN_PAGES,
    ABLESCI_ASSIST_SPACING,
    ABLESCI_BASE_URL,
    ABLESCI_COLLECT_SPACING,
    ABLESCI_LOGIN_TIMEOUT,
    ABLESCI_MAX_SUBMITS_PER_RUN,
    ABLESCI_SUBMIT_SPACING,
    ABLESCI_WAIT_POLL_INTERVAL,
    ABLESCI_WAIT_TIMEOUT,
    BROWSER_DOWNLOAD_ENABLED,
    DOWNLOAD_BASE_DELAY,
    TIMEOUT,
    ZOT_INDEX_ENABLED,
)
from .download_plan import (
    DownloadPlan,
    build_download_plan,
    load_download_plan,
    ready_papers,
    save_download_plan,
)
from .download_service import DownloadManagerFactory, execute_download_plan
from .input_parser import (
    auto_detect_column,
    build_papers_from_identifiers,
    detect_input_type,
    parse_identifier_string,
    read_identifier_values_from_csv,
)
from .input_planner import build_download_plan_from_unified_input
from .logger import Logger
from .protocols import DownloadContext, SearchProvider
from .run_report import build_run_summary, load_failed_papers, save_run_summary
from .schemas import DownloadPayload, DownloadResult, PmcidStats, SearchPayload
from .storage import LocalPDFStore
from .supplement_requests import (
    export_failed_supplements,
    read_requests,
    request_key,
    write_requests,
)


class CliFetcher(SearchProvider, DownloadContext, Protocol):
    """Fetcher capabilities required by CLI workflows."""


class Counter(Protocol):
    """PMCID counter instance used by search workflows."""

    def count_pmcid(self, query: str, limit: int = 1000) -> PmcidStats: ...


class CounterFactory(Protocol):
    """Factory for PMCID counter instances."""

    def __call__(
        self,
        *,
        email: str | None = None,
        api_key: str | None = None,
        source: str = "pubmed",
    ) -> Counter: ...


class StatsFormatterProtocol(Protocol):
    """Statistics formatter API used by CLI workflows."""

    def format(self, stats: PmcidStats, format_type: str | None = None) -> str: ...

    def save_report(
        self,
        stats: PmcidStats,
        filename: str,
        format_type: str | None = None,
    ) -> None: ...


class CommonWorkflowArgs(Protocol):
    """CLI argument attributes shared by workflow modes."""

    o: str
    t: int
    format: str | None
    delay: float | None
    dry_run: bool
    source_priority: str


class SearchWorkflowArgs(CommonWorkflowArgs, Protocol):
    """CLI argument attributes for search mode."""

    s: str
    S: str
    l: int  # noqa: E741 - argparse attribute from the public -l option.
    d: bool


class UnifiedInputWorkflowArgs(CommonWorkflowArgs, Protocol):
    """CLI argument attributes for unified input mode."""

    m: str
    c: str | None
    l: int  # noqa: E741 - argparse attribute from the public -l option.


class ResumeWorkflowArgs(CommonWorkflowArgs, Protocol):
    """CLI argument attributes for resume mode."""

    resume: str


def log_download_stats(logger: Logger, results: list[DownloadResult]) -> dict[str, int]:
    """Log download statistics and return the summary."""
    success_count = sum(1 for r in results if r.get("success"))
    pdf_count = sum(
        1
        for r in results
        if r.get("path")
        and (r.get("source") != "cnki" or r.get("body_format") == "pdf")
    )

    logger.info("\n下载统计:")
    logger.info(f"   总计: {len(results)}")
    logger.info(f"   成功: {success_count}")
    logger.info(f"   PDF: {pdf_count}")
    logger.info(f"   失败: {len(results) - success_count}")
    manifests = [r["supplements"] for r in results if "supplements" in r]
    if manifests:
        totals = {
            name: sum(m["stats"].get(name, 0) for m in manifests)
            for name in ("total", "success", "failed", "unavailable", "external")
        }
        logger.info(
            f"   补充附件: 总计 {totals['total']}，成功 {totals['success']}，"
            f"失败 {totals['failed']}，未提供 {totals['unavailable']}，外链 {totals['external']}"
        )
        discovery_failures = sum(m["discovery_status"] != "success" for m in manifests)
        if discovery_failures:
            logger.info(f"   附件发现未完成: {discovery_failures} 篇（详情见运行报告）")
        unfinished = sum(
            entry["status"] not in {"success", "failed", "unavailable", "external"}
            for manifest in manifests
            for entry in manifest["entries"]
        )
        if unfinished:
            logger.info(
                f"   附件待处理: {unfinished} 个（含权限/登录等待，详情见运行报告）"
            )

    return {
        "total": len(results),
        "success_count": success_count,
        "pdf_count": pdf_count,
    }


def parse_source_priority(value: str) -> list[str]:
    """Parse and validate a comma-separated download source priority string."""
    allowed = {"pmc", "europe_pmc", "arxiv", "direct", "browser"}
    sources = [source.strip() for source in value.split(",") if source.strip()]
    unknown = [source for source in sources if source not in allowed]
    if unknown:
        raise ValueError(f"不支持的下载来源: {', '.join(unknown)}")
    return sources or ["pmc", "europe_pmc", "arxiv", "direct"]


def save_json(path: Path, payload: dict[str, Any]) -> None:
    """Persist JSON output, creating parent directories when needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, ensure_ascii=False)


def build_search_payload(query: str, papers: list[dict[str, Any]]) -> SearchPayload:
    """Build a schema-first payload for search output."""
    return {
        "schema": "paper_record.v1",
        "query": query,
        "timestamp": time.time(),
        "total": len(papers),
        "results": papers,
    }


def build_download_payload(
    results: list[DownloadResult], *, source: str, input_value: str | None = None
) -> DownloadPayload:
    """Build a schema-first payload for download output."""
    success_count = sum(1 for result in results if result.get("success"))
    payload: DownloadPayload = {
        "schema": "download_result.v1",
        "timestamp": time.time(),
        "source": source,
        "total": len(results),
        "success": success_count,
        "results": results,
    }
    if input_value is not None:
        payload["input_value"] = input_value
    return payload


def is_downloadable(paper: dict[str, Any]) -> bool:
    """Whether the paper has a direct download route."""
    return bool(paper.get("pmcid") or paper.get("arxiv_id") or paper.get("pdf_url"))


def log_download_plan(logger: Logger, plan: DownloadPlan) -> None:
    """Log a compact download plan summary."""
    duplicate_count = sum(
        1 for entry in plan["entries"] if entry.get("skip_reason") == "duplicate"
    )
    no_route_count = sum(
        1
        for entry in plan["entries"]
        if entry.get("skip_reason") == "no_download_route"
    )
    logger.info(
        f"\n下载计划: 总计 {plan['total']}，可下载 {plan['ready']}，跳过 {plan['skipped']}"
    )
    if duplicate_count or no_route_count:
        logger.info(f"   跳过原因: 重复 {duplicate_count}，无下载路径 {no_route_count}")


def emit_download_plan(logger: Logger, plan: DownloadPlan, output_dir: str) -> Path:
    """Persist the download plan for audit and dry-run workflows."""
    plan_file = save_download_plan(output_dir, plan)
    logger.info(f"\n下载计划已保存到: {plan_file}")
    return plan_file


def _enable_supplements(plan: DownloadPlan, args: CommonWorkflowArgs) -> None:
    """Persist file options so plan/report resume retains them."""
    for entry in plan["entries"]:
        if (
            entry["paper"].get("cnki_url")
            and getattr(args, "cnki_format", "auto") != "auto"
        ):
            entry["paper"]["cnki_format"] = str(getattr(args, "cnki_format", "auto"))
    if getattr(args, "with_supplements", False) or getattr(
        args, "supplements_only", False
    ):
        for entry in plan["entries"]:
            entry["paper"]["with_supplements"] = True
            if getattr(args, "supplements_only", False):
                entry["paper"]["supplements_only"] = True


def _supplement_options(args: CommonWorkflowArgs) -> dict[str, bool]:
    return {
        name: True
        for name in ("with_supplements", "supplements_only")
        if getattr(args, name, False)
    }


def get_primary_identifier_display(paper: dict[str, Any]) -> tuple[str, str]:
    """Return the most user-friendly identifier label/value pair."""
    identifier = str(paper.get("identifier") or "")
    identifier_type = str(paper.get("identifier_type") or "")

    if identifier and identifier_type == "pmcid":
        return "PMCID", identifier
    if identifier and identifier_type == "arxiv":
        return "arXiv", identifier
    if identifier and identifier_type == "doi":
        return "DOI", identifier
    if identifier and identifier_type == "pmid":
        return "PMID", identifier
    if identifier and identifier_type == "cnki":
        return "CNKI", identifier

    if paper.get("pmcid"):
        return "PMCID", str(paper["pmcid"])
    if paper.get("arxiv_id"):
        return "arXiv", str(paper["arxiv_id"])
    if paper.get("doi"):
        return "DOI", str(paper["doi"])
    if paper.get("pmid"):
        return "PMID", str(paper["pmid"])

    return "", ""


def display_search_results(logger: Logger, papers: list[dict[str, Any]]) -> None:
    """Render a compact search result list to the logger."""
    logger.info(f"\n搜索结果 ({len(papers)} 篇):")
    for index, paper in enumerate(papers, 1):
        authors = paper.get("authors") or []
        author_text = ", ".join(authors[:3])
        if len(authors) > 3:
            author_text += "..."

        venue = (
            paper.get("journal")
            or paper.get("repository")
            or paper.get("source")
            or "Unknown"
        )
        year = paper.get("year") or "Unknown"

        logger.info(f"\n{index}. {paper.get('title', 'Untitled')}")
        if author_text:
            logger.info(f"   作者: {author_text}")
        logger.info(f"   来源: {venue} ({year})")
        identifier_label, identifier_value = get_primary_identifier_display(paper)
        if identifier_label and identifier_value:
            logger.info(f"   {identifier_label}: {identifier_value}")
        if paper.get("doi") and identifier_label != "DOI":
            logger.info(f"   DOI: {paper['doi']}")
        if paper.get("pmcid") and identifier_label != "PMCID":
            logger.info(f"   PMCID: {paper['pmcid']}")
        if paper.get("arxiv_id") and identifier_label != "arXiv":
            logger.info(f"   arXiv: {paper['arxiv_id']}")
        logger.info(f"   可下载: {'是' if is_downloadable(paper) else '否'}")


def save_search_results(
    output_dir: str, query: str, papers: list[dict[str, Any]]
) -> Path:
    """Save search results to a timestamped JSON file."""
    path = Path(output_dir) / f"search_results_{int(time.time())}.json"
    save_json(path, build_search_payload(query, papers))
    return path


def emit_search_results(
    logger: Logger,
    query: str,
    papers: list[dict[str, Any]],
    output_dir: str,
    output_format: str | None,
    *,
    stream_output: bool = True,
) -> Path:
    """Render search results for humans and save a schema-first payload."""
    if output_format == "json" and stream_output:
        print(
            json.dumps(
                build_search_payload(query, papers), ensure_ascii=False, indent=2
            )
        )
    else:
        display_search_results(logger, papers)

    search_results_file = save_search_results(output_dir, query, papers)
    logger.info(f"\n搜索结果已保存到: {search_results_file}")
    return search_results_file


def emit_download_results(
    logger: Logger,
    results: list[DownloadResult],
    output_dir: str,
    output_format: str | None,
    *,
    source: str,
    input_value: str | None = None,
) -> Path:
    """Render download results for machines and save a schema-first payload."""
    payload = build_download_payload(results, source=source, input_value=input_value)
    if any(result.get("supplements") for result in results):
        queue = export_failed_supplements(results, output_dir)
        logger.info(f"附件缺失清单已保存: {queue}")
    if output_format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    download_results_file = Path(output_dir) / "download_results.json"
    save_json(download_results_file, payload)
    logger.info(f"\n下载结果已保存到: {download_results_file}")
    return download_results_file


def emit_failed_dois(
    logger: Logger,
    results: list[DownloadResult],
    output_dir: str,
    *,
    plan_entries: Sequence[Mapping[str, Any]] | None = None,
) -> Path | None:
    """把失败/未解决的 DOI 导出为 failed_dois.csv，可直接喂给 --ablesci-submit。

    来源有两类：下载失败且有 DOI 的记录，以及计划期因
    ``unresolved_identifier`` 跳过且有 DOI 的条目（它们从未进入下载）。
    """
    dois: list[str] = []
    for result in results:
        if result.get("success") or result.get("pdf_requested") is False:
            continue
        doi = str(result.get("doi") or "").strip()
        if doi and doi not in dois:
            dois.append(doi)
    for entry in plan_entries or []:
        if entry.get("status") != "skipped":
            continue
        if (entry.get("paper") or {}).get("supplements_only"):
            continue
        if entry.get("skip_reason") != "unresolved_identifier":
            continue
        doi = str((entry.get("paper") or {}).get("doi") or "").strip()
        if doi and doi not in dois:
            dois.append(doi)
    if not dois:
        return None

    path = Path(output_dir) / "failed_dois.csv"
    with open(path, "w", encoding="utf-8", newline="") as fp:
        fp.write("doi\n")
        for doi in dois:
            fp.write(f"{doi}\n")
    logger.info(
        f"失败 DOI 已导出: {path}（可直接用于 pdfget --ablesci-submit -m {path.name}）"
    )
    return path


def emit_run_summary(
    logger: Logger,
    results: list[DownloadResult],
    output_dir: str,
    *,
    papers: list[dict[str, Any]] | None = None,
    plan_entries: Sequence[Mapping[str, Any]] | None = None,
    source: str,
    input_value: str | None = None,
    previous_report: str | None = None,
    download_plan_path: str | None = None,
) -> Path:
    """Save a retryable run summary for every download run."""
    summary = build_run_summary(
        results,
        papers=papers,
        plan_entries=plan_entries,
        source=source,
        output_dir=output_dir,
        input_value=input_value,
        previous_report=previous_report,
        download_plan_path=download_plan_path,
    )
    summary_file = save_run_summary(output_dir, summary)
    logger.info(f"\n运行报告已保存到: {summary_file}")
    log_failure_diagnostics(logger, summary["stats"])
    return summary_file


def log_failure_diagnostics(logger: Logger, stats: dict[str, Any]) -> None:
    """Log a compact failed-download diagnostic summary."""
    by_failure_category = stats.get("by_failure_category") or {}
    if not by_failure_category:
        return

    retryable_failures = int(stats.get("retryable_failures") or 0)
    logger.info("\n失败诊断:")
    for category, count in sorted(by_failure_category.items()):
        logger.info(f"   {category}: {count}")
    logger.info(f"   可重试失败: {retryable_failures}")


def load_resume_plan_or_papers(
    resume_path: str,
    *,
    fetcher: CliFetcher,
) -> tuple[DownloadPlan, str]:
    """Load a resume source as a download plan, preserving old run-summary resume."""
    with open(resume_path, encoding="utf-8") as file:
        payload = json.load(file)

    schema = payload.get("schema")
    if schema == "download_plan.v1":
        return load_download_plan(resume_path), "download_plan"
    if schema == "run_summary.v2":
        papers = load_failed_papers(resume_path)
        return (
            build_download_plan(
                papers,
                source="resume",
                resolver=fetcher,
                oa_resolver=getattr(fetcher, "oa_resolver", None),
                browser_fallback=BROWSER_DOWNLOAD_ENABLED,
                local_index=_zot_index_or_none(),
            ),
            "run_summary",
        )
    raise ValueError(f"不支持的续跑文件 schema: {schema}")


def print_pmcid_stats(stats: PmcidStats) -> None:
    """Print PMCID statistics in console mode."""
    print("\nPMCID统计结果:")
    print(f"   查询: {stats['query']}")
    print(f"   总文献数: {stats['total']:,} 篇")
    print(f"   检查了: {stats['checked']:,} 篇 (由 -l 参数指定)")
    print(f"   其中有 PMCID: {stats['with_pmcid']:,} 篇 ({stats['rate']:.1f}%)")
    print(f"   无 PMCID: {stats['without_pmcid']:,} 篇")
    print(f"   耗时: {stats['elapsed_seconds']:.1f} 秒")
    if stats["elapsed_seconds"] > 0:
        speed = stats["checked"] / stats["elapsed_seconds"]
        print(f"   处理速度: {speed:.1f} 篇/秒")
    else:
        print("   处理速度: N/A (使用缓存)")

    if stats["with_pmcid"] > 0:
        print("\n如果下载所有开放获取文献:")
        print(f"   文件数量: {stats['with_pmcid']:,} 个 PDF")
        size_mb = stats["estimated_size_mb"]
        size_gb = size_mb / 1024
        print(f"   估算大小: {size_mb:.1f} MB ({size_gb:.2f} GB)")

    if stats["checked"] < stats["total"]:
        print(f"\n说明: 仅检查了前 {stats['checked']:,} 篇文献的 PMCID 状态")


def run_search_workflow(
    args: SearchWorkflowArgs,
    *,
    logger: Logger,
    fetcher: CliFetcher,
    download_manager_cls: DownloadManagerFactory,
    counter_cls: CounterFactory,
    stats_formatter: StatsFormatterProtocol,
) -> None:
    """Run search mode, optionally followed by download."""
    logger.info(f"\n搜索文献: {args.s} (数据源: {args.S})")

    if args.d or getattr(args, "supplements_only", False):
        fetch_pmcid = args.S == "pubmed"
        papers = fetcher.search_papers(
            args.s, limit=args.l, source=args.S, fetch_pmcid=fetch_pmcid
        )

        if not papers:
            logger.error("未找到匹配的文献")
            raise SystemExit(1)

        emit_search_results(
            logger,
            args.s,
            papers,
            args.o,
            args.format,
            stream_output=args.format != "json",
        )

        plan = build_download_plan(
            papers,
            source="search",
            resolver=fetcher,
            oa_resolver=getattr(fetcher, "oa_resolver", None),
            browser_fallback=BROWSER_DOWNLOAD_ENABLED,
            local_index=_zot_index_or_none(),
            **_supplement_options(args),
        )
        _enable_supplements(plan, args)
        log_download_plan(logger, plan)
        plan_file = emit_download_plan(logger, plan, args.o)
        downloadable_papers = ready_papers(plan)
        if args.dry_run:
            logger.info("\nDry run 完成，未执行下载")
            return
        logger.info(f"\n开始下载 PDF，找到 {len(downloadable_papers)} 篇可下载文献")

        results: list[DownloadResult] = []
        if downloadable_papers:
            download_manager = download_manager_cls(
                fetcher=fetcher,
                max_workers=args.t,
                base_delay=(
                    args.delay if args.delay is not None else DOWNLOAD_BASE_DELAY
                ),
                source_priority=parse_source_priority(args.source_priority),
            )
            results = download_manager.download_batch(
                downloadable_papers, timeout=TIMEOUT
            )
            log_download_stats(logger, results)
        else:
            logger.info("没有可下载文献，已将跳过原因写入运行报告")

        emit_run_summary(
            logger,
            results,
            args.o,
            papers=downloadable_papers,
            plan_entries=plan["entries"],
            source="search",
            input_value=args.s,
            download_plan_path=str(plan_file),
        )
        emit_download_results(
            logger,
            results,
            args.o,
            args.format,
            source="search",
        )
        emit_failed_dois(logger, results, args.o, plan_entries=plan["entries"])
        return

    if args.S in ("arxiv", "openalex"):
        papers = fetcher.search_papers(args.s, limit=args.l, source=args.S)
        if not papers:
            logger.error("未找到匹配的文献")
            raise SystemExit(1)

        emit_search_results(logger, args.s, papers, args.o, args.format)
        return

    counter = counter_cls(email=fetcher.email, api_key=fetcher.api_key, source=args.S)
    stats = counter.count_pmcid(args.s, limit=args.l)

    if args.format and args.format != "console":
        formatted_output = stats_formatter.format(stats, args.format)
        print(formatted_output)
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        filename = f"pmcid_stats_{timestamp}"
        stats_formatter.save_report(stats, filename, args.format)
    else:
        print_pmcid_stats(stats)


def run_unified_input_workflow(
    args: UnifiedInputWorkflowArgs,
    *,
    logger: Logger,
    fetcher: CliFetcher,
    download_manager_cls: DownloadManagerFactory,
) -> None:
    """Run CSV or direct identifier download mode."""
    logger.info(f"\n批量输入下载: {args.m}")
    plan = build_download_plan_from_unified_input(
        args.m,
        column=args.c,
        limit=args.l,
        resolver=fetcher,
        oa_resolver=getattr(fetcher, "oa_resolver", None),
        local_index=_zot_index_or_none(),
        logger=logger,
        **_supplement_options(args),
    )
    _enable_supplements(plan, args)
    log_download_plan(logger, plan)
    plan_file = emit_download_plan(logger, plan, args.o)
    if args.dry_run:
        logger.info("\nDry run 完成，未执行下载")
        return
    downloadable_papers = ready_papers(plan)
    if not downloadable_papers:
        logger.info("\n没有可下载的标识符")
        return
    results = execute_download_plan(
        plan,
        fetcher=fetcher,
        max_workers=args.t,
        base_delay=args.delay if args.delay is not None else DOWNLOAD_BASE_DELAY,
        source_priority=parse_source_priority(args.source_priority),
        download_manager_cls=download_manager_cls,
    )
    log_download_stats(logger, results)
    emit_run_summary(
        logger,
        results,
        args.o,
        papers=downloadable_papers,
        plan_entries=plan["entries"],
        source="unified_input",
        input_value=args.m,
        download_plan_path=str(plan_file),
    )
    emit_download_results(
        logger,
        results,
        args.o,
        args.format,
        source="unified_input",
        input_value=args.m,
    )
    emit_failed_dois(logger, results, args.o, plan_entries=plan["entries"])


def run_resume_workflow(
    args: ResumeWorkflowArgs,
    *,
    logger: Logger,
    fetcher: CliFetcher,
    download_manager_cls: DownloadManagerFactory,
) -> None:
    """Retry failed items from a run summary."""
    logger.info(f"\n重试失败下载: {args.resume}")
    plan, resume_source = load_resume_plan_or_papers(args.resume, fetcher=fetcher)
    if _supplement_options(args):
        plan = build_download_plan(
            [dict(entry["paper"]) for entry in plan["entries"]],
            source="resume",
            resolver=fetcher,
            oa_resolver=getattr(fetcher, "oa_resolver", None),
            browser_fallback=BROWSER_DOWNLOAD_ENABLED,
            **_supplement_options(args),
        )
    _enable_supplements(plan, args)
    log_download_plan(logger, plan)
    plan_file = emit_download_plan(logger, plan, args.o)
    if args.dry_run:
        logger.info("\nDry run 完成，未执行下载")
        return
    downloadable_papers = ready_papers(plan)
    if not downloadable_papers:
        logger.info("续跑文件中没有可下载或可重试的项目")
        return
    logger.info(f"准备续跑 {len(downloadable_papers)} 个项目")
    results = execute_download_plan(
        plan,
        fetcher=fetcher,
        max_workers=args.t,
        base_delay=args.delay if args.delay is not None else DOWNLOAD_BASE_DELAY,
        source_priority=parse_source_priority(args.source_priority),
        download_manager_cls=download_manager_cls,
    )
    log_download_stats(logger, results)
    emit_run_summary(
        logger,
        results,
        args.o,
        papers=downloadable_papers,
        plan_entries=plan["entries"],
        source="resume",
        input_value=resume_source,
        previous_report=args.resume,
        download_plan_path=str(plan_file),
    )
    emit_download_results(
        logger,
        results,
        args.o,
        args.format,
        source="resume",
        input_value=args.resume,
    )
    emit_failed_dois(logger, results, args.o, plan_entries=plan["entries"])


# ---------------------------------------------------------------------------
# 科研通（AbleSci）文献求助兜底通道
# ---------------------------------------------------------------------------


class AbleSciSubmitWorkflowArgs(Protocol):
    """CLI argument attributes for ABLESCI submit mode."""

    m: str
    c: str | None
    o: str
    official_url: str | None
    supplement_note: str | None


class AbleSciCollectWorkflowArgs(Protocol):
    """CLI argument attributes for ABLESCI collect mode."""

    o: str


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _normalize_ablesci_doi(value: str) -> str:
    doi = value.strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix) :].strip()
            break
    return doi


def _ablesci_client_or_none(
    logger: Logger, client_cls: type[AbleSciClient]
) -> AbleSciClient | None:
    """构造已验证会话的客户端；未配置/过期时提示并返回 None。

    会话有效时顺手执行每日签到（幂等，失败静默，不影响主流程）。
    """
    cookie = resolve_ablesci_cookie()
    if not cookie:
        logger.info("未配置科研通凭据，跳过（运行 pdfget --ablesci-login 启用该通道）")
        return None
    client = client_cls(cookie)
    if not client.verify_session():
        logger.error("科研通登录已过期，请重新运行 pdfget --ablesci-login")
        return None
    sign_in = client.sign_in()
    if sign_in.get("success"):
        points = str(sign_in.get("points") or "")
        suffix = f"，获得 {points} 积分" if points else ""
        logger.info(f"今日科研通签到已完成{suffix}")
    elif sign_in.get("already"):
        logger.debug(f"今日已签到: {sign_in.get('message', '')}")
    else:
        logger.debug(f"签到未成功（不影响本次操作）: {sign_in.get('message', '')}")
    return client


def _collect_dois_from_input(input_value: str, column: str | None) -> list[str]:
    """复用统一输入解析，从 CSV/标识符串中提取 DOI（保序去重）。"""
    input_type = detect_input_type(input_value)
    if input_type == "invalid":
        raise ValueError(f"无效的输入: {input_value}")
    if input_type in ("bibtex_file", "ris_file"):
        papers = parse_bibliography_file(input_value)
    elif input_type == "csv_file":
        detected = column
        if detected is None:
            try:
                detected = auto_detect_column(input_value)
            except Exception as exc:
                raise ValueError(f"无法自动检测CSV列名: {input_value} ({exc})") from exc
        identifiers = read_identifier_values_from_csv(input_value, detected)
        papers = build_papers_from_identifiers(identifiers)
    else:
        papers = build_papers_from_identifiers(parse_identifier_string(input_value))
    dois: list[str] = []
    for paper in papers:
        doi = str(paper.get("doi") or "").strip()
        if doi and doi not in dois:
            dois.append(doi)
    return dois


def _resolve_assist_title(client: AbleSciClient, doi: str) -> tuple[str, bool]:
    """智能提取文献标题；返回 (title, doi_mismatch)。"""
    data = client.smart_lookup(doi)
    if not data:
        return "", False
    found_doi = str(data.get("doi") or "").strip()
    if found_doi and _normalize_ablesci_doi(found_doi) != _normalize_ablesci_doi(doi):
        return "", True
    return str(data.get("title") or "").strip(), False


def run_ablesci_login_workflow(
    args: object,
    *,
    logger: Logger,
    client_cls: type[AbleSciClient] = AbleSciClient,
) -> None:
    """弹浏览器登录科研通并保存会话 Cookie；未装 playwright 时降级为粘贴。"""
    _ = args
    logger.info("\n科研通账号登录")

    def _verify(cookie: str) -> bool:
        return client_cls(cookie).verify_session()

    cookie: str | None = None
    try:
        cookie = browser_login(timeout=ABLESCI_LOGIN_TIMEOUT, verify=_verify)
    except AbleSciLoginError as exc:
        logger.error(f"浏览器登录失败: {exc}")
        return

    if cookie is None:
        logger.info("未安装 playwright 可选依赖，降级为手动粘贴模式")
        logger.info('如需自动登录可执行: pip install "pdfget[ablesci]"')
        webbrowser.open(f"{ABLESCI_BASE_URL}/site/login")
        logger.info(
            "登录后：F12 打开开发者工具 → Network → 刷新页面 → 点击任意请求 → "
            "复制请求头中完整的 Cookie 值"
        )
        cookie = input("粘贴 Cookie 后回车（直接回车取消）: ").strip()
        if not cookie:
            logger.info("已取消登录")
            return

    if not client_cls(cookie).verify_session():
        logger.error("Cookie 验证失败（可能不完整或已过期），未保存")
        return
    path = save_cookie(cookie)
    logger.info(f"登录成功，凭据已保存到: {path}")


def run_ablesci_logout_workflow(args: object, *, logger: Logger) -> None:
    """删除本地科研通凭据。"""
    _ = args
    if delete_cookie():
        logger.info("已删除科研通凭据")
    else:
        logger.info("没有已保存的科研通凭据")


def run_ablesci_submit_workflow(
    args: AbleSciSubmitWorkflowArgs,
    *,
    logger: Logger,
    client_cls: type[AbleSciClient] = AbleSciClient,
    oa_resolver: Any = None,
) -> None:
    """把输入中的 DOI 逐条发布为科研通求助（低频串行，单次有上限）。"""
    if getattr(args, "request_kind", "paper") == "supplements":
        from .ablesci_supplements import submit_supplements

        if Path(args.m).suffix.lower() == ".json":
            requests = read_requests(args.m)
        else:
            requests = [
                {"doi": doi, "missing_files": []}
                for doi in _collect_dois_from_input(args.m, args.c)
            ]
        for request in requests:
            if getattr(args, "official_url", None):
                request["official_url"] = args.official_url
            if getattr(args, "supplement_note", None):
                request["note"] = args.supplement_note
        if getattr(args, "dry_run", False):
            preview = json.dumps(
                {"schema": "supplement_requests.v1", "requests": requests},
                ensure_ascii=False,
                indent=2,
            )
            if getattr(args, "format", None) == "json":
                print(preview)
            else:
                logger.info(preview)
            logger.info("附件求助预览完成，未登录、发布或扣分")
            return
        client = _ablesci_client_or_none(logger, client_cls)
        if client is not None:
            submit_supplements(client, requests, args.o, logger, _resolve_assist_title)
        return
    logger.info("\n科研通文献求助提交")
    client = _ablesci_client_or_none(logger, client_cls)
    if client is None:
        return

    dois = _collect_dois_from_input(args.m, args.c)
    if not dois:
        logger.error("输入中未找到可提交的 DOI")
        return

    state = load_state(args.o)
    assists = state["assists"]
    store = LocalPDFStore(args.o)

    def _already_tracked(doi: str) -> bool:
        entry = assists.get(doi)
        return bool(entry) and (
            entry_is_active(entry) or entry.get("status") == "collected"
        )

    def _already_have_pdf(doi: str) -> bool:
        # 已下载到的文献不再发求助，避免浪费积分
        if store.has({"pmcid": "", "doi": doi}):
            return True
        # 本地 Zotero 文库已有同样跳过（含 zot CLI 索引）
        with contextlib.suppress(Exception):
            from .zot_local import get_index

            return get_index().has(doi)
        return False

    tracked = [doi for doi in dois if _already_tracked(doi)]
    have_pdf = [doi for doi in dois if doi not in tracked and _already_have_pdf(doi)]
    todo = [doi for doi in dois if doi not in tracked and doi not in have_pdf]

    # 修复①：OA 快检——能解析到 OA 副本的不发求助（省积分）
    if oa_resolver is not None and todo:
        still_todo: list[str] = []
        for doi in todo:
            hits = oa_resolver.resolve_oa_pdfs([doi])
            if not hits:
                still_todo.append(doi)
                continue
            pdf_url, provider = hits[doi]
            tmp_dir = Path(args.o) / "ablesci_assist_tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = tmp_dir / f"oacheck_{doi.replace('/', '_')}.pdf"
            download = client.download_file(pdf_url, tmp_path)
            if not download.get("success") and BROWSER_DOWNLOAD_ENABLED:
                with contextlib.suppress(Exception):
                    from .browser_fetch import BrowserFetcher

                    browser_result = BrowserFetcher().fetch(doi, tmp_path)
                    if browser_result.get("success"):
                        download = {"success": True, "message": ""}
            if download.get("success"):
                target = store.path_for({"pmcid": "", "doi": doi})
                target.parent.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    target.write_bytes(tmp_path.read_bytes())
                logger.info(
                    f"  OA 快检命中：{doi} 可从 {provider} 获取，"
                    f"已下载到 {target.name}，不发求助（省 10 分）"
                )
            else:
                still_todo.append(doi)
            tmp_path.unlink(missing_ok=True)
        todo = still_todo
    if tracked:
        logger.info(f"跳过 {len(tracked)} 个已在跟踪中的求助")
    if have_pdf:
        logger.info(f"跳过 {len(have_pdf)} 个已有本地 PDF 的文献（无需求助）")
    if not todo:
        logger.info("没有需要新提交的 DOI")
        return

    cap = ABLESCI_MAX_SUBMITS_PER_RUN
    if len(todo) > cap:
        logger.info(f"单次最多提交 {cap} 篇（平台低频合规上限），其余请下次运行")
        todo = todo[:cap]

    submitted = failed = 0
    for index, doi in enumerate(todo, 1):
        logger.info(f"[{index}/{len(todo)}] {doi}")
        title, mismatch = _resolve_assist_title(client, doi)
        if mismatch:
            logger.info("  智能提取返回的 DOI 不匹配，跳过（请人工核对后手动发布）")
            failed += 1
            continue
        if not title:
            logger.info(f"  无法获取文献标题，跳过。可手动发布: {MANUAL_CREATE_URL}")
            failed += 1
            continue

        result = client.create_assist(doi, title)
        success = bool(result.get("success"))
        assists[doi] = {
            "assist_id": result.get("assist_id", ""),
            "detail_url": result.get("detail_url", ""),
            "title": title,
            "point": 10,
            "status": "submitted" if success else "failed",
            "submitted_at": _now_iso(),
            "error": "" if success else str(result.get("message", "")),
        }
        save_state(args.o, state)
        if success:
            submitted += 1
            logger.info(
                f"  求助已发布（消耗 10 积分）: {result.get('detail_url') or '详情页未知'}"
            )
        else:
            failed += 1
            logger.error(f"  发布失败: {result.get('message', '')}")
        if index < len(todo):
            time.sleep(ABLESCI_SUBMIT_SPACING)

    logger.info(
        f"\n科研通提交完成: 成功 {submitted}，失败 {failed}，"
        f"跳过 {len(tracked) + len(have_pdf)}"
    )
    logger.info(
        "注意: 求助完结后文件仅保留 24 小时，请及时运行 pdfget --ablesci-collect 收取"
    )


def _collect_ablesci_file(
    client: AbleSciClient,
    doi: str,
    status: dict[str, Any],
    meta: dict[str, Any],
    store: LocalPDFStore,
    logger: Logger,
) -> bool:
    """先下载并校验文件，确认有效后才采纳（避免为坏文件付悬赏）。"""
    download_url = str(status.get("download_url") or "")
    if not download_url:
        logger.error(f"  未找到下载链接，请人工查看: {status.get('detail_url')}")
        return False

    # 修复⑥：如果页面上有多个应助文件候选，提示
    all_downloads = re.findall(
        r'href="(/assist/download[^"]*)"', str(status.get("_raw_html") or "")
    )
    if len(all_downloads) > 1:
        logger.info(f"  注意：该求助有 {len(all_downloads)} 个应助文件，取第一个")

    path = store.path_for({"pmcid": "", "doi": doi})
    result = client.download_file(download_url, path)
    if not result.get("success"):
        logger.error(f"  下载失败: {result.get('message', '')}")
        path.unlink(missing_ok=True)
        return False

    # 文件已校验为 PDF（download_file 内含魔数检查），此时才采纳
    if status.get("awaiting_confirm") and status.get("assist_file_id"):
        page_doi = str(status.get("doi") or "")
        if page_doi and _normalize_ablesci_doi(page_doi) != _normalize_ablesci_doi(doi):
            logger.error(
                f"  详情页 DOI ({page_doi}) 与目标不一致，已跳过自动采纳，"
                f"请人工确认: {status.get('detail_url')}"
            )
            return False
        accepted = client.accept_file(str(status["assist_file_id"]))
        if not accepted.get("success"):
            logger.warning(
                f"  文件已下载但自动采纳未成功: {accepted.get('message', '')}"
                f"（可到详情页手动采纳）"
            )

    meta["status"] = "collected"
    meta["file_path"] = str(path)
    meta["collected_at"] = _now_iso()
    meta.setdefault("completed_at", _now_iso())
    logger.info(f"  文件已保存: {path}")
    return True


def run_ablesci_collect_workflow(
    args: AbleSciCollectWorkflowArgs,
    *,
    logger: Logger,
    client_cls: type[AbleSciClient] = AbleSciClient,
    wait: bool = False,
) -> None:
    """轮询已提交的求助，下载已完成应助的 PDF 到输出目录。

    ``wait=True`` 时（CLI 的 ``--wait``），跑完首轮后进入轮询循环，
    直到所有单到达终态或超时（默认 30 分钟）。
    """
    logger.info("\n科研通求助收货" + ("（等待模式）" if wait else ""))
    client = _ablesci_client_or_none(logger, client_cls)
    if client is None:
        return

    total_collected = 0
    pass_count = 0
    deadline = time.time() + ABLESCI_WAIT_TIMEOUT

    while True:
        pass_count += 1
        selected_ids = getattr(args, "assist_file_id", None)
        if selected_ids:
            collected, waiting, failed, expired_dois = _collect_pass(
                client, args.o, logger, selected_ids=selected_ids
            )
        else:
            collected, waiting, failed, expired_dois = _collect_pass(
                client, args.o, logger
            )
        total_collected += collected

        if not wait or waiting == 0 or time.time() >= deadline:
            break
        logger.info(
            f"\n  第 {pass_count} 轮完成，{waiting} 单仍在等待，"
            f"{int(deadline - time.time())} 秒后超时，"
            f"{ABLESCI_WAIT_POLL_INTERVAL:.0f} 秒后重试..."
        )
        time.sleep(ABLESCI_WAIT_POLL_INTERVAL)

    # 优化③：过期 DOI 写入重发清单
    state = load_state(args.o)
    _emit_resubmit_list(state, args.o, logger)

    # 优化⑤：对账应助收益
    _reconcile_given_assists(client, state, args.o, logger)

    # 优化⑥：积分账本汇总
    balance = point_balance(state)
    if balance["spent"] or balance["earned"]:
        logger.info(
            f"  积分账本: 支出 {balance['spent']} | 收入 {balance['earned']} | "
            f"净额 {'+' if balance['net'] >= 0 else ''}{balance['net']}"
        )

    logger.info(f"\n科研通收货完成（共 {pass_count} 轮）: 累计成功 {total_collected}")


def _collect_pass(
    client: AbleSciClient,
    output_dir: str,
    logger: Logger,
    *,
    selected_ids: list[str] | None = None,
) -> tuple[int, int, int, list[str]]:
    """单轮收集：返回 (成功数, 等待数, 失败数, 过期DOI列表)。"""
    state = load_state(output_dir)
    assists = state["assists"]

    tracked: dict[str, dict] = {
        doi: meta
        for doi, meta in assists.items()
        if entry_is_active(meta)
        or (meta.get("kind") == "supplements" and meta.get("status") == "needs_review")
    }
    for assist_id in client.list_my_pending_confirmations():
        if any(str(meta.get("assist_id")) == assist_id for meta in assists.values()):
            continue
        tracked[f"assist:{assist_id}"] = {
            "assist_id": assist_id,
            "status": "submitted",
            "point": 0,
            "title": "",
        }
    for assist_id in client.list_my_waiting_requests():
        if any(str(meta.get("assist_id")) == assist_id for meta in assists.values()):
            continue
        tracked[f"assist:{assist_id}"] = {
            "assist_id": assist_id,
            "status": "submitted",
            "point": 0,
            "title": "",
        }
    if not tracked:
        logger.info("  本轮没有待收取的求助")
        return 0, 0, 0, []

    store = LocalPDFStore(output_dir)
    collected = failed = waiting = 0
    expired_dois: list[str] = []
    for index, (tracking_key, meta) in enumerate(tracked.items(), 1):
        doi = str(meta.get("doi") or tracking_key.removeprefix("supplements:"))
        assist_id = str(meta.get("assist_id") or "")
        if not assist_id:
            logger.warning(f"  [{index}/{len(tracked)}] {doi} 缺少求助单号，跳过")
            failed += 1
            continue
        logger.info(f"  [{index}/{len(tracked)}] 检查: {doi}")
        status = client.get_assist_status(assist_id)
        if doi.startswith("assist:") and status.get("doi"):
            doi = str(status["doi"])
            meta["doi"] = doi
        kind = str(meta.get("kind") or status.get("request_kind") or "paper")
        meta["kind"] = kind
        if kind == "supplements":
            tracking_key = request_key(doi, kind)
            existing = assists.get(tracking_key) or {}
            if existing and not existing.get("assist_id"):
                meta = {
                    **existing,
                    "assist_id": assist_id,
                    "doi": doi,
                    "kind": kind,
                    "status": "submitted",
                }
        elif not doi.startswith("assist:"):
            tracking_key = doi
        message = str(status.get("message") or "")
        if "登录已过期" in message:
            logger.error(message)
            return collected, waiting, failed, expired_dois

        if status.get("file_deleted") or entry_expired(meta):
            meta["status"] = "expired"
            expired_dois.append(doi)
            logger.warning("  求助文件已超 24 小时窗口被删除")
            failed += 1
        elif status.get("file_ready"):
            if kind == "supplements":
                from .ablesci_supplements import collect_supplements

                success = collect_supplements(
                    client,
                    doi,
                    status,
                    meta,
                    output_dir,
                    logger,
                    selected_ids=selected_ids or meta.get("selected_file_ids"),
                )
            else:
                success = _collect_ablesci_file(
                    client, doi, status, meta, store, logger
                )
            if success:
                collected += 1
                log_point(state, "collect", 0, doi=doi, note="收货完成")
            else:
                failed += 1
        elif status.get("awaiting_confirm") and status.get("assist_file_id"):
            if kind == "supplements":
                meta["status"] = "awaiting_acceptance"
                meta["error"] = "缺少下载链接，未验证附件前不会自动采纳"
                state["assists"][tracking_key] = meta
                save_state(output_dir, state)
                failed += 1
                continue
            accepted = client.accept_file(str(status["assist_file_id"]))
            if accepted.get("success"):
                logger.info("  已采纳应助文件，重新检查下载链接")
                status = client.get_assist_status(assist_id)
                if status.get("file_ready") and _collect_ablesci_file(
                    client, doi, status, meta, store, logger
                ):
                    collected += 1
                else:
                    failed += 1
            else:
                logger.error(f"  采纳失败: {accepted.get('message', '')}")
                failed += 1
        elif status.get("state") == "completed":
            meta["status"] = "completed"
            meta.setdefault("completed_at", _now_iso())
            waiting += 1
        else:
            waiting += 1

        if not doi.startswith("assist:"):
            meta["assist_id"] = assist_id
            meta["doi"] = doi
            state["assists"][tracking_key] = meta
        save_state(output_dir, state)
        if index < len(tracked):
            time.sleep(ABLESCI_COLLECT_SPACING)

    return collected, waiting, failed, expired_dois


def _emit_resubmit_list(state: dict, output_dir: str, logger: Logger) -> None:
    """优化③：把过期/失败的 DOI 写入 resubmit_dois.csv，可直接回喂 submit。"""
    dois: list[str] = []
    supplements = []
    for doi, meta in (state.get("assists") or {}).items():
        if meta.get("kind") == "supplements" or doi.startswith("supplements:"):
            if meta.get("status") == "expired":
                supplements.append(meta)
            continue
        if meta.get("status") == "expired" and doi not in dois:
            dois.append(doi)
    write_requests(Path(output_dir) / "resubmit_supplements.json", supplements)
    queue = Path(output_dir) / "failed_supplements.json"
    if queue.is_file():
        with contextlib.suppress(OSError, ValueError):
            outstanding = [
                r
                for r in read_requests(queue)
                if (
                    state.get("assists", {}).get(request_key(r["doi"], "supplements"))
                    or {}
                ).get("status")
                != "collected"
            ]
            write_requests(queue, outstanding)
    if not dois:
        return
    path = Path(output_dir) / "resubmit_dois.csv"
    with open(path, "w", encoding="utf-8", newline="") as fp:
        fp.write("doi\n")
        for doi in dois:
            fp.write(f"{doi}\n")
    logger.info(
        f"  过期可重发 DOI 已导出: {path}"
        f"（pdfget --ablesci-submit -m {path.name} -o {output_dir}）"
    )


def _reconcile_given_assists(
    client: AbleSciClient, state: dict, output_dir: str, logger: Logger
) -> None:
    """对照平台「我的应助」列表，更新本地 assists_given 的状态与收益。"""
    given = state.get("assists_given") or {}
    if not given:
        return
    platform = client.list_my_given_assists()
    if not platform:
        return
    credited_count = 0
    credited_points = 0
    pending_count = 0
    for assist_id, info in given.items():
        if info.get("status") != "uploaded":
            continue
        platform_info = platform.get(assist_id)
        if not platform_info:
            continue
        platform_status = platform_info.get("status")
        if platform_status == "credited":
            info["status"] = "credited"
            credited_count += 1
            credited_points += int(info.get("point") or 0)
        elif platform_status == "rejected":
            info["status"] = "rejected"
        elif platform_status == "pending":
            pending_count += 1
    save_state(output_dir, state)
    if credited_count or pending_count:
        logger.info(
            f"  应助对账: 已采纳 {credited_count} 篇（+{credited_points} 分），"
            f"待审核 {pending_count} 篇"
        )


def _try_assist_from_local(
    client: AbleSciClient,
    brief: dict,
    output_dir: str,
    given: dict,
    state: dict,
    oa_resolver: Any,
    logger: Logger,
) -> bool:
    """本地文库已有该 DOI 的 PDF 且确认为 OA 时直接上传。

    只在 OA 确认时上传：机构订阅 PDF 的再分发违反订阅协议。
    """
    doi = str(brief.get("doi") or "")
    try:
        from .zot_local import get_index

        local_path = get_index().path_for(doi)
    except Exception:  # noqa: BLE001 - 索引不可用时走正常解析链
        return False
    if local_path is None:
        return False

    hits = oa_resolver.resolve_oa_pdfs([doi])
    if not hits:
        logger.info("  本地已有该文献，但非 OA（不做再分发），跳过")
        return False

    upload = client.upload_assist_file(str(brief["assist_id"]), local_path)
    if upload.get("success"):
        given[str(brief["assist_id"])] = {
            "doi": doi,
            "title": brief.get("title", ""),
            "point": brief.get("point", 0),
            "provider": "local_zot",
            "status": "uploaded",
            "assisted_at": _now_iso(),
        }
        save_state(output_dir, state)
        logger.info(
            f"  本地文库文件已上传（+{brief['point']} 分待确认）: {brief['detail_url']}"
        )
        return True
    logger.error(f"  本地文件上传失败: {upload.get('message', '')}")
    return False


def _zot_index_or_none() -> object | None:
    """本地文库索引（未启用或不可用时返回 None）。"""
    if not ZOT_INDEX_ENABLED:
        return None
    with contextlib.suppress(Exception):
        from .zot_local import get_index

        return get_index()
    return None


def _assist_entry_blocks_retry(entry: dict[str, Any] | None) -> bool:
    """该挂单是否应跳过：已上传永久跳过；无源失败 3 天内不重试。"""
    if not entry:
        return False
    status = str(entry.get("status") or "")
    if status == "uploaded":
        return True
    if status != "no_source":
        return False
    attempted_at = str(entry.get("assisted_at") or "")
    try:
        attempted = datetime.fromisoformat(attempted_at)
    except ValueError:
        return False
    return datetime.now() - attempted < timedelta(days=3)


def run_ablesci_assist_workflow(
    args: AbleSciCollectWorkflowArgs,
    *,
    logger: Logger,
    client_cls: type[AbleSciClient] = AbleSciClient,
    oa_resolver: Any = None,
) -> None:
    """扫描求助大厅，为可交付的挂单上传应助文件（有守门纪律）。"""
    logger.info("\n科研通应助模式（帮他人找文献）")
    client = _ablesci_client_or_none(logger, client_cls)
    if client is None:
        return
    if oa_resolver is None:
        logger.error("OA 解析器不可用（PDFGET_OA_RESOLVER=0 时无法应助）")
        return

    state = load_state(args.o)
    given = state["assists_given"]
    briefs = client.list_waiting_assists(
        max_items=ABLESCI_ASSIST_SCAN_ITEMS, max_pages=ABLESCI_ASSIST_SCAN_PAGES
    )
    logger.info(f"大厅扫描完成，取到 {len(briefs)} 个挂单")

    candidates: list[dict] = []
    for assist_id in briefs:
        brief = client.get_assist_brief(assist_id)
        message = str(brief.get("message") or "")
        if "登录已过期" in message:
            logger.error(message)
            return
        if (
            not brief.get("doi")
            or brief.get("is_own")
            or not brief.get("waiting")
            or brief.get("already_assisted")
        ):
            continue
        if int(brief.get("point") or 0) >= 1000:
            logger.info(
                f"  跳过高额悬赏单 {assist_id}（{brief['point']} 分，疑似公告/陷阱）"
            )
            continue
        if _assist_entry_blocks_retry(given.get(assist_id)):
            continue
        candidates.append(brief)
        if len(candidates) >= ABLESCI_ASSIST_MAX_PER_RUN:
            break

    logger.info(
        f"守门过滤后候选 {len(candidates)} 单（上限 {ABLESCI_ASSIST_MAX_PER_RUN}）"
    )
    assisted = failed = 0
    tmp_dir = Path(args.o) / "ablesci_assist_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for index, brief in enumerate(candidates[:ABLESCI_ASSIST_MAX_PER_RUN], 1):
        doi = str(brief["doi"])
        logger.info(
            f"[{index}/{min(len(candidates), ABLESCI_ASSIST_MAX_PER_RUN)}] "
            f"尝试应助 {doi}（{brief['point']} 分）"
        )
        # 本地文库优先：文件已在本地且该 DOI 确认为 OA 时才上传
        local_uploaded = _try_assist_from_local(
            client, brief, args.o, given, state, oa_resolver, logger
        )
        if local_uploaded:
            assisted += 1
            if index < len(candidates[:ABLESCI_ASSIST_MAX_PER_RUN]):
                time.sleep(ABLESCI_ASSIST_SPACING)
            continue

        hits = oa_resolver.resolve_oa_pdfs([doi])
        if not hits:
            logger.info("  解析链未命中，跳过（3 天内不再重试该单）")
            given[str(brief["assist_id"])] = {
                "doi": doi,
                "title": brief.get("title", ""),
                "point": brief.get("point", 0),
                "status": "no_source",
                "reason": "resolver_miss",
                "assisted_at": _now_iso(),
            }
            save_state(args.o, state)
            continue
        pdf_url, provider = hits[doi]
        tmp_path = tmp_dir / f"{brief['assist_id']}.pdf"
        download = client.download_file(pdf_url, tmp_path)
        if not download.get("success") and BROWSER_DOWNLOAD_ENABLED:
            # 出版社对普通 HTTP 客户端有风控：OA 文件改走浏览器通道取件
            try:
                from .browser_fetch import BrowserFetcher

                browser_result = BrowserFetcher().fetch(doi, tmp_path)
                if browser_result.get("success"):
                    download = {"success": True, "path": str(tmp_path), "message": ""}
                    provider = f"{provider}+browser"
            except Exception as exc:  # noqa: BLE001 - 浏览器不可用时保持原失败
                logger.debug(f"浏览器兜底取件失败: {exc}")
        if not download.get("success"):
            logger.info(
                f"  文件不可交付（{provider}），放弃该单: {download.get('message', '')}"
            )
            tmp_path.unlink(missing_ok=True)
            given[str(brief["assist_id"])] = {
                "doi": doi,
                "title": brief.get("title", ""),
                "point": brief.get("point", 0),
                "provider": provider,
                "status": "no_source",
                "reason": "download_failed",
                "assisted_at": _now_iso(),
            }
            save_state(args.o, state)
            failed += 1
            continue

        # 竞态预检：解析+下载可能耗时 30-60 秒，期间可能已被他人抢先应助
        recheck = client.get_assist_brief(str(brief["assist_id"]))
        if recheck.get("already_assisted") or not recheck.get("waiting"):
            logger.info("  竞态：该单已被他人应助或已关闭，放弃上传")
            tmp_path.unlink(missing_ok=True)
            given[str(brief["assist_id"])] = {
                "doi": doi,
                "title": brief.get("title", ""),
                "point": brief.get("point", 0),
                "provider": provider,
                "status": "lost_race",
                "assisted_at": _now_iso(),
            }
            save_state(args.o, state)
            failed += 1
            continue

        upload = client.upload_assist_file(str(brief["assist_id"]), tmp_path)
        tmp_path.unlink(missing_ok=True)
        if upload.get("success"):
            assisted += 1
            given[str(brief["assist_id"])] = {
                "doi": doi,
                "title": brief.get("title", ""),
                "point": brief.get("point", 0),
                "provider": provider,
                "status": "uploaded",
                "assisted_at": _now_iso(),
            }
            log_point(
                state,
                "assist",
                int(brief.get("point") or 0),
                doi=doi,
                note="应助上传（待确认）",
            )
            save_state(args.o, state)
            logger.info(
                f"  应助文件已上传（+{brief['point']} 分待确认）: {brief['detail_url']}"
            )
        else:
            failed += 1
            logger.error(f"  上传失败: {upload.get('message', '')}")
        if index < len(candidates[:ABLESCI_ASSIST_MAX_PER_RUN]):
            time.sleep(ABLESCI_ASSIST_SPACING)

    logger.info(
        f"\n科研通应助完成: 成功 {assisted}，失败/未命中 {failed}，"
        f"候选外跳过 {len(candidates) - min(len(candidates), ABLESCI_ASSIST_MAX_PER_RUN)}"
    )
