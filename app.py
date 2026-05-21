import gradio as gr
import pandas as pd
import os
import json
import base64
from logic.parser import PDFParser, MetadataExtractor
from logic.processor import TextProcessor

def image_to_base64(img_path):
    """将本地图片转为 base64 编码，以便在 HTML 中直接显示"""
    if os.path.exists(img_path):
        with open(img_path, "rb") as f:
            return base64.b64encode(f.read()).decode()
    return ""

def process_paper(file):
    if file is None:
        return None, None, None, "", "请先上传文件"
    
    try:
        # 1. 执行深度解析（包含图形裁剪）
        parser = PDFParser(file.name, media_dir="media_cache")
        questions = parser.parse()
        
        # 2. 提取元数据
        first_page_text = questions[0]['content'] if questions else ""
        metadata = MetadataExtractor.extract(os.path.basename(file.name), first_page_text)
        meta_df = pd.DataFrame([metadata])
        
        # 3. 题目预览表格
        q_list = []
        for q in questions:
            q_list.append({
                "层级": "  " * (q['level'] - 1) + str(q['level']),
                "题号": q['title'],
                "图形数": len(q.get('media', [])),
                "指纹": TextProcessor.generate_fingerprint(q['content'])[:8]
            })
        q_df = pd.DataFrame(q_list)
        
        # 4. 生成图文校对预览 HTML
        html_content = "<div style='background-color: #f9f9f9; padding: 20px;'>"
        for idx, q in enumerate(questions):
            html_content += f"""
            <div style='background: white; border-radius: 8px; padding: 15px; margin-bottom: 20px; border-left: 5px solid #2196F3; box-shadow: 0 2px 4px rgba(0,0,0,0.1);'>
                <p style='color: #666; font-size: 12px;'>第 {q['page']} 页 | 层级 {q['level']}</p>
                <h3 style='margin-top: 5px;'>{q['title']}</h3>
                <pre style='white-space: pre-wrap; font-family: sans-serif; background: #f4f4f4; padding: 10px; border-radius: 4px;'>{q['content']}</pre>
            """
            if q.get('media'):
                html_content += "<div style='display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px;'>"
                for m in q['media']:
                    b64 = image_to_base64(m['path'])
                    html_content += f"""
                    <div style='text-align: center; border: 1px solid #ddd; padding: 5px; border-radius: 4px;'>
                        <img src='data:image/png;base64,{b64}' style='max-width: 250px; max-height: 200px;' />
                        <p style='font-size: 10px; color: #999; margin: 0;'>{m['id']} ({m['type']})</p>
                    </div>
                    """
                html_content += "</div>"
            html_content += "</div>"
        html_content += "</div>"
        
        # 5. JSON 完整数据
        full_data = {"metadata": metadata, "questions": questions}
        json_str = json.dumps(full_data, ensure_ascii=False, indent=2)
        
        return meta_df, q_df, json_str, html_content, f"✅ 解析完成！识别到 {len(questions)} 个题目，包含 {sum(len(q.get('media', [])) for q in questions)} 张图形。"
    except Exception as e:
        import traceback
        return None, None, None, "", f"❌ 解析出错: {str(e)}\n{traceback.format_exc()}"

with gr.Blocks(title="智能试卷结构化工作台 v1.3", css=".gradio-container {max-width: 1200px !important}") as demo:
    gr.Markdown("# 📝 智能试卷结构化工作台 v1.3 (图形增强版)")
    
    with gr.Row():
        file_input = gr.File(label="第一步：上传 PDF 试卷")
        btn = gr.Button("第二步：开始深度解析", variant="primary")
    
    with gr.Tabs():
        with gr.TabItem("🖼️ 图文校对预览"):
            html_output = gr.HTML(label="题目与图形关联详情", value="<p style='text-align: center; color: #999; padding: 50px;'>等待解析后显示图文内容...</p>")
            
        with gr.TabItem("📊 结构化概览"):
            with gr.Row():
                with gr.Column(scale=1):
                    gr.Markdown("### 试卷元数据")
                    meta_output = gr.DataFrame()
                with gr.Column(scale=2):
                    gr.Markdown("### 题目识别列表")
                    q_output = gr.DataFrame()
            
        with gr.TabItem("{} 原始 JSON"):
            json_output = gr.Code(language="json", label="完整解析结果")
            
        with gr.TabItem("📜 运行日志"):
            status_output = gr.Textbox(label="状态信息", lines=10)

    btn.click(
        fn=process_paper,
        inputs=[file_input],
        outputs=[meta_output, q_output, json_output, html_output, status_output]
    )

if __name__ == "__main__":
    demo.launch(server_name="0.0.0.0", ssr_mode=False)
