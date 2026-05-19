import gradio as gr
import pandas as pd
import os
from logic.parser import PDFParser, MetadataExtractor
from logic.processor import TextProcessor

from paddleocr import PaddleOCR

# 全局变量，用于延迟初始化
_ocr = None

def get_ocr():
    global _ocr
    if _ocr is None:
        # use_gpu=False 强制使用 CPU，适应 HF 免费环境
        _ocr = PaddleOCR(use_angle_cls=True, lang="ch", use_gpu=False, show_log=False)
    return _ocr

def process_paper(file):
    if file is None:
        return "请先上传文件", None, None
    
    try:
        # 1. 解析结构
        parser = PDFParser(file.name)
        questions = parser.parse()
        
        # 2. 如果需要 OCR 增强识别（可选逻辑）
        # ocr = get_ocr() 
        # ... 进行 OCR 识别 ...

        # 3. 提取元数据
        first_page_text = questions[0]['content'] if questions else ""
        metadata = MetadataExtractor.extract(os.path.basename(file.name), first_page_text)
        meta_df = pd.DataFrame([metadata])
        
        # 4. 结构化题目预览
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
    except Exception as e:
        return None, None, f"解析出错: {str(e)}"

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
