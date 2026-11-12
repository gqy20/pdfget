"""Download run summary helpers."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from .paper_schema import PaperRecord, build_identifier, normalize_paper_record
from .schemas import DownloadResult, RunSummary, RunSummaryEntry

RUN_SUMMARY_SCHEMA: Literal["run_summary.v2"] = "run_summary.v2"
RETRYABLE_STAGES = {"download_pdf", "save_file", "worker_error"}
NON_RETRYABLE_STAGES = {"resolve_identifier", "validate_response", "cache_hit"}

FAILURE_ADVICE = {
    "network": "网络或远端服务暂时不可用，建议稍后续跑或降低并发后重试。",
    "not_found": "下载源未找到对应 PDF，建议检查标识符或尝试其他来源。",
    "access_denied": "远端拒绝访问或需要权限，建议手动访问来源页面确认开放状态。",
    "needs_verification": "需要在浏览器窗口中完成人机验证，完成后重跑该篇即可（同站验证结果会被复用）。",
    "invalid_pdf": "返回内容不是 PDF，建议检查链接是否指向论文页面而不是文件。",
    "source_exhausted": "已尝试所有可用下载源，建议调整来源优先级或补充 DOI/PMCID/arXiv 信息。",
    "metadata_missing": "缺少可下载标识符，建议补充 PMCID、arXiv ID 或 PDF URL。",
    "storage_error": "文件保存失败，建议检查输出目录权限和磁盘空间后重试。",
    "worker_error": "下载任务执行异常，建议续跑并查看日志定位具体异常。",
    "plan_skip": "该条目在下载计划阶段被跳过，不会参与续跑。",
    "unknown": "失败原因无法明确分类，建议查看 attempts 和日志后决定是否手动处理。",
}


def _result_paper(result: DownloadResult) -> PaperRecord:
    """Build a retryable paper record from a download result."""
    return normalize_paper_record(
        {
            "pmcid": result.get("pmcid") or "",
            "doi": result.get("doi") or "",
            "arxiv_id": result.get("arxiv_id") or "",
            "pdf_url": result.get("pdf_url") or result.get("source_url") or "",
            "title": result.get("title") or "",
            "source": result.get("source") or "download_result",
            **(
                {
                    "cnki_url": result["cnki_url"],
                    "cnki_id": result.get("cnki_id", ""),
                    "cnki_format": result.get("cnki_format", "auto"),
                }
                if result.get("cnki_url")
                else {}
            ),
            **({"with_supplements": True} if result.get("supplements") else {}),
            **(
                {"supplements_only": True}
                if result.get("pdf_requested") is False
                else {}
            ),
        },
        str(result.get("source") or "download_result"),
    )


def _entry_paper(
    papers: list[dict[str, Any]] | None, result: DownloadResult, index: int
) -> dict[str, Any] | PaperRecord:
    if papers is not None and index < len(papers):
        return papers[index]
    return _result_paper(result)


def _build_download_entry(
    *,
    index: int,
    paper: dict[str, Any] | PaperRecord,
    result: DownloadResult,
) -> RunSummaryEntry:
    identifier, identifier_type = build_identifier({**paper, **result})
    success = bool(result.get("success"))
    failure_category, retryable, retry_reason, retry_advice = diagnose_failure(
        result, paper
    )
    supplements = result.get("supplements")
    incomplete_supplements = bool(supplements and not supplements["success"])
    report_paper: dict[str, Any] = dict(paper)
    if result.get("cnki_url"):
        report_paper.update(
            cnki_url=result["cnki_url"],
            cnki_id=result.get("cnki_id", ""),
            cnki_format=result.get("cnki_format", "auto"),
        )
    if supplements:
        report_paper["with_supplements"] = True
        if result.get("pdf_requested") is False:
            report_paper["supplements_only"] = True
    supplement_error = ""
    if incomplete_supplements and supplements:
        supplement_error = (
            supplements["error"]
            or "Supplementary files incomplete; see supplements.entries"
        )
    return {
        "index": index,
        "status": "success" if success and not incomplete_supplements else "failed",
        "stage": (
            "download_supplements"
            if success and incomplete_supplements
            else result.get("stage") or ""
        ),
        "identifier": identifier,
        "identifier_type": identifier_type,
        "paper": report_paper,
        "result": result,
        "path": result.get("path") or "",
        "error": result.get("error") or supplement_error,
        "retryable": retryable,
        "retry_reason": retry_reason,
        "failure_category": failure_category,
        "retry_advice": retry_advice,
    }


def _build_skipped_entry(plan_entry: Mapping[str, Any]) -> RunSummaryEntry:
    paper = plan_entry.get("paper") or {}
    skip_reason = str(plan_entry.get("skip_reason") or "skipped")
    identifier = str(plan_entry.get("identifier") or "")
    identifier_type = str(plan_entry.get("identifier_type") or "")
    if not identifier:
        identifier, identifier_type = build_identifier(paper)

    result: DownloadResult = {
        "success": False,
        "stage": "plan_skip",
        "source": "download_plan",
        "error": skip_reason,
        "attempts": [
            {
                "source": "download_plan",
                "success": False,
                "stage": "plan_skip",
                "error": skip_reason,
            }
        ],
    }
    return {
        "index": int(plan_entry.get("index") or 0),
        "status": "skipped",
        "stage": "plan_skip",
        "identifier": identifier,
        "identifier_type": identifier_type,
        "paper": paper,
        "result": result,
        "path": "",
        "error": skip_reason,
        "retryable": False,
        "retry_reason": skip_reason,
        "failure_category": "plan_skip",
        "retry_advice": FAILURE_ADVICE["plan_skip"],
    }


def _missing_download_result(plan_entry: Mapping[str, Any]) -> DownloadResult:
    paper = plan_entry.get("paper") or {}
    paper_mapping = paper if isinstance(paper, Mapping) else {}
    return {
        "success": False,
        "stage": "missing_download_result",
        "source": "run_summary",
        "error": "Missing download result for ready plan entry",
        "pmcid": str(paper_mapping.get("pmcid") or ""),
        "doi": str(paper_mapping.get("doi") or ""),
        "arxiv_id": str(paper_mapping.get("arxiv_id") or ""),
        "attempts": [
            {
                "source": "run_summary",
                "success": False,
                "stage": "missing_download_result",
                "error": "Missing download result for ready plan entry",
            }
        ],
    }


def classify_retryability(
    result: DownloadResult,
    paper: dict[str, Any] | PaperRecord,
) -> tuple[bool, str]:
    """Return whether a failed result should be retried by default."""
    _, retryable, retry_reason, _ = diagnose_failure(result, paper)
    return retryable, retry_reason


def diagnose_failure(
    result: DownloadResult,
    paper: dict[str, Any] | PaperRecord,
) -> tuple[str, bool, str, str]:
    """Classify a failed result and return category, retry flag, reason, and advice."""
    if result.get("cnki_url") and (
        not result.get("success")
        or (result.get("supplements") and not result["supplements"]["success"])
    ):
        status = result.get("cnki_status") or "download_cnki"
        return (
            status,
            bool(result.get("cnki_retryable", True)),
            status,
            "请检查知网机构登录、人工验证或 Chrome 下载多个文件权限后续跑；已校验文件将跳过，失效链接重新发现。",
        )
    supplements = result.get("supplements")
    if (
        supplements
        and not supplements["success"]
        and (
            result.get("success")
            or supplements["retryable"]
            or result.get("pdf_requested") is False
        )
    ):
        return (
            "supplements",
            supplements["retryable"],
            "supplements",
            "附件未完成；续跑会校验已有文件并补下载失败或缺失附件，外链和未提供文件见清单。",
        )
    if result.get("success"):
        return "", False, "", ""
    if result.get("needs_verification"):
        return (
            "needs_verification",
            True,
            "human_verification",
            FAILURE_ADVICE["needs_verification"],
        )

    normalized = normalize_paper_record(paper, str(paper.get("source") or "resume"))
    if not normalized["is_downloadable"]:
        return (
            "metadata_missing",
            False,
            "not_downloadable",
            FAILURE_ADVICE["metadata_missing"],
        )

    stage = str(result.get("stage") or "")
    error = str(result.get("error") or "").lower()
    if stage in NON_RETRYABLE_STAGES:
        if stage == "resolve_identifier":
            return (
                "metadata_missing",
                False,
                "missing_identifier",
                FAILURE_ADVICE["metadata_missing"],
            )
        if stage == "validate_response":
            return "invalid_pdf", False, "invalid_pdf", FAILURE_ADVICE["invalid_pdf"]
        return "unknown", False, stage, FAILURE_ADVICE["unknown"]
    if "no downloadable identifier" in error or "no identifier" in error:
        return (
            "metadata_missing",
            False,
            "missing_identifier",
            FAILURE_ADVICE["metadata_missing"],
        )
    if "不是 pdf 文件" in error or "not pdf" in error:
        return "invalid_pdf", False, "not_pdf", FAILURE_ADVICE["invalid_pdf"]
    if _matches_any(
        error, ("401", "403", "forbidden", "unauthorized", "access denied", "权限")
    ):
        return (
            "access_denied",
            False,
            "access_denied",
            FAILURE_ADVICE["access_denied"],
        )
    if _matches_any(error, ("404", "not found", "未找到", "不存在")):
        return "not_found", False, "not_found", FAILURE_ADVICE["not_found"]
    if stage == "save_file":
        return "storage_error", True, "save_file", FAILURE_ADVICE["storage_error"]
    if stage == "worker_error":
        return "worker_error", True, "worker_error", FAILURE_ADVICE["worker_error"]
    if _matches_any(
        error, ("timeout", "超时", "connection", "network", "429", "502", "503", "504")
    ):
        return "network", True, "network", FAILURE_ADVICE["network"]
    if "所有" in error and "源都失败" in error:
        return (
            "source_exhausted",
            True,
            "source_exhausted",
            FAILURE_ADVICE["source_exhausted"],
        )
    if stage in RETRYABLE_STAGES:
        return "network", True, stage, FAILURE_ADVICE["network"]
    if "failed" in error or "失败" in error:
        return "network", True, "download_failed", FAILURE_ADVICE["network"]
    return "unknown", False, "unknown_failure", FAILURE_ADVICE["unknown"]


def _matches_any(value: str, needles: tuple[str, ...]) -> bool:
    return any(needle in value for needle in needles)


def _increment(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def build_run_stats(entries: list[RunSummaryEntry]) -> dict[str, Any]:
    """Build aggregate statistics for machine-readable run reports."""
    by_status: dict[str, int] = {}
    by_stage: dict[str, int] = {}
    by_retry_reason: dict[str, int] = {}
    by_failure_category: dict[str, int] = {}
    by_skip_reason: dict[str, int] = {}
    by_source: dict[str, int] = {}
    attempts_by_source: dict[str, dict[str, int]] = {}
    retryable_failures = 0

    for entry in entries:
        _increment(by_status, entry["status"])
        if entry["stage"]:
            _increment(by_stage, entry["stage"])
        if entry["retry_reason"]:
            _increment(by_retry_reason, entry["retry_reason"])
        if entry["failure_category"]:
            _increment(by_failure_category, entry["failure_category"])
        if entry["status"] == "failed" and entry["retryable"]:
            retryable_failures += 1
        if entry["status"] == "skipped" and entry["error"]:
            _increment(by_skip_reason, entry["error"])

        result = entry["result"]
        source = str(result.get("source") or "")
        if source:
            _increment(by_source, source)

        for attempt in result.get("attempts", []):
            attempt_source = str(attempt.get("source") or "unknown")
            bucket = attempts_by_source.setdefault(
                attempt_source, {"total": 0, "success": 0, "failed": 0}
            )
            bucket["total"] += 1
            if attempt.get("success"):
                bucket["success"] += 1
            else:
                bucket["failed"] += 1

    stats: dict[str, Any] = {
        "by_status": by_status,
        "by_stage": by_stage,
        "by_retry_reason": by_retry_reason,
        "by_failure_category": by_failure_category,
        "by_skip_reason": by_skip_reason,
        "by_source": by_source,
        "attempts_by_source": attempts_by_source,
        "retryable_failures": retryable_failures,
    }
    manifests = [
        e["result"]["supplements"] for e in entries if "supplements" in e["result"]
    ]
    if manifests:
        stats["supplements"] = {
            name: sum(m["stats"].get(name, 0) for m in manifests)
            for name in (
                "total",
                "pending",
                "success",
                "failed",
                "unavailable",
                "external",
                "waiting_permission",
                "waiting_download",
                "needs_login",
                "needs_verification",
            )
        }
        stats["supplements"]["discovery_failed"] = sum(
            m["discovery_status"] != "success" for m in manifests
        )
    return stats


def build_run_summary(
    results: list[DownloadResult],
    *,
    papers: list[dict[str, Any]] | None = None,
    plan_entries: Sequence[Mapping[str, Any]] | None = None,
    source: str,
    output_dir: str,
    input_value: str | None = None,
    previous_report: str | None = None,
    download_plan_path: str | None = None,
) -> RunSummary:
    """Build a retryable summary for one download run."""
    entries: list[RunSummaryEntry] = []
    if plan_entries is None:
        for index, result in enumerate(results):
            paper = _entry_paper(papers, result, index)
            entries.append(
                _build_download_entry(index=index, paper=paper, result=result)
            )
    else:
        download_index = 0
        for plan_entry in plan_entries:
            if plan_entry.get("status") == "skipped":
                entries.append(_build_skipped_entry(plan_entry))
                continue

            result_index = download_index
            if result_index >= len(results):
                result = _missing_download_result(plan_entry)
            else:
                result = results[result_index]
                download_index += 1
            paper = plan_entry.get("paper") or _entry_paper(
                papers, result, result_index
            )
            entries.append(
                _build_download_entry(
                    index=int(plan_entry.get("index") or download_index),
                    paper=paper,
                    result=result,
                )
            )

    failed_count = sum(1 for entry in entries if entry["status"] == "failed")
    skipped_count = sum(1 for entry in entries if entry["status"] == "skipped")
    payload: RunSummary = {
        "schema": RUN_SUMMARY_SCHEMA,
        "timestamp": time.time(),
        "source": source,
        "output_dir": output_dir,
        "total": len(entries),
        "success": sum(1 for entry in entries if entry["status"] == "success"),
        "failed": failed_count,
        "skipped": skipped_count,
        "stats": build_run_stats(entries),
        "results": entries,
    }
    if input_value is not None:
        payload["input_value"] = input_value
    if previous_report is not None:
        payload["previous_report"] = previous_report
    if download_plan_path is not None:
        payload["download_plan_path"] = download_plan_path
    return payload


def save_run_summary(output_dir: str, summary: RunSummary) -> Path:
    """Save the latest run summary and a timestamped copy."""
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    latest_path = output_path / "run_summary.json"
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    archived_path = output_path / f"run_summary_{timestamp}.json"

    for path in (latest_path, archived_path):
        with open(path, "w", encoding="utf-8") as file:
            json.dump(summary, file, indent=2, ensure_ascii=False)

    return latest_path


def load_failed_papers(report_path: str | Path) -> list[PaperRecord]:
    """Load retryable paper records from failed report entries."""
    path = Path(report_path)
    with open(path, encoding="utf-8") as file:
        payload = json.load(file)

    if payload.get("schema") != RUN_SUMMARY_SCHEMA:
        raise ValueError(f"不支持的运行报告 schema: {payload.get('schema')}")

    papers: list[PaperRecord] = []
    for entry in payload.get("results", []):
        if entry.get("status") != "failed":
            continue
        paper = entry.get("paper") or _result_paper(entry.get("result") or {})
        retryable = entry.get("retryable")
        if not retryable:
            continue
        normalized = normalize_paper_record(paper, str(paper.get("source") or "resume"))
        if normalized["is_downloadable"]:
            papers.append(normalized)

    return papers
