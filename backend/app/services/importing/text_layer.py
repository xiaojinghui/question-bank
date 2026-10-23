"""PDF 文本层直抽:题号定位 → 切块 → 公式密度分流 → 本地题渲染。

背景:线上 PDF 导入原为「整页渲染图 → 视觉模型」单通道,视觉模型对多页密集数学排版
识别不全(14 页样本 PDF 只抽出 8 题)。本模块用 PyMuPDF ``page.get_text("dict")`` 直抽
纯文字题(主路径,解决漏抽);公式密集题(OMath 私用区乱码)或含题图题判定为
``AI_FALLBACK``,下沉现有视觉模型兜底校正公式与题图引用。

产出 dict 与 AI 抽取结果同构(``contracts.RawQuestion``),统一走 ``normalize.py`` 单一
漏斗落库,不新增第二条落库路径。
"""
from __future__ import annotations

import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

# --- 分流阈值 ---------------------------------------------------------------
# 公式密度 = max(私用区 span 占比, 乱码字符占比);密度 > 阈值 或 含题图 → 送视觉(逐题精抽)。
# 阈值默认 0.0:只有**完全无乱码**的题才走本地直抽,哪怕一个 OMath 私用码位也会让题干错乱
# (实测「专题07 函数.pdf」60 题全部含 OMath,原 τ=0.15 判出的「本地题」全部带乱码)。
# 常量可用环境变量 ``PDF_FORMULA_DENSITY_THRESHOLD`` 覆盖,便于其它学科放宽。
PDF_FORMULA_DENSITY_THRESHOLD = 0.0
_FORMULA_DENSITY_ENV = "PDF_FORMULA_DENSITY_THRESHOLD"

# 题块 → 单题 PNG 的裁剪参数:留白与题图裁剪(_crop_figure)一致,避免截断上下标/根号。
_QUESTION_CROP_PAD = 8.0
_QUESTION_CROP_SCALE = 2.0

LOCAL = "local"
AI_FALLBACK = "ai_fallback"

RectTuple = tuple[float, float, float, float]

# 同一行内两个 span 的水平间距超过该值且两侧均为 ASCII 字母时,补一个空格当分词边界。
_SPACE_GAP = 1.5
# 题图区域与文本行 bbox 的重叠判定容差(pt);0 表示要求真实相交。
_FIGURE_OVERLAP_PAD = 0.0
# 去重键最小长度:过短题干(如「1. A」)不足以判定重复,避免误删。
STEM_KEY_MIN_LENGTH = 8

# 题号锚点:行首 1-2 位数字 + 分隔符,且其后紧跟非数字(排除小数点/常数 1.5)。
_QUESTION_LABEL_RE = re.compile(r"^\s*(\d{1,2})\s*[.．、]\s*(?=[^\d\s])")
# 题号独占一行(如「17．」后换行接题干)同样算锚点。
_QUESTION_LABEL_ONLY_RE = re.compile(r"^\s*(\d{1,2})\s*[.．、]\s*$")
# 真题/试卷来源标记:用于识别「目录页里的编号说明」与正文题目。
_QUESTION_SIGNAL_RE = re.compile(r"[（(]\s*20\d{2}\s*[·.・]|高考真题|真题|模拟|联考")
# 目录/考情页标题:这些页面上的编号列表是考情说明,不是题目。
_PRELUDE_HEADING_RE = re.compile(
    r"^\s*(?:考情分析|三年考情|命题规律|命题特点|命题趋势|考点分类|分值分布|考频统计|目录|使用说明)"
)
# 章节/考点标题:作为切块边界,本身不入题。
_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:考点|专题|题型|模块|练习)\s*[一二三四五六七八九十\d]*"
    r"|^\s*[一二三四五六七八九十]{1,3}\s*[、.．]"
)
# 页眉页脚等噪声行:纯页码、「第 N 页」、分页号、分隔线。
_NOISE_LINE_PATTERNS = (
    re.compile(r"^\d{1,3}$"),
    re.compile(r"^第\s*\d+\s*页(?:\s*/?\s*共?\s*\d+\s*页)?$"),
    re.compile(r"^\d+\s*/\s*\d+$"),
    re.compile(r"^[-—_=]{3,}$"),
)
# 行首题号(渲染本地题时剥掉)。
_LEADING_LABEL_RE = re.compile(r"^\s*\d{1,2}\s*[.．、]\s*")
# 答案/解析小节标记:必须带括号或冒号,避免题干里的「解答下列…」被误当解析。
_ANSWER_MARKER_RE = re.compile(r"^\s*(?:【参考答案】|【答案】|参考答案[:：]|答案[:：])")
_ANALYSIS_MARKER_RE = re.compile(r"^\s*(?:【解析】|【详解】|解析[:：]|详解[:：])")
# 选项行:"A. 内容" / "（A）内容" / "A、内容" / "A：内容"。
_OPTION_LINE_RE = re.compile(
    r"^\s*(?:[（(]\s*([A-D])\s*[)）]|([A-D])\s*[.．、:：])\s*(.*)$"
)
# 同行并列选项(如「A. 甲   B. 乙」)的切分点。
_INLINE_OPTION_SPLIT_RE = re.compile(
    r"\s+(?=(?:[（(]\s*[A-D]\s*[)）]|[A-D]\s*[.．、:：]))"
)
_PRIVATE_USE_RE = re.compile(r"[\ue000-\uf8ff]")
_BLANK_RE = re.compile(r"_{2,}|＿{2,}")


@dataclass
class TextSpan:
    """一个 PyMuPDF span:文本 + bbox(pt)。"""

    text: str
    bbox: RectTuple


@dataclass
class TextLine:
    """一行文本:同页同基线的一组 span。"""

    page: int  # 1 起
    bbox: RectTuple
    spans: list[TextSpan] = field(default_factory=list)

    @property
    def text(self) -> str:
        return _join_span_text(self.spans)


@dataclass
class PageText:
    """一页的文本层:按阅读顺序的文本行 + 该页题图区域 bbox。"""

    page: int  # 1 起
    lines: list[TextLine] = field(default_factory=list)
    figures: list[RectTuple] = field(default_factory=list)


@dataclass
class QuestionBlock:
    """切块结果:一题 = 从本题号到下一题号/考点标题/文末的行集合。"""

    label: str
    number: Optional[int]
    lines: list[TextLine] = field(default_factory=list)

    @property
    def pages(self) -> list[int]:
        """本题涉及的全部页码(1 起,升序);跨页题自然带上两页。"""

        return sorted({line.page for line in self.lines})

    @property
    def bbox(self) -> RectTuple:
        """本题全部文本行的 bbox 并集(单题裁剪 / 题图重叠判据都用它)。"""

        return union_bbox(line.bbox for line in self.lines)

    @property
    def spans(self) -> Iterator[TextSpan]:
        for line in self.lines:
            yield from line.spans


def formula_density_threshold() -> float:
    """当前生效的公式密度阈值:常量,可被 ``PDF_FORMULA_DENSITY_THRESHOLD`` 覆盖。"""

    raw = os.getenv(_FORMULA_DENSITY_ENV)
    if raw:
        try:
            return float(raw)
        except ValueError:
            logger.warning(
                "%s=%r is not a number; falling back to %s",
                _FORMULA_DENSITY_ENV,
                raw,
                PDF_FORMULA_DENSITY_THRESHOLD,
            )
    return PDF_FORMULA_DENSITY_THRESHOLD


def _join_span_text(spans: Sequence[TextSpan]) -> str:
    parts: list[str] = []
    previous: Optional[TextSpan] = None
    for span in spans:
        text = span.text
        if not text:
            continue
        if previous is not None and parts and parts[-1] != " ":
            gap = span.bbox[0] - previous.bbox[2]
            if gap > _SPACE_GAP and _needs_word_space(parts[-1][-1:], text[:1]):
                parts.append(" ")
        parts.append(text)
        previous = span
    return "".join(parts)


def _needs_word_space(left: str, right: str) -> bool:
    """只在「ASCII 字母 + ASCII 字母」之间补空格,避免把中文/公式拆开。"""

    return (
        len(left) == 1
        and len(right) == 1
        and left.isascii()
        and left.isalpha()
        and right.isascii()
        and right.isalpha()
    )


def union_bbox(bboxes: Iterable[RectTuple]) -> RectTuple:
    """若干 bbox 的并集;空集合返回全零矩形。"""

    xs0: list[float] = []
    ys0: list[float] = []
    xs1: list[float] = []
    ys1: list[float] = []
    for x0, y0, x1, y1 in bboxes:
        xs0.append(x0)
        ys0.append(y0)
        xs1.append(x1)
        ys1.append(y1)
    if not xs0:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs0), min(ys0), max(xs1), max(ys1))


def _is_noise_line(text: str) -> bool:
    return any(pattern.match(text) for pattern in _NOISE_LINE_PATTERNS)


def _question_label(text: str) -> Optional[str]:
    """行首题号锚点;非题号(选项行、小数、普通续行)返回 None。"""

    match = _QUESTION_LABEL_RE.match(text) or _QUESTION_LABEL_ONLY_RE.match(text)
    if not match:
        return None
    return match.group(0).strip()


def _label_number(label: str) -> int:
    match = re.match(r"\d+", label)
    return int(match.group(0)) if match else 0


def _prelude_pages(pages: Sequence[PageText]) -> set[int]:
    """目录/考情页:含「命题规律」类标题,且全页没有一道带来源标记的真题。

    这些页面上的编号列表(「1. 核心基础考查：…」)是考情说明而非题目,按页整体抑制
    编号锚点,避免把说明文字当题导入。普通试卷页不含该类标题,行为不变。
    """

    prelude: set[int] = set()
    for page in pages:
        texts = [line.text.strip() for line in page.lines if line.text.strip()]
        if not any(_PRELUDE_HEADING_RE.match(text) for text in texts):
            continue
        if any(
            _question_label(text) and _QUESTION_SIGNAL_RE.search(text) for text in texts
        ):
            continue
        prelude.add(page.page)
    return prelude


def _is_section_heading(text: str) -> bool:
    return bool(_SECTION_HEADING_RE.match(text))


def page_text_from_raw(
    page_number: int,
    raw: Mapping[str, Any],
    *,
    figures: Optional[Sequence[RectTuple]] = None,
) -> PageText:
    """把 ``page.get_text("dict")`` 的原始结构转成 :class:`PageText`(纯函数,可单测)。"""

    lines: list[TextLine] = []
    for block in raw.get("blocks") or []:
        if block.get("type", 0) != 0:  # 跳过图片块
            continue
        for line in block.get("lines") or []:
            spans: list[TextSpan] = []
            for span in line.get("spans") or []:
                text = span.get("text")
                bbox = span.get("bbox") or (0.0, 0.0, 0.0, 0.0)
                spans.append(TextSpan(text="" if text is None else str(text), bbox=tuple(bbox)))
            if not spans:
                continue
            line_bbox = line.get("bbox")
            if line_bbox is None:
                line_bbox = union_bbox(span.bbox for span in spans)
            lines.append(TextLine(page=page_number, bbox=tuple(line_bbox), spans=spans))
    return PageText(page=page_number, lines=lines, figures=list(figures or []))


def extract_text_layer(file_path: Path, *, detect_figures: bool = True) -> list[PageText]:
    """打开 PDF 抽每页文本层 + 题图区域(题图判据复用 ingest.locate_figure_regions)。

    只读文本与矢量/位图 bbox,不做整页渲染;调用方负责送线程池避免阻塞事件循环。
    """

    try:
        import pymupdf
    except ImportError as exc:  # pragma: no cover - 依赖已在 pyproject
        raise RuntimeError("PyMuPDF is required for PDF text extraction") from exc

    from .ingest import locate_figure_regions

    pages: list[PageText] = []
    with pymupdf.open(file_path) as document:
        for page_number, page in enumerate(document, start=1):
            figures: list[RectTuple] = []
            if detect_figures:
                try:
                    figures = [
                        (rect.x0, rect.y0, rect.x1, rect.y1)
                        for rect in locate_figure_regions(page)
                    ]
                except Exception as exc:  # 单页定位失败不应让整份 PDF 导入失败
                    logger.warning(
                        "PDF page %d figure detection failed in text layer: %s",
                        page_number,
                        exc,
                    )
            pages.append(
                page_text_from_raw(page_number, page.get_text("dict"), figures=figures)
            )
    return pages


def split_questions(pages: Sequence[PageText]) -> list[QuestionBlock]:
    """按行首题号锚点切块;考点标题与文首非题目文字只作边界,不入题。

    - 只认行首 1-2 位数字 + 分隔符(排除选项行、小数、公式常数);
    - 题号独占一行(「17．」后换行接题干)也算锚点;
    - 目录/考情页上的编号说明按页整体抑制(见 :func:`_prelude_pages`)。
    """

    prelude_pages = _prelude_pages(pages)
    blocks: list[QuestionBlock] = []
    current: Optional[QuestionBlock] = None
    for page in pages:
        for line in page.lines:
            text = line.text.strip()
            if not text:
                continue
            if _is_section_heading(text):
                current = None
                continue
            label = _question_label(text)
            if label:
                if page.page in prelude_pages:
                    current = None
                    continue
                current = QuestionBlock(
                    label=label, number=_label_number(label), lines=[line]
                )
                blocks.append(current)
                continue
            if current is not None:
                current.lines.append(line)
    return blocks


def _is_garbage_char(char: str) -> bool:
    """控制符/私用区/替换字符等「乱码」字符(\\t\\n 等常规空白除外)。"""

    if char in "\t\n\r\x0b\x0c":
        return False
    if char == "\ufffd":
        return True
    return unicodedata.category(char) in {"Cc", "Cf", "Co", "Cn"}


def formula_density(block: QuestionBlock) -> float:
    """公式密度 = max(私用区 span 占比, 乱码字符占比)。"""

    spans = [span for span in block.spans if span.text and span.text.strip()]
    if not spans:
        return 0.0
    private_use_spans = sum(1 for span in spans if _PRIVATE_USE_RE.search(span.text))
    private_use_span_ratio = private_use_spans / len(spans)
    total_chars = sum(len(span.text) for span in spans)
    garbage_chars = sum(
        1 for span in spans for char in span.text if _is_garbage_char(char)
    )
    garbage_char_ratio = garbage_chars / total_chars if total_chars else 0.0
    return max(private_use_span_ratio, garbage_char_ratio)


def classify(
    block: QuestionBlock,
    *,
    has_figure: bool = False,
    threshold: Optional[float] = None,
) -> str:
    """分流:含题图、或公式密度超阈值 → ``AI_FALLBACK``(逐题精抽),否则 ``LOCAL``。

    默认阈值 0.0 → 只要题内出现一个乱码/私用区字符就下沉视觉,本地直抽只兜住真正纯文字题。
    """

    if has_figure:
        return AI_FALLBACK
    limit = formula_density_threshold() if threshold is None else threshold
    return AI_FALLBACK if formula_density(block) > limit else LOCAL


def figure_regions_by_page(pages: Sequence[PageText]) -> dict[int, list[RectTuple]]:
    """{页码(1 起): 题图 bbox 列表},供题图重叠判据使用。"""

    return {page.page: list(page.figures) for page in pages if page.figures}


def rects_overlap(a: RectTuple, b: RectTuple, *, pad: float = 0.0) -> bool:
    return (
        a[0] - pad < b[2]
        and b[0] - pad < a[2]
        and a[1] - pad < b[3]
        and b[1] - pad < a[3]
    )


def block_has_figure(
    block: QuestionBlock,
    figure_regions: Mapping[int, Sequence[RectTuple]],
    *,
    pad: float = _FIGURE_OVERLAP_PAD,
) -> bool:
    """题内任一行 bbox 与所在页题图区域重叠 → 本地抽不出图,必须下沉 AI 兜底。"""

    for line in block.lines:
        for rect in figure_regions.get(line.page, ()):
            if rects_overlap(line.bbox, rect, pad=pad):
                return True
    return False


def _normalize_text(text: str) -> str:
    lines = []
    for raw in text.split("\n"):
        line = re.sub(r"[ \t\u3000]+", " ", raw).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def _split_answer_sections(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
    """把「题干 / 答案 / 解析」小节拆开(标记行只在题干段生效,避免误切)。"""

    stem: list[str] = []
    answer: list[str] = []
    analysis: list[str] = []
    bucket = stem
    for line in lines:
        if bucket is stem:
            match = _ANSWER_MARKER_RE.match(line)
            if match:
                bucket = answer
                rest = line[match.end():].strip()
                if rest:
                    answer.append(rest)
                continue
        if bucket is not analysis:
            match = _ANALYSIS_MARKER_RE.match(line)
            if match:
                bucket = analysis
                rest = line[match.end():].strip()
                if rest:
                    analysis.append(rest)
                continue
        bucket.append(line)
    return stem, answer, analysis


def _split_options(lines: list[str]) -> tuple[list[str], list[str]]:
    """题干里拆出选项:识别行首选项标号(含同行并列选项),未识别行归入题干。"""

    stem: list[str] = []
    options: list[str] = []
    for line in lines:
        segments = (
            _INLINE_OPTION_SPLIT_RE.split(line)
            if _INLINE_OPTION_SPLIT_RE.search(line)
            else [line]
        )
        for segment in segments:
            segment = segment.strip()
            if not segment:
                continue
            match = _OPTION_LINE_RE.match(segment)
            if match and (options or stem):
                label = match.group(1) or match.group(2)
                content = match.group(3).strip()
                options.append(f"{label}. {content}".strip())
                continue
            if options:
                options[-1] = f"{options[-1]} {segment}".strip()
            else:
                stem.append(segment)
    return stem, options


def _infer_q_type(content: str, options: Sequence[str]) -> str:
    if options:
        return "single_choice"
    if _BLANK_RE.search(content):
        return "fill_in_the_blank"
    return "free_response"


def render_local_question(block: QuestionBlock) -> Optional[dict]:
    """本地纯文字题 → legacy raw dict(题干/选项/答案/解析),与 AI 题同构。"""

    lines = [line.text.strip() for line in block.lines]
    lines = [line for line in lines if line and not _is_noise_line(line)]
    if lines:
        lines[0] = _LEADING_LABEL_RE.sub("", lines[0], count=1)
    lines = [line for line in lines if line.strip()]
    if not lines:
        return None

    stem_lines, answer_lines, analysis_lines = _split_answer_sections(lines)
    stem_lines, options = _split_options(stem_lines)

    content = _normalize_text("\n".join(stem_lines))
    if not content:
        return None

    question: dict = {
        "q_type": _infer_q_type(content, options),
        "content": content,
        "options": options,
        "answer": _normalize_text("\n".join(answer_lines)) or None,
    }
    analysis = _normalize_text("\n".join(analysis_lines))
    if analysis:
        question["analysis"] = analysis
    return question


def question_vertical_bounds(
    block: QuestionBlock, blocks: Sequence[QuestionBlock]
) -> tuple[float, float]:
    """同页相邻题的最近文本行边界,用于把上下留白收紧到题间距内。

    样本页题间距最小仅 ~1.9pt,统一 8pt 留白会让题图切入上/下一题的首行(实测第 13 题
    题图带出第 14 题残影)。这里取正上方最近行的下沿与正下方最近行的上沿作硬边界;无邻题
    时退回本题 bbox 的上下沿(= 不收紧)。
    """

    bbox = block.bbox
    top: Optional[float] = None
    bottom: Optional[float] = None
    for page in block.pages:
        for other in blocks:
            if other is block or page not in other.pages:
                continue
            for line in other.lines:
                if line.page != page:
                    continue
                x0, y0, x1, y1 = line.bbox
                if x1 <= bbox[0] or x0 >= bbox[2]:  # 水平不相交:不是同列邻题
                    continue
                if y1 <= bbox[1]:
                    top = y1 if top is None else max(top, y1)
                elif y0 >= bbox[3]:
                    bottom = y0 if bottom is None else min(bottom, y0)
    return (bbox[1] if top is None else top, bbox[3] if bottom is None else bottom)


def question_clip_rect(
    page,
    block: QuestionBlock,
    *,
    pad: float = _QUESTION_CROP_PAD,
    bounds: Optional[tuple[float, float]] = None,
):
    """题块 bbox 加留白后与页面求交,得到单题裁剪矩形(pymupdf.Rect)。

    ``bounds`` 为 ``question_vertical_bounds`` 给出的上下硬边界:留白向内收紧,但绝不越过
    本题 bbox 自身,也不越出页面。
    """

    import pymupdf

    x0, y0, x1, y1 = block.bbox
    top, bottom = y0 - pad, y1 + pad
    if bounds is not None:
        top = max(top, min(bounds[0], y0))
        bottom = min(bottom, max(bounds[1], y1))
    return pymupdf.Rect(x0 - pad, top, x1 + pad, bottom) & page.rect


def render_question_image(
    file_path: Path,
    block: QuestionBlock,
    *,
    pad: float = _QUESTION_CROP_PAD,
    scale: float = _QUESTION_CROP_SCALE,
    bounds: Optional[tuple[float, float]] = None,
) -> bytes:
    """把一个题块按 bbox 裁剪渲染成单题 PNG(144 DPI 等效)。

    跨页题(题块横跨两页)无法用单个矩形表达,返回空字节由调用方降级为整页送图。
    裁剪区域为空/无效时同样返回空字节,不抛异常。``bounds`` 见 ``question_clip_rect``。
    """

    pages = block.pages
    if len(pages) != 1:
        return b""

    try:
        import pymupdf
    except ImportError as exc:  # pragma: no cover - 依赖已在 pyproject
        raise RuntimeError("PyMuPDF is required for PDF question rendering") from exc

    with pymupdf.open(file_path) as document:
        page = document[pages[0] - 1]
        clip = question_clip_rect(page, block, pad=pad, bounds=bounds)
        if clip.is_empty or clip.width < 1 or clip.height < 1:
            return b""
        pixmap = page.get_pixmap(
            clip=clip, matrix=pymupdf.Matrix(scale, scale), alpha=False
        )
        if pixmap.width < 1 or pixmap.height < 1:
            return b""
        return pixmap.tobytes("png")
