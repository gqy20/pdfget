"""Explicit supplementary requests and multi-format delivery collection."""

from __future__ import annotations

import contextlib
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .ablesci import AbleSciClient, entry_is_active, load_state, log_point, save_state
from .ablesci_files import AbleSciSupplementDownloader
from .config import ABLESCI_MAX_SUBMITS_PER_RUN, ABLESCI_SUBMIT_SPACING
from .supplement_requests import fulfill_original, match_deliveries, request_key


def submit_supplements(
    client: AbleSciClient,
    requests: list[dict[str, Any]],
    output_dir: str,
    logger: Any,
    title_lookup: Any,
) -> None:
    """Submit explicitly requested supplements; paper/OA availability is irrelevant."""
    state = load_state(output_dir)
    submitted = 0
    seen: set[str] = set()
    for request in requests:
        doi = str(request.get("doi") or "").strip().lower()
        key = request_key(doi, "supplements")
        if not re.fullmatch(r"10\.\d+/\S+", doi) or key in seen:
            continue
        seen.add(key)
        old = state["assists"].get(key) or {}
        if entry_is_active(old) or old.get("status") in {
            "collected",
            "needs_review",
            "submission_unknown",
        }:
            logger.info(f"  跳过已有附件求助: {doi}（{old.get('status')}）")
            continue
        files = request.get("missing_files") or []
        note = str(request.get("note") or "").strip()
        if not files and not note:
            logger.warning(
                f"  {doi}: 附件范围尚未确认，请在清单中填写 missing_files 或提供 --supplement-note"
            )
            continue
        url = str(
            request.get("official_url") or f"https://doi.org/{quote(doi, safe='/')}"
        )
        if urlsplit(url).scheme not in {"https", "http"}:
            logger.error(f"  {doi}: 官网 URL 无效")
            continue
        title = str(request.get("title") or "").strip()
        if not title:
            title, mismatch = title_lookup(client, doi)
            if mismatch or not title:
                logger.error(f"  {doi}: 无法核对论文标题，未发布附件求助")
                continue
        names = [str(file.get("filename") or file.get("label") or "") for file in files]
        notes = "仅求助补充材料，不需要正文。"
        if names:
            notes += "\n需要的附件：" + "；".join(name for name in names if name)
        if note:
            notes += "\n" + note
        if submitted >= ABLESCI_MAX_SUBMITS_PER_RUN:
            logger.info(f"  本轮已达到 {ABLESCI_MAX_SUBMITS_PER_RUN} 条附件求助上限")
            break
        if submitted:
            time.sleep(ABLESCI_SUBMIT_SPACING)
        # Persist intent before the remote write. An interruption after the
        # server receives it must not turn the next run into a duplicate post.
        state["assists"][key] = {
            **request,
            "doi": doi,
            "kind": "supplements",
            "title": title,
            "official_url": url,
            "note": notes,
            "point": 10,
            "assist_id": "",
            "status": "submission_unknown",
            "error": "提交结果尚未确认，请先核对平台",
            "submitted_at": datetime.now().isoformat(timespec="seconds"),
        }
        save_state(output_dir, state)
        result = client.create_assist(
            doi, title, url=url, request_kind="supplements", note=notes
        )
        submitted += 1
        success = bool(result.get("success"))
        status = (
            "submitted"
            if success
            else (
                "submission_unknown" if result.get("submission_uncertain") else "failed"
            )
        )
        meta = {
            **request,
            "doi": doi,
            "kind": "supplements",
            "title": title,
            "note": notes,
            "official_url": url,
            "assist_id": result.get("assist_id", ""),
            "detail_url": result.get("detail_url", ""),
            "point": 10,
            "status": status,
            "submitted_at": datetime.now().isoformat(timespec="seconds"),
            "error": "" if success else str(result.get("message", "")),
        }
        state["assists"][key] = meta
        if success:
            log_point(state, "submit", -10, doi=doi, note="补充附件求助")
        save_state(output_dir, state)
        logger.info(
            f"  附件求助 {doi}: {status}（每条悬赏 10 积分） {meta['detail_url']}"
        )


def collect_supplements(
    client: AbleSciClient,
    doi: str,
    status: dict[str, Any],
    meta: dict[str, Any],
    output_dir: str,
    logger: Any,
    selected_ids: list[str] | None = None,
) -> bool:
    """Select unambiguous deliveries; never accept before validation/completeness."""
    if not re.fullmatch(r"10\.\d+/\S+", doi):
        meta.update(
            status="needs_review", error="未解析到可核对的 DOI，未下载或采纳附件"
        )
        logger.warning(meta["error"])
        return False
    page_doi = str(status.get("doi") or "").lower().strip()
    if page_doi and page_doi != doi.lower().strip():
        meta.update(
            status="needs_review", error="求助详情页 DOI 与目标不一致，未下载或采纳"
        )
        logger.error(meta["error"])
        return False
    files = status.get("files") or []
    if not files and status.get("download_url"):
        file_id = str(status.get("assist_file_id") or "")
        files = [
            {
                "id": file_id or "delivery",
                "assist_file_id": file_id,
                "download_url": status["download_url"],
                "filename": "",
                "accepted": False,
            }
        ]
    meta["candidates"] = files
    if selected_ids:
        chosen = [
            file
            for file in files
            if str(file.get("id")) in selected_ids
            or str(file.get("assist_file_id")) in selected_ids
        ]
    else:
        chosen = [file for file in files if file.get("accepted")]
        if not chosen and len(files) == 1:
            chosen = files
        if (
            not chosen
            and files
            and all(file.get("assist_file_id") for file in files)
            and len({file["assist_file_id"] for file in files}) == 1
        ):
            chosen = files
    if not chosen:
        meta.update(
            status="needs_review",
            error="存在多个应助候选或指定文件不在本单；请核对 candidates 后用 --assist-file-id 选择",
        )
        logger.warning(f"  {doi}: {meta['error']}")
        return False
    manifest = AbleSciSupplementDownloader(
        output_dir, client, str(meta["assist_id"]), chosen
    ).download(doi)
    meta["delivery_manifest_path"] = manifest["manifest_path"]
    meta["files"] = manifest["entries"]
    meta["selected_file_ids"] = [str(file["id"]) for file in chosen]
    meta["status"] = "partial"
    meta["error"] = manifest["error"]
    expected = meta.get("missing_files") or []
    matches = match_deliveries(expected, manifest)
    linked = 0
    if matches and meta.get("manifest_path"):
        with contextlib.suppress(OSError, ValueError):
            linked = fulfill_original(meta, manifest, output_dir)
    meta["fulfilled_files"] = list(matches)
    meta["linked_files"] = linked
    complete = bool(
        manifest["success"] and (not expected or len(matches) == len(expected))
    )
    if not complete:
        meta["error"] = (
            meta["error"] or "部分交付文件失败，或交付文件名/压缩包成员未覆盖所需附件"
        )
        logger.warning(f"  {doi}: {meta['error']}；已完成文件保留，下次收货复用")
        return False
    if (
        meta.get("manifest_path")
        and Path(str(meta["manifest_path"])).is_file()
        and linked < len(expected)
    ):
        meta.update(
            status="needs_review",
            error="附件名称匹配，但未通过原始清单校验或路径核对，请人工核验",
        )
        logger.warning(meta["error"])
        return False
    platform_confirmed = (
        not status.get("awaiting_confirm") and status.get("state") == "completed"
    )
    if not expected and not (
        all(file.get("accepted") for file in chosen) or platform_confirmed
    ):
        meta.update(
            status="needs_review",
            error="文件已保存，但没有可自动核对的附件清单，请核对后在详情页采纳",
        )
        logger.warning(meta["error"])
        return False
    if status.get("awaiting_confirm"):
        accepted_ids: set[str] = set()
        for file in chosen:
            file_id = str(file.get("assist_file_id") or "")
            if file.get("accepted") or file_id in accepted_ids:
                continue
            if not file_id:
                meta.update(
                    status="awaiting_acceptance",
                    error="文件已保存但没有可核验的采纳 ID，请到详情页采纳",
                )
                return False
            accepted = client.accept_file(file_id)
            if not accepted.get("success"):
                meta.update(
                    status="awaiting_acceptance",
                    error=str(accepted.get("message") or "采纳失败"),
                )
                return False
            accepted_ids.add(file_id)
    meta.update(
        status="collected",
        error="",
        collected_at=datetime.now().isoformat(timespec="seconds"),
    )
    logger.info(f"  附件已保存并核对完成: {manifest['manifest_path']}")
    return True
