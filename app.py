import gradio as gr
import pandas as pd
import os
from logic.parser import PDFParser, MetadataExtractor
from logic.processor import TextProcessor

# 暂时关闭 OCR 以确保启动和运行速度
# def get_ocr():
#     from paddleocr import PaddleOCR
#     return PaddleOCR(use_angle_cls=True, lang="ch", use_gpu=False, show_log=False)

def process_paper(file):
    if file is None:
        return None, None, "请先上传文件"
    
    try:
        # 1. 结构化解析
        parser = PDFParser(file.name)
        questions = parser.parse()
        
        # 2. 提取元数据
        # 优先从文件名提取，如果没有再从第一页内容提取
        first_page_text = questions[0]['content'] if questions else ""
        metadata = MetadataExtractor.extract(os.path.basename(file.name), first_page_text)
        meta_df = pd.DataFrame([metadata])
        
        # 3. 题目列表预览
        q_list = []
        for q in questions:
            q_list.append({
                "层级": "  " * (q['level'] - 1) + str(q['level']),
                "页码": q['page'],
                "题号": q['title'],
                "题干预览": q['stem'],
                "语义指纹": TextProcessor.generate_fingerprint(q['content'])
            })
        q_df = pd.DataFrame(q_list)
        
        return meta_df, q_df, f"✅ 解析完成！共发现 {len(questions)} 个题目区块。"
    except Exception as e:
        import traceback
        error_msg = traceback.format_exc()
        return None, None, f"❌ 解析出错: {str(e)}\n{error_msg}"

with gr.Blocks(title="智能试卷结构化工作台") as demo:
    gr.Markdown("# 📝 智能试卷结构化工作台")
    gr.Markdown("上传 PDF 试卷，系统将自动识别年级科目并拆分题目。")
    
    with gr.Row():
        file_input = gr.File(label="第一步：上传试卷 (PDF)")
        btn = gr.Button("第二步：开始解析", variant="primary")
    
    with gr.Tabs():
        with gr.TabItem("解析结果"):
            gr.Markdown("### 试卷元数据")
            meta_output = gr.DataFrame(interactive=False)
            gr.Markdown("### 题目结构化预览")
            q_output = gr.DataFrame(interactive=False)
        
        with gr.TabItem("运行日志"):
            status_output = gr.Textbox(label="状态", interactive=False, lines=10)

    btn.click(
        fn=process_paper,
        inputs=[file_input],
        outputs=[meta_output, q_output, status_output]
    )

if __name__ == "__main__":
    # 关闭 ssr_mode 以获得更好的稳定性
    demo.launch(server_name="0.0.0.0", ssr_mode=False)
