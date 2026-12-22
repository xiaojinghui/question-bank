"""视觉题图定位:归一化 bbox 清洗、坐标换算、Pillow 裁切、视觉定位调用封装。

定位发生在 ingest 阶段(页图已渲染、抽取尚未开始),与 ``locate_figure_regions`` 平行,产出
同构的 ``FigureImage`` 供下游 ``@@FIGn@@`` 关联链路零改动复用。

设计要点(见 plans/figure-bbox-crop/design.md §3):
- 模型输出 ``{"figures": [{"bbox": [x0, y0, x1, y1], "confidence": …}]}``,bbox 为相对整页
  宽高的归一化 0..1 小数,左上原点,与任何分辨率无关(跨 provider 唯一稳定契约)。
- ``sanitize_figure_bboxes`` 一次性做:clamp、排序、越界/非正/过小/整页/低置信丢弃、碎片合并、
  上限 6、先上后下先左后右排序。
- 本模块顶层不 import 任何 app 内模块(定位/换算函数惰性 import),避免与 ``ai_provider`` 形成
  循环依赖(``ai_provider`` 需要复用本模块的 ``FigureBBox``/``FIGURE_DETECT_PROMPT``)。
"""
from __future__ import annotations

import io
import json
import logging
import os
from typing import Any, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# 归一化(0..1)语义的阈值,与 ingest.py 里 pt 语义的常量一一对应:
# 越界/短边下限/整页上限/碎片合并容差/每页上限/置信度下限。
_MIN_FIG_SIDE_FRACTION = 0.05
_MAX_PAGE_FRACTION = 0.9
_MERGE_TOL_FRACTION = 0.02
_MAX_FIGURES_PER_PAGE = 6
_MIN_FIG_CONFIDENCE = 0.5

_VISION_FIGURE_DETECTION_ENV = "VISION_FIGURE_DETECTION"

# 定位专用 prompt:只要求自包含 bbox JSON,不掺任何抽取指令(与 extract 调用完全解耦)。
FIGURE_DETECT_PROMPT = """你是一个题目图片定位助手。请分析这张整页/整图，找出其中所有"题图"(题目配图，例如函数图像、几何图形、物理示意图)。

要求：
1. 只输出 JSON，不要输出任何解释文字或 Markdown 代码块。
2. JSON 结构为 {"figures": [{"bbox": [x0, y0, x1, y1], "confidence": 0.0}]}。
3. bbox 的四个数是相对整图宽高的归一化小数(0 到 1，左上角为原点)：x0,y0 是左上角，x1,y1 是右下角，满足 x0<x1、y0<y1。
4. confidence 是该框确实是一张题图的置信度(0 到 1)。
5. 不要框选整页背景、页眉页脚、装饰横幅、页码、公式符号、纯文字或表格线。
6. 如果没有题图，输出 {"figures": []}。"""


class FigureBBox(BaseModel):
    """一张题图的归一化 bbox(左上原点,0..1)与置信度。"""

    x0: float
    y0: float
    x1: float
    y1: float
    confidence: float = 1.0

    def as_tuple(self) -> Tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1, self.y1)

    @classmethod
    def from_raw(cls, raw: Any) -> Optional["FigureBBox"]:
        """从模型返回的 ``{"bbox": [...], "confidence": …}`` (或裸四元组)构造;无法解析返回 None。"""
        if isinstance(raw, FigureBBox):
            return raw
        if isinstance(raw, dict):
            box = raw.get("bbox")
            confidence = raw.get("confidence", 1.0)
        else:
            box = raw
            confidence = 1.0
        try:
            x0, y0, x1, y1 = (float(value) for value in box)
        except (TypeError, ValueError):
            return None
        try:
            confidence_value = float(confidence)
        except (TypeError, ValueError):
            confidence_value = 1.0
        return cls(x0=x0, y0=y0, x1=x1, y1=y1, confidence=confidence_value)


class FigureBBoxPayload(BaseModel):
    """定位调用的响应 schema 单元(与模型 JSON 的 bbox/confidence 字段对齐)。"""

    bbox: List[float]
    confidence: Optional[float] = None


class FigureDetectResult(BaseModel):
    """定位调用的顶层响应 schema。"""

    figures: List[FigureBBoxPayload] = Field(default_factory=list)


def parse_detect_result(data: Any) -> List[FigureBBox]:
    """把模型返回的 JSON(dict 或裸 list)解析成 ``FigureBBox`` 列表;无法解析的项跳过。"""
    if isinstance(data, dict):
        items = data.get("figures", [])
    elif isinstance(data, list):
        items = data
    else:
        return []
    result: List[FigureBBox] = []
    for item in items or []:
        box = FigureBBox.from_raw(item)
        if box is not None:
            result.append(box)
    return result


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _coerce_boxes(raw: Any) -> List[FigureBBox]:
    """接受 FigureBBox / dict / list,统一成 ``FigureBBox`` 列表。"""
    if isinstance(raw, FigureBBox):
        return [raw]
    if isinstance(raw, dict):
        return parse_detect_result(raw)
    if isinstance(raw, (list, tuple)):
        boxes: List[FigureBBox] = []
        for item in raw:
            box = FigureBBox.from_raw(item)
            if box is not None:
                boxes.append(box)
        return boxes
    return []


def _short_side_ok(box: FigureBBox, *, w: float, h: float) -> bool:
    """短边是否达到整图短边的 ``_MIN_FIG_SIDE_FRACTION``(物理像素口径,用上 w/h)。"""
    reference = min(w, h) or 1.0
    short_px = min((box.x1 - box.x0) * w, (box.y1 - box.y0) * h)
    return short_px / reference >= _MIN_FIG_SIDE_FRACTION


def _inflated_overlaps(a: FigureBBox, b: FigureBBox, tol: float) -> bool:
    return (
        a.x0 - tol <= b.x1 + tol
        and b.x0 - tol <= a.x1 + tol
        and a.y0 - tol <= b.y1 + tol
        and b.y0 - tol <= a.y1 + tol
    )


def _union(a: FigureBBox, b: FigureBBox) -> FigureBBox:
    return FigureBBox(
        x0=min(a.x0, b.x0),
        y0=min(a.y0, b.y0),
        x1=max(a.x1, b.x1),
        y1=max(a.y1, b.y1),
        confidence=max(a.confidence, b.confidence),
    )


def _merge_fragments(boxes: List[FigureBBox]) -> List[FigureBBox]:
    """复用 locate_figure_regions 的「外扩容差后相交即合并」思想,把归一化语义下同一题图散落的
    碎片拼回一个框(不会粘连被容差隔开的相邻题图)。"""
    merged = list(boxes)
    changed = True
    while changed:
        changed = False
        combined: List[FigureBBox] = []
        for box in merged:
            for index, existing in enumerate(combined):
                if _inflated_overlaps(box, existing, _MERGE_TOL_FRACTION):
                    combined[index] = _union(existing, box)
                    changed = True
                    break
            else:
                combined.append(box)
        merged = combined
    return merged


def sanitize_figure_bboxes(
    raw: Any,
    *,
    w: float,
    h: float,
    max_figures: int = _MAX_FIGURES_PER_PAGE,
    min_confidence: float = _MIN_FIG_CONFIDENCE,
) -> List[FigureBBox]:
    """清洗视觉定位输出,产出一页/一张图内按位置排序的题图 bbox 列表。

    依次:clamp + 坐标排序 → 丢弃退化/过小/整页/低置信 → 碎片合并 → 合并后再过滤 →
    按面积降序取前 ``max_figures`` → 按「先上后下、先左后右」排序。
    """
    boxes = _coerce_boxes(raw)
    cleaned: List[FigureBBox] = []
    for box in boxes:
        x0, x1 = sorted((_clamp01(box.x0), _clamp01(box.x1)))
        y0, y1 = sorted((_clamp01(box.y0), _clamp01(box.y1)))
        candidate = FigureBBox(x0=x0, y0=y0, x1=x1, y1=y1, confidence=box.confidence)
        if candidate.x1 - candidate.x0 <= 0 or candidate.y1 - candidate.y0 <= 0:
            continue
        if not _short_side_ok(candidate, w=w, h=h):
            continue
        if (candidate.x1 - candidate.x0) * (candidate.y1 - candidate.y0) >= _MAX_PAGE_FRACTION:
            continue
        if candidate.confidence < min_confidence:
            logger.warning(
                "vision figure bbox dropped (low confidence %.2f): %s",
                candidate.confidence,
                tuple(round(value, 3) for value in candidate.as_tuple()),
            )
            continue
        cleaned.append(candidate)

    merged = _merge_fragments(cleaned)
    # 合并后可能拼出整页框或退化框,再过一遍尺寸/整页过滤(与 locate_figure_regions 合并后过滤一致)。
    final: List[FigureBBox] = []
    for box in merged:
        if box.x1 - box.x0 <= 0 or box.y1 - box.y0 <= 0:
            continue
        if not _short_side_ok(box, w=w, h=h):
            continue
        if (box.x1 - box.x0) * (box.y1 - box.y0) >= _MAX_PAGE_FRACTION:
            continue
        final.append(box)

    final.sort(key=lambda box: (box.x1 - box.x0) * (box.y1 - box.y0), reverse=True)
    final = final[:max_figures]
    final.sort(key=lambda box: (round(box.y0, 4), round(box.x0, 4)))
    return final


def rel_bbox_to_pt_rect(bbox: FigureBBox, *, page_w: float, page_h: float):
    """归一化 bbox → PyMuPDF ``Rect``(pt),用于 PDF 页图裁切。"""
    import pymupdf

    x0, y0, x1, y1 = bbox.as_tuple()
    return pymupdf.Rect(x0 * page_w, y0 * page_h, x1 * page_w, y1 * page_h)


def rel_bbox_to_pixel_box(
    bbox: FigureBBox, *, w: float, h: float
) -> Tuple[float, float, float, float]:
    """归一化 bbox → 像素框 ``(x0, y0, x1, y1)``,用于单图像素裁切。"""
    x0, y0, x1, y1 = bbox.as_tuple()
    return (x0 * w, y0 * h, x1 * w, y1 * h)


def _crop_image_region(image, rel_rect: Sequence[float]) -> bytes:
    """按归一化 rect 裁切 Pillow 图像并返回 PNG 字节;越界/空裁切返回 ``b""``。

    裁切前先对输入图做 ``exif_transpose``,确保定位用的像素矩阵与裁切一致(避免竖图横显)。
    """
    from PIL import ImageOps

    try:
        image = ImageOps.exif_transpose(image)
        width, height = image.size
        x0, y0, x1, y1 = (float(value) for value in rel_rect)
    except (TypeError, ValueError):
        return b""
    if width < 1 or height < 1:
        return b""

    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    left = max(0, min(width, int(round(x0 * width))))
    right = max(0, min(width, int(round(x1 * width))))
    top = max(0, min(height, int(round(y0 * height))))
    bottom = max(0, min(height, int(round(y1 * height))))
    if right - left < 1 or bottom - top < 1:
        return b""

    cropped = image.crop((left, top, right, bottom))
    if cropped.mode not in ("1", "L", "LA", "RGB", "RGBA", "P"):
        cropped = cropped.convert("RGBA" if "A" in cropped.getbands() else "RGB")
    buffer = io.BytesIO()
    cropped.save(buffer, format="PNG")
    return buffer.getvalue()


def vision_figure_detection_enabled() -> bool:
    """运行期开关:``VISION_FIGURE_DETECTION="0"`` 时完全跳过视觉定位(一键回滚)。"""
    return os.getenv(_VISION_FIGURE_DETECTION_ENV, "1") != "0"


async def detect_figures(
    image_bytes: bytes,
    *,
    db: Any = None,
    w: float,
    h: float,
    provider: Any = None,
    config: Optional[dict] = None,
) -> Optional[List[FigureBBox]]:
    """对一整页/一张图发起视觉定位,返回清洗后的 bbox 列表。

    返回语义(供调用方区分):
    - ``None``:开关关闭,未发起调用,调用方应完全跳过视觉定位;
    - ``[]``:已调用但无结果或非 429 失败(该页 figures 置空,文本路径不受影响)。

    ``429`` / ``RESOURCE_EXHAUSTED`` 一律向上抛,交给 worker 现有熔断,绝不静默吞。
    """
    if not vision_figure_detection_enabled():
        return None

    if provider is None:
        from app.services.ai_provider import get_ai_provider
        from app.services.importing.provider_config import resolve_active_provider

        provider_name, resolved_config = await resolve_active_provider(db, is_vision=True)
        if provider_name is None:
            logger.warning("No active vision provider configured for figure detection.")
            return []
        provider = get_ai_provider(provider_name)
        config = resolved_config

    try:
        raw = await provider.detect_figures(image_bytes, config)
    except Exception as exc:
        if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
            raise
        logger.warning("Vision figure detection failed: %s", exc)
        return []

    return sanitize_figure_bboxes(raw, w=w, h=h)
