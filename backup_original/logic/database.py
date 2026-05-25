import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from .models import Base

# 获取 Neon 数据库连接字符串
# 格式: postgresql://user:password@ep-xxx.neon.tech/neondb
DATABASE_URL = os.environ.get("DATABASE_URL")

# 兜底使用 SQLite (仅用于本地开发)
if not DATABASE_URL:
    DATABASE_URL = "sqlite:///./test_paper.db"
elif DATABASE_URL.startswith("postgres://"):
    # 兼容某些环境将 postgres:// 作为前缀的情况
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
