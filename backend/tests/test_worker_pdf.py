"""PDF 异步导入的分批、自适应降批与「本地直抽 + 视觉兜底」编排。"""

from pathlib import Path
from types import SimpleNamespace

import pytest

import app.worker as worker_module
from app.services.importing import text_layer as text_layer_module
from app.services.importing.ingest import CanonicalDoc, FigureImage
from app.worker import (
    PDF_BATCH_SIZE,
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
    async def _ingest(file_path, *, task_id):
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
            process_pdf=_record_process_pdf(record, batch_returns),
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
