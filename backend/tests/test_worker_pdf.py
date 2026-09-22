"""PDF 异步导入的分批与自适应降批。"""

from types import SimpleNamespace

import app.worker as worker_module
from app.worker import PDF_BATCH_SIZE, _extract_pdf_batch, _pdf_page_batches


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
