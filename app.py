import gradio as gr
import pandas as pd
import os
import json
from logic.parser import PDFParser, MetadataExtractor
from logic.gemini_parser import GeminiParser
from logic.processor import TextProcessor

def process_paper(file, engine_type, subject, api_key_manual, model_name):
    if file is None:
        return None, None, None, "请先上传文件"
    
    api_key = os.environ.get("GEMINI_API_KEY") or api_key_manual
    
    try:
        questions = []
        metadata = {}
        
        if engine_type == "Gemini AI 解析":
            if not api_key: 
                return None, None, None, "❌ 错误：未检测到 API Key。请在 HF Settings 配置或手动输入。"
            ai_parser = GeminiParser(api_key, model_name, subject)
            metadata, questions = ai_parser.parse_pdf(file.name)
        else:
            parser = PDFParser(file.name, media_dir="media_cache")
            questions = parser.parse()
            # 传统模式兜底元数据提取
            first_content = questions[0].get('content', '') if questions else ""
            metadata = MetadataExtractor.extract(os.path.basename(file.name), first_content)
        
        meta_df = pd.DataFrame([metadata])
        
        q_list = []
        for q in questions:
            q_list.append({
                "页码": q.get('page', 1),
                "题号": q.get('title', '-'),
                "题干预览": q.get('stem', '')[:100],
                "AI标记图形": "是" if q.get('has_image') else "否"
            })
        q_df = pd.DataFrame(q_list)
        
        full_data = {"metadata": metadata, "questions": questions}
        json_str = json.dumps(full_data, ensure_ascii=False, indent=2)
        
        return meta_df, q_df, json_str, f"✅ 解析完成！引擎: {engine_type} | 模型: {model_name} | 学科: {subject}"
    except Exception as e:
        import traceback
        return None, None, None, f"❌ 失败: {str(e)}\n{traceback.format_exc()}"

env_key_exists = "GEMINI_API_KEY" in os.environ

with gr.Blocks(title="智能试卷 AI 工作台 v2.2", css=".gradio-container {max-width: 1200px !important}") as demo:
    gr.Markdown("# 🤖 智能试卷 AI 解析工作台 v2.2")
    
    with gr.Row():
        with gr.Column(scale=1):
            file_input = gr.File(label="上传试卷 (PDF)")
            engine_radio = gr.Radio(["传统物理解析", "Gemini AI 解析"], label="解析引擎", value="Gemini AI 解析")
            
            subject_dropdown = gr.Dropdown(
                ["自动识别", "语文", "数学", "英语"], 
                label="学科专家模式", 
                value="自动识别"
            )
            
            if env_key_exists:
                gr.Markdown("✅ **已加载预设 API Key**")
            
            api_key_input = gr.Textbox(label="API Key (可选覆盖)", type="password")
            
            model_dropdown = gr.Dropdown(
                ["gemini-3-flash-preview", "gemini-2.5-flash", "gemini-3.1-flash-lite"], 
                label="AI 模型选择", 
                value="gemini-3.1-flash-lite"
            )
            btn = gr.Button("开始深度解析", variant="primary")
        
        with gr.Column(scale=2):
            with gr.Tabs():
                with gr.TabItem("📊 解析结果"):
                    gr.Markdown("### 1. 试卷元数据 (AI/自动提取)")
                    meta_output = gr.DataFrame()
                    gr.Markdown("### 2. 题目结构化列表")
                    q_output = gr.DataFrame()
                with gr.TabItem("{} 完整 JSON"):
                    json_output = gr.Code(language="json")
                with gr.TabItem("📜 日志"):
                    status_output = gr.Textbox(lines=10)

    btn.click(
        fn=process_paper,
        inputs=[file_input, engine_radio, subject_dropdown, api_key_input, model_dropdown],
        outputs=[meta_output, q_output, json_output, status_output]
    )

if __name__ == "__main__":
    demo.launch(server_name="0.0.0.0")
