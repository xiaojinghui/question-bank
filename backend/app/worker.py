import asyncio
import logging
import json
import re
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional
from sqlalchemy import select, update, func, text
from sqlalchemy.ext.asyncio import AsyncSession

# Add backend directory to path so we can import app modules
sys.path.append(str(Path(__file__).parent.parent))

from app.db.session import SessionLocal
from app.core.config import get_db_url, is_configured
from app.models.import_task import ImportTask, ImportTaskStatus
from app.models.question import QuestionStatus
from app.models.user import User
from app.services.doc_processor import doc_processor
from app.services.embedding import reload_embedding_function
from app.services.importing.contracts import ImportDefaults
from app.services.importing.ingest import FigureImage
from app.services.importing.normalize import question_importer
from app.services.importing import text_layer

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


PDF_BATCH_SIZE = 3
# 含公式/题图题的视觉批大小(仅**降级路径**使用:`PDF_PER_QUESTION_VISION=False`、无文本层
# 扫描件、solve 模式)。主路径是逐题精抽,见 `PDF_PER_QUESTION_VISION`。
PDF_FALLBACK_BATCH_SIZE = 1

# 逐题精抽(主路径):用文本层的题号切块得到精准题边界,把每道含公式/题图的题单独裁剪成
# 一张题图,1 题 1 次视觉调用,而不是整页 3 页/批盲抓(样本「专题07 函数.pdf」14 页 60 题,
# 整页批只抓 8 题)。逐题送图时模型每次只需读一道题,识别精度与 token 都更可控。
PDF_PER_QUESTION_VISION = True


def _pdf_page_batches(page_count: int) -> list[list[int]]:
    return [
        list(range(start, min(start + PDF_BATCH_SIZE, page_count)))
        for start in range(0, page_count, PDF_BATCH_SIZE)
    ]


def _pdf_page_batches_for_pages(
    page_indices: list[int], *, batch_size: int = PDF_FALLBACK_BATCH_SIZE
) -> list[list[int]]:
    """把给定的页索引(0 起)按批切分,供视觉兜底按批送图。

    兜底页在文档里可能不连续(只有公式密集题/含图题所在的页才下沉视觉模型),故按
    给定顺序切批,而不是按页码区间枚举全部页。批大小默认 :data:`PDF_FALLBACK_BATCH_SIZE`。
    """

    return [
        list(page_indices[start:start + batch_size])
        for start in range(0, len(page_indices), batch_size)
    ]


# 去重键:剥掉题号、空白与 LaTeX/Markdown 标记后比对,用于丢弃视觉模型在兜底页上重抽的
# 纯文字题(同页既走了本地直抽、又因页内其它公式题走了视觉兜底)。过短题干不参与,避免误删。
STEM_KEY_MIN_LENGTH = 8
_LEADING_NUMBER_RE = re.compile(r"^\s*[（(]?\s*(\d{1,2})\s*[)）.．、]")
_STEM_STRIP_RE = re.compile(r'[\s\\$*`_{}\[\]()（）【】“”‘’"、]+')


def _stem_key(content: Optional[str]) -> str:
    text = _LEADING_NUMBER_RE.sub("", (content or "").strip(), count=1)
    return _STEM_STRIP_RE.sub("", text)


def _question_digest(question: dict) -> Optional[str]:
    """去重指纹 = 归一化题干 + 选项指纹;题干过短(< ``STEM_KEY_MIN_LENGTH``)不参与去重。

    只比对题干会误删不同题:公共题干(「下列说法正确的是」)配不同选项是两道不同的题,
    故选项按序一起入指纹(同一题在本地/视觉两条通道下选项文本一致)。
    """

    stem = _stem_key(question.get("content"))
    if len(stem) < STEM_KEY_MIN_LENGTH:
        return None
    options = question.get("options") or []
    return f"{stem}||opts:{','.join(_stem_key(str(option)) for option in options)}"


def _leading_number(content: Optional[str]) -> int:
    """题干里保留的题号;模型未保留时返回 0。"""

    match = _LEADING_NUMBER_RE.match((content or "").strip())
    return int(match.group(1)) if match else 0


async def _question_images(
    file_path: Path,
    block,
    pdf_doc,
    *,
    bounds: Optional[tuple] = None,
    bounds_by_page: Optional[dict[int, tuple[float, float]]] = None,
) -> list[bytes]:
    """单题送图:单页题块裁一张题图,跨页题块按页两段裁剪竖拼成一张题图。

    ``bounds`` 为单页题的同页相邻题文本行边界(``text_layer.question_vertical_bounds``),
    ``bounds_by_page`` 为跨页题按页的同类边界
    (``text_layer.question_vertical_bounds_by_page``),都把留白收紧到题间距内,避免题图
    切入上/下一题。

    裁剪/拼图失败或结果为空时不漏抽:退化为该题涉及的整页送图(题图随之送)。
    """

    pages = block.pages
    if len(pages) == 1:
        try:
            crop = await asyncio.to_thread(
                text_layer.render_question_image, file_path, block, bounds=bounds
            )
        except Exception as exc:  # 裁剪失败不该让整题漏抽,退化为整页送图
            logger.warning(
                "PDF import: question crop failed (page %s): %s", pages, exc
            )
            crop = b""
        if crop:
            return [crop]
    elif len(pages) > 1:
        try:
            crop = await asyncio.to_thread(
                text_layer.render_cross_page_image,
                file_path,
                block,
                bounds_by_page=bounds_by_page,
            )
        except Exception as exc:  # 拼图失败同样退化为整页送图,不整题漏抽
            logger.warning(
                "PDF import: cross-page question stitching failed (pages %s): %s; "
                "falling back to full page images",
                pages,
                exc,
            )
            crop = b""
        if crop:
            return [crop]
    return [
        pdf_doc.images[page - 1]
        for page in pages
        if 0 < page <= len(pdf_doc.images)
    ]


def _block_figures_by_page(
    block,
    figure_regions: dict[int, list],
    figures_by_page: dict[int, list[FigureImage]],
) -> dict[int, list[FigureImage]]:
    """题块命中的题图(bbox 重叠),按 0 起页索引分组,随该题的题图一起送模型。

    题图区域来自 ``locate_figure_regions``,与 ingest 裁剪题图时调用完全一致,故可按页内
    顺序与 ``pdf_doc.figures`` 一一对应;数量对不上(理论上不会)时不上送,避免张冠李戴
    ——题图本身也已包含在题块裁剪图里。

    重叠判据按页取该页文本行的 bbox 并集:跨页题块的行分布在不同页,跨页并集没有几何
    意义(会误配整页题图)。
    """

    grouped: dict[int, list[FigureImage]] = {}
    for page in block.pages:
        regions = figure_regions.get(page, [])
        figures = figures_by_page.get(page - 1, [])
        if len(regions) != len(figures):
            continue
        box = text_layer.union_bbox(
            line.bbox for line in block.lines if line.page == page
        )
        if box == (0.0, 0.0, 0.0, 0.0):
            continue
        hits = [
            figure
            for region, figure in zip(regions, figures)
            if text_layer.rects_overlap(box, region)
        ]
        if hits:
            grouped[page - 1] = hits
    return grouped


async def _extract_pdf_batch(
    *,
    file_path: Path,
    db: AsyncSession,
    task_id: str,
    filename: str,
    mode: str,
    subject_id: Optional[int],
    images: list[bytes],
    page_numbers: list[int],
    figures_by_page: dict[int, list[FigureImage]] | None = None,
) -> tuple[list[dict], list[dict]]:
    figures_by_page = figures_by_page or {}
    # 题图按 0 起页索引分组,自适应降批时按 page_numbers 子集自动重算,无需手工切分。
    batch_figures = [
        figure for index in page_numbers for figure in figures_by_page.get(index, [])
    ]
    try:
        result = await doc_processor.process_pdf(
            file_path,
            db,
            task_id=task_id,
            mode=mode,
            subject_id=subject_id,
            images=images,
            figures=batch_figures,
            filename=filename,
        )
        return result.get("questions", []), []
    except Exception as exc:
        if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
            raise

        if len(images) == 1:
            return [], [{"pages": page_numbers, "error": str(exc)}]

        split_at = (len(images) + 1) // 2
        left_questions, left_failures = await _extract_pdf_batch(
            file_path=file_path,
            db=db,
            task_id=task_id,
            filename=filename,
            mode=mode,
            subject_id=subject_id,
            images=images[:split_at],
            page_numbers=page_numbers[:split_at],
            figures_by_page=figures_by_page,
        )
        right_questions, right_failures = await _extract_pdf_batch(
            file_path=file_path,
            db=db,
            task_id=task_id,
            filename=filename,
            mode=mode,
            subject_id=subject_id,
            images=images[split_at:],
            page_numbers=page_numbers[split_at:],
            figures_by_page=figures_by_page,
        )
        return left_questions + right_questions, left_failures + right_failures


async def _extract_pdf_questions(
    *,
    file_path: Path,
    db: AsyncSession,
    task_id: str,
    filename: str,
    mode: str,
    subject_id: Optional[int],
    on_progress: Optional[Callable[[int, int, int, list[dict]], Awaitable[None]]] = None,
) -> dict:
    """PDF 导入编排:文本层题号切块 → 逐题精抽(主路径) + 整页视觉兜底(降级)。

    主路径用 ``text_layer.split_questions`` 得到每题的精准边界,把含公式/题图的题单独
    裁剪成一张题图,1 题 1 次视觉调用(``PDF_PER_QUESTION_VISION``),取代「整页 3 页/批
    盲抓」——样本「专题07 函数.pdf」14 页 60 题整页批只抓 8 题。真正无公式无题图的纯文字
    题仍本地直抽(``text_layer.render_local_question``),不走 AI 调用。

    整页批仅保留给降级路径:``PDF_PER_QUESTION_VISION=False``、无文本层(扫描件)或
    solve 模式,批大小与改造前一致。本地题与视觉题同构,统一走 ``normalize.py`` 单一漏斗。
    """
    pdf_doc = await doc_processor.ingest_pdf(file_path, task_id=task_id, db=db)
    if not pdf_doc.images:
        raise ValueError("PDF does not contain any pages")

    # 题图按 0 起页索引分组,供每批随页图一起送模型。
    figures_by_page: dict[int, list[FigureImage]] = {}
    for figure in pdf_doc.figures:
        figures_by_page.setdefault(figure.page - 1, []).append(figure)

    local_entries: list[tuple[tuple[int, int, int, int], dict]] = []
    # 本地题指纹 → 该题所在页(1 起)集合:用于「本地题 vs 同页视觉题」去重。
    local_digest_pages: dict[str, set[int]] = {}
    blocks: list = []
    vision_blocks: list = []
    fallback_page_numbers: set[int] = set()
    figure_regions: dict[int, list] = {}
    # 无文本层(扫描件)/ solve 模式 = 整篇视觉通道(legacy):批大小保持 PDF_BATCH_SIZE,
    # 与改造前一致;文本层兜底路径每批 1 页(见 PDF_FALLBACK_BATCH_SIZE)。
    legacy_vision = mode == "solve"

    if mode == "solve":
        # solve 模式需要模型作答,本地直抽只给题干,故整篇仍走视觉通道。
        fallback_page_numbers = set(range(len(pdf_doc.images)))
    else:
        page_texts = await asyncio.to_thread(text_layer.extract_text_layer, file_path)
        blocks = text_layer.split_questions(page_texts)
        figure_regions = text_layer.figure_regions_by_page(page_texts)
        if not blocks:
            # 无文本层(扫描件)或无题号锚点:整篇交回视觉通道,不回退改造前能力。
            fallback_page_numbers = set(range(len(pdf_doc.images)))
            legacy_vision = True
        else:
            for page_text in page_texts:
                if page_text.page - 1 >= len(pdf_doc.images):
                    continue
                # 页内无文本(扫描页)→ 该页整页下沉视觉模型:文本层给不出题边界。
                if not any(line.text.strip() for line in page_text.lines):
                    fallback_page_numbers.add(page_text.page - 1)
            for block in blocks:
                has_figure = text_layer.block_has_figure(block, figure_regions)
                if text_layer.classify(block, has_figure=has_figure) != text_layer.LOCAL:
                    # 含公式/题图 → 逐题精抽(主路径),题块边界来自题号切块。
                    vision_blocks.append(block)
                    continue
                # 真正无公式无题图的纯文字题:本地直抽,不走 AI(解决视觉模型漏抽)。
                question = text_layer.render_local_question(block)
                if not question:
                    continue
                digest = _question_digest(question)
                if digest is not None:
                    local_digest_pages.setdefault(digest, set()).update(
                        block.pages or [block.pages[0] if block.pages else 1]
                    )
                local_entries.append(
                    (
                        (
                            block.pages[0] if block.pages else 1,
                            0,
                            block.number or 0,
                            len(local_entries),
                        ),
                        question,
                    )
                )
            if vision_blocks and not PDF_PER_QUESTION_VISION:
                # 逐题精抽关闭(降级):视觉题所在页整体按页批送图,与改造前一致。
                for block in vision_blocks:
                    for page in block.pages:
                        fallback_page_numbers.add(page - 1)

    local_questions = [question for _, question in local_entries]
    accepted_vision: list[tuple[tuple[int, int, int, int], dict]] = []
    seen_vision_digests: set[str] = set()
    failed_batches: list[dict] = []

    def _accept_vision(
        batch_questions: list[dict], *, pages: set[int], first_page: int
    ) -> None:
        """视觉题并入结果,并丢弃重复件。

        重复判定用「题干 + 选项」指纹,分两级:

        - 本地题优先:同指纹的本地题落在本批页集合内 → 丢弃视觉重抽件(本地直抽是权威版);
        - 视觉题之间:同指纹(不看页码)只保留先到的一件 —— 跨页题在相邻页批里会被重抽,
          靠这一级去重(页批的 ``first_page`` 是批首页,不能当题所在页用)。

        排序键 = (页码, 有无题号, 题号, 落库序):模型未保留题号的题排在同页有题号的题
        之后,保证落库顺序按「页序 + 题号」稳定;同键按并入先后稳定排序。
        """

        for question in batch_questions:
            digest = _question_digest(question)
            if digest is not None:
                local_pages = local_digest_pages.get(digest)
                if local_pages and local_pages & pages:
                    logger.info(
                        "PDF import: drop vision question duplicate of local question "
                        "(pages %s)",
                        sorted(local_pages & pages),
                    )
                    continue
                if digest in seen_vision_digests:
                    logger.info(
                        "PDF import: drop duplicate vision question (page %d)",
                        first_page,
                    )
                    continue
                seen_vision_digests.add(digest)
            number = _leading_number(question.get("content"))
            accepted_vision.append(
                (
                    (first_page, 0 if number else 1, number, len(accepted_vision)),
                    question,
                )
            )

    # 主路径 = 逐题精抽(1 题 1 次视觉调用);整页批仅在降级路径出现。
    per_question = bool(vision_blocks) and not legacy_vision and PDF_PER_QUESTION_VISION
    fallback_batches = _pdf_page_batches_for_pages(
        sorted(fallback_page_numbers),
        batch_size=PDF_BATCH_SIZE if legacy_vision else PDF_FALLBACK_BATCH_SIZE,
    )
    total_batches = (len(vision_blocks) if per_question else 0) + len(fallback_batches)

    if on_progress is not None:
        await on_progress(0, total_batches, len(local_questions), failed_batches)

    processed = 0
    if per_question:
        for block in vision_blocks:
            pages = block.pages
            first_page = pages[0] if pages else 1
            if len(pages) > 1:
                # 跨页题按页算上下硬边界,再两段裁剪竖拼成单张题图(逐题精抽语义不变)。
                images = await _question_images(
                    file_path,
                    block,
                    pdf_doc,
                    bounds_by_page={
                        page: text_layer.question_vertical_bounds_by_page(
                            block, blocks, page
                        )
                        for page in pages
                    },
                )
            else:
                images = await _question_images(
                    file_path,
                    block,
                    pdf_doc,
                    bounds=text_layer.question_vertical_bounds(block, blocks),
                )
            if images:
                batch_questions, batch_failures = await _extract_pdf_batch(
                    file_path=file_path,
                    db=db,
                    task_id=task_id,
                    filename=filename,
                    mode=mode,
                    subject_id=subject_id,
                    images=images,
                    page_numbers=[page - 1 for page in pages],
                    figures_by_page=_block_figures_by_page(
                        block, figure_regions, figures_by_page
                    ),
                )
                failed_batches.extend(batch_failures)
                _accept_vision(
                    batch_questions,
                    pages=set(block.pages) or {first_page},
                    first_page=first_page,
                )
            processed += 1
            if on_progress is not None:
                await on_progress(
                    processed,
                    total_batches,
                    len(local_questions) + len(accepted_vision),
                    failed_batches,
                )

    for page_numbers in fallback_batches:
        batch_questions, batch_failures = await _extract_pdf_batch(
            file_path=file_path,
            db=db,
            task_id=task_id,
            filename=filename,
            mode=mode,
            subject_id=subject_id,
            images=[pdf_doc.images[index] for index in page_numbers],
            page_numbers=page_numbers,
            figures_by_page=figures_by_page,
        )
        failed_batches.extend(batch_failures)
        _accept_vision(
            batch_questions,
            pages={index + 1 for index in page_numbers},
            first_page=page_numbers[0] + 1 if page_numbers else 1,
        )
        processed += 1
        if on_progress is not None:
            await on_progress(
                processed,
                total_batches,
                len(local_questions) + len(accepted_vision),
                failed_batches,
            )

    merged = sorted(local_entries + accepted_vision, key=lambda entry: entry[0])
    return {
        "task_id": task_id,
        "image_urls": pdf_doc.image_urls,
        "questions": [question for _, question in merged],
        "batch_count": total_batches,
        "failed_batches": failed_batches,
        "local_count": len(local_questions),
    }


async def _write_pdf_progress(
    db: AsyncSession,
    task: ImportTask,
    *,
    batch: int,
    total_batches: int,
    questions_so_far: int,
    failed_batches: list[dict],
) -> None:
    task.result_summary = json.dumps(
        {
            "stage": "processing",
            "batch": batch,
            "total_batches": total_batches,
            "questions_so_far": questions_so_far,
            "failed_batches": failed_batches,
        },
        ensure_ascii=False,
    )
    task.updated_at = datetime.now(timezone.utc)
    db.add(task)
    await db.commit()
    await db.refresh(task)


async def process_task(db: AsyncSession, task: ImportTask):
    try:
        logger.info(f"Starting task {task.id} ({task.file_type}): {task.original_filename}")
        
        # Update status to PROCESSING
        task.status = ImportTaskStatus.PROCESSING
        task.updated_at = datetime.now(timezone.utc)
        db.add(task)
        await db.commit()
        await db.refresh(task)
        logger.info(f"Task {task.id} status updated to PROCESSING")
        
        # Process file
        file_path = Path(task.file_path)
        if not file_path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        # Resolve subject up-front so knowledge-point retrieval can be subject-scoped.
        subject_id = None
        if task.user_id:
            user_stmt = select(User).where(User.id == task.user_id)
            user_result = await db.execute(user_stmt)
            user = user_result.scalar_one_or_none()
            if user:
                subject_id = user.last_active_subject_id or user.subject_id

        result = None
        pdf_failed_batches = []
        pdf_batch_count = None
        if task.file_type == 'docx':
            import uuid
            proc_task_id = str(uuid.uuid4())
            result = await doc_processor.process_docx(file_path, db=db, task_id=proc_task_id, mode=task.mode or "extract", subject_id=subject_id)
        elif task.file_type == 'markdown':
            content = file_path.read_text(encoding='utf-8')
            import uuid
            proc_task_id = str(uuid.uuid4())
            result = await doc_processor.process_markdown(content, db=db, filename=task.original_filename, task_id=proc_task_id, mode=task.mode or "extract", subject_id=subject_id)
        elif task.file_type == 'pdf':
            import uuid
            proc_task_id = str(uuid.uuid4())
            async def _progress(
                batch: int,
                total_batches: int,
                questions_so_far: int,
                failed_batches: list[dict],
            ) -> None:
                await _write_pdf_progress(
                    db,
                    task,
                    batch=batch,
                    total_batches=total_batches,
                    questions_so_far=questions_so_far,
                    failed_batches=failed_batches,
                )

            result = await _extract_pdf_questions(
                file_path=file_path,
                db=db,
                task_id=proc_task_id,
                filename=task.original_filename,
                mode=task.mode or "extract",
                subject_id=subject_id,
                on_progress=_progress,
            )
            pdf_batch_count = result.get("batch_count") or 0
            pdf_failed_batches = result.get("failed_batches") or []

        if result:
            # Save questions via the shared importer (same path as /questions/batch-legacy).
            questions_data = result.get("questions", [])
            defaults = ImportDefaults(
                subject_id=subject_id,
                status=QuestionStatus.PENDING,
                source=task.original_filename,
            )
            report = await question_importer.import_batch(
                db,
                questions_data,
                user_id=task.user_id,
                import_task_id=task.id,
                defaults=defaults,
            )

            result_summary = {
                "count": report.saved_count,
                "failed": report.failed_count,
                "proc_task_id": result.get("task_id"),
            }
            if task.file_type == "pdf":
                result_summary.update(
                    {
                        "stage": "completed",
                        "batch": pdf_batch_count,
                        "total_batches": pdf_batch_count,
                        "questions_so_far": len(questions_data),
                        "failed_batches": pdf_failed_batches,
                        "local_count": result.get("local_count", 0),
                    }
                )
            task.result_summary = json.dumps(result_summary, ensure_ascii=False)
            task.status = ImportTaskStatus.COMPLETED
            logger.info(
                f"Task {task.id} completed. Saved {report.saved_count} questions, "
                f"{report.failed_count} skipped (un-adaptable)."
            )
        else:
            task.status = ImportTaskStatus.FAILED
            task.error_message = "No result from processor"
            logger.error(f"Task {task.id} failed: No result")
            
    except Exception as e:
        logger.error(f"Error processing task {task.id}: {e}", exc_info=True)
        task.status = ImportTaskStatus.FAILED
        task.error_message = str(e)

        if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            logger.critical("Quota exceeded (429), stopping worker...")
            raise SystemExit(1)
    finally:
        task.updated_at = datetime.now(timezone.utc)
        await db.commit()

async def wait_for_schema() -> None:
    """Block until the database schema has been migrated.

    ``is_configured()`` only tells us a database URL exists — the tables may not
    be there yet because migrations run in a *different* process (the backend
    entrypoint / the setup wizard) and can still be in progress. Probing a core
    table here prevents the worker from querying (and erroring on) tables that
    have not been created yet.
    """
    while True:
        try:
            async with SessionLocal() as db:
                await db.execute(text("SELECT 1 FROM import_tasks LIMIT 1"))
            return
        except Exception:
            logger.info("Worker: waiting for database schema (migrations)...")
            await asyncio.sleep(5)


async def _heartbeat(db: AsyncSession, stage: str, detail: str = "") -> None:
    """写 worker 启动阶段心跳到 system_settings，供 API 层诊断。

    心跳失败（如 DB 未就绪）不抛异常——诊断本身不能影响 worker 生命周期。
    """
    try:
        from app.crud.crud_system_setting import system_setting
        from app.schemas.system_setting import SystemSettingCreate

        existing = await system_setting.get_by_key(db, "WORKER_HEARTBEAT")
        value = f"{stage}|{detail}|{int(time.time())}"
        if existing:
            existing.value = value
            db.add(existing)
        else:
            await system_setting.create(
                db, obj_in=SystemSettingCreate(
                    key="WORKER_HEARTBEAT", value=value,
                    description="worker startup heartbeat for diagnostics",
                )
            )
        await db.commit()
    except Exception as exc:
        logger.warning(f"heartbeat write failed ({stage}): {exc}")


async def worker():
    logger.info("Worker started, initializing...")
    # 直打 stderr，确保 HF 容器日志一定能看到（绕过 logging 缓冲）。
    print("[worker] Worker started, initializing...", file=sys.stderr, flush=True)

    # 最早阶段心跳：只要 worker() 被执行，就尝试写（DB 未 ready 时静默跳过）。
    try:
        async with SessionLocal() as db:
            await _heartbeat(db, "worker_started")
    except Exception:
        pass

    # In a packaged desktop build the worker is spawned before the first-run
    # setup wizard has picked a database. Wait until the app is configured
    # before touching the DB or the embedding model.
    while not is_configured():
        logger.info("Worker: database not configured yet, waiting for setup...")
        print("[worker] db not configured yet, waiting...", file=sys.stderr, flush=True)
        await asyncio.sleep(5)

    # A configured URL does not guarantee the schema exists yet: migrations may
    # still be running in another process. Wait for the tables before touching
    # the DB or the embedding model (which reads ``system_settings``).
    await wait_for_schema()
    print("[worker] schema ready, entering main loop...", file=sys.stderr, flush=True)
    async with SessionLocal() as db:
        await _heartbeat(db, "schema_ready")

    # Initialize Embedding Function
    try:
        await reload_embedding_function()
        logger.info("Embedding function initialized.")
    except Exception as e:
        logger.error(f"Failed to initialize embedding function: {e}")
    async with SessionLocal() as db:
        await _heartbeat(db, "embedding_ready")

    logger.info("Worker waiting for tasks...")
    async with SessionLocal() as db:
        await _heartbeat(db, "main_loop")
    # SQLite does not support ``SELECT ... FOR UPDATE SKIP LOCKED``. In the
    # single-writer SQLite (desktop) case there is only one worker anyway, so
    # row-level locking is unnecessary; on MySQL we keep SKIP LOCKED so multiple
    # workers can pull tasks concurrently without contention.
    use_row_lock = not get_db_url().startswith("sqlite")
    while True:
        async with SessionLocal() as db:
            try:
                # SKIP LOCKED query
                stmt = select(ImportTask).where(
                    ImportTask.status == ImportTaskStatus.PENDING,
                    ImportTask.source == "batch_upload"
                )\
                    .order_by(ImportTask.created_at)\
                    .limit(1)
                if use_row_lock:
                    stmt = stmt.with_for_update(skip_locked=True)
                
                result = await db.execute(stmt)
                task = result.scalar_one_or_none()
                
                if task:
                    await process_task(db, task)
                else:
                    await db.commit()
                    await asyncio.sleep(10)
            except Exception as e:
                logger.error(f"Worker loop error: {e}")
                await asyncio.sleep(5)

def main():
    """Blocking entry point. Importable so the packaged desktop launcher can run
    the worker in a child process (see the packaging plan)."""
    asyncio.run(worker())


if __name__ == "__main__":
    main()
