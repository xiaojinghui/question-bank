from sqlalchemy.orm import Session
from .models import Question, QuestionVersion, Subject
from .processor import TextProcessor
import uuid

def save_parsed_data(db: Session, metadata: dict, questions: list):
    """
    保存 AI 解析后的完整数据
    """
    subject_name = metadata.get("subject", "数学")
    subject = db.query(Subject).filter(Subject.name == subject_name).first()
    if not subject:
        subject = Subject(name=subject_name)
        db.add(subject)
        db.commit()
        db.refresh(subject)

    results = []
    for q_data in questions:
        stem = q_data.get("stem", "")
        # 生成语义指纹以查重
        fingerprint = TextProcessor.generate_fingerprint(stem)
        
        # 1. 查找是否存在同指纹题目
        existing_q = db.query(Question).filter(
            Question.semantic_fingerprint == fingerprint,
            Question.subject_id == subject.id
        ).first()

        if existing_q:
            # 2. 存在则增加新版本
            max_v = db.query(QuestionVersion).filter(
                QuestionVersion.question_id == existing_q.id
            ).order_by(QuestionVersion.version_number.desc()).first()
            new_v_num = (max_v.version_number + 1) if max_v else 1
            
            new_version = QuestionVersion(
                question_id=existing_q.id,
                stem=stem,
                options=q_data.get("options", {}),
                answer=q_data.get("answer", ""),
                version_number=new_v_num
            )
            db.add(new_version)
            db.commit()
            results.append({"id": existing_q.id, "action": "new_version"})
        else:
            # 3. 不存在则新建题目和版本 1
            new_q = Question(
                subject_id=subject.id,
                semantic_fingerprint=fingerprint,
                metadata=metadata
            )
            db.add(new_q)
            db.flush()
            
            new_v = QuestionVersion(
                question_id=new_q.id,
                stem=stem,
                options=q_data.get("options", {}),
                answer=q_data.get("answer", ""),
                version_number=1
            )
            db.add(new_v)
            db.commit()
            results.append({"id": new_q.id, "action": "created"})
            
    return results
