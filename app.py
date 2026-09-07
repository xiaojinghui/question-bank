import streamlit as st
import asyncio
import os
import io
from PIL import Image
from logic.database import DBManager, QuestionModel
from logic.gemini_parser import GeminiParser
from dotenv import load_dotenv

load_dotenv()

# 配置页面
st.set_page_config(page_title="AI 智能错题本", layout="wide")

# 初始化组件
@st.cache_resource
def get_db():
    conn_str = os.getenv("COSMOS_DB_URL")
    if not conn_str:
        st.error("请在环境变量中配置 COSMOS_DB_URL")
        return None
    return DBManager(conn_str)

# 不再 cache parser，或者根据 model_name 进行缓存，以支持模型切换
def get_parser(model_name):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        st.error("请在环境变量中配置 GEMINI_API_KEY")
        return None
    return GeminiParser(api_key, model_name=model_name)

db = get_db()

st.title("📚 AI 智能错题本")
st.sidebar.header("管理面板")

# 模型选择
available_models = ["gemini-3-flash-preview", "gemini-2.5-flash", "gemini-3.1-flash-lite"]
selected_model = st.sidebar.selectbox("选择 AI 模型", available_models)
parser = get_parser(selected_model)

# 学科管理
default_subjects = ["语文", "数学", "英语"]
subjects = asyncio.run(db.get_subjects()) if db else []
all_subjects = sorted(list(set(default_subjects + subjects)))
selected_subject = st.sidebar.selectbox("选择学科", all_subjects)

new_subject = st.sidebar.text_input("新增学科")
if st.sidebar.button("添加"):
    if new_subject:
        # 简单处理：刷新即可显示在列表中
        st.rerun()

# 主界面：录入与浏览
tab1, tab2 = st.tabs(["题目入库", "错题回顾"])

with tab1:
    st.header(f"入库新题目 - {selected_subject}")
    uploaded_file = st.file_uploader("上传题目图片（支持单题或多题）", type=["jpg", "png", "jpeg"])
    
    if uploaded_file:
        image_bytes = uploaded_file.read()
        st.image(image_bytes, caption="上传预览", use_container_width=True)
        
        if st.button("开始 AI 识别"):
            with st.spinner("AI 正在解析题目并切分中..."):
                results = asyncio.run(parser.parse_question_image(image_bytes, selected_subject))
                
                for i, res in enumerate(results):
                    st.markdown(f"### 识别结果 #{i+1}")
                    col1, col2 = st.columns(2)
                    with col1:
                        content = st.text_area(f"题干 #{i+1}", value=res.get("content", ""), height=150)
                        tags_str = st.text_input(f"标签 #{i+1} (逗号隔开)", value=", ".join(res.get("tags", [])))
                    with col2:
                        answer = st.text_area(f"答案 #{i+1}", value=res.get("answer", ""), height=70)
                        analysis = st.text_area(f"解析 #{i+1}", value=res.get("analysis", ""), height=70)
                    
                    if st.button(f"确认存入数据库 #{i+1}"):
                        q = QuestionModel(
                            subject=selected_subject,
                            content=content,
                            tags=[t.strip() for t in tags_str.split(",") if t.strip()],
                            raw_image=image_bytes, # MVP 阶段直接存原图（已在 db 层压缩）
                            ai_analysis={"answer": answer, "analysis": analysis}
                        )
                        qid = asyncio.run(db.save_question(q))
                        st.success(f"已存入数据库，ID: {qid}")

with tab2:
    st.header(f"{selected_subject} 错题列表")
    if db:
        questions = asyncio.run(db.get_questions(subject=selected_subject))
        for q in questions:
            with st.expander(f"题目：{q['content'][:50]}..."):
                if q.get("raw_image"):
                    st.image(q["raw_image"], use_container_width=True)
                st.write("**解析：**", q.get("ai_analysis", {}).get("analysis", "暂无"))
                st.write("**答案：**", q.get("ai_analysis", {}).get("answer", "暂无"))
                st.info(f"标签: {', '.join(q.get('tags', []))}")
                st.caption(f"录入时间: {q['created_at']}")
