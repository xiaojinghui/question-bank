"""Phase 3 单测:Ingest 阶段(CanonicalDoc 产出、媒体路径归一化)。"""

import io
import logging
import zipfile

import pytest
import pymupdf

import app.services.importing.ingest as ingest_module
from app.core.config import settings
from app.services.importing.figure_vision import FigureBBox
from app.services.importing.ingest import (
    DocxIngestor,
    ImageIngestor,
    MarkdownArchiveIngestor,
    MarkdownIngestor,
    PdfIngestor,
    extract_archive_and_rewrite,
    locate_figure_regions,
)


async def test_markdown_ingestor_saves_and_returns_doc():
    doc = await MarkdownIngestor().ingest("# hello", task_id="md-unit", filename="q.md")

    assert doc.task_id == "md-unit"
    assert doc.markdown == "# hello"
    assert doc.filename == "q.md"
    saved = settings.UPLOAD_DIR / "md-unit" / "content.md"
    assert saved.read_text(encoding="utf-8") == "# hello"


async def test_image_ingestor_returns_normalized_png_and_public_url():
    doc = await ImageIngestor().ingest(io.BytesIO(_png_bytes()), task_id="img-unit")

    # 单图摄取统一归一化为 PNG(exif_transpose 后再重编码)。
    assert doc.image_data.startswith(b"\x89PNG")
    assert doc.image_url == "/static/media/img-unit/uploaded_image.png"
    uploaded = settings.MEDIA_DIR / "img-unit" / "uploaded_image.png"
    assert uploaded.exists()
    assert uploaded.read_bytes() == doc.image_data


def _jpeg_with_orientation(orientation: int) -> bytes:
    """生成一张带 EXIF Orientation 的竖图(宽 4 高 8,上半红下半蓝)JPEG。"""
    from PIL import Image

    image = Image.new("RGB", (4, 8), (255, 0, 0))
    for y in range(4, 8):
        for x in range(4):
            image.putpixel((x, y), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = orientation  # 0x0112 = Orientation
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()


async def test_image_ingestor_normalizes_exif_transpose():
    """带 EXIF Orientation=6 的竖图经摄取后转正为横向 PNG(顺带修好竖图横显)。"""
    raw = _jpeg_with_orientation(orientation=6)
    doc = await ImageIngestor().ingest(io.BytesIO(raw), task_id="img-exif")

    from PIL import Image

    assert doc.image_data.startswith(b"\x89PNG")
    with Image.open(io.BytesIO(doc.image_data)) as normalized:
        # 4×8 竖图转正后为 8×4 横向。
        assert normalized.size == (8, 4)


async def test_image_ingestor_produces_figures_when_vision_hits(monkeypatch):
    """视觉定位命中后裁出题图,page 恒为 1,落盘 fig-1-{n}.png。"""

    async def fake_detect(image_bytes, *, db=None, w, h, provider=None, config=None):
        assert image_bytes.startswith(b"\x89PNG")
        return [FigureBBox(x0=0.0, y0=0.0, x1=0.5, y1=0.5)]

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)

    doc = await ImageIngestor().ingest(
        io.BytesIO(_png_bytes()), task_id="img-vision", db=object()
    )

    assert len(doc.figures) == 1
    figure = doc.figures[0]
    assert figure.page == 1
    assert figure.url == "/static/media/img-vision/fig-1-1.png"
    assert figure.data.startswith(b"\x89PNG")
    assert (settings.MEDIA_DIR / "img-vision" / "fig-1-1.png").exists()


async def test_image_ingestor_skips_vision_without_db(monkeypatch):
    """无 db(纯摄取)时不做视觉定位,figures 恒为空。"""

    def boom(*args, **kwargs):
        raise AssertionError("vision must not run without db")

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", boom)

    doc = await ImageIngestor().ingest(io.BytesIO(_png_bytes()), task_id="img-nodb")

    assert doc.figures == []
    assert doc.fig_urls == []


async def test_image_ingestor_propagates_429_from_vision(monkeypatch):
    """单图视觉定位 429 向上抛(同步路径最终表现为 500),不被吞。"""

    async def fake_detect(image_bytes, *, db=None, w, h, provider=None, config=None):
        raise ValueError("429 RESOURCE_EXHAUSTED")

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)

    with pytest.raises(ValueError):
        await ImageIngestor().ingest(
            io.BytesIO(_png_bytes()), task_id="img-429", db=object()
        )


async def test_image_ingestor_skips_vision_when_disabled(monkeypatch):
    """VISION_FIGURE_DETECTION=0 时跳过视觉定位(= 现状行为)。"""
    monkeypatch.setenv("VISION_FIGURE_DETECTION", "0")

    doc = await ImageIngestor().ingest(
        io.BytesIO(_png_bytes()), task_id="img-off", db=object()
    )

    assert doc.figures == []
    assert doc.fig_urls == []


async def test_image_ingestor_isolates_vision_config_failure(monkeypatch):
    """定位前置错误(provider 配置解析/DB 异常)只丢题图,不拖垮单图上传(review F1)。"""

    async def boom(db, *, is_vision):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        "app.services.importing.provider_config.resolve_active_provider", boom
    )

    doc = await ImageIngestor().ingest(
        io.BytesIO(_png_bytes()), task_id="img-config-fail", db=object()
    )

    assert doc.figures == []
    assert doc.fig_urls == []
    # 整图 image_data 照常产出并落盘,文本抽取链路不受影响。
    assert doc.image_data.startswith(b"\x89PNG")
    assert (settings.MEDIA_DIR / "img-config-fail" / "uploaded_image.png").exists()


async def test_image_ingestor_isolates_figure_crop_failure(monkeypatch):
    """单张题图裁切/写盘失败只跳过该张,不影响整图摄取。"""

    async def fake_detect(image_bytes, *, db=None, w, h, provider=None, config=None):
        return [FigureBBox(x0=0.0, y0=0.0, x1=0.25, y1=0.25)]

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)
    monkeypatch.setattr(
        ingest_module.figure_vision, "_crop_image_region", lambda image, rel_rect: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    doc = await ImageIngestor().ingest(
        io.BytesIO(_png_bytes()), task_id="img-crop-fail", db=object()
    )

    # 裁切失败只丢题图,整图 image_data 仍正常产出。
    assert doc.figures == []
    assert doc.image_data.startswith(b"\x89PNG")


async def test_pdf_ingestor_renders_pages_and_returns_public_urls(tmp_path):
    pdf_path = tmp_path / "source.pdf"
    with pymupdf.open() as document:
        for page_number in range(1, 4):
            page = document.new_page(width=200, height=100)
            page.insert_text((20, 20), f"Page {page_number}")
        document.save(pdf_path)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-unit")

    assert doc.task_id == "pdf-unit"
    assert doc.filename == "source.pdf"
    assert doc.markdown == ""
    assert doc.image_data is None
    assert len(doc.images) == 3
    assert doc.image_urls == [
        "/static/media/pdf-unit/page-1.png",
        "/static/media/pdf-unit/page-2.png",
        "/static/media/pdf-unit/page-3.png",
    ]
    for page_number in range(1, 4):
        rendered = settings.MEDIA_DIR / "pdf-unit" / f"page-{page_number}.png"
        assert rendered.read_bytes() == doc.images[page_number - 1]
        assert rendered.read_bytes().startswith(b"\x89PNG")


async def test_docx_ingestor_rewrites_media_paths(monkeypatch, tmp_path):
    """pandoc 抽取的媒体路径在摄取边界统一改写成 /static/media/<task>/。"""
    task_id = "docx-unit"
    task_dir = settings.UPLOAD_DIR / task_id

    def fake_convert_file(src, fmt, outputfile=None, extra_args=None):
        # 模拟 pandoc:写出引用 media/ 子目录图片的 markdown,并落一张媒体文件。
        media_folder = task_dir / "media"
        media_folder.mkdir(parents=True, exist_ok=True)
        (media_folder / "img1.png").write_bytes(b"png")
        content = f"![alt]({task_dir}/media/img1.png)"
        with open(outputfile, "w", encoding="utf-8") as f:
            f.write(content)

    monkeypatch.setattr(
        "app.services.importing.ingest.pypandoc.convert_file", fake_convert_file
    )

    src = tmp_path / "in.docx"
    src.write_bytes(b"fake docx")
    doc = await DocxIngestor().ingest(src, task_id=task_id)

    assert doc.filename == "in.docx"
    assert f"/static/media/{task_id}/img1.png" in doc.markdown
    # 媒体已搬到 MEDIA_DIR,临时 media/ 子目录已清理。
    assert (settings.MEDIA_DIR / task_id / "img1.png").exists()
    assert not (task_dir / "media").exists()


def _make_zip(tmp_path, members: dict[str, bytes]):
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return zip_path


def test_extract_archive_rewrites_local_image(tmp_path):
    zip_path = _make_zip(
        tmp_path,
        {
            "note.md": b"# Q\n\n![diagram](assets/img.png)\n",
            "assets/img.png": b"\x89PNG-fake",
        },
    )

    parts = extract_archive_and_rewrite(zip_path, media_id="arc-unit")

    assert len(parts) == 1
    md_name, rewritten = parts[0]
    assert md_name == "note.md"
    assert "/static/media/arc-unit/assets/img.png" in rewritten
    assert (settings.MEDIA_DIR / "arc-unit" / "assets" / "img.png").exists()


def test_extract_archive_leaves_url_and_unresolved_refs(tmp_path):
    zip_path = _make_zip(
        tmp_path,
        {
            "note.md": (
                "![a](https://example.com/x.png)\n"
                "![b](/abs/local.png)\n"
                "![c](missing.png)\n"
                "![d](data:image/png;base64,AAAA)\n"
            ).encode(),
        },
    )

    parts = extract_archive_and_rewrite(zip_path, media_id="arc-keep")
    _, rewritten = parts[0]

    assert "![a](https://example.com/x.png)" in rewritten
    assert "![b](/abs/local.png)" in rewritten
    assert "![c](missing.png)" in rewritten
    assert "![d](data:image/png;base64,AAAA)" in rewritten


def test_extract_archive_rejects_zip_slip(tmp_path):
    # 手工构造带 ../ 逃逸路径的成员。
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../evil.md", b"# pwned")

    with pytest.raises(ValueError):
        extract_archive_and_rewrite(zip_path, media_id="arc-slip")


def test_extract_archive_without_md_raises(tmp_path):
    zip_path = _make_zip(tmp_path, {"only.png": b"png"})

    with pytest.raises(ValueError):
        extract_archive_and_rewrite(zip_path, media_id="arc-nomd")


async def test_markdown_archive_ingestor_concatenates_md(tmp_path):
    zip_path = _make_zip(
        tmp_path,
        {
            "b.md": b"second",
            "a.md": b"first",
        },
    )

    doc = await MarkdownArchiveIngestor().ingest(zip_path, task_id="arc-concat")

    assert doc.task_id == "arc-concat"
    assert doc.filename == "archive.zip"
    # 按包内路径序拼接:a.md 在 b.md 前。
    assert doc.markdown == "first\n\nsecond"


def _png_bytes() -> bytes:
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8))
    pixmap.set_rect(pixmap.irect, (10, 20, 30))
    return pixmap.tobytes("png")


def test_locate_figure_regions_keeps_vector_figure_excludes_table_artifacts():
    """矢量题图被定位;坐标轴细线、表格分隔线、表格浅灰底纹都不入候选。"""
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=400)
        # 矢量题图:直径 120pt 的圆 + 两条穿过它的细坐标轴。
        page.draw_circle((200, 150), 60, color=(0, 0, 0), width=1)
        page.draw_line((130, 150), (270, 150), color=(0, 0, 0), width=0.5)
        page.draw_line((200, 80), (200, 220), color=(0, 0, 0), width=0.5)
        # 表格:两条分隔线 + 一排浅灰单元格底纹。
        page.draw_line((30, 300), (370, 300), color=(0, 0, 0), width=0.7)
        page.draw_line((30, 330), (370, 330), color=(0, 0, 0), width=0.7)
        for left in (30, 145, 260):
            page.draw_rect(
                pymupdf.Rect(left, 300, left + 110, 330),
                color=None,
                fill=(0.949, 0.949, 0.949),
            )

        regions = locate_figure_regions(page)

    assert len(regions) == 1
    region = regions[0]
    # 圆(120×120)向外留白 8pt,且区域完全落在表格上方。
    assert region.x1 - region.x0 == pytest.approx(136.0, abs=0.5)
    assert region.y1 - region.y0 == pytest.approx(136.0, abs=0.5)
    assert region.y1 < 300


def test_locate_figure_regions_uses_bitmap_bbox_and_drops_page_icons():
    """位图通道用 get_image_info 的 bbox;页边小图标(过小)不入候选。"""
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=400)
        page.insert_image(pymupdf.Rect(100, 100, 220, 216), stream=_png_bytes())
        page.insert_image(pymupdf.Rect(20, 20, 46, 47), stream=_png_bytes())

        regions = locate_figure_regions(page)

    assert len(regions) == 1
    region = regions[0]
    assert region.x0 == pytest.approx(92.0, abs=0.5)
    assert region.y0 == pytest.approx(92.0, abs=0.5)
    assert region.x1 == pytest.approx(228.0, abs=0.5)
    assert region.y1 == pytest.approx(224.0, abs=0.5)


async def test_pdf_ingestor_crops_figures_and_exposes_public_urls(tmp_path):
    pdf_path = tmp_path / "figures.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=400)
        page.insert_text((20, 20), "Page 1")
        page.insert_image(pymupdf.Rect(100, 100, 220, 216), stream=_png_bytes())
        document.save(pdf_path)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-fig-crop")

    assert doc.fig_urls == ["/static/media/pdf-fig-crop/fig-1-1.png"]
    assert doc.fig_pages == [1]
    assert len(doc.figures) == 1
    figure = doc.figures[0]
    assert figure.page == 1
    assert figure.data.startswith(b"\x89PNG")
    saved = settings.MEDIA_DIR / "pdf-fig-crop" / "fig-1-1.png"
    assert saved.read_bytes() == figure.data
    # 裁剪分辨率高于整页渲染的等效尺寸(120×116pt → 2x → 240×232)。
    pixmap = pymupdf.Pixmap(figure.data)
    assert pixmap.width > 200
    assert pixmap.height > 200


async def test_pdf_ingestor_without_figures_keeps_empty_figure_fields(tmp_path):
    pdf_path = tmp_path / "plain.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=200)
        page.insert_text((20, 20), "only text")
        document.save(pdf_path)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-no-fig")

    assert doc.figures == []
    assert doc.fig_urls == []
    assert doc.fig_pages == []


def test_locate_figure_regions_drops_decorative_page_banner(caplog):
    """页眉装饰横幅(宽高比 ~5、短边 51pt)不得抢占题图编号,真图仍被保留。"""
    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        # 页眉横幅:253×51pt,与样本页 1/2 的装饰横幅同形。
        page.insert_image(pymupdf.Rect(170, 120, 423, 171), stream=_png_bytes())
        # 真题图:114×106pt。
        page.insert_image(pymupdf.Rect(90, 400, 204, 506), stream=_png_bytes())

        with caplog.at_level(logging.DEBUG, logger="app.services.importing.ingest"):
            regions = locate_figure_regions(page)

    assert len(regions) == 1
    region = regions[0]
    assert region.y0 == pytest.approx(392.0, abs=0.5)
    assert region.y1 == pytest.approx(514.0, abs=0.5)
    # 剔除原因被记录(page / bbox / reason)。
    rejected = [record.getMessage() for record in caplog.records]
    assert any("rejected (decorative_banner)" in message for message in rejected)
    assert any("page 1" in message for message in rejected)


def test_locate_figure_regions_keeps_non_banner_wide_figure(caplog):
    """宽高比 ≥4 但短边足够大(≥60pt)的区域不算装饰横幅,仍作题图候选。"""
    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        page.insert_image(pymupdf.Rect(60, 400, 460, 480), stream=_png_bytes())

        regions = locate_figure_regions(page)

    assert len(regions) == 1
    assert regions[0].x1 - regions[0].x0 == pytest.approx(416.0, abs=0.5)


def test_crop_figure_returns_empty_bytes_for_out_of_page_clip():
    """裁剪区域与页面无交集时返回空字节,交给调用方跳过。"""
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=200)
        assert ingest_module._crop_figure(page, pymupdf.Rect(300, 300, 400, 400)) == b""


async def test_pdf_ingestor_skips_figure_whose_crop_fails(monkeypatch, tmp_path):
    """单张题图裁剪失败只跳过该张,其余题图照常落库,不影响整份 PDF 导入。"""
    pdf_path = tmp_path / "figures.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=400)
        page.insert_image(pymupdf.Rect(100, 100, 220, 216), stream=_png_bytes())
        page.insert_image(pymupdf.Rect(100, 260, 220, 376), stream=_png_bytes())
        document.save(pdf_path)

    real_crop = ingest_module._crop_figure
    calls = {"count": 0}

    def flaky_crop(page, rect, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("boom")
        return real_crop(page, rect, **kwargs)

    monkeypatch.setattr(ingest_module, "_crop_figure", flaky_crop)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-crop-fail")

    assert calls["count"] == 2
    assert len(doc.figures) == 1
    # 编号按 region 序保持稳定(第 1 张失败,第 2 张仍叫 fig-1-2.png)。
    assert doc.figures[0].url == "/static/media/pdf-crop-fail/fig-1-2.png"
    assert (settings.MEDIA_DIR / "pdf-crop-fail" / "fig-1-2.png").exists()


def test_locate_figure_regions_drops_vector_banner_but_keeps_vector_figure():
    """矢量描边横幅(宽高比 ~5、短边 51pt)同样被剔除,与位图通道对称;矢量题图保留。"""
    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        # 仅描边、非填充,因此不会被「浅色底纹」规则剔除,只会被横幅规则剔除。
        page.draw_rect(pymupdf.Rect(170, 120, 423, 171), color=(0, 0, 0), width=1)
        page.draw_circle((200, 400), 60, color=(0, 0, 0), width=1)

        regions = locate_figure_regions(page)

    assert len(regions) == 1
    region = regions[0]
    assert region.y0 == pytest.approx(332.0, abs=0.5)
    assert region.y1 == pytest.approx(468.0, abs=0.5)


async def test_pdf_ingestor_uses_vision_when_heuristic_empty(monkeypatch, tmp_path):
    """照片式「整页一张位图」:确定性判空 → 视觉定位命中 → 产出 figures/fig_urls。"""
    pdf_path = tmp_path / "photo.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_image(page.rect, stream=_png_bytes())
        document.save(pdf_path)

    with pymupdf.open(pdf_path) as document:
        assert locate_figure_regions(document[0]) == []  # 确定性定位确实判空

    async def fake_detect(image_bytes, *, db=None, w, h, provider=None, config=None):
        return [FigureBBox(x0=0.1, y0=0.1, x1=0.5, y1=0.5)]

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-vision", db=object())

    assert doc.fig_urls == ["/static/media/pdf-vision/fig-1-1.png"]
    assert doc.fig_pages == [1]
    assert (settings.MEDIA_DIR / "pdf-vision" / "fig-1-1.png").exists()


async def test_pdf_ingestor_keeps_deterministic_for_native_pdf(monkeypatch, tmp_path):
    """原生嵌入图:确定性定位命中 → 即便传了 db 也不触发视觉调用。"""
    pdf_path = tmp_path / "native.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=400)
        page.insert_image(pymupdf.Rect(100, 100, 220, 216), stream=_png_bytes())
        document.save(pdf_path)

    called = {"count": 0}

    async def fake_detect(*args, **kwargs):
        called["count"] += 1
        raise AssertionError("native PDF must not trigger vision detection")

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-native", db=object())

    assert called["count"] == 0
    assert doc.fig_urls == ["/static/media/pdf-native/fig-1-1.png"]


async def test_pdf_ingestor_propagates_429_from_vision(monkeypatch, tmp_path):
    """429 从视觉定位向上传播,不被页级/整份 PDF 的失败隔离吞掉。"""
    pdf_path = tmp_path / "photo429.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_image(page.rect, stream=_png_bytes())
        document.save(pdf_path)

    async def fake_detect(image_bytes, *, db=None, w, h, provider=None, config=None):
        raise ValueError("429 RESOURCE_EXHAUSTED")

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)

    with pytest.raises(ValueError):
        await PdfIngestor().ingest(pdf_path, task_id="pdf-429", db=object())


async def test_pdf_ingestor_skips_vision_when_disabled(monkeypatch, tmp_path):
    """VISION_FIGURE_DETECTION=0 时完全跳过视觉定位(= 现状行为)。"""
    pdf_path = tmp_path / "photo-off.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_image(page.rect, stream=_png_bytes())
        document.save(pdf_path)

    monkeypatch.setenv("VISION_FIGURE_DETECTION", "0")

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-off", db=object())

    assert doc.figures == []
    assert doc.fig_urls == []


async def test_pdf_ingestor_isolation_keeps_page_images_on_vision_failure(monkeypatch, tmp_path):
    """非 429 的视觉定位失败只丢题图:整页 page-1.png 与页图字节照常产出。"""
    pdf_path = tmp_path / "photo-fail.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_image(page.rect, stream=_png_bytes())
        document.save(pdf_path)

    async def fake_detect(image_bytes, *, db=None, w, h, provider=None, config=None):
        raise RuntimeError("model timeout")

    monkeypatch.setattr(ingest_module.figure_vision, "detect_figures", fake_detect)

    doc = await PdfIngestor().ingest(pdf_path, task_id="pdf-fail-iso", db=object())

    assert doc.figures == []
    assert len(doc.images) == 1
    assert (settings.MEDIA_DIR / "pdf-fail-iso" / "page-1.png").exists()
