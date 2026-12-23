"""PDF 异步导入的分批、自适应降批与「本地直抽 + 视觉兜底」编排。"""

from pathlib import Path
from types import SimpleNamespace

import pytest

import app.worker as worker_module
from app.services.importing import text_layer as text_layer_module
from app.services.importing.ingest import CanonicalDoc, FigureImage
from app.worker import (
    PDF_BATCH_SIZE,
    PDF_FALLBACK_BATCH_SIZE,
    PDF_PER_QUESTION_VISION,
    _extract_pdf_batch,
    _extract_pdf_questions,
    _pdf_page_batches,
    _pdf_page_batches_for_pages,
)


def test_pdf_page_batches_use_three_page_limit():
    assert _pdf_page_batches(8) == [[0, 1, 2], [3, 4, 5], [6, 7]]
    assert PDF_BATCH_SIZE == 3


async def test_pdf_batch_splits_in_half_until_single_pages(monkeypatch, tmp_path):
    calls = []

    async def fake_process_pdf(
        file_path,
        db,
        *,
        task_id,
        mode,
        subject_id,
        images,
        filename,
        figures=None,
    ):
        page_numbers = [
            int(image.decode().split("-")[-1]) for image in images
        ]
        calls.append(page_numbers)
        if len(images) > 1:
            raise ValueError("JSON truncated")
        return {"task_id": task_id, "questions": [{"content": f"page-{page_numbers[0]}"}]}

    monkeypatch.setattr(
        worker_module,
        "doc_processor",
        SimpleNamespace(process_pdf=fake_process_pdf),
    )

    questions, failures = await _extract_pdf_batch(
        file_path=tmp_path / "source.pdf",
        db=None,
        task_id="pdf-worker",
        filename="source.pdf",
        mode="extract",
        subject_id=None,
        images=[b"page-0", b"page-1", b"page-2"],
        page_numbers=[0, 1, 2],
    )

    assert calls == [[0, 1, 2], [0, 1], [0], [1], [2]]
    assert [question["content"] for question in questions] == [
        "page-0",
        "page-1",
        "page-2",
    ]
    assert failures == []


async def test_pdf_batch_records_single_page_failure(monkeypatch, tmp_path):
    async def fake_process_pdf(*args, **kwargs):
        raise ValueError("still truncated")

    monkeypatch.setattr(
        worker_module,
        "doc_processor",
        SimpleNamespace(process_pdf=fake_process_pdf),
    )

    questions, failures = await _extract_pdf_batch(
        file_path=tmp_path / "source.pdf",
        db=None,
        task_id="pdf-worker",
        filename="source.pdf",
        mode="extract",
        subject_id=None,
        images=[b"page-0"],
        page_numbers=[0],
    )

    assert questions == []
    assert failures == [{"pages": [0], "error": "still truncated"}]


async def test_pdf_batch_forwards_figures_grouped_by_their_page(monkeypatch, tmp_path):
    """题图按 0 起页索引分组:每批只带本批页的题图;自适应降批后按页子集自动重算。

    让 fake 在 len(images) > 1 时抛异常,强制走 3 -> [0,1]+[2] -> [0]+[1]+[2] 的降批路径。
    """
    from app.services.importing.ingest import FigureImage

    received = []

    async def fake_process_pdf(
        file_path, db, *, task_id, mode, subject_id, images, filename, figures=None
    ):
        pages = [int(image.decode().split("-")[-1]) for image in images]
        received.append((pages, [figure.url for figure in (figures or [])]))
        if len(images) > 1:
            raise ValueError("JSON truncated")
        return {"task_id": task_id, "questions": []}

    monkeypatch.setattr(
        worker_module,
        "doc_processor",
        SimpleNamespace(process_pdf=fake_process_pdf),
    )

    figures_by_page = {
        0: [FigureImage(page=1, data=b"f1", url="/static/media/t/fig-1-1.png")],
        1: [FigureImage(page=2, data=b"f2", url="/static/media/t/fig-2-1.png")],
        2: [FigureImage(page=3, data=b"f3", url="/static/media/t/fig-3-1.png")],
    }

    await _extract_pdf_batch(
        file_path=tmp_path / "source.pdf",
        db=None,
        task_id="pdf-worker",
        filename="source.pdf",
        mode="extract",
        subject_id=None,
        images=[b"page-0", b"page-1", b"page-2"],
        page_numbers=[0, 1, 2],
        figures_by_page=figures_by_page,
    )

    assert received == [
        ([0, 1, 2], ["/static/media/t/fig-1-1.png", "/static/media/t/fig-2-1.png", "/static/media/t/fig-3-1.png"]),
        ([0, 1], ["/static/media/t/fig-1-1.png", "/static/media/t/fig-2-1.png"]),
        ([0], ["/static/media/t/fig-1-1.png"]),
        ([1], ["/static/media/t/fig-2-1.png"]),
        ([2], ["/static/media/t/fig-3-1.png"]),
    ]


# --- 本地直抽 + 视觉兜底编排 -------------------------------------------------


def _line(page, text, top=0.0, width=200.0):
    span = text_layer_module.TextSpan(text=text, bbox=(0.0, top, width, top + 12.0))
    return text_layer_module.TextLine(
        page=page, bbox=(0.0, top, width, top + 12.0), spans=[span]
    )


def _page_text(number, *texts, figures=()):
    return text_layer_module.PageText(
        page=number,
        lines=[_line(number, text, top=index * 20.0) for index, text in enumerate(texts)],
        figures=list(figures),
    )


def _stub_ingest(images, figures=()):
    async def _ingest(file_path, *, task_id, db=None):
        return CanonicalDoc(
            task_id=task_id,
            filename=Path(file_path).name,
            images=list(images),
            image_urls=[
                f"/static/media/{task_id}/page-{index}.png"
                for index in range(1, len(images) + 1)
            ],
            figures=list(figures),
        )

    return _ingest


def _record_process_pdf(record, batch_returns):
    """记录每次视觉批调用;batch_returns 按调用序号给出该批返回的题目。"""

    async def _process_pdf(
        file_path, db, *, task_id, mode, subject_id, images, filename, figures=None
    ):
        index = len(record)
        record.append(
            {
                "page_count": len(images),
                "figures": [figure.url for figure in (figures or [])],
                "mode": mode,
            }
        )
        questions = batch_returns[index] if index < len(batch_returns) else []
        return {"task_id": task_id, "questions": list(questions)}

    return _process_pdf


async def _run(
    monkeypatch,
    tmp_path,
    *,
    pages,
    images,
    figures=(),
    batch_returns=(),
    mode="extract",
    on_progress=None,
    process_pdf=None,
):
    monkeypatch.setattr(
        text_layer_module, "extract_text_layer", lambda file_path, **kw: list(pages)
    )
    record = []
    monkeypatch.setattr(
        worker_module,
        "doc_processor",
        SimpleNamespace(
            ingest_pdf=_stub_ingest(images, figures),
            process_pdf=process_pdf or _record_process_pdf(record, batch_returns),
        ),
    )
    result = await _extract_pdf_questions(
        file_path=tmp_path / "source.pdf",
        db=None,
        task_id="pdf-orchestration",
        filename="source.pdf",
        mode=mode,
        subject_id=None,
        on_progress=on_progress,
    )
    return record, result


def test_pdf_page_batches_for_pages_sends_one_page_per_fallback_batch():
    # 兜底页默认每批 1 页,避免「多页密集排版」再次触发视觉模型漏抽。
    assert _pdf_page_batches_for_pages([0, 2, 5, 7]) == [[0], [2], [5], [7]]
    assert _pdf_page_batches_for_pages([]) == []
    # 需要时可显式回到整页批(旧行为)。
    assert _pdf_page_batches_for_pages([0, 2, 5, 7], batch_size=PDF_BATCH_SIZE) == [
        [0, 2, 5],
        [7],
    ]


def test_stem_key_normalizes_latex_and_spacing():
    assert worker_module._stem_key(
        "1. 若 $f(x)=x+a$ 是奇函数"
    ) == worker_module._stem_key("若 f(x)=x+a 是奇函数")


async def test_pdf_extract_local_only_skips_vision(monkeypatch, tmp_path):
    pages = [
        _page_text(
            1,
            "1. 若函数 f(x)=x+a 是奇函数,则 a=______",
            "2. 已知集合 A 中的元素是整数",
        )
    ]

    record, result = await _run(monkeypatch, tmp_path, pages=pages, images=[b"page-1"])

    # 全为纯文字题 → 完全不调视觉模型(主路径解决漏抽)。
    assert record == []
    assert result["batch_count"] == 0
    assert result["local_count"] == 2
    assert [q["content"] for q in result["questions"]] == [
        "若函数 f(x)=x+a 是奇函数,则 a=______",
        "已知集合 A 中的元素是整数",
    ]
    assert result["image_urls"] == ["/static/media/pdf-orchestration/page-1.png"]


async def test_pdf_extract_formula_page_goes_to_vision_and_dedupes_local_copy(
    monkeypatch, tmp_path
):
    pages = [
        _page_text(
            1,
            "1. 若函数 f(x)=x+a 是奇函数,则 a=______",
            "2. 已知 \ue000\ue001 成立",
        )
    ]
    batch_returns = [
        [
            {
                "content": "若函数 f(x)=x+a 是奇函数,则 a=______",
                "q_type": "fill_in_the_blank",
            },
            {"content": "已知 $f(x)=3$ 成立", "q_type": "free_response"},
        ]
    ]

    record, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1"],
        batch_returns=batch_returns,
    )

    # 页内有公式题 → 整页带页图下沉视觉模型(视觉 prompt 通道)。
    assert record == [{"page_count": 1, "figures": [], "mode": "extract"}]
    assert result["batch_count"] == 1
    assert result["local_count"] == 1
    # 本地纯文字题保留,视觉模型重抽的同题被去重,公式题保留。
    assert [q["content"] for q in result["questions"]] == [
        "若函数 f(x)=x+a 是奇函数,则 a=______",
        "已知 $f(x)=3$ 成立",
    ]


async def test_pdf_extract_figure_overlap_sends_page_and_figures_to_vision(
    monkeypatch, tmp_path
):
    page = _page_text(1, "1. 如图,函数 f(x) 的图象如图所示")
    page.figures = [(0.0, 0.0, 200.0, 12.0)]  # 覆盖该行 bbox → 该题含图
    figure = FigureImage(
        page=1, data=b"fig", url="/static/media/pdf-orchestration/fig-1-1.png"
    )

    record, result = await _run(
        monkeypatch,
        tmp_path,
        pages=[page],
        images=[b"page-1"],
        figures=[figure],
        batch_returns=[
            [{"content": "如图,函数 $f(x)$ 的图象如图所示", "q_type": "free_response"}]
        ],
    )

    assert record == [
        {
            "page_count": 1,
            "figures": ["/static/media/pdf-orchestration/fig-1-1.png"],
            "mode": "extract",
        }
    ]
    assert result["local_count"] == 0
    assert len(result["questions"]) == 1


async def test_pdf_extract_without_text_layer_keeps_full_page_vision_batching(
    monkeypatch, tmp_path
):
    pages = [_page_text(1), _page_text(2), _page_text(3), _page_text(4)]
    batch_returns = [
        [{"content": "扫描件前三页抽到的题目", "q_type": "free_response"}],
        [{"content": "扫描件第四页抽到的题目", "q_type": "free_response"}],
    ]

    record, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2", b"page-3", b"page-4"],
        batch_returns=batch_returns,
    )

    # 无文本层(扫描件)→ 整篇按 PDF_BATCH_SIZE=3 走原有视觉通道,行为不回退。
    assert [item["page_count"] for item in record] == [3, 1]
    assert result["batch_count"] == 2
    assert result["local_count"] == 0
    assert len(result["questions"]) == 2


async def test_pdf_extract_solve_mode_skips_text_layer_and_keeps_vision(
    monkeypatch, tmp_path
):
    text_layer_calls = []
    monkeypatch.setattr(
        text_layer_module,
        "extract_text_layer",
        lambda file_path, **kw: text_layer_calls.append(file_path) or [],
    )
    record = []
    monkeypatch.setattr(
        worker_module,
        "doc_processor",
        SimpleNamespace(
            ingest_pdf=_stub_ingest([b"page-1", b"page-2"]),
            process_pdf=_record_process_pdf(
                record, [[{"content": "解答题", "q_type": "free_response"}]]
            ),
        ),
    )

    result = await _extract_pdf_questions(
        file_path=tmp_path / "source.pdf",
        db=None,
        task_id="pdf-solve",
        filename="source.pdf",
        mode="solve",
        subject_id=None,
    )

    # solve 模式需要模型作答,不做本地直抽,整篇走视觉通道(mode 原样透传)。
    assert text_layer_calls == []
    assert record == [{"page_count": 2, "figures": [], "mode": "solve"}]
    assert result["local_count"] == 0


async def test_pdf_extract_reports_progress_and_orders_by_page_then_number(
    monkeypatch, tmp_path
):
    pages = [
        _page_text(1, "1. 第一页第一题"),
        _page_text(2, "2. 第二页含 \ue000 公式"),
    ]
    events = []

    async def on_progress(batch, total_batches, questions_so_far, failed_batches):
        events.append((batch, total_batches, questions_so_far))

    record, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        batch_returns=[[{"content": "2. 第二页含 $f(x)$ 公式", "q_type": "free_response"}]],
        on_progress=on_progress,
    )

    assert len(record) == 1
    assert events == [(0, 1, 1), (1, 1, 2)]
    assert [q["content"] for q in result["questions"]] == [
        "第一页第一题",
        "2. 第二页含 $f(x)$ 公式",
    ]


async def test_pdf_extract_raises_without_pages(monkeypatch, tmp_path):
    monkeypatch.setattr(
        worker_module, "doc_processor", SimpleNamespace(ingest_pdf=_stub_ingest([]))
    )

    with pytest.raises(ValueError):
        await _extract_pdf_questions(
            file_path=tmp_path / "empty.pdf",
            db=None,
            task_id="pdf-empty",
            filename="empty.pdf",
            mode="extract",
            subject_id=None,
        )


async def test_pdf_extract_end_to_end_with_real_text_layer(monkeypatch, tmp_path):
    """真实 PDF 走通「文本层 → 题号切块 → 本地题」,仅视觉调用被 stub。"""

    import pymupdf

    pdf_path = tmp_path / "source.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_text((20, 40), "1. 纯文字题一", fontname="china-s")
        page.insert_text((20, 80), "2. 纯文字题二", fontname="china-s")
        document.save(pdf_path)

    record = []
    monkeypatch.setattr(
        worker_module,
        "doc_processor",
        SimpleNamespace(
            ingest_pdf=_stub_ingest([b"page-1"]),
            process_pdf=_record_process_pdf(record, []),
        ),
    )

    result = await _extract_pdf_questions(
        file_path=pdf_path,
        db=None,
        task_id="pdf-real",
        filename="source.pdf",
        mode="extract",
        subject_id=None,
    )

    assert record == []
    assert result["local_count"] == 2
    assert [q["content"] for q in result["questions"]] == ["纯文字题一", "纯文字题二"]


# --- 逐题精抽(主路径):1 题 1 张题图、1 次视觉调用 --------------------------


def _record_sent_images(record, batch_returns=()):
    """记录每次视觉调用实际送出的图片字节与题图 URL。"""

    async def _process_pdf(
        file_path, db, *, task_id, mode, subject_id, images, filename, figures=None
    ):
        index = len(record)
        record.append(
            {
                "images": list(images),
                "figures": [figure.url for figure in (figures or [])],
                "mode": mode,
            }
        )
        questions = batch_returns[index] if index < len(batch_returns) else []
        return {"task_id": task_id, "questions": list(questions)}

    return _process_pdf


def _stub_question_crop(monkeypatch):
    """把单题裁剪 stub 成 `crop-p<页码>-n<题号>`,并记录传入的留白边界。"""

    rendered = []

    def _render(file_path, block, **kwargs):
        rendered.append((block.pages[0], block.number, kwargs.get("bounds")))
        return f"crop-p{block.pages[0]}-n{block.number}".encode()

    monkeypatch.setattr(text_layer_module, "render_question_image", _render)
    return rendered


def test_pdf_per_question_vision_is_enabled_by_default():
    assert PDF_PER_QUESTION_VISION is True
    assert PDF_FALLBACK_BATCH_SIZE == 1


async def test_pdf_extract_per_question_sends_one_crop_per_question(monkeypatch, tmp_path):
    pages = [
        _page_text(1, "1. 已知 \ue000 成立", "2. 已知 \ue001 成立"),
        _page_text(2, "1. 已知 \ue002 成立"),
    ]
    rendered = _stub_question_crop(monkeypatch)
    calls = []
    batch_returns = [
        [{"content": f"{number}. 视觉题{number}", "q_type": "free_response"}]
        for number in (1, 2, 3)
    ]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        batch_returns=batch_returns,
        process_pdf=_record_sent_images(calls, batch_returns),
    )

    # 3 道含公式题 → 3 次视觉调用,每次只送 1 张裁剪后的单题图(不再是整页/3 页批)。
    assert [(page, number) for page, number, _ in rendered] == [(1, 1), (1, 2), (2, 1)]
    assert [call["images"] for call in calls] == [
        [b"crop-p1-n1"],
        [b"crop-p1-n2"],
        [b"crop-p2-n1"],
    ]
    assert result["batch_count"] == 3
    assert result["local_count"] == 0
    assert [question["content"] for question in result["questions"]] == [
        "1. 视觉题1",
        "2. 视觉题2",
        "3. 视觉题3",
    ]


async def test_pdf_extract_per_question_calls_once_per_question_at_sample_scale(
    monkeypatch, tmp_path
):
    """样本规模(60 题全含公式):逐题精抽 = 60 次调用,每次 1 张题图。"""

    per_page = 15
    pages = [
        # 每页题干的文字内容不同,贴近真实卷面(逐字重复的行会被 P1-1 的页眉判定当成运行页眉)。
        _page_text(
            page,
            *[
                f"{n}. {'一二三四'[page - 1]}组第{n}题含 \ue000 公式"
                for n in range(1, per_page + 1)
            ],
        )
        for page in range(1, 5)
    ]
    _stub_question_crop(monkeypatch)
    calls = []
    batch_returns = [
        [{"content": f"{index}. 视觉题{index}", "q_type": "free_response"}]
        for index in range(1, per_page * 4 + 1)
    ]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2", b"page-3", b"page-4"],
        batch_returns=batch_returns,
        process_pdf=_record_sent_images(calls, batch_returns),
    )

    assert len(calls) == 60
    assert all(len(call["images"]) == 1 for call in calls)
    assert result["batch_count"] == 60
    assert len(result["questions"]) == 60


async def test_pdf_extract_per_question_stitches_cross_page_question_into_one_image(
    monkeypatch, tmp_path
):
    """跨页题 → 按页两段裁剪拼成 1 张题图,并按页传入上下边界(不再是两张整页图)。"""

    pages = [_page_text(1, "1. 已知 \ue000 跨页题"), _page_text(2, "续行 \ue001")]
    stitched = []
    calls = []

    def _render_cross_page(file_path, block, **kwargs):
        stitched.append(
            {"pages": list(block.pages), "bounds": kwargs.get("bounds_by_page")}
        )
        return b"stitched-cross"

    monkeypatch.setattr(text_layer_module, "render_cross_page_image", _render_cross_page)

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        batch_returns=[[{"content": "1. 跨页题", "q_type": "free_response"}]],
        process_pdf=_record_sent_images(
            calls, [[{"content": "1. 跨页题", "q_type": "free_response"}]]
        ),
    )

    assert [call["images"] for call in calls] == [[b"stitched-cross"]]
    assert stitched == [
        {"pages": [1, 2], "bounds": {1: (0.0, 12.0), 2: (0.0, 12.0)}}
    ]
    assert result["batch_count"] == 1
    assert len(result["questions"]) == 1


async def test_pdf_extract_cross_page_question_sends_figures_from_both_pages(
    monkeypatch, tmp_path
):
    """page_numbers 传全页 → 第二页题图不再被 page_numbers 过滤掉(P2-1 修复)。"""

    page1 = _page_text(1, "1. 已知 \ue000 跨页题")
    page1.figures = [(0.0, 0.0, 200.0, 12.0)]  # 覆盖第 1 页本题行
    page2 = text_layer_module.PageText(
        page=2,
        lines=[_line(2, "续行 \ue001", top=20.0)],
        figures=[(0.0, 20.0, 200.0, 32.0)],  # 覆盖第 2 页本题续行
    )
    figures = [
        FigureImage(page=1, data=b"f1", url="/static/media/t/fig-1-1.png"),
        FigureImage(page=2, data=b"f2", url="/static/media/t/fig-2-1.png"),
    ]
    monkeypatch.setattr(
        text_layer_module,
        "render_cross_page_image",
        lambda *args, **kwargs: b"stitched-cross",
    )
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=[page1, page2],
        images=[b"page-1", b"page-2"],
        figures=figures,
        process_pdf=_record_sent_images(
            calls, [[{"content": "1. 跨页题", "q_type": "free_response"}]]
        ),
    )

    assert [call["images"] for call in calls] == [[b"stitched-cross"]]
    assert calls[0]["figures"] == [
        "/static/media/t/fig-1-1.png",
        "/static/media/t/fig-2-1.png",
    ]
    assert len(result["questions"]) == 1


async def test_pdf_extract_per_question_cross_page_stitch_failure_falls_back_to_pages(
    monkeypatch, tmp_path
):
    """拼图抛异常 → 退化为整页送图(题块涉及的页都送),不整题漏抽。"""

    pages = [_page_text(1, "1. 已知 \ue000 跨页题"), _page_text(2, "续行 \ue001")]

    def _render_cross_page(file_path, block, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(text_layer_module, "render_cross_page_image", _render_cross_page)
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        process_pdf=_record_sent_images(
            calls, [[{"content": "1. 跨页题", "q_type": "free_response"}]]
        ),
    )

    assert [call["images"] for call in calls] == [[b"page-1", b"page-2"]]
    assert result["batch_count"] == 1
    assert len(result["questions"]) == 1


async def test_pdf_extract_per_question_crop_failure_falls_back_to_page_image(
    monkeypatch, tmp_path
):
    """裁剪抛异常(如文件不可读)不该让整题漏抽:退化为该页整页送图。"""

    pages = [_page_text(1, "1. 已知 \ue000 成立")]

    def _render(file_path, block, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(text_layer_module, "render_question_image", _render)
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1"],
        process_pdf=_record_sent_images(
            calls, [[{"content": "1. 已知 $f(x)$ 成立", "q_type": "free_response"}]]
        ),
    )

    assert [call["images"] for call in calls] == [[b"page-1"]]
    assert len(result["questions"]) == 1


async def test_pdf_extract_per_question_attaches_overlapping_figure(monkeypatch, tmp_path):
    """含题图的题:题图随该题的单题图一起送,`@@FIGn@@` 引用可还原。"""

    page = _page_text(1, "1. 已知 \ue000 的图象如图所示")
    page.figures = [(0.0, 0.0, 200.0, 12.0)]  # 覆盖该行 bbox → 该题含图
    figure = FigureImage(
        page=1, data=b"fig", url="/static/media/pdf-orchestration/fig-1-1.png"
    )
    _stub_question_crop(monkeypatch)
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=[page],
        images=[b"page-1"],
        figures=[figure],
        process_pdf=_record_sent_images(
            calls, [[{"content": "如图,题图见 $$FIG1$$", "q_type": "free_response"}]]
        ),
    )

    assert calls == [
        {
            "images": [b"crop-p1-n1"],
            "figures": ["/static/media/pdf-orchestration/fig-1-1.png"],
            "mode": "extract",
        }
    ]
    assert result["batch_count"] == 1
    assert len(result["questions"]) == 1


async def test_pdf_extract_per_question_keeps_local_question_when_only_some_formulas(
    monkeypatch, tmp_path
):
    """混合文档:纯文字题本地直抽(0 次视觉),含公式题逐题送图;顺序按页序 + 题号。"""

    pages = [
        _page_text(1, "1. 若函数 f(x)=x+a 是奇函数", "2. 已知 \ue000\ue001 成立"),
        _page_text(2, "1. 纯文字题二"),
    ]
    _stub_question_crop(monkeypatch)
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        process_pdf=_record_sent_images(
            calls, [[{"content": "2. 已知 $f(x)=3$ 成立", "q_type": "free_response"}]]
        ),
    )

    assert len(calls) == 1  # 只有第 2 题含公式 → 只 1 次调用
    assert calls[0]["images"] == [b"crop-p1-n2"]
    assert result["batch_count"] == 1
    assert result["local_count"] == 2
    assert [question["content"] for question in result["questions"]] == [
        "若函数 f(x)=x+a 是奇函数",
        "2. 已知 $f(x)=3$ 成立",
        "纯文字题二",
    ]


async def test_pdf_extract_blank_page_alongside_questions_goes_to_whole_page_vision(
    monkeypatch, tmp_path
):
    """混合文档里的扫描页(无文本层):整页下沉视觉,不因其它页有文本层而被漏掉。"""

    pages = [_page_text(1, "1. 已知 \ue000 成立"), _page_text(2)]
    _stub_question_crop(monkeypatch)
    calls = []
    batch_returns = [
        [{"content": "1. 视觉题", "q_type": "free_response"}],
        [{"content": "扫描页题", "q_type": "free_response"}],
    ]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        process_pdf=_record_sent_images(calls, batch_returns),
    )

    assert [call["images"] for call in calls] == [[b"crop-p1-n1"], [b"page-2"]]
    assert result["batch_count"] == 2
    assert result["local_count"] == 0
    assert len(result["questions"]) == 2


async def test_pdf_extract_disabled_per_question_vision_batches_by_page(
    monkeypatch, tmp_path
):
    """`PDF_PER_QUESTION_VISION=False` → 降级回整页按页批(每批 1 页),与改造前行为一致。"""

    monkeypatch.setattr(worker_module, "PDF_PER_QUESTION_VISION", False)
    pages = [
        _page_text(1, "1. 已知 \ue000 成立"),
        _page_text(2, "1. 已知 \ue001 成立"),
    ]
    _stub_question_crop(monkeypatch)
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        process_pdf=_record_sent_images(calls),
    )

    # 降级:按页切批(每批 1 页),送整页图而不是单题裁剪图。
    assert [call["images"] for call in calls] == [[b"page-1"], [b"page-2"]]
    assert result["batch_count"] == 2


async def test_pdf_extract_per_question_passes_neighbour_bounds_to_crop(monkeypatch, tmp_path):
    """同页多题:相邻题的行边界随裁剪一起传入,留白不得越界到邻题首行。"""

    pages = [_page_text(1, "1. 已知 \ue000 成立", "2. 已知 \ue001 成立")]
    rendered = _stub_question_crop(monkeypatch)

    await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1"],
        process_pdf=_record_sent_images(
            [], [[{"content": "1. 视觉题1"}, {"content": "2. 视觉题2"}]]
        ),
    )

    # _page_text 的行高 12、行距 20 → 第 1 题下边界收到第 2 题上沿,反之亦然。
    assert [bound for _, _, bound in rendered] == [(0.0, 20.0), (12.0, 32.0)]


async def test_pdf_extract_cross_page_block_matches_figures_per_page(monkeypatch, tmp_path):
    """跨页题块的题图重叠按页取该页行 bbox,不用跨页并集(否则会误配整页题图)。"""

    page1 = _page_text(1, "1. 已知 \ue000 跨页题")
    page1.figures = [(0.0, 0.0, 200.0, 12.0)]  # 覆盖本页本题行
    page2 = text_layer_module.PageText(
        page=2,
        lines=[_line(2, "续行 \ue001", top=20.0)],
        figures=[(0.0, 0.0, 200.0, 12.0)],  # 只与本页页眉重叠,离本题行很远
    )
    figures = [
        FigureImage(page=1, data=b"f1", url="/static/media/t/fig-1-1.png"),
        FigureImage(page=2, data=b"f2", url="/static/media/t/fig-2-1.png"),
    ]
    calls = []

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=[page1, page2],
        images=[b"page-1", b"page-2"],
        figures=figures,
        process_pdf=_record_sent_images(
            calls, [[{"content": "1. 跨页题", "q_type": "free_response"}]]
        ),
    )

    assert [call["images"] for call in calls] == [[b"page-1", b"page-2"]]
    # 跨页并集 (0,0,200,212) 会把第 2 页页眉题图也算进来;按页取并集则只带第 1 页题图。
    assert calls[0]["figures"] == ["/static/media/t/fig-1-1.png"]
    assert len(result["questions"]) == 1


# --- P1-3 去重键:题干 + 选项指纹,本地题按页比对 --------------------------


async def test_pdf_extract_keeps_same_stem_questions_with_different_options(
    monkeypatch, tmp_path
):
    """视觉模型在同一次调用里返回两道公共题干、选项不同的题 → 都要保留。

    只按题干去重(修复前)会把第二道静默丢掉,与本需求「不再漏题」直接冲突。
    """

    pages = [_page_text(1, "1. 已知 \ue000 成立")]
    batch_returns = [
        [
            {
                "content": "1. 下列说法正确的是",
                "q_type": "single_choice",
                "options": ["A. 甲", "B. 乙"],
            },
            {
                "content": "2. 下列说法正确的是",
                "q_type": "single_choice",
                "options": ["A. 丙", "B. 丁"],
            },
        ]
    ]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1"],
        batch_returns=batch_returns,
    )

    assert result["local_count"] == 0
    assert [question["content"] for question in result["questions"]] == [
        "1. 下列说法正确的是",
        "2. 下列说法正确的是",
    ]
    assert [question["options"] for question in result["questions"]] == [
        ["A. 甲", "B. 乙"],
        ["A. 丙", "B. 丁"],
    ]


async def test_pdf_extract_keeps_vision_question_with_same_stem_but_other_options(
    monkeypatch, tmp_path
):
    """同页本地题与视觉题题干相同但选项不同 → 是两道题,不能当重抽件丢弃。"""

    pages = [
        _page_text(
            1,
            "1. 下列说法正确的是",
            "A. 甲",
            "B. 乙",
            "2. 已知 \ue000 成立",
        )
    ]
    batch_returns = [
        [
            {
                "content": "1. 下列说法正确的是",
                "q_type": "single_choice",
                "options": ["A. 丙", "B. 丁"],
            },
            {"content": "2. 已知 $f(x)=3$ 成立", "q_type": "free_response"},
        ]
    ]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1"],
        batch_returns=batch_returns,
    )

    assert result["local_count"] == 1
    contents = [question["content"] for question in result["questions"]]
    assert contents == [
        "下列说法正确的是",
        "1. 下列说法正确的是",
        "2. 已知 $f(x)=3$ 成立",
    ]
    assert result["questions"][1]["options"] == ["A. 丙", "B. 丁"]


async def test_pdf_extract_still_drops_identical_vision_duplicate_of_local(
    monkeypatch, tmp_path
):
    """同页同题干同选项的视觉重抽件仍被丢弃(本地直抽是权威版本)。"""

    pages = [
        _page_text(
            1,
            "1. 下列说法正确的是",
            "A. 甲",
            "B. 乙",
            "2. 已知 \ue000 成立",
        )
    ]
    batch_returns = [
        [
            {
                "content": "1. 下列说法正确的是",
                "q_type": "single_choice",
                "options": ["A. 甲", "B. 乙"],
            },
            {"content": "2. 已知 $f(x)=3$ 成立", "q_type": "free_response"},
        ]
    ]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1"],
        batch_returns=batch_returns,
    )

    assert result["local_count"] == 1
    assert [question["content"] for question in result["questions"]] == [
        "下列说法正确的是",
        "2. 已知 $f(x)=3$ 成立",
    ]


async def test_pdf_extract_dedupes_vision_duplicate_across_page_batches(
    monkeypatch, tmp_path
):
    """降级按页批路径:跨页题被相邻两页批各抽一次 → 只保留一件(视觉题之间仍去重)。"""

    monkeypatch.setattr(worker_module, "PDF_PER_QUESTION_VISION", False)
    pages = [
        _page_text(1, "1. 已知 \ue000 跨页题"),
        _page_text(2, "1. 已知 \ue001 续行"),
    ]
    duplicate = {
        "content": "1. 已知函数 $f(x)$ 在区间上的跨页题",
        "q_type": "free_response",
    }
    batch_returns = [[dict(duplicate)], [dict(duplicate)]]

    _, result = await _run(
        monkeypatch,
        tmp_path,
        pages=pages,
        images=[b"page-1", b"page-2"],
        batch_returns=batch_returns,
    )

    assert len(result["questions"]) == 1
