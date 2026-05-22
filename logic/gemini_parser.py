import google.generativeai as genai
import time
import json
from PIL import Image
import io
import fitz  # PyMuPDF
from google.api_core import exceptions

class GeminiParser:
    def __init__(self, api_key: str, model_name: str = "gemini-1.5-flash"):
        genai.configure(api_key=api_key)
        self.model = genai.GenerativeModel(model_name)
        self.prompt = """
        你是一个专业的试卷解析助手。请解析提供的试卷图片，并以 JSON 数组的格式输出所有题目。
        要求：
        1. 结构化：提取题号、题干(stem)、选项(options, 若有)、层级(level, 1-3级)。
        2. 图形描述：如果题目包含图形，请在题干中标记为 [图形]，并在 JSON 中增加一个 field "has_image": true。
        3. 语言：中文。
        4. 格式：严格的 JSON，不要包含 Markdown 代码块标记。
        """

    def parse_pdf(self, file_path: str):
        doc = fitz.open(file_path)
        all_questions = []
        
        for idx, page in enumerate(doc):
            # 基础延迟，防止瞬时并发
            if idx > 0: time.sleep(2)
            
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
            img_data = pix.tobytes("png")
            img = Image.open(io.BytesIO(img_data))
            
            # 带有指数退避的重试逻辑
            max_retries = 5
            retry_delay = 10  # 初始重试等待时间 (秒)
            
            for attempt in range(max_retries):
                try:
                    response = self.model.generate_content([self.prompt, img])
                    clean_text = response.text.strip()
                    if "```json" in clean_text:
                        clean_text = clean_text.split("```json")[1].split("```")[0]
                    elif "```" in clean_text:
                        clean_text = clean_text.split("```")[1].split("```")[0]
                    
                    page_questions = json.loads(clean_text.strip())
                    for q in page_questions:
                        q['page'] = idx + 1
                    all_questions.extend(page_questions)
                    break # 成功后跳出重试循环
                    
                except exceptions.ResourceExhausted as e:
                    if attempt < max_retries - 1:
                        print(f"触发频率限制 (429)，第 {attempt+1} 次重试，等待 {retry_delay}s...")
                        time.sleep(retry_delay)
                        retry_delay *= 2 # 指数增长等待时间
                    else:
                        all_questions.append({"title": f"第{idx+1}页", "stem": "解析失败：配额耗尽，请稍后再试或更换模型。"})
                except Exception as e:
                    all_questions.append({"title": f"第{idx+1}页", "stem": f"解析异常: {str(e)}"})
                    break
        
        doc.close()
        return all_questions
