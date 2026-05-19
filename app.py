import gradio as gr
import pandas as pd
import os
from app.parser import PDFParser, MetadataExtractor
from app.processor import TextProcessor

def process_paper(file):
    if file is None:
        return "请先上传文件", None, None
    
    # 1. 解析题目
    parser = PDFParser(file.name)
    questions = parser.parse()
    
    # 2. 提取元数据
    first_page_text = questions[0]['content'] if questions else ""
    metadata = MetadataExtractor.extract(os.path.basename(file.name), first_page_text)
    meta_df = pd.DataFrame([metadata])
    
    # 3. 结构化题目预览
    q_list = []
    for q in questions:
        q_list.append({
            "题号": q['title'],
            "题干预览": q['stem'][:50] + "...",
            "语义指纹": TextProcessor.generate_fingerprint(q['content']),
            "所在页码": q['page']
        })
    q_df = pd.DataFrame(q_list)
    
    return meta_df, q_df, f"成功解析出 {len(questions)} 道题目"

with gr.Blocks(title="智能试卷结构化工作台") as demo:
    gr.Markdown("# 📝 智能试卷结构化工作台")
    gr.Markdown("上传 PDF 或 Word 试卷，AI 将自动提取元数据并拆分题目。")
    
    with gr.Row():
        file_input = gr.File(label="上传试卷 (PDF/Docx)")
        btn = gr.Button("开始 AI 解析", variant="primary")
    
    with gr.Column():
        gr.Markdown("### 1. 试卷元数据 (自动提取)")
        meta_output = gr.DataFrame()
        
        gr.Markdown("### 2. 题目结构化列表")
        q_output = gr.DataFrame()
        
        status_output = gr.Textbox(label="状态信息")

    btn.click(
        fn=process_paper,
        inputs=[file_input],
        outputs=[meta_output, q_output, status_output]
    )

if __name__ == "__main__":
    demo.launch(server_name="0.0.0.0")
