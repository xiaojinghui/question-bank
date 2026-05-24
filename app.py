import gradio as gr
import pandas as pd
import os
import json
from logic.parser import PDFParser, MetadataExtractor
from logic.gemini_parser import GeminiParser
from logic.processor import TextProcessor
from logic.database import SessionLocal
from logic.crud import save_parsed_data

def process_paper(file, engine_type, subject, api_key_manual, model_name):
    if file is None:
        return None, None, None, "请先上传文件", gr.update(visible=False)
    
    api_key = os.environ.get("GEMINI_API_KEY") or api_key_manual
    
    try:
        questions = []
        metadata = {}
        
        if engine_type == "Gemini AI 解析":
            if not api_key: return None, None, None, "❌ 错误：未输入 Key", gr.update(visible=False)
            ai_parser = GeminiParser(api_key, model_name, subject)
            metadata, questions = ai_parser.parse_pdf(file.name)
        else:
            parser = PDFParser(file.name, media_dir="media_cache")
            questions = parser.parse()
            first_content = questions[0].get('content', '') if questions else ""
            metadata = MetadataExtractor.extract(os.path.basename(file.name), first_content)
        
        meta_df = pd.DataFrame([metadata])
        q_list = [{"页码": q.get('page', 1), "题号": q.get('title', '-'), "题干": q.get('stem', '')[:50]} for q in questions]
        q_df = pd.DataFrame(q_list)
        
        full_data = {"metadata": metadata, "questions": questions}
        json_str = json.dumps(full_data, ensure_ascii=False, indent=2)
        
        return meta_df, q_df, json_str, "✅ 解析完成！可以点击下方按钮存入数据库。", gr.update(visible=True)
    except Exception as e:
        return None, None, None, f"❌ 失败: {str(e)}", gr.update(visible=False)

def persist_to_db(json_data):
    if not json_data: return "无数据可存"
    try:
        data = json.loads(json_data)
        db = SessionLocal()
        save_parsed_data(db, data['metadata'], data['questions'])
        db.close()
        return "🚀 成功：数据已保存至 Neon 数据库！"
    except Exception as e:
        return f"❌ 数据库写入失败: {str(e)}"

env_key_exists = "GEMINI_API_KEY" in os.environ

with gr.Blocks(title="智能试卷 AI 工作台 v2.3") as demo:
    gr.Markdown("# 🤖 智能试卷 AI 解析工作台 v2.3 (Neon DB)")
    
    with gr.Row():
        with gr.Column(scale=1):
            file_input = gr.File(label="上传试卷 (PDF)")
            engine_radio = gr.Radio(["传统物理解析", "Gemini AI 解析"], label="解析引擎", value="Gemini AI 解析")
            subject_dropdown = gr.Dropdown(["自动识别", "语文", "数学", "英语"], label="学科专家模式", value="自动识别")
            api_key_input = gr.Textbox(label="API Key (可选覆盖)", type="password")
            model_dropdown = gr.Dropdown(["gemini-3-flash-preview", "gemini-2.5-flash", "gemini-3.1-flash-lite"], label="AI 模型选择", value="gemini-3.1-flash-lite")
            
            btn_parse = gr.Button("1. 开始深度解析", variant="primary")
            btn_save = gr.Button("2. 💾 确认无误，存入数据库", variant="secondary", visible=False)
        
        with gr.Column(scale=2):
            meta_output = gr.DataFrame(label="元数据")
            q_output = gr.DataFrame(label="题目预览")
            json_cache = gr.State() # 隐藏状态存储
            json_output = gr.Code(label="JSON 源码", language="json")
            status_output = gr.Textbox(label="操作日志")

    btn_parse.click(
        fn=process_paper,
        inputs=[file_input, engine_radio, subject_dropdown, api_key_input, model_dropdown],
        outputs=[meta_output, q_output, json_output, status_output, btn_save]
    ).then(lambda x: x, inputs=json_output, outputs=json_cache)

    btn_save.click(
        fn=persist_to_db,
        inputs=[json_cache],
        outputs=[status_output]
    )

if __name__ == "__main__":
    demo.launch(server_name="0.0.0.0")
