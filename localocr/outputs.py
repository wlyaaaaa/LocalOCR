from __future__ import annotations

import json
import os
import tempfile
from numbers import Real
from pathlib import Path
from typing import Any


REVIEW_NOTE = "初读有字，增强后未读到文字，请对照原页复核。"


def atomic_write(path: Path, payload: bytes) -> None:
    """Publish a whole artifact or nothing; a job manifest is the final commit point."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_outputs(
    result: dict[str, Any], file_path: Path, out_dir: Path
) -> dict[str, Path]:
    """把单个文件的结果写成 .txt / .md / .json 三份，返回各路径。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_output_stem(file_path)
    txt_path = out_dir / f"{stem}.txt"
    md_path = out_dir / f"{stem}.md"
    json_path = out_dir / f"{stem}.json"
    atomic_write(txt_path, _to_txt(result, file_path).encode("utf-8"))
    atomic_write(md_path, _to_md(result, file_path).encode("utf-8"))
    atomic_write(json_path, _to_json(result, file_path).encode("utf-8"))
    return {"txt": txt_path, "md": md_path, "json": json_path}


def write_isolated_projections(
    result: dict[str, Any],
    file_path: Path,
    out_dir: Path,
    *,
    request_hash: str,
) -> dict[str, Path]:
    """Write hash-isolated projections while retaining legacy stem outputs.

    The legacy ``<stem>.txt|md|json`` files remain convenient display
    projections and are intentionally compatible.  Cacheable artifacts use
    these request-bound paths so same-stem files from different directories
    cannot share a canonical output path.
    """

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = request_output_stem(file_path, request_hash)
    paths = {
        "canonical_txt": out_dir / f"{stem}.txt",
        "canonical_md": out_dir / f"{stem}.md",
        "canonical_json": out_dir / f"{stem}.json",
    }
    atomic_write(paths["canonical_txt"], _to_txt(result, file_path).encode("utf-8"))
    atomic_write(paths["canonical_md"], _to_md(result, file_path).encode("utf-8"))
    atomic_write(paths["canonical_json"], _to_json(result, file_path).encode("utf-8"))
    return paths


def safe_output_stem(path: Path, *, suffix: str = ".json") -> str:
    import re

    stem = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", path.stem)[:120]
    # ext4 limits each filename to 255 bytes. Drop any partial final code point.
    budget = 255 - len(suffix.encode("utf-8"))
    return stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")


def request_output_stem(path: Path, request_hash: str) -> str:
    """Reserve the longest extension so all request-bound files share a stem."""
    suffix = (request_hash or "unknown")[:32]
    stem = safe_output_stem(path, suffix=f".{suffix}.objective.json")
    return f"{stem}.{suffix}"


def build_display_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic, human-readable projection of objective OCR state.

    This is deliberately presentation-only.  It never infers ``no_text_detected``
    from empty blocks and does not alter the objective sidecar contract.
    """

    objective = result.get("objective_result")
    if not isinstance(objective, dict):
        objective = {}

    execution = result.get("execution")
    if not isinstance(execution, dict):
        execution = objective.get("execution")
    if not isinstance(execution, dict):
        execution = {}

    coverage = result.get("coverage")
    if not isinstance(coverage, dict):
        coverage = objective.get("coverage")
    if not isinstance(coverage, dict):
        coverage = {}

    quality = result.get("quality")
    if not isinstance(quality, dict):
        quality = objective.get("quality")
    if not isinstance(quality, dict):
        quality = {}

    outcome = str(
        result.get("objective_outcome")
        or objective.get("objective_outcome")
        or "indeterminate"
    )
    execution_status = str(
        result.get("execution_status") or execution.get("status") or "unknown"
    )
    coverage_status = str(coverage.get("status") or "unknown")
    quality_status = str(quality.get("status") or "unknown")
    review_indices = quality.get("review_page_indices") or []

    text_block_count = 0
    scores: list[float] = []
    for page in result.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for block in page.get("blocks") or []:
            if not isinstance(block, dict) or not str(
                block.get("text") or ""
            ).strip():
                continue
            text_block_count += 1
            score = block.get("score")
            if (
                isinstance(score, Real)
                and not isinstance(score, bool)
                and 0.0 <= float(score) <= 1.0
            ):
                scores.append(float(score))
    mean_score = round(sum(scores) / len(scores), 6) if scores else None

    warnings: list[str] = []
    if execution_status != "completed":
        warnings.append(f"execution_{execution_status}")
    if coverage_status != "complete":
        warnings.append(f"coverage_{coverage_status}")
    if quality_status != "sufficient":
        warnings.append(f"quality_{quality_status}")
    for flag in quality.get("flags") or []:
        warnings.append(str(flag))
    for item in objective.get("uncertainty") or []:
        warnings.append(str(item))
    failure = result.get("failure") or objective.get("failure")
    if isinstance(failure, dict):
        code = failure.get("code") or failure.get("error_code")
        if code:
            warnings.append(f"failure_{code}")
    warnings = list(dict.fromkeys(warnings))

    route = result.get("route")
    if not isinstance(route, dict):
        route = {}
    route_escalated = bool(route.get("escalated"))

    coverage_label = {
        "complete": "完整",
        "partial": "不完整",
        "unknown": "未知",
    }.get(coverage_status, coverage_status)
    quality_label = {
        "sufficient": "充分",
        "low_confidence": "置信度较低",
        "unknown": "未知",
    }.get(quality_status, quality_status)

    if execution_status != "completed":
        message = f"识别未完成（{execution_status}）；不能判断图片是否有文字。"
    elif outcome == "text_detected":
        prefix = "" if review_indices else "识别完成："
        parts = [
            f"{prefix}检测到 {text_block_count} 个文字块",
            f"覆盖{coverage_label}",
            f"质量{quality_label}",
        ]
        if mean_score is not None and not review_indices:
            parts.append(f"平均置信度 {mean_score * 100:.2f}%")
        parts.append("已自动升级到增强模型" if route_escalated else "未触发自动升级")
        message = "；".join(parts) + "。"
    elif outcome == "no_text_detected":
        message = f"识别完成：已验证未检测到文字；覆盖{coverage_label}；质量{quality_label}。"
    else:
        message = "未提取到可确认文字，但当前证据不足以判断图片确实无文字。"
    if review_indices:
        numbers = "、".join(str(index + 1) for index in review_indices)
        message = f"第 {numbers} 页{REVIEW_NOTE}" + message
    if "escalation_skipped_gpu_unavailable" in warnings:
        reason = str(route.get("device_reason") or "")
        cause = ("显卡被占用" if reason.startswith("gpu_busy:") else {
            "gpu_broker_timeout": "显卡调度服务答复超时",
            "gpu_broker_unavailable": "无法连接显卡调度服务",
        }.get(reason, "显卡调度服务未能提供显卡"))
        message += f"需要升级的页因{cause}未升级。"

    return {
        "status": outcome,
        "message": message,
        "execution_status": execution_status,
        "coverage_status": coverage_status,
        "quality_status": quality_status,
        "text_block_count": text_block_count,
        "mean_score": mean_score,
        "route_escalated": route_escalated,
        "warnings": warnings,
    }


def _to_txt(result: dict, file_path: Path) -> str:
    parts = [
        f"文件: {file_path.name}",
        f"引擎: {result.get('engine')}",
        f"模型: {result.get('model')}",
        f"设备: {result.get('device')}",
    ]
    display_summary = result.get("display_summary")
    if isinstance(display_summary, dict) and display_summary.get("message"):
        parts.append(f"摘要: {display_summary['message']}")
    parts.append("")
    review_indices = set((result.get("quality") or {}).get("review_page_indices") or [])
    for index, page in enumerate(result.get("pages", [])):
        idx = page.get("page_index", index)
        parts.append(f"----- 第 {idx + 1} 页 -----")
        if idx in review_indices:
            parts.append(f"【{REVIEW_NOTE}】")
        for b in page.get("blocks", []):
            t = (b.get("text") or "").strip()
            if t:
                if b.get("type") == "table":
                    parts.append(t)
                elif b.get("type") == "formula":
                    parts.append(t)
                else:
                    parts.append(t)
        parts.append("")
    return "\n".join(parts)


def _to_md(result: dict, file_path: Path) -> str:
    parts = [
        f"# {file_path.name}\n",
        f"- 引擎: `{result.get('engine')}`  模型: `{result.get('model')}`  设备: `{result.get('device')}`\n",
    ]
    if result.get("page_angle") is not None:
        parts.append(f"- 方向检测角度: {result['page_angle']}\n")
    display_summary = result.get("display_summary")
    if isinstance(display_summary, dict) and display_summary.get("message"):
        parts.append(f"- 摘要: {display_summary['message']}\n")
    parts.append("\n")
    pages = result.get("pages", [])
    review_indices = set((result.get("quality") or {}).get("review_page_indices") or [])
    for index, page in enumerate(pages):
        idx = page.get("page_index", index)
        parts.append(f"## 第 {idx + 1} 页\n\n")
        if idx in review_indices:
            parts.append(f"> {REVIEW_NOTE}\n\n")
        for b in page.get("blocks", []):
            t = (b.get("text") or "").strip()
            if not t:
                continue
            btype = b.get("type", "text")
            if btype == "table":
                parts.append(f"{t}\n\n")
            elif btype == "formula":
                parts.append(f"$$\n{t}\n$$\n\n")
            elif btype in ("title", "heading"):
                parts.append(f"### {t}\n\n")
            else:
                parts.append(f"{t}\n\n")
    return "".join(parts)


def _to_json(result: dict, file_path: Path) -> str:
    payload = {
        "file": str(file_path),
        "file_name": file_path.name,
        "engine": result.get("engine"),
        "engine_key": result.get("engine_key"),
        "model": result.get("model"),
        "model_id": result.get("model_id"),
        "device": result.get("device"),
        "page_angle": result.get("page_angle"),
        "page_width": result.get("page_width"),
        "page_height": result.get("page_height"),
        "route": result.get("route"),
        "display_summary": result.get("display_summary"),
        # New objective-result fields are additive.  Existing consumers can
        # continue reading engine/pages/route while callers that need to
        # distinguish empty OCR from no-text evidence use these fields.
        "objective_result": result.get("objective_result"),
        "objective_outcome": result.get("objective_outcome"),
        "execution_status": result.get("execution_status"),
        "execution": result.get("execution"),
        "coverage": result.get("coverage"),
        "quality": result.get("quality"),
        "failure": result.get("failure"),
        "text_detection": result.get("text_detection"),
        "objective_result_file": result.get("objective_result_file"),
        "objective_result_sha256": result.get("objective_result_sha256"),
        "output_file_size_bytes": result.get("output_file_size_bytes"),
        "caller_binding": result.get("caller_binding"),
        "pages": result.get("pages", []),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
