"""摄取阶段:把各种源(docx / markdown / image)归一为 CanonicalDoc。

CanonicalDoc 是抽取阶段唯一认识的输入:文本源产出 markdown,图像源产出 image_data +
公开 URL。媒体路径重写(pandoc → /static/media/...)在此一次做完,下游不再感知物理路径。
"""
from __future__ import annotations

import asyncio
import glob
import io
import logging
import re
import shutil
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, List, Optional
from urllib.parse import quote, unquote, urlsplit

import pypandoc

from app.core.config import settings
from app.services.importing import figure_vision

logger = logging.getLogger(__name__)


@dataclass
class FigureImage:
    """一张题图:所属页(1 起)、裁剪后的 PNG 字节、公开访问 URL。"""

    page: int
    data: bytes
    url: str


@dataclass
class CanonicalDoc:
    task_id: str
    markdown: str = ""                       # 文本源内容;图像源为空
    filename: Optional[str] = None           # 传给 AI 抽取的文件名上下文
    image_data: Optional[bytes] = None       # 视觉抽取用
    image_url: Optional[str] = None          # 图像源的公开访问 URL
    images: List[bytes] = field(default_factory=list)       # PDF 等多页视觉源
    image_urls: List[str] = field(default_factory=list)     # 多图源的公开访问 URL
    figures: List[FigureImage] = field(default_factory=list)  # PDF 页内裁剪出的题图(按页序)

    @property
    def fig_urls(self) -> List[str]:
        """题图的公开 URL,按页内出现顺序排列。"""
        return [figure.url for figure in self.figures]

    @property
    def fig_pages(self) -> List[int]:
        """每张题图所属页码(1 起),与 ``fig_urls`` 一一对应。"""
        return [figure.page for figure in self.figures]


def _ensure_task_id(task_id: Optional[str]) -> str:
    return task_id or str(uuid.uuid4())


# --- Markdown 归档(zip)摄取:解压 + 本地图片落地 + 路径重写 ---------------------

# zip 炸弹防护上限:文件数 / 解压后总字节 / 单文件字节。
_ARCHIVE_MAX_FILES = 2000
_ARCHIVE_MAX_TOTAL_BYTES = 200 * 1024 * 1024
_ARCHIVE_MAX_FILE_BYTES = 50 * 1024 * 1024

_IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".tif", ".tiff",
}

# markdown 图片语法 ![alt](URL "可选标题"):分三段捕获,只重写中间的 URL 段。
_MD_IMAGE_RE = re.compile(
    r"(!\[[^\]]*\]\()"      # 1: ![alt](
    r"([^)\s]+)"           # 2: URL(不含空格/右括号)
    r"((?:\s+\"[^\"]*\")?\))"  # 3: 可选标题 + )
)


def _safe_extract_zip(zip_path: Path, dest: Path) -> None:
    """把 zip 解压到 dest,防 zip-slip(拒绝 ../ 或绝对路径逃逸)与 zip 炸弹(数量/体积上限)。"""
    dest_root = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > _ARCHIVE_MAX_FILES:
            raise ValueError(f"压缩包内文件过多(>{_ARCHIVE_MAX_FILES})")
        total = 0
        for info in infos:
            if info.file_size > _ARCHIVE_MAX_FILE_BYTES:
                raise ValueError(f"压缩包内单个文件过大: {info.filename}")
            total += info.file_size
            if total > _ARCHIVE_MAX_TOTAL_BYTES:
                raise ValueError("压缩包解压后总体积过大")
            target = (dest_root / info.filename).resolve()
            if dest_root not in target.parents and target != dest_root:
                raise ValueError(f"压缩包包含非法路径: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def _rewrite_markdown_images(
    markdown: str, *, md_dir: Path, extract_root: Path, media_dir: Path, media_id: str
) -> str:
    """把 markdown 里指向压缩包内本地图片的引用拷到媒体目录并改写成 /static/media 路径。

    仅处理能在包内解析到的本地图片;URL(http/https/data 等)、绝对路径、解析不到或逃逸出
    解压根的引用一律原样保留(坏链但保文字)。媒体按其在包内的相对路径落地,天然去重防撞名。
    """
    extract_root = extract_root.resolve()

    def _sub(match: re.Match[str]) -> str:
        raw_url = match.group(2)
        # 带 scheme(http/https/data/...)或以 / 开头的绝对路径:不动。
        if urlsplit(raw_url).scheme or raw_url.startswith("/"):
            return match.group(0)

        rel = unquote(raw_url.split("#", 1)[0].split("?", 1)[0])
        if not rel:
            return match.group(0)

        src = (md_dir / rel).resolve()
        # 逃逸出解压根、不存在、非图片扩展名:不动。
        if extract_root not in src.parents:
            return match.group(0)
        if not src.is_file() or src.suffix.lower() not in _IMAGE_EXTENSIONS:
            return match.group(0)

        rel_to_root = src.relative_to(extract_root)
        target = media_dir / rel_to_root
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)

        new_url = f"/static/media/{media_id}/{quote(rel_to_root.as_posix())}"
        return f"{match.group(1)}{new_url}{match.group(3)}"

    return _MD_IMAGE_RE.sub(_sub, markdown)


def extract_archive_and_rewrite(zip_path: Path, *, media_id: str) -> list[tuple[str, str]]:
    """解压 markdown 归档,落地被引用的本地图片,返回 [(包内 md 相对路径, 重写后 markdown)]。

    所有 md 共用同一个 media_id(同一 /static/media/{media_id}/ 目录),因此跨 md 引用同一张图
    会落到同一目标、天然去重。无 md 文件时抛 ValueError。**不做 AI 抽取**,同步/批量入口共用。
    """
    extract_root = settings.UPLOAD_DIR / media_id / "archive"
    media_dir = settings.MEDIA_DIR / media_id
    if extract_root.exists():
        shutil.rmtree(extract_root)
    extract_root.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)

    _safe_extract_zip(zip_path, extract_root)

    md_paths = sorted(
        (p for p in extract_root.rglob("*") if p.is_file() and p.suffix.lower() == ".md"),
        key=lambda p: p.relative_to(extract_root).as_posix(),
    )
    if not md_paths:
        raise ValueError("压缩包内未找到 .md 文件")

    results: list[tuple[str, str]] = []
    for md_path in md_paths:
        content = md_path.read_text(encoding="utf-8")
        rewritten = _rewrite_markdown_images(
            content,
            md_dir=md_path.parent,
            extract_root=extract_root,
            media_dir=media_dir,
            media_id=media_id,
        )
        results.append((md_path.relative_to(extract_root).as_posix(), rewritten))
    return results


class MarkdownArchiveIngestor:
    async def ingest(
        self, zip_path: Path, *, task_id: Optional[str] = None
    ) -> CanonicalDoc:
        """同步/单条导入用:解压归档、重写图片路径,把包内所有 md 按路径序拼成一个文档。"""
        media_id = _ensure_task_id(task_id)
        parts = await asyncio.to_thread(
            extract_archive_and_rewrite, zip_path, media_id=media_id
        )
        markdown = "\n\n".join(md for _, md in parts)
        return CanonicalDoc(task_id=media_id, markdown=markdown, filename=zip_path.name)


class MarkdownIngestor:
    async def ingest(
        self, content: str, *, task_id: Optional[str] = None, filename: Optional[str] = None
    ) -> CanonicalDoc:
        task_id = _ensure_task_id(task_id)

        task_dir = settings.UPLOAD_DIR / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        output_path = task_dir / "content.md"
        await asyncio.to_thread(output_path.write_text, content, encoding="utf-8")

        return CanonicalDoc(task_id=task_id, markdown=content, filename=filename)


class DocxIngestor:
    async def ingest(self, file_path: Path, *, task_id: Optional[str] = None) -> CanonicalDoc:
        task_id = _ensure_task_id(task_id)

        task_dir = settings.UPLOAD_DIR / task_id
        media_dir = settings.MEDIA_DIR / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        media_dir.mkdir(parents=True, exist_ok=True)
        output_path = task_dir / "content.md"

        try:
            await asyncio.to_thread(
                pypandoc.convert_file,
                glob.escape(str(file_path.resolve())),
                # 只保留 pipe 表格(禁用 grid/multiline/simple):下游 markdown-it 仅解析 pipe 表格。
                "markdown-grid_tables-multiline_tables-simple_tables",
                outputfile=str(output_path),
                # --wrap=none:避免 pandoc 把表格行硬换行,破坏 pipe 表格结构。
                extra_args=[f"--extract-media={str(task_dir)}", "--mathml", "--wrap=none"],
            )
        except Exception as e:
            raise RuntimeError(f"Pandoc conversion failed: {e}") from e

        if not output_path.exists():
            raise RuntimeError("Conversion output file not found")

        content = await asyncio.to_thread(output_path.read_text, encoding="utf-8")

        def handle_media_and_update_content(content_str: str) -> str:
            generated_media_folder = task_dir / "media"
            if generated_media_folder.exists():
                for item in generated_media_folder.iterdir():
                    if item.is_file():
                        shutil.move(str(item), str(media_dir / item.name))

                shutil.rmtree(str(generated_media_folder))

                pandoc_media_prefix = f"{str(task_dir)}/media/"
                public_media_url = f"/static/media/{task_id}/"
                content_str = content_str.replace(pandoc_media_prefix, public_media_url)

                output_path.write_text(content_str, encoding="utf-8")
            return content_str

        content = await asyncio.to_thread(handle_media_and_update_content, content)

        return CanonicalDoc(task_id=task_id, markdown=content, filename=file_path.name)


class ImageIngestor:
    async def ingest(
        self, image_file: BinaryIO, *, task_id: Optional[str] = None, db=None
    ) -> CanonicalDoc:
        """单图摄取:EXIF 转正 + 归一化为 PNG 后作为唯一 ``image_data`` 落盘。

        ``db`` 供视觉题图定位(与 PDF 路径同一视觉模型);``db=None`` 时完全跳过定位,
        仅做「EXIF 转正 + PNG 归一化 + 落盘」(纯摄取语义不变)。429 从定位向上抛。
        """
        task_id = _ensure_task_id(task_id)

        media_dir = settings.MEDIA_DIR / task_id
        media_dir.mkdir(parents=True, exist_ok=True)

        image_filename = "uploaded_image.png"
        image_path = media_dir / image_filename

        raw_data = await asyncio.to_thread(image_file.read)
        image_data, width, height = await asyncio.to_thread(
            self._normalize_image, raw_data
        )
        await asyncio.to_thread(image_path.write_bytes, image_data)

        figures = await self._vision_figures(
            image_data, width=width, height=height, media_dir=media_dir, task_id=task_id, db=db
        )

        return CanonicalDoc(
            task_id=task_id,
            image_data=image_data,
            image_url=f"/static/media/{task_id}/{image_filename}",
            figures=figures,
        )

    @staticmethod
    def _normalize_image(raw: bytes) -> tuple[bytes, int, int]:
        """Pillow 打开 → ``exif_transpose`` 转正 → 重编码 PNG,返回 (PNG 字节, 宽, 高)。

        转正后归一化为 PNG 可移除 EXIF Orientation(顺带修好竖图横显),并保证定位与抽取
        用的是同一个像素矩阵。无法解析的原始字节在此抛异常(与现有单图导入失败语义一致)。
        """
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            return buffer.getvalue(), image.width, image.height

    async def _vision_figures(
        self,
        image_data: bytes,
        *,
        width: int,
        height: int,
        media_dir: Path,
        task_id: str,
        db,
    ) -> List[FigureImage]:
        """单图视觉题图定位:开关关闭/无 db/定位失败→空;429 向上抛;逐张裁切隔离。"""
        if db is None:
            return []
        # 与 PdfIngestor._vision_regions 对齐:整体兜底,定位前置错误
        # (provider 配置解析/DB 异常等)不拖垮单图上传;429 仍向上抛。
        try:
            boxes = await figure_vision.detect_figures(
                image_data, db=db, w=width, h=height
            )
        except Exception as exc:
            if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                raise
            logger.warning("Image vision figure detection failed: %s", exc)
            return []
        if not boxes:
            return []

        def crop_and_store() -> List[FigureImage]:
            from PIL import Image

            figures: List[FigureImage] = []
            with Image.open(io.BytesIO(image_data)) as image:
                for index, box in enumerate(boxes, start=1):
                    try:
                        figure_data = figure_vision._crop_image_region(
                            image, box.as_tuple()
                        )
                    except Exception as exc:
                        logger.warning(
                            "Image figure %d crop failed: %s", index, exc
                        )
                        continue
                    if not figure_data:
                        logger.warning(
                            "Image figure %d crop produced no data; skipped", index
                        )
                        continue

                    figure_name = f"fig-1-{index}.png"
                    try:
                        (media_dir / figure_name).write_bytes(figure_data)
                    except Exception as exc:
                        logger.warning(
                            "Image figure %d write failed (%s): %s",
                            index,
                            figure_name,
                            exc,
                        )
                        continue
                    figures.append(
                        FigureImage(
                            page=1,
                            data=figure_data,
                            url=f"/static/media/{task_id}/{figure_name}",
                        )
                    )
            return figures

        return await asyncio.to_thread(crop_and_store)


# --- PDF 题图区域定位与裁剪 ----------------------------------------------------
#
# PDF 走「整页渲染 + 视觉模型」路线,内嵌题图(高中数学函数图/几何图)不会单独落库,题干因此
# 无法引用图片。这里在整页渲染之外,再定位页内题图区域并高分辨率裁剪为独立 PNG,供题干以
# ``![](/static/media/{task_id}/fig-{page}-{n}.png)`` 引用。
#
# 双通道定位:
# - 矢量通道 ``page.get_drawings()``(**best-effort,未验证**):题图若是矢量绘制,取每个 path 的
#   rect 作候选。已知样本(专题07 函数.pdf)的 drawing 全是表格线/表格底纹/数学字形,没有真正的
#   矢量题图,该通道尚无实证,仅作兜底保留,本轮不对其阈值调优。该通道已与位图通道对称应用
#   线段过滤、装饰横幅过滤、尺寸下限与底纹过滤。
# - 位图通道 ``page.get_image_info()``:题图若是位图,取每个 image 的 bbox 作候选。
#
# 候选过滤(避免把表格线/表格底纹/数学字形/装饰页眉误当题图):
# - 任一边 < ``_LINE_MAX_SIDE`` pt 的 path 视为线/边框(表格分隔线、坐标轴、下划线),剔除。
# - 均匀浅色填充的 path 视为背景底纹(如表格单元格底纹),剔除。
# - 尺寸小于题图下限的候选剔除(数学字形矢量填充、页边图标)。
# - 宽而扁的装饰横幅(页眉/页脚图,宽高比 ≥ ``_BANNER_ASPECT_RATIO`` 且短边 <
#   ``_BANNER_MAX_SHORT_SIDE`` pt)剔除,避免其抢占题图编号、让题干显示错图。
# - 覆盖整页超过 ``_MAX_PAGE_FRACTION`` 的候选剔除(整页背景)。
# 过滤后的候选按「外扩 ``_MERGE_TOLERANCE`` pt 后是否相交」聚合,拼合同一题图散落的线条/曲线
# 片段而不会粘连相邻题图;合并结果再向外留白 ``_PAD`` pt,单页最多保留面积最大的 6 张。
_LINE_MAX_SIDE = 4.0
_MIN_FIGURE_SHORT_SIDE = 12.0
_MIN_FIGURE_LONG_SIDE = 48.0
_MERGE_TOLERANCE = 2.0
_PAD = 8.0
_MAX_FIGURES_PER_PAGE = 6
_MAX_PAGE_FRACTION = 0.9
_SHADING_MIN_CHANNEL = 0.8
_FIGURE_SCALE = 2.0
# 装饰横幅判定:页眉/页脚横幅又宽又扁(样本页 1/2 为 253x51、254x53pt,宽高比约 5)。
_BANNER_ASPECT_RATIO = 4.0
_BANNER_MAX_SHORT_SIDE = 60.0


def locate_figure_regions(page, *, max_figures: int = _MAX_FIGURES_PER_PAGE) -> list:
    """定位单页题图区域,返回按页内位置排序的 ``pymupdf.Rect`` 列表(已含留白)。"""
    import pymupdf

    page_rect = page.rect
    page_area = abs(page_rect.get_area()) or 1.0

    def _inflate(rect, amount):
        return pymupdf.Rect(
            rect.x0 - amount, rect.y0 - amount, rect.x1 + amount, rect.y1 + amount
        )

    def _is_shading(drawing) -> bool:
        fill = drawing.get("fill")
        if not fill:
            return False
        try:
            return min(fill) >= _SHADING_MIN_CHANNEL
        except TypeError:
            return False

    def _is_figure_sized(rect) -> bool:
        return (
            max(rect.width, rect.height) >= _MIN_FIGURE_LONG_SIDE
            and min(rect.width, rect.height) >= _MIN_FIGURE_SHORT_SIDE
        )

    def _is_decorative_banner(rect) -> bool:
        """宽而扁的装饰横幅(页眉/页脚图):宽高比大且短边不足以承载题图内容。"""
        short_side = min(rect.width, rect.height)
        long_side = max(rect.width, rect.height)
        if short_side <= 0:
            return False
        return (
            long_side / short_side >= _BANNER_ASPECT_RATIO
            and short_side < _BANNER_MAX_SHORT_SIDE
        )

    page_number = page.number + 1
    candidates = []
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        if rect is None:
            continue
        if min(rect.width, rect.height) < _LINE_MAX_SIDE:
            continue
        # 矢量描边画出的装饰横幅同样剔除,与位图通道保持对称。
        if _is_decorative_banner(rect):
            continue
        if _is_shading(drawing) or not _is_figure_sized(rect):
            continue
        candidates.append(pymupdf.Rect(rect))

    for info in page.get_image_info():
        bbox = info.get("bbox")
        if not bbox:
            continue
        rect = pymupdf.Rect(bbox)
        reason = None
        if rect.is_empty:
            reason = "empty_bbox"
        elif not _is_figure_sized(rect):
            reason = "below_figure_size"
        elif _is_decorative_banner(rect):
            reason = "decorative_banner"
        elif abs(rect.get_area()) >= _MAX_PAGE_FRACTION * page_area:
            reason = "page_background"
        if reason is not None:
            logger.debug(
                "PDF page %s bitmap candidate rejected (%s): bbox=%s",
                page_number,
                reason,
                tuple(round(value, 1) for value in bbox),
            )
            continue
        candidates.append(rect)

    if not candidates:
        return []

    merged = [pymupdf.Rect(candidate) for candidate in candidates]
    changed = True
    while changed:
        changed = False
        combined: list = []
        for rect in merged:
            for index, existing in enumerate(combined):
                if _inflate(rect, _MERGE_TOLERANCE).intersects(
                    _inflate(existing, _MERGE_TOLERANCE)
                ):
                    combined[index] = existing | rect
                    changed = True
                    break
            else:
                combined.append(rect)
        merged = combined

    regions = []
    for rect in merged:
        padded = _inflate(rect, _PAD) & page_rect
        if padded.is_empty:
            continue
        if abs(padded.get_area()) >= _MAX_PAGE_FRACTION * page_area:
            continue
        regions.append(padded)

    regions.sort(key=lambda r: abs(r.get_area()), reverse=True)
    regions = regions[:max_figures]
    # 按页内出现位置(先上后下、先左后右)输出,使 @@FIGn@@ 编号可预期。
    regions.sort(key=lambda r: (round(r.y0, 1), round(r.x0, 1)))
    return regions


def _crop_figure(page, rect, *, scale: float = _FIGURE_SCALE) -> bytes:
    """按区域高分辨率重渲染并返回 PNG 字节(144 DPI)。

    裁剪区域为空/无效时返回空字节,由调用方跳过,不抛异常。
    """
    import pymupdf

    clip = pymupdf.Rect(rect) & page.rect
    if clip.is_empty or clip.width < 1 or clip.height < 1:
        return b""
    pixmap = page.get_pixmap(
        clip=clip, matrix=pymupdf.Matrix(scale, scale), alpha=False
    )
    if pixmap.width < 1 or pixmap.height < 1:
        return b""
    return pixmap.tobytes("png")


class PdfIngestor:
    async def ingest(
        self,
        file_path: Path,
        *,
        task_id: Optional[str] = None,
        db=None,
    ) -> CanonicalDoc:
        """Render PDF pages to PNG files for vision-model extraction.

        ``db`` 仅在「确定性定位判空」的照片/扫描页上传给视觉定位调用(复用同一视觉模型);原生
        PDF 命中确定性区域时不触发视觉调用,``db=None`` 时也完全跳过视觉定位(纯确定性摄取)。
        """
        task_id = _ensure_task_id(task_id)
        media_dir = settings.MEDIA_DIR / task_id
        images, image_urls, deterministic, page_dims = await asyncio.to_thread(
            self._render_pages, file_path, media_dir, task_id
        )

        # 视觉定位只补「确定性判空」的页:命中确定性区域的原生 PDF 页零成本、零回归。
        regions_by_page: dict[int, list] = {}
        for index, deterministic_regions in enumerate(deterministic):
            if deterministic_regions:
                regions_by_page[index] = deterministic_regions
            elif db is not None:
                pt_regions = await self._vision_regions(
                    images[index], page_dims[index], index + 1, db=db
                )
                if pt_regions:
                    regions_by_page[index] = pt_regions

        figures = await asyncio.to_thread(
            self._crop_and_store_figures, file_path, regions_by_page, media_dir, task_id
        )
        return CanonicalDoc(
            task_id=task_id,
            filename=file_path.name,
            images=images,
            image_urls=image_urls,
            figures=figures,
        )

    def _render_pages(
        self, file_path: Path, media_dir: Path, task_id: str
    ) -> tuple[list[bytes], list[str], list[list[tuple]], list[tuple]]:
        """整页渲染 + 确定性题图定位,返回 (页图字节, 页图 URL, 每页确定性区域(pt 元组), 页尺寸(pt))。

        区域用纯 pt 元组承载,跨到视觉定位/裁切阶段时不再持有 PyMuPDF Page(避免跨线程引用)。
        """
        try:
            import pymupdf
        except ImportError as exc:
            raise RuntimeError("PyMuPDF is required for PDF import") from exc

        media_dir.mkdir(parents=True, exist_ok=True)
        images: list[bytes] = []
        image_urls: list[str] = []
        deterministic: list[list[tuple]] = []
        page_dims: list[tuple] = []
        with pymupdf.open(file_path) as document:
            for page_number, page in enumerate(document, start=1):
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                image_data = pixmap.tobytes("png")
                image_path = media_dir / f"page-{page_number}.png"
                image_path.write_bytes(image_data)
                images.append(image_data)
                image_urls.append(f"/static/media/{task_id}/page-{page_number}.png")

                regions = self._deterministic_regions(page, page_number)
                deterministic.append(
                    [(rect.x0, rect.y0, rect.x1, rect.y1) for rect in regions]
                )
                page_dims.append((page.rect.width, page.rect.height))
        return images, image_urls, deterministic, page_dims

    def _deterministic_regions(self, page, page_number: int) -> list:
        """确定性定位:单页失败记 warning 并返回空(不拖垮整份 PDF 导入)。"""
        try:
            return locate_figure_regions(page)
        except Exception as exc:
            logger.warning("PDF page %d figure detection failed: %s", page_number, exc)
            return []

    async def _vision_regions(
        self, image_data: bytes, page_dims: tuple, page_number: int, *, db
    ) -> list[tuple]:
        """照片/扫描页(确定性判空)才走的视觉定位;429 向上抛,其余失败该页置空。"""
        if db is None:
            return []
        page_w, page_h = page_dims
        try:
            boxes = await figure_vision.detect_figures(
                image_data, db=db, w=page_w, h=page_h
            )
        except Exception as exc:
            if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                raise
            logger.warning(
                "PDF page %d vision figure detection failed: %s", page_number, exc
            )
            return []
        if not boxes:
            return []
        try:
            rects = [
                figure_vision.rel_bbox_to_pt_rect(box, page_w=page_w, page_h=page_h)
                for box in boxes
            ]
        except Exception as exc:
            logger.warning(
                "PDF page %d vision bbox conversion failed: %s", page_number, exc
            )
            return []
        return [(rect.x0, rect.y0, rect.x1, rect.y1) for rect in rects]

    def _crop_and_store_figures(
        self,
        file_path: Path,
        regions_by_page: dict[int, list],
        media_dir: Path,
        task_id: str,
    ) -> list[FigureImage]:
        """按页定位结果逐张高分辨率裁剪并落盘;逐张隔离,单张失败只跳过该张。"""
        import pymupdf

        figures: list[FigureImage] = []
        with pymupdf.open(file_path) as document:
            for offset, page in enumerate(document):
                page_number = offset + 1
                for figure_index, region in enumerate(
                    regions_by_page.get(offset, []), start=1
                ):
                    rect = pymupdf.Rect(region)
                    try:
                        figure_data = _crop_figure(page, rect)
                    except Exception as exc:
                        logger.warning(
                            "PDF page %d figure crop failed at %s: %s",
                            page_number,
                            tuple(round(value, 1) for value in region),
                            exc,
                        )
                        continue
                    if not figure_data:
                        logger.warning(
                            "PDF page %d figure crop produced no data at %s; skipped",
                            page_number,
                            tuple(round(value, 1) for value in region),
                        )
                        continue

                    figure_name = f"fig-{page_number}-{figure_index}.png"
                    try:
                        (media_dir / figure_name).write_bytes(figure_data)
                    except Exception as exc:
                        logger.warning(
                            "PDF page %d figure write failed (%s): %s",
                            page_number,
                            figure_name,
                            exc,
                        )
                        continue
                    figures.append(
                        FigureImage(
                            page=page_number,
                            data=figure_data,
                            url=f"/static/media/{task_id}/{figure_name}",
                        )
                    )
        return figures
