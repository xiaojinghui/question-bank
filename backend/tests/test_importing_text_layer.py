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
    page_text_from_raw,
    render_local_question,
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


def test_default_threshold_is_documented_constant():
    assert PDF_FORMULA_DENSITY_THRESHOLD == 0.15


def test_env_threshold_override_affects_classification(monkeypatch):
    block = _ten_span_block("\ue000")
    assert 0.0 < formula_density(block) < PDF_FORMULA_DENSITY_THRESHOLD
    assert classify(block) == LOCAL

    monkeypatch.setenv("PDF_FORMULA_DENSITY_THRESHOLD", "0.01")
    assert formula_density_threshold() == 0.01
    assert classify(block) == AI_FALLBACK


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


def test_classify_mixed_block_stays_local_below_threshold():
    # 10 个 span 里 1 个乱码 = 0.1 < 0.15 → 仍走本地直抽。
    assert classify(_ten_span_block("\ue000")) == LOCAL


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
