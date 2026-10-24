"""Phase 4 单测:PDF 本地文本层直抽(题号定位 / 切块 / 公式密度 / 本地题渲染 / 分流边界)。"""

import pytest
from sqlalchemy import select

from app.models.question import Question, QuestionStatus
from app.models.user import User
from app.services.importing.contracts import ImportDefaults
from app.services.importing.normalize import question_importer
from app.services.importing.text_layer import (
    AI_FALLBACK,
    LOCAL,
    PDF_FORMULA_DENSITY_THRESHOLD,
    PageText,
    QuestionBlock,
    TextLine,
    TextSpan,
    block_has_figure,
    classify,
    extract_text_layer,
    figure_regions_by_page,
    formula_density,
    formula_density_threshold,
    page_bbox,
    page_lines,
    page_text_from_raw,
    question_clip_rect,
    question_vertical_bounds,
    question_vertical_bounds_by_page,
    render_cross_page_image,
    render_local_question,
    render_question_image,
    split_questions,
)


def _span(text, x0=0.0, x1=None, top=0.0):
    return TextSpan(
        text=text,
        bbox=(x0, top, x1 if x1 is not None else x0 + len(text) * 6.0, top + 12.0),
    )


def _line(page, *texts, top=0.0, x0=0.0, width=200.0):
    spans = [_span(text, x0=x0, x1=x0 + width, top=top) for text in texts]
    return TextLine(page=page, bbox=(x0, top, x0 + width, top + 12.0), spans=spans)


def _page(number, *texts, figures=()):
    return PageText(
        page=number,
        lines=[_line(number, text, top=index * 20.0) for index, text in enumerate(texts)],
        figures=list(figures),
    )


def _block(*texts, page=1):
    block = QuestionBlock(label="1.", number=1)
    block.lines = [
        _line(page, text, top=index * 20.0) for index, text in enumerate(texts)
    ]
    return block


def _ten_span_block(garbage: str):
    """10 个 span 的题,只有最后一个含乱码字符,用于验证 span 占比与字符占比的边界。"""

    line = TextLine(
        page=1,
        bbox=(0.0, 0.0, 300.0, 12.0),
        spans=[_span("一二三四五六七八九")] * 9 + [_span(garbage)],
    )
    return QuestionBlock(label="1.", number=1, lines=[line])


# --- 题号定位与切块 ---------------------------------------------------------


def test_question_labels_match_only_line_start_digits():
    pages = [
        _page(
            1,
            "考点一 函数",
            "1. 若函数 f(x)=x+a 是奇函数,则 a=______",
            "2. 已知集合 A",
            "A. 选项甲",
            "1.5<x<2 且 x>0",
            "10. 第十题",
        )
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2, 10]
    # 选项行、小数行都不是题号,归入当前题;不产生额外块。
    assert len(blocks[1].lines) == 3


def test_split_questions_keeps_open_question_across_pages():
    pages = [_page(1, "1. 题干第一段", "跨页续行"), _page(2, "跨页结尾", "2. 第二题")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert blocks[0].pages == [1, 2]
    assert blocks[1].pages == [2]
    assert len(blocks[0].lines) == 3
    assert blocks[0].lines[-1].text == "跨页结尾"


def test_section_heading_closes_current_question():
    pages = [_page(1, "1. 题干", "考点二 导数", "游离文字", "2. 第二题")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    # 考点标题作边界且不入题,其后的游离文字也不粘到上一题。
    assert len(blocks[0].lines) == 1
    assert len(blocks[1].lines) == 1


def test_text_before_first_question_belongs_to_no_block():
    pages = [_page(1, "专题07 函数", "本卷共 10 题", "1. 第一题")]

    blocks = split_questions(pages)

    assert len(blocks) == 1
    assert [line.text for line in blocks[0].lines] == ["1. 第一题"]


# --- 公式密度判据 -----------------------------------------------------------


def test_formula_density_is_zero_for_plain_text():
    assert formula_density(_block("1. 若函数 f(x)=x+a 是奇函数,则 a=______")) == 0.0


def test_formula_density_uses_private_use_span_ratio():
    block = _block("1. 已知 f  x ", "\ue000\ue001")

    assert formula_density(block) == 0.5


def test_formula_density_takes_max_of_span_and_char_ratios():
    block = _ten_span_block("\ue000" * 20)

    # 私用区 span 占比 = 1/10 = 0.1;乱码字符占比 = 20/(9*9+20) ≈ 0.198 → 取较大者
    assert formula_density(block) == pytest.approx(20 / 101)


def test_formula_density_counts_control_characters_via_char_ratio():
    # 控制符不是私用区字符,不抬高 span 占比,但会经「乱码字符占比」被算出来。
    block = _block("1. 已知 f(x)\x01=3")

    assert formula_density(block) == pytest.approx(1 / 13)


def test_default_threshold_is_zero_so_any_garbage_falls_back():
    """默认阈值 0.0:实测样本 60 题全部含 OMath 乱码,一个乱码位就足以让题干错乱。

    τ=0.15 会把「函数 ( )\\nf x 的部分图象」这类乱码题误判成纯文字题、直抽落库成脏数据。
    """

    assert PDF_FORMULA_DENSITY_THRESHOLD == 0.0
    assert classify(_ten_span_block("\ue000")) == AI_FALLBACK
    assert classify(_block("1. 纯文字题,无公式")) == LOCAL


def test_env_threshold_override_relaxes_classification(monkeypatch):
    block = _ten_span_block("\ue000")
    assert formula_density(block) == pytest.approx(0.1)
    # 默认 τ=0.0 → 一个私用区 span 就下沉视觉模型。
    assert classify(block) == AI_FALLBACK

    # 其它学科放宽阈值时,可用环境变量把 0.1 密度的题留在本地直抽。
    monkeypatch.setenv("PDF_FORMULA_DENSITY_THRESHOLD", "0.2")
    assert formula_density_threshold() == 0.2
    assert classify(block) == LOCAL


def test_invalid_env_threshold_falls_back_to_constant(monkeypatch):
    monkeypatch.setenv("PDF_FORMULA_DENSITY_THRESHOLD", "not-a-number")

    assert formula_density_threshold() == PDF_FORMULA_DENSITY_THRESHOLD


# --- 分流边界(0 公式 / 全公式 / 混合) ------------------------------------


def test_classify_routes_plain_text_local_and_formula_dense_fallback():
    assert classify(_block("1. 纯文字题,无公式")) == LOCAL
    assert classify(_block("1. 已知 f  x ", "\ue000 \ue001 \ue002")) == AI_FALLBACK


def test_classify_boundary_is_strictly_greater_than_threshold():
    block = _ten_span_block("\ue000" * 20)
    density = formula_density(block)

    assert classify(block, threshold=density) == LOCAL
    assert classify(block, threshold=density - 0.01) == AI_FALLBACK


def test_classify_mixed_block_stays_local_only_with_explicit_higher_threshold():
    # 10 个 span 里 1 个乱码 = 0.1:默认 τ=0.0 下沉视觉;显式放宽到 0.2 才留本地。
    assert classify(_ten_span_block("\ue000")) == AI_FALLBACK
    assert classify(_ten_span_block("\ue000"), threshold=0.2) == LOCAL


def test_classify_figure_overlap_forces_fallback():
    block = _block("1. 纯文字题,无公式")

    assert classify(block, has_figure=True) == AI_FALLBACK


def test_block_has_figure_detects_line_figure_overlap():
    block = _block("1. 题干。")

    assert block_has_figure(block, {1: [(150.0, 4.0, 260.0, 40.0)]}) is True
    assert block_has_figure(block, {1: [(300.0, 4.0, 400.0, 40.0)]}) is False
    # 其它页的题图不算。
    assert block_has_figure(block, {2: [(0.0, 0.0, 200.0, 12.0)]}) is False


def test_figure_regions_by_page_skips_pages_without_figures():
    pages = [_page(1, "1. 题干", figures=[(10.0, 10.0, 50.0, 50.0)]), _page(2, "2. 题干")]

    assert figure_regions_by_page(pages) == {1: [(10.0, 10.0, 50.0, 50.0)]}


# --- 本地题渲染 -------------------------------------------------------------


def test_render_local_question_strips_label_and_splits_options():
    block = _block(
        "1. 已知集合 A={1,2},则 A∪B 等于",
        "A. {1}",
        "B. {2}",
        "C. {1,2}",
        "D. ∅",
    )

    question = render_local_question(block)

    assert question["q_type"] == "single_choice"
    assert question["content"] == "已知集合 A={1,2},则 A∪B 等于"
    assert question["options"] == ["A. {1}", "B. {2}", "C. {1,2}", "D. ∅"]
    assert question["answer"] is None


def test_render_local_question_splits_inline_options():
    block = _block("5. 下列说法正确的是", "A. 甲   B. 乙   C. 丙")

    question = render_local_question(block)

    assert question["content"] == "下列说法正确的是"
    assert question["options"] == ["A. 甲", "B. 乙", "C. 丙"]


def test_render_local_question_infers_question_types():
    assert (
        render_local_question(_block("3. 若 f(2)=______,则 a="))["q_type"]
        == "fill_in_the_blank"
    )
    assert (
        render_local_question(_block("4. 证明:函数 f(x) 在 R 上单调递增。"))["q_type"]
        == "free_response"
    )


def test_render_local_question_extracts_answer_and_analysis():
    block = _block("1. 求 f(1) 的值。", "【答案】2", "解析:代入得 f(1)=2")

    question = render_local_question(block)

    assert question["content"] == "求 f(1) 的值。"
    assert question["answer"] == "2"
    assert question["analysis"] == "代入得 f(1)=2"


def test_render_local_question_drops_page_noise_lines():
    block = _block("1. 题干内容", "第 1 页", "12", "------")

    assert render_local_question(block)["content"] == "题干内容"


def test_render_local_question_returns_none_for_label_only_block():
    assert render_local_question(_block("1.")) is None


# --- PyMuPDF 结构解析与真实 PDF --------------------------------------------


def test_page_text_from_raw_maps_lines_and_skips_image_blocks():
    raw = {
        "blocks": [
            {"type": 1, "bbox": (0, 0, 10, 10)},
            {
                "type": 0,
                "bbox": (0, 0, 200, 40),
                "lines": [
                    {
                        "bbox": (0, 0, 200, 12),
                        "spans": [
                            {"text": "1.", "bbox": (0.0, 0.0, 8.0, 12.0)},
                            {"text": " 题干", "bbox": (10.0, 0.0, 60.0, 12.0)},
                        ],
                    }
                ],
            },
        ]
    }

    page = page_text_from_raw(3, raw, figures=[(0.0, 20.0, 100.0, 80.0)])

    assert page.page == 3
    assert [line.text for line in page.lines] == ["1. 题干"]
    assert page.figures == [(0.0, 20.0, 100.0, 80.0)]


def test_extract_text_layer_reads_real_pdf(tmp_path):
    import pymupdf

    pdf_path = tmp_path / "sample.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=200)
        page.insert_text((20, 40), "1. Let a=1")
        page.insert_text((20, 80), "2. Let b=2")
        document.save(pdf_path)

    pages = extract_text_layer(pdf_path)

    assert [page.page for page in pages] == [1]
    blocks = split_questions(pages)
    assert [block.number for block in blocks] == [1, 2]
    assert "Let a=1" in blocks[0].lines[0].text
    assert pages[0].figures == []


def test_extract_text_layer_reads_cjk_question_numbers(tmp_path):
    import pymupdf

    pdf_path = tmp_path / "cjk.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=200)
        page.insert_text((20, 40), "1. 若 f(x)=x+a 是奇函数", fontname="china-s")
        page.insert_text((20, 80), "2. 已知集合 A", fontname="china-s")
        document.save(pdf_path)

    blocks = split_questions(extract_text_layer(pdf_path))

    assert [block.number for block in blocks] == [1, 2]
    assert "奇函数" in blocks[0].lines[0].text


# --- 与 AI 题同构:复用 normalize.py 单一漏斗落库 --------------------------


async def test_local_question_flows_through_shared_normalizer(db_session):
    user = User(username="text-layer-unit", full_name="U", hashed_password="x", is_active=True)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    block = _block("1. 已知集合 A={1,2},则 A∪B 等于", "A. {1}", "B. {2}")
    question = render_local_question(block)

    report = await question_importer.import_batch(
        db_session,
        [question],
        user_id=user.id,
        import_task_id=None,
        defaults=ImportDefaults(
            subject_id=None, status=QuestionStatus.PENDING, source="专题07 函数.pdf"
        ),
    )

    # 本地题与 AI 题走同一漏斗:无答案时同样降级 draft,不新开落库路径。
    assert report.saved_count == 1
    assert report.failed_count == 0
    rows = (await db_session.execute(select(Question))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == QuestionStatus.DRAFT
    assert rows[0].source == "专题07 函数.pdf"


def test_question_label_alone_on_its_own_line_is_an_anchor():
    """真实样本回归:「17．」这类题号独占一行的锚点不能漏(否则整题漏抽)。"""

    pages = [
        _page(
            1,
            "1．",
            "（2026·上海·高考真题）已知函数 f(x)",
            "2．",
            "（2025·北京·高考真题）下列函数",
        )
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert "已知函数" in render_local_question(blocks[0])["content"]


def test_prelude_page_numbered_notes_are_not_questions():
    """真实样本回归:目录/考情页的「1. 核心基础考查：…」是说明文字,不是题目。"""

    prelude = _page(
        1,
        "专题07 函数",
        "三年考情（2024-2026）",
        "1. 核心基础考查：函数奇偶、单调、周期、对称四大性质；",
        "2. 题型分布广泛：选择、填空高频考查基础识图与性质求值；",
    )
    body = _page(
        2,
        "考点01 函数及其性质",
        "1．（2026·北京·高考真题）下列函数是奇函数的是（  ）",
        "2．（2026·全国II 卷·高考真题）已知函数 f(x) 为偶函数",
    )

    blocks = split_questions([prelude, body])

    assert [block.pages for block in blocks] == [[2], [2]]
    assert [block.number for block in blocks] == [1, 2]


# --- 题块 bbox 与单题裁剪渲染(逐题精抽送图) --------------------------------


def test_question_block_bbox_is_union_of_line_boxes():
    block = QuestionBlock(
        label="1.",
        number=1,
        lines=[
            TextLine(page=1, bbox=(10.0, 20.0, 200.0, 32.0), spans=[_span("题干")]),
            TextLine(page=1, bbox=(30.0, 60.0, 120.0, 72.0), spans=[_span("选项")]),
        ],
    )

    assert block.bbox == (10.0, 20.0, 200.0, 72.0)


def test_question_block_bbox_is_empty_for_lineless_block():
    assert QuestionBlock(label="1.", number=1).bbox == (0.0, 0.0, 0.0, 0.0)


def _render_marked_pdf(path):
    """两题各带一块彩色底纹,用于验证单题裁剪只含本题内容。"""

    import pymupdf

    page = pymupdf.open()
    pdf_page = page.new_page(width=400, height=400)
    pdf_page.draw_rect(pymupdf.Rect(20, 28, 180, 48), color=None, fill=(1, 0, 0))
    pdf_page.insert_text((24, 44), "1. red question", fontname="china-s")
    pdf_page.draw_rect(pymupdf.Rect(20, 288, 180, 308), color=None, fill=(0, 0, 1))
    pdf_page.insert_text((24, 304), "2. blue question", fontname="china-s")
    page.save(path)
    page.close()
    return path


def _crop_colors(png):
    """返回裁剪图里是否出现红/蓝底纹(>180 主通道、其余 <80)。"""

    import pymupdf

    pixmap = pymupdf.Pixmap(png)
    red = blue = False
    for offset in range(0, len(pixmap.samples), pixmap.n):
        r, g, b = pixmap.samples[offset : offset + 3]
        red = red or (r > 180 and g < 80 and b < 80)
        blue = blue or (b > 180 and r < 80 and g < 80)
    return red, blue


def test_render_question_image_crops_only_that_question(tmp_path):
    """题号 N 的题图只含该题内容:第 1 题的裁剪图有红底纹、不含第 2 题的蓝底纹。"""

    pdf_path = _render_marked_pdf(tmp_path / "marked.pdf")
    blocks = split_questions(extract_text_layer(pdf_path))
    assert [block.number for block in blocks] == [1, 2]

    first = render_question_image(pdf_path, blocks[0])
    second = render_question_image(pdf_path, blocks[1])

    assert first and second
    assert _crop_colors(first) == (True, False)
    assert _crop_colors(second) == (False, True)


def test_render_question_image_is_bounded_to_question_bbox(tmp_path):
    """裁剪尺寸 = 题块 bbox + 留白,远小于整页(证明不是整页送图)。"""

    import pymupdf

    pdf_path = _render_marked_pdf(tmp_path / "marked.pdf")
    page_texts = extract_text_layer(pdf_path)
    blocks = split_questions(page_texts)
    block = blocks[0]

    with pymupdf.open(pdf_path) as document:
        page = document[0]
        clip = question_clip_rect(page, block)
        full_height = page.rect.height

    crop = render_question_image(pdf_path, block)
    pixmap = pymupdf.Pixmap(crop)

    assert pixmap.height == pytest.approx(clip.height * 2, abs=2)
    assert pixmap.width == pytest.approx(clip.width * 2, abs=2)
    assert pixmap.height < full_height  # 单题图明显矮于整页图


def test_question_clip_rect_clamps_to_page(tmp_path):
    """页边题块加留白后与页面求交,不越出页面边界。"""

    import pymupdf

    pdf_path = tmp_path / "edge.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=200)
        page.insert_text((2, 10), "1. edge", fontname="china-s")
        document.save(pdf_path)

    pages = extract_text_layer(pdf_path)
    block = split_questions(pages)[0]
    with pymupdf.open(pdf_path) as document:
        clip = question_clip_rect(document[0], block)

    assert clip.y0 >= 0
    assert clip.x0 >= 0
    assert clip.y1 <= 200
    assert clip.x1 <= 400
    assert block.bbox[0] - clip.x0 <= 8.0 + 1e-6


def test_render_question_image_returns_empty_for_cross_page_block(tmp_path):
    """跨页题无法用单个矩形表达 → 空字节,由调用方退化为整页送图。"""

    pdf_path = _render_marked_pdf(tmp_path / "marked.pdf")
    block = QuestionBlock(
        label="1.",
        number=1,
        lines=[
            TextLine(page=1, bbox=(10.0, 20.0, 200.0, 32.0), spans=[_span("题干")]),
            TextLine(page=2, bbox=(10.0, 20.0, 200.0, 32.0), spans=[_span("续")]),
        ],
    )

    assert render_question_image(pdf_path, block) == b""


def _stacked(page, number, top):
    """构造一道位于指定 y 的行块,用于验证留白收紧的上下边界。"""

    return QuestionBlock(
        label=f"{number}.",
        number=number,
        lines=[
            TextLine(
                page=page,
                bbox=(0.0, top, 200.0, top + 12.0),
                spans=[_span(f"{number}. 题干")],
            )
        ],
    )


def test_question_vertical_bounds_clamp_to_neighbour_lines():
    first, second = _stacked(1, 1, 0.0), _stacked(1, 2, 20.0)

    # 第 1 题下边界收到第 2 题首行上沿;第 2 题上边界收到第 1 题末行下沿。
    assert question_vertical_bounds(first, [first, second]) == (0.0, 20.0)
    assert question_vertical_bounds(second, [first, second]) == (12.0, 32.0)


def test_question_vertical_bounds_fall_back_to_own_bbox_without_neighbours():
    only, other_page = _stacked(1, 1, 0.0), _stacked(2, 2, 20.0)

    assert question_vertical_bounds(only, [only]) == (0.0, 12.0)
    # 其它页的题不算邻题,不收紧留白。
    assert question_vertical_bounds(only, [only, other_page]) == (0.0, 12.0)


def test_question_clip_rect_clamps_padding_to_neighbour_bounds():
    import pymupdf

    first, second = _stacked(1, 1, 40.0), _stacked(1, 2, 60.0)
    document = pymupdf.open()
    page = document.new_page(width=300, height=300)
    bounds = question_vertical_bounds(first, [first, second])

    loose = question_clip_rect(page, first)
    clamped = question_clip_rect(page, first, bounds=bounds)

    # 默认 8pt 留白会向上/向下溢出;收紧后恰好停在本题 bbox 边界。
    assert (loose.y0, loose.y1) == (32.0, 60.0)
    assert (clamped.y0, clamped.y1) == (40.0, 60.0)
    document.close()


def test_render_question_image_clamps_padding_to_neighbour_question(tmp_path):
    """题间距极小时(实测样本最小 ~1.9pt),留白收紧 → 第 1 题图不含第 2 题底纹。"""

    import pymupdf

    pdf_path = tmp_path / "tight.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=200)
        page.draw_rect(pymupdf.Rect(0, 33, 400, 47), fill=(1, 0, 0))  # 第 2 题字形带
        page.draw_rect(pymupdf.Rect(0, 19, 400, 32), fill=(0, 0, 1))  # 第 1 题字形带
        page.insert_text((20, 30), "1. first question", fontname="china-s")
        page.insert_text((20, 44), "2. second question", fontname="china-s")
        document.save(pdf_path)

    blocks = split_questions(extract_text_layer(pdf_path))
    assert [block.number for block in blocks] == [1, 2]

    bounds = question_vertical_bounds(blocks[0], blocks)
    clamped = render_question_image(pdf_path, blocks[0], bounds=bounds)
    loose = render_question_image(pdf_path, blocks[0])

    assert _crop_colors(clamped) == (False, True)  # 只有本题底纹
    assert _crop_colors(loose) == (True, True)  # 不收紧留白则带出第 2 题底纹


# --- 跨页题两段裁剪拼竖图(逐题精抽跨页修复) --------------------------------


def _cross_pdf(path):
    """两页,每页各有「本题段」底纹与紧邻的「下一题」底纹,验证跨页拼图的几何隔离。"""

    import pymupdf

    document = pymupdf.open()
    first_page = document.new_page(width=400, height=200)
    first_page.draw_rect(pymupdf.Rect(0, 19, 400, 32), fill=(0, 0, 1))  # 第 1 页本题段(蓝)
    first_page.draw_rect(pymupdf.Rect(0, 33, 400, 47), fill=(1, 0, 0))  # 第 1 页下一题(红)
    second_page = document.new_page(width=400, height=200)
    second_page.draw_rect(pymupdf.Rect(0, 19, 400, 32), fill=(0, 0.6, 0))  # 第 2 页本题段(绿)
    second_page.draw_rect(pymupdf.Rect(0, 33, 400, 47), fill=(1, 1, 0))  # 第 2 页下一题(黄)
    document.save(path)
    document.close()
    return path


def _cross_block(page1_top=19.0, page2_top=19.0):
    """一道跨两页的题:第 1 页一段行 + 第 2 页一段行(各带独立页面坐标系)。"""

    return QuestionBlock(
        label="1.",
        number=1,
        lines=[
            TextLine(
                page=1,
                bbox=(0.0, page1_top, 400.0, page1_top + 13.0),
                spans=[_span("题干")],
            ),
            TextLine(
                page=2,
                bbox=(0.0, page2_top, 400.0, page2_top + 13.0),
                spans=[_span("续行")],
            ),
        ],
    )


def _png_has_color(png, rgb, tol=60):
    """裁剪图里是否出现指定颜色(0-1 浮点三通道,容差匹配)。"""

    import pymupdf

    target = tuple(round(channel * 255) for channel in rgb)
    pixmap = pymupdf.Pixmap(png)
    for offset in range(0, len(pixmap.samples), pixmap.n):
        pixel = pixmap.samples[offset : offset + 3]
        if all(abs(value - want) <= tol for value, want in zip(pixel, target)):
            return True
    return False


def test_page_lines_and_page_bbox_group_by_page():
    """跨页题的行/bbox 按页取,绝不落到跨页并集(review P2-4)。"""

    block = _cross_block(page1_top=19.0, page2_top=59.0)

    assert [line.page for line in page_lines(block, 1)] == [1]
    assert [line.page for line in page_lines(block, 2)] == [2]
    assert page_lines(block, 3) == []
    assert page_bbox(block, 1) == (0.0, 19.0, 400.0, 32.0)
    assert page_bbox(block, 2) == (0.0, 59.0, 400.0, 72.0)
    assert page_bbox(block, 3) == (0.0, 0.0, 0.0, 0.0)
    # 跨页并集 (0,19,400,72) 与逐页 bbox 不同:裁剪必须用逐页值。
    assert block.bbox == (0.0, 19.0, 400.0, 72.0) != page_bbox(block, 1)


def test_question_vertical_bounds_by_page_uses_only_that_page_neighbours():
    """按页算上下硬边界:另一页的邻题行不参与,同页邻题只收紧本页。"""

    block = _cross_block(page1_top=0.0, page2_top=40.0)
    page1_neighbour = _stacked(1, 2, 20.0)  # 第 1 页正下方邻题
    page2_neighbour = _stacked(2, 3, 60.0)  # 第 2 页正下方邻题
    blocks = [block, page1_neighbour, page2_neighbour]

    assert question_vertical_bounds_by_page(block, blocks, 1) == (0.0, 20.0)
    assert question_vertical_bounds_by_page(block, blocks, 2) == (40.0, 60.0)


def test_question_vertical_bounds_by_page_falls_back_to_page_bbox():
    """该页无邻题 → 退回该页 bbox 上下沿,不借用另一页的题。"""

    block = _cross_block(page1_top=5.0, page2_top=45.0)
    other_page_neighbour = _stacked(1, 9, 200.0)

    assert question_vertical_bounds_by_page(
        block, [block, other_page_neighbour], 2
    ) == (45.0, 58.0)


def test_render_cross_page_image_stitches_two_segments_with_isolated_geometry(tmp_path):
    """跨页题两段竖拼成一张图:段间 16px 分隔带,不越页也不含同页其它题底纹。"""

    import pymupdf

    pdf_path = _cross_pdf(tmp_path / "cross.pdf")
    crop = render_cross_page_image(
        pdf_path, _cross_block(), bounds_by_page={1: (19.0, 33.0), 2: (19.0, 33.0)}
    )
    pixmap = pymupdf.Pixmap(crop)

    # 两段各 14pt 高 ×2 缩放 = 28px,中间 16px 白色分隔带。
    assert pixmap.height == pytest.approx((14 + 14) * 2 + 16, abs=2)
    assert pixmap.width == pytest.approx(400 * 2, abs=2)
    # 只含两页「本题段」底纹(蓝/绿);不含任一同页邻题底纹(红/黄)。
    assert _png_has_color(crop, (0, 0, 1))
    assert _png_has_color(crop, (0, 0.6, 0))
    assert not _png_has_color(crop, (1, 0, 0))
    assert not _png_has_color(crop, (1, 1, 0))


def test_render_cross_page_image_without_bounds_bleeds_into_same_page_neighbour(tmp_path):
    """不传按页 bounds 时留白带出同页下一题底纹 —— 证明按页边界确实在收紧裁剪窗。"""

    pdf_path = _cross_pdf(tmp_path / "cross.pdf")

    loose = render_cross_page_image(pdf_path, _cross_block())

    assert _png_has_color(loose, (1, 0, 0))
    assert _png_has_color(loose, (1, 1, 0))


def test_render_cross_page_image_sends_single_segment_when_other_page_empty(tmp_path):
    """任一段裁剪为空(如正文全在下页)→ 只送非空段,不带分隔带。"""

    import pymupdf

    pdf_path = _cross_pdf(tmp_path / "cross.pdf")
    block = _cross_block(page2_top=500.0)  # 第 2 页段落在页外 → 裁剪窗为空

    crop = render_cross_page_image(pdf_path, block, bounds_by_page={1: (19.0, 33.0)})
    pixmap = pymupdf.Pixmap(crop)

    assert _png_has_color(crop, (0, 0, 1))  # 只有第 1 页一段
    assert not _png_has_color(crop, (0, 0.6, 0))
    assert pixmap.height == pytest.approx(14 * 2, abs=2)  # 无 16px 分隔带


def test_render_cross_page_image_returns_empty_when_no_segment_renderable(tmp_path):
    """两段都落在页外 → 空字节,由调用方降级整页送图。"""

    pdf_path = _cross_pdf(tmp_path / "cross.pdf")
    block = _cross_block(page1_top=500.0, page2_top=500.0)

    assert render_cross_page_image(pdf_path, block) == b""


def test_render_cross_page_image_returns_empty_for_single_page_block(tmp_path):
    """非跨页题块不归拼图渲染器管(单页题仍走 render_question_image)。"""

    pdf_path = _cross_pdf(tmp_path / "cross.pdf")
    block = QuestionBlock(
        label="1.",
        number=1,
        lines=[
            TextLine(page=1, bbox=(0.0, 19.0, 400.0, 32.0), spans=[_span("题干")])
        ],
    )

    assert render_cross_page_image(pdf_path, block) == b""


# --- P1-1 页面噪声 / 页眉页脚 / 跨页续行 -------------------------------------


def _plain_line(page, text, top, x0=0.0, width=200.0):
    return TextLine(
        page=page,
        bbox=(x0, top, x0 + width, top + 12.0),
        spans=[_span(text, x0=x0, x1=x0 + width, top=top)],
    )


def test_page_furniture_patterns_do_not_enter_blocks():
    """页码文字/分页号/分隔线在建块前过滤,不并入上一题。"""

    pages = [
        _page(1, "1. 题干一", "第 1 页", "3/14"),
        _page(2, "第 2 页", "2. 题干二", "------"),
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert [[line.text for line in block.lines] for block in blocks] == [
        ["1. 题干一"],
        ["2. 题干二"],
    ]
    assert blocks[0].pages == [1]


def test_bare_page_number_in_margin_does_not_extend_block():
    """裸页码(仅数字)在页边重复出现时按页脚剔除:不扩张题块 bbox、不拖成跨页。"""

    pages = []
    for number in (1, 2, 3):
        pages.append(
            PageText(
                page=number,
                lines=[
                    _plain_line(number, "内容行占位", 60.0),
                    _plain_line(number, f"{number}. 题干{number}", 80.0),
                    _plain_line(number, str(number), 800.0),
                ],
            )
        )

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2, 3]
    for block in blocks:
        assert len(block.lines) == 1
        assert block.pages == [block.number]
        assert block.bbox[3] < 200  # 页脚 y=800 未进入 bbox


def test_repeated_formula_fragments_are_kept():
    """反例守门:正文里反复出现的单字符/数字行是公式片段,不能当页码删掉。"""

    pages = [
        PageText(page=1, lines=[
            _plain_line(1, "1. 题干一", 80.0),
            _plain_line(1, "2", 100.0),
            _plain_line(1, "100", 120.0),
        ]),
        PageText(page=2, lines=[
            _plain_line(2, "2. 题干二", 80.0),
            _plain_line(2, "2", 100.0),
            _plain_line(2, "100", 120.0),
        ]),
    ]

    blocks = split_questions(pages)

    assert [[line.text for line in block.lines] for block in blocks] == [
        ["1. 题干一", "2", "100"],
        ["2. 题干二", "2", "100"],
    ]


def test_running_header_is_not_treated_as_section_heading():
    """运行页眉(与考点标题同形)按多页重复剔除:不截断跨页题的续行。"""

    pages = [
        PageText(page=1, lines=[
            _plain_line(1, "考点01 函数", 40.0),
            _plain_line(1, "1. 第一题题干", 60.0),
        ]),
        PageText(page=2, lines=[
            _plain_line(2, "考点01 函数", 40.0),
            _plain_line(2, "跨页续行", 60.0),
            _plain_line(2, "2. 第二题题干", 80.0),
        ]),
        PageText(page=3, lines=[
            _plain_line(3, "考点01 函数", 40.0),
            _plain_line(3, "3. 第三题题干", 60.0),
        ]),
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2, 3]
    assert [line.text for line in blocks[0].lines] == ["1. 第一题题干", "跨页续行"]
    assert blocks[0].pages == [1, 2]
    assert all("考点01" not in line.text for block in blocks for line in block.lines)


def test_cross_page_continuation_joins_when_previous_page_is_full():
    pages = [
        PageText(page=1, lines=[
            _plain_line(1, "1. 第一题题干", 60.0),
            _plain_line(1, "末行贴近页底", 700.0),
        ]),
        PageText(page=2, lines=[
            _plain_line(2, "跨页续行", 60.0),
            _plain_line(2, "2. 第二题题干", 80.0),
        ]),
    ]

    blocks = split_questions(pages)

    assert [line.text for line in blocks[0].lines] == ["1. 第一题题干", "末行贴近页底", "跨页续行"]
    assert blocks[0].pages == [1, 2]


def test_cross_page_stray_line_is_dropped_when_previous_page_not_full():
    """上一页明显没写满时,下一页的游离行不并入上一题(否则单页题被拖成跨页)。"""

    pages = [
        PageText(page=1, lines=[_plain_line(1, "1. 第一题题干", 60.0)]),
        PageText(page=2, lines=[
            _plain_line(2, "页边残留文字", 600.0),
            _plain_line(2, "2. 第二题题干", 620.0),
        ]),
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert [line.text for line in blocks[0].lines] == ["1. 第一题题干"]
    assert blocks[0].pages == [1]
    assert all(
        "页边残留" not in line.text for block in blocks for line in block.lines
    )


# --- P1-2 答案/解析小节作为切块边界 -----------------------------------------


def test_answer_section_numbered_answers_produce_no_ghost_question():
    """文末答案区「1. A  2. B」不再生成伪题(落库成 content=「A  2. B」)。"""

    pages = [_page(1, "1. 第一题", "2. 第二题", "【参考答案】", "1. A  2. B", "解析略")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert [line.text for line in blocks[1].lines] == ["2. 第二题"]
    assert all(
        "A  2. B" not in line.text and "解析略" not in line.text
        for block in blocks
        for line in block.lines
    )


def test_answer_section_ends_at_next_chapter_heading():
    pages = [
        _page(
            1,
            "1. 第一题",
            "参考答案与解析",
            "1. A",
            "考点02 函数的应用",
            "1. 新章节第一题",
        )
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 1]
    assert [line.text for line in blocks[-1].lines] == ["1. 新章节第一题"]


def test_inline_answer_marker_is_not_an_answer_section():
    """单题答案标记(「【答案】2」)不算答案区,其后仍是正常题目。"""

    pages = [_page(1, "1. 第一题", "【答案】2", "2. 第二题")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert [line.text for line in blocks[0].lines] == ["1. 第一题", "【答案】2"]


# --- P1-6 题号锚点覆盖 ------------------------------------------------------


def test_question_label_supports_numeric_leading_stem_and_three_digits():
    pages = [
        _page(
            1,
            "3. 5个人排成一排",
            "12. 2x+1=0 的解",
            "100. 第一百题",
            "1.5<x<2 且 x>0",
        )
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [3, 12, 100]
    # 小数行不是题号,归入当前题。
    assert [line.text for line in blocks[-1].lines] == ["100. 第一百题", "1.5<x<2 且 x>0"]


def test_enum_label_starts_first_block_and_label_is_stripped():
    pages = [_page(1, "（1）已知集合 A={1}")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1]
    assert render_local_question(blocks[0])["content"] == "已知集合 A={1}"


def test_bare_enum_label_starts_first_block():
    pages = [_page(1, "1) 已知集合 B={2}")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1]
    assert render_local_question(blocks[0])["content"] == "已知集合 B={2}"


def test_enum_numbered_paper_splits_sibling_questions():
    """整卷用「（n）」编号时,(1)/(2) 是同级新题,应各自成块。"""

    pages = [
        PageText(page=1, lines=[
            _plain_line(1, "（1）", 60.0),
            _plain_line(1, "题干一", 80.0),
            _plain_line(1, "（2）", 100.0),
            _plain_line(1, "题干二", 120.0),
        ])
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert [line.text for line in blocks[0].lines] == ["（1）", "题干一"]


def test_enum_labels_do_not_split_inline_sub_questions():
    pages = [_page(1, "1. 已知函数 f(x)", "（1）求 f(1)；（2）求 f(2)。")]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1]
    assert len(blocks[0].lines) == 2


def test_enum_labels_do_not_split_indented_sub_items():
    pages = [
        PageText(page=1, lines=[
            _plain_line(1, "1. 已知函数 f(x)。", 60.0, x0=82.0),
            _plain_line(1, "（1）", 80.0, x0=102.0),
            _plain_line(1, "求 f(1)；", 100.0, x0=102.0),
            _plain_line(1, "（2）", 120.0, x0=102.0),
            _plain_line(1, "求 f(2)。", 140.0, x0=102.0),
            _plain_line(1, "2. 第二题", 160.0, x0=82.0),
        ])
    ]

    blocks = split_questions(pages)

    assert [block.number for block in blocks] == [1, 2]
    assert len(blocks[0].lines) == 5
