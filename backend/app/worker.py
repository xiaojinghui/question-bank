import asyncio
import logging
import json
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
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

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


PDF_BATCH_SIZE = 3


def _pdf_page_batches(page_count: int) -> list[list[int]]:
    return [
        list(range(start, min(start + PDF_BATCH_SIZE, page_count)))
        for start in range(0, page_count, PDF_BATCH_SIZE)
    ]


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
            pdf_doc = await doc_processor.ingest_pdf(
                file_path, task_id=proc_task_id, db=db
            )
            if not pdf_doc.images:
                raise ValueError("PDF does not contain any pages")

            batches = _pdf_page_batches(len(pdf_doc.images))
            pdf_batch_count = len(batches)
            # 题图按 0 起页索引分组,供每批随页图一起送模型。
            figures_by_page: dict[int, list[FigureImage]] = {}
            for figure in pdf_doc.figures:
                figures_by_page.setdefault(figure.page - 1, []).append(figure)
            extracted_questions = []
            await _write_pdf_progress(
                db,
                task,
                batch=0,
                total_batches=pdf_batch_count,
                questions_so_far=0,
                failed_batches=pdf_failed_batches,
            )

            for batch_number, page_numbers in enumerate(batches, start=1):
                batch_questions, batch_failures = await _extract_pdf_batch(
                    file_path=file_path,
                    db=db,
                    task_id=proc_task_id,
                    filename=task.original_filename,
                    mode=task.mode or "extract",
                    subject_id=subject_id,
                    images=[pdf_doc.images[index] for index in page_numbers],
                    page_numbers=page_numbers,
                    figures_by_page=figures_by_page,
                )
                extracted_questions.extend(batch_questions)
                pdf_failed_batches.extend(batch_failures)
                await _write_pdf_progress(
                    db,
                    task,
                    batch=batch_number,
                    total_batches=pdf_batch_count,
                    questions_so_far=len(extracted_questions),
                    failed_batches=pdf_failed_batches,
                )

            result = {
                "task_id": proc_task_id,
                "image_urls": pdf_doc.image_urls,
                "questions": extracted_questions,
            }
            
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
