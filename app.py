import gradio as gr
import pandas as pd
import os
import json
from logic.parser import PDFParser, MetadataExtractor
from logic.gemini_parser import GeminiParser
from logic.processor import TextProcessor

def process_paper(file, engine_type, api_key_manual, model_name):
    if file is None:
        return None, None, None, "请先上传文件"
    
    # 优先使用环境变量中的 Key，其次使用界面手动输入的 Key
    api_key = os.environ.get("GEMINI_API_KEY") or api_key_manual
    
    try:
        questions = []
        if engine_type == "Gemini AI 解析":
            if not api_key: 
                return None, None, None, "❌ 错误：未检测到 Gemini API Key。请在 HF Settings 中配置 GEMINI_API_KEY 环境变量，或在下方手动输入。"
            ai_parser = GeminiParser(api_key, model_name)
            questions = ai_parser.parse_pdf(file.name)
        else:
            parser = PDFParser(file.name, media_dir="media_cache")
            questions = parser.parse()
        
        # 提取元数据
        first_content = questions[0].get('stem', '') if questions else ""
        metadata = MetadataExtractor.extract(os.path.basename(file.name), first_content)
        meta_df = pd.DataFrame([metadata])
        
        # 题目预览表格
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
        
        return meta_df, q_df, json_str, f"✅ 解析完成！使用引擎: {engine_type} | 模型: {model_name}"
    except Exception as e:
        import traceback
        return None, None, None, f"❌ 失败: {str(e)}\n{traceback.format_exc()}"

# 获取环境变量状态用于 UI 提示
env_key_exists = "GEMINI_API_KEY" in os.environ

with gr.Blocks(title="智能试卷 AI 工作台 v2.1", css=".gradio-container {max-width: 1200px !important}") as demo:
    gr.Markdown("# 🤖 智能试卷 AI 解析工作台 v2.1")
    
    with gr.Row():
        with gr.Column(scale=1):
            file_input = gr.File(label="上传试卷 (PDF)")
            engine_radio = gr.Radio(["传统物理解析", "Gemini AI 解析"], label="解析引擎", value="Gemini AI 解析")
            
            # 状态提示
            if env_key_exists:
                gr.Markdown("✅ **系统已检测到预设 API Key** (Hugging Face Secrets)")
            
            api_key_input = gr.Textbox(
                label="Gemini API Key (可选)", 
                type="password", 
                placeholder="环境变量未配置或需覆盖时输入"
            )
            
            model_dropdown = gr.Dropdown(
                [
                    "gemini-3-flash-preview", 
                    "gemini-2.5-flash", 
                    "gemini-3.1-flash-lite"
                ], 
                label="AI 模型选择 (推荐使用 Lite 版以获得更高配额)", 
                value="gemini-3.1-flash-lite"
            )
            btn = gr.Button("开始深度解析", variant="primary")
        
        with gr.Column(scale=2):
            with gr.Tabs():
                with gr.TabItem("📊 解析预览"):
                    meta_output = gr.DataFrame(label="元数据")
                    q_output = gr.DataFrame(label="题目列表")
                with gr.TabItem("{} 完整 JSON"):
                    json_output = gr.Code(language="json")
                with gr.TabItem("📜 日志"):
                    status_output = gr.Textbox(lines=10)

    btn.click(
        fn=process_paper,
        inputs=[file_input, engine_radio, api_key_input, model_dropdown],
        outputs=[meta_output, q_output, json_output, status_output]
    )

if __name__ == "__main__":
    demo.launch(server_name="0.0.0.0")
