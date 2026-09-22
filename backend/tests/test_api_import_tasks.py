from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.models.import_task import ImportTask
from app.models.user import User


async def test_create_import_tasks_accepts_pdf(client, db_session, tmp_path, monkeypatch):
    user = User(
        username="pdf-importer",
        full_name="PDF Importer",
        hashed_password=get_password_hash("s3cret"),
        is_active=True,
        is_superuser=False,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    monkeypatch.setattr(settings, "UPLOAD_DIR", tmp_path)

    response = await client.post(
        "/api/v1/imports?mode=extract",
        headers={"Authorization": f"Bearer {create_access_token(subject=user.id)}"},
        files={"files": ("math.pdf", b"%PDF-1.4 fake", "application/pdf")},
    )

    assert response.status_code == 200
    assert response.json()[0]["original_filename"] == "math.pdf"
    task = (await db_session.execute(select(ImportTask))).scalar_one()
    assert task.file_type == "pdf"
    assert task.source == "batch_upload"
    assert Path(task.file_path).read_bytes() == b"%PDF-1.4 fake"
