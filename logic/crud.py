from sqlalchemy.orm import Session
from .models import Question, QuestionVersion, QuestionStatus
from .processor import TextProcessor
import uuid

def save_question(db: Session, question_data: dict, subject_id: int):
    """
    核心保存逻辑：
    1. 生成指纹
    2. 查找是否存在相同指纹的题目
    3. 如果存在，添加新版本
    4. 如果不存在，创建新题目和版本1
    """
    stem = question_data.get("stem", "")
    fingerprint = TextProcessor.generate_fingerprint(stem)
    
    # 查找相同指纹的题目
    existing_question = db.query(Question).filter(
        Question.semantic_fingerprint == fingerprint,
        Question.subject_id == subject_id
    ).first()
    
    if existing_question:
        # 添加新版本
        # 获取当前最高版本号
        max_v = db.query(QuestionVersion).filter(
            QuestionVersion.question_id == existing_question.id
        ).order_by(QuestionVersion.version_number.desc()).first()
        
        new_v_num = (max_v.version_number + 1) if max_v else 1
        
        new_version = QuestionVersion(
            question_id=existing_question.id,
            stem=stem,
            options=question_data.get("options", {}),
            answer=question_data.get("answer", ""),
            analysis=question_data.get("analysis", ""),
            version_number=new_v_num,
            status=QuestionStatus.PENDING
        )
        db.add(new_version)
        db.commit()
        db.refresh(new_version)
        return {"action": "new_version", "question_id": existing_question.id, "version_id": new_version.id}
    else:
        # 创建新题目
        new_question = Question(
            subject_id=subject_id,
            semantic_fingerprint=fingerprint,
            is_composite=False # 默认非复合
        )
        db.add(new_question)
        db.flush() # 获取 ID
        
        new_version = QuestionVersion(
            question_id=new_question.id,
            stem=stem,
            options=question_data.get("options", {}),
            answer=question_data.get("answer", ""),
            analysis=question_data.get("analysis", ""),
            version_number=1,
            status=QuestionStatus.PENDING
        )
        db.add(new_version)
        new_question.current_version_id = new_version.id
        
        db.commit()
        db.refresh(new_question)
        return {"action": "created", "question_id": new_question.id, "version_id": new_version.id}
