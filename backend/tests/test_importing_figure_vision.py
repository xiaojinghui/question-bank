"""figure_vision 纯函数与视觉定位封装单测(无 AI、无 DB)。"""

import pymupdf
import pytest
from PIL import Image

from app.services.importing import figure_vision as fv
from app.services.importing.figure_vision import (
    FigureBBox,
    _crop_image_region,
    detect_figures,
    rel_bbox_to_pixel_box,
    rel_bbox_to_pt_rect,
    sanitize_figure_bboxes,
)


def _box(raw):
    return sanitize_figure_bboxes(raw, w=1.0, h=1.0)


# --- sanitize:clamp / 排序 / 丢弃 / 合并 / 上限 ---------------------------------


def test_sanitize_clamps_and_orders_bbox():
    """越界被 clamp 到 0..1,翻转的 x0>x1/y0>y1 被排序修正后保留。"""
    result = _box([{"bbox": [0.9, -0.05, 0.3, 0.4], "confidence": 0.9}])

    assert len(result) == 1
    tuple_ = result[0].as_tuple()
    assert tuple_[0] == pytest.approx(0.3)
    assert tuple_[1] == pytest.approx(0.0)
    assert tuple_[2] == pytest.approx(0.9)
    assert tuple_[3] == pytest.approx(0.4)


def test_sanitize_drops_out_of_bounds_and_nonpositive():
    """完全越界的框 clamp 后退化、非正(零宽/零高)框均被丢弃;合法框保留。"""
    result = _box(
        [
            [1.2, 1.3, 1.5, 1.6],   # 完全越界 → clamp 后退化
            [0.3, 0.2, 0.3, 0.5],   # 零宽
            [0.3, 0.2, 0.9, 0.2],   # 零高
            [0.1, 0.1, 0.4, 0.4],   # 合法
        ]
    )

    assert len(result) == 1
    assert result[0].as_tuple() == pytest.approx((0.1, 0.1, 0.4, 0.4))


def test_sanitize_drops_tiny_bbox():
    """短边小于整图短边 5% 的框被丢弃(滤小图标/页码/装饰点)。"""
    result = _box([[0.02, 0.2, 0.06, 0.5], [0.1, 0.1, 0.4, 0.4]])

    assert [box.as_tuple() for box in result] == pytest.approx([(0.1, 0.1, 0.4, 0.4)])


def test_sanitize_drops_whole_page_bbox():
    """面积 ≥ 0.9 的近整页框被丢弃(防「整页背景」误检)。"""
    result = _box([[0.0, 0.0, 0.99, 0.99], [0.1, 0.1, 0.4, 0.4]])

    assert [box.as_tuple() for box in result] == pytest.approx([(0.1, 0.1, 0.4, 0.4)])


def test_sanitize_drops_low_confidence():
    """置信度低于阈值(默认 0.5)的框被丢弃。"""
    result = _box(
        [
            {"bbox": [0.1, 0.1, 0.4, 0.4], "confidence": 0.2},
            {"bbox": [0.5, 0.5, 0.8, 0.8], "confidence": 0.9},
        ]
    )

    assert [box.as_tuple() for box in result] == pytest.approx([(0.5, 0.5, 0.8, 0.8)])


def test_sanitize_merges_fragments_not_neighbors():
    """同一题图散落的碎片(相接)合并成一个框;被容差隔开的相邻题图不粘连。"""
    result = _box(
        [
            [0.05, 0.05, 0.15, 0.25],  # 碎片 A
            [0.15, 0.05, 0.25, 0.25],  # 碎片 B(与 A 相接)
            [0.45, 0.05, 0.55, 0.25],  # 相邻题图 C(间隔 > 容差)
        ]
    )

    assert [box.as_tuple() for box in result] == pytest.approx(
        [(0.05, 0.05, 0.25, 0.25), (0.45, 0.05, 0.55, 0.25)]
    )


def test_sanitize_caps_at_max_figures_and_sorts():
    """超过上限时按面积降序保留前 6 张,再按先上后下先左后右排序。"""
    raw = []
    sizes = [0.10 + 0.01 * index for index in range(7)]
    for index, size in enumerate(sizes):
        col, row = index % 3, index // 3
        x = 0.05 + col * 0.3
        y = 0.05 + row * 0.3
        raw.append([x, y, x + size, y + size])

    result = _box(raw)

    assert len(result) == 6
    # 面积最小的第 1 个框(尺寸 0.10)被裁掉。
    assert all(box.x1 - box.x0 != pytest.approx(0.10) for box in result)
    # 输出按 (y0, x0) 递增排序。
    keys = [(round(box.y0, 4), round(box.x0, 4)) for box in result]
    assert keys == sorted(keys)
    assert result[0].as_tuple() == pytest.approx((0.35, 0.05, 0.46, 0.16))
    assert result[-1].as_tuple() == pytest.approx((0.05, 0.65, 0.21, 0.81))


# --- 坐标换算 -----------------------------------------------------------------


def test_rel_bbox_to_pt_rect():
    rect = rel_bbox_to_pt_rect(FigureBBox(x0=0.1, y0=0.2, x1=0.9, y1=0.45), page_w=600, page_h=800)

    assert isinstance(rect, pymupdf.Rect)
    assert (rect.x0, rect.y0, rect.x1, rect.y1) == pytest.approx((60.0, 160.0, 540.0, 360.0))


def test_rel_bbox_to_pixel_box():
    box = rel_bbox_to_pixel_box(FigureBBox(x0=0.1, y0=0.2, x1=0.9, y1=0.45), w=200, h=300)

    assert box == pytest.approx((20.0, 60.0, 180.0, 135.0))


# --- Pillow 裁切 --------------------------------------------------------------


def test_crop_image_region_size_and_png():
    image = Image.new("RGB", (100, 100), (10, 20, 30))

    data = _crop_image_region(image, (0.0, 0.0, 0.5, 0.5))

    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    pixmap = pymupdf.Pixmap(data)
    assert (pixmap.width, pixmap.height) == (50, 50)


def test_crop_image_region_exif_transposed(tmp_path):
    """带 EXIF Orientation=6(顺时针 90°)的 JPEG 先转正再裁切,坐标与转正后矩阵一致。"""
    path = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (100, 200), (200, 50, 50))
    exif = Image.Exif()
    exif[0x0112] = 6
    image.save(path, format="JPEG", exif=exif)

    with Image.open(path) as opened:
        data = _crop_image_region(opened, (0.0, 0.0, 0.5, 0.5))

    pixmap = pymupdf.Pixmap(data)
    # 100x200 转正后为 200x100,取左上四分之一 → 100x50。
    assert (pixmap.width, pixmap.height) == (100, 50)


def test_crop_image_region_empty_when_invalid():
    image = Image.new("RGB", (10, 10))

    assert _crop_image_region(image, (1.2, 1.3, 1.5, 1.6)) == b""
    assert _crop_image_region(image, (0.5, 0.5, 0.5, 0.9)) == b""


# --- 视觉定位封装(开关 / 失败隔离 / 429 熔断) --------------------------------


class _StubProvider:
    def __init__(self, result=None, exc=None, capture=None):
        self._result = result if result is not None else []
        self._exc = exc
        self.called = 0
        self._capture = capture if capture is not None else {}

    async def detect_figures(self, image_bytes, config=None):
        self.called += 1
        self._capture["image_bytes"] = image_bytes
        self._capture["config"] = config
        if self._exc is not None:
            raise self._exc
        return self._result


async def test_detect_figures_disabled_returns_none(monkeypatch):
    monkeypatch.setenv("VISION_FIGURE_DETECTION", "0")
    provider = _StubProvider(result=[{"bbox": [0.1, 0.1, 0.4, 0.4]}])

    result = await detect_figures(b"img", db=None, w=100, h=100, provider=provider, config={})

    assert result is None
    assert provider.called == 0


async def test_detect_figures_swallows_non_429_and_reraises_429(monkeypatch):
    monkeypatch.delenv("VISION_FIGURE_DETECTION", raising=False)

    swallowed = await detect_figures(
        b"img",
        db=None,
        w=100,
        h=100,
        provider=_StubProvider(exc=RuntimeError("model timeout")),
        config={},
    )
    assert swallowed == []

    with pytest.raises(ValueError):
        await detect_figures(
            b"img",
            db=None,
            w=100,
            h=100,
            provider=_StubProvider(exc=ValueError("429 RESOURCE_EXHAUSTED")),
            config={},
        )


async def test_detect_figures_sanitizes_provider_output(monkeypatch):
    monkeypatch.delenv("VISION_FIGURE_DETECTION", raising=False)
    provider = _StubProvider(
        result=[
            {"bbox": [0.1, 0.1, 0.4, 0.4], "confidence": 0.9},
            {"bbox": [0.0, 0.0, 0.99, 0.99], "confidence": 0.9},  # 整页 → 丢弃
        ]
    )

    result = await detect_figures(b"img", db=None, w=100, h=100, provider=provider, config={})

    assert result is not None
    assert [box.as_tuple() for box in result] == pytest.approx([(0.1, 0.1, 0.4, 0.4)])


def test_figure_vision_constants_and_prompt():
    """模块对外常量命名/取值与 prompt 契约稳定(review/下游引用)。"""
    assert fv._MIN_FIG_SIDE_FRACTION == 0.05
    assert fv._MAX_PAGE_FRACTION == 0.9
    assert fv._MERGE_TOL_FRACTION == 0.02
    assert fv._MAX_FIGURES_PER_PAGE == 6
    assert fv._MIN_FIG_CONFIDENCE == 0.5
    assert "figures" in fv.FIGURE_DETECT_PROMPT
