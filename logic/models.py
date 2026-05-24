from sqlalchemy import Column, String, Boolean, Integer, ForeignKey, Text, JSON, DateTime, func, Enum, Numeric
from sqlalchemy.orm import relationship, declarative_base
from sqlalchemy.dialects.postgresql import UUID, JSONB
import uuid
import enum

Base = declarative_base()

class QuestionStatus(enum.Enum):
    PENDING = "pending"
    PUBLISHED = "published"
    DEPRECATED = "deprecated"

class Subject(Base):
    __tablename__ = 'subjects'
    id = Column(Integer, primary_key=True)
    name = Column(String(50), unique=True, nullable=False)

class Question(Base):
    __tablename__ = 'questions'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subject_id = Column(Integer, ForeignKey('subjects.id'))
    parent_id = Column(UUID(as_uuid=True), ForeignKey('questions.id'), nullable=True)
    is_composite = Column(Boolean, default=False)
    semantic_fingerprint = Column(String(255), index=True)
    tags = Column(JSONB)  # List of strings: ["知识点1", "知识点2"]
    metadata = Column(JSONB) # Store grade, semester, year, etc.
    difficulty = Column(Integer)
    
    # Relationships
    children = relationship("Question", backref="parent", remote_side=[id])
    versions = relationship("QuestionVersion", back_populates="question")
    current_version_id = Column(UUID(as_uuid=True), nullable=True)

class QuestionVersion(Base):
    __tablename__ = 'question_versions'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    question_id = Column(UUID(as_uuid=True), ForeignKey('questions.id'))
    stem = Column(Text, nullable=False)
    options = Column(JSONB)  # {"A": "...", "B": "..."}
    answer = Column(Text)
    analysis = Column(Text)
    score = Column(Numeric(precision=5, scale=2))
    version_number = Column(Integer, default=1)
    status = Column(Enum(QuestionStatus), default=QuestionStatus.PENDING)
    created_at = Column(DateTime, server_default=func.now())
    
    question = relationship("Question", back_populates="versions")
    media = relationship("MediaResource", back_populates="version")

class MediaResource(Base):
    __tablename__ = 'media_resources'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    version_id = Column(UUID(as_uuid=True), ForeignKey('question_versions.id'))
    oss_key = Column(String(255))
    resource_type = Column(String(20)) # IMAGE, AUDIO
    position_tag = Column(String(50)) # e.g., {{img_1}}

    version = relationship("QuestionVersion", back_populates="media")
