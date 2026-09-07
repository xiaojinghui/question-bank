import os
import io
from datetime import datetime
from typing import List, Optional
from motor.motor_asyncio import AsyncIOMotorClient
from bson import Binary, ObjectId
from PIL import Image
from pydantic import BaseModel, Field

class QuestionModel(BaseModel):
    subject: str
    content: str
    tags: List[str] = []
    raw_image: Optional[bytes] = None
    ai_analysis: dict = {}
    mastery: int = 0
    created_at: datetime = Field(default_factory=datetime.utcnow)
    next_review: datetime = Field(default_factory=datetime.utcnow)

class DBManager:
    def __init__(self, connection_string: str):
        # Azure Cosmos DB 推荐关闭 retryWrites，并设置较大的连接超时
        self.client = AsyncIOMotorClient(
            connection_string,
            serverSelectionTimeoutMS=5000,
            retryWrites=False
        )
        self.db = self.client.get_database("MistakeBook")
        self.collection = self.db.get_collection("Questions")

    async def save_question(self, question: QuestionModel):
        # 压缩图片逻辑
        if question.raw_image:
            img = Image.open(io.BytesIO(question.raw_image))
            # 转换为 RGB 以支持 JPEG 压缩
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            
            output = io.BytesIO()
            # 限制最大宽度为 1280px，质量 85
            img.thumbnail((1280, 1280))
            img.save(output, format="JPEG", quality=85, optimize=True)
            question.raw_image = Binary(output.getvalue())

        doc = question.dict()
        result = await self.collection.insert_one(doc)
        return str(result.inserted_id)

    async def get_questions(self, subject: Optional[str] = None, tag: Optional[str] = None):
        query = {}
        if subject:
            query["subject"] = subject
        if tag:
            query["tags"] = tag
        
        cursor = self.collection.find(query).sort("created_at", -1)
        questions = await cursor.to_list(length=100)
        for q in questions:
            q["_id"] = str(q["_id"])
        return questions

    async def get_subjects(self):
        return await self.collection.distinct("subject")
