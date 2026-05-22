import google.generativeai as genai
import time
import json
from PIL import Image
import io
import pdf2image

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
        示例：
        [{"title": "1.", "level": 2, "stem": "1+1等于几？", "options": {"A": "1", "B": "2"}, "has_image": false}]
        """

    def parse_pdf(self, file_path: str):
        # 1. PDF 转图片
        images = pdf2image.convert_from_path(file_path, dpi=200)
        all_questions = []
        
        for idx, img in enumerate(images):
            # 处理速率限制 (TPM ~10)
            if idx > 0:
                time.sleep(6) # 约每分钟 10 次请求的保护
            
            try:
                response = self.model.generate_content([self.prompt, img])
                # 清理可能的 Markdown 格式
                raw_json = response.text.replace("```json", "").replace("```", "").strip()
                page_questions = json.loads(raw_json)
                
                # 注入页码信息
                for q in page_questions:
                    q['page'] = idx + 1
                    if 'media' not in q: q['media'] = []
                
                all_questions.extend(page_questions)
            except Exception as e:
                all_questions.append({
                    "title": f"第{idx+1}页解析失败",
                    "level": 1,
                    "stem": str(e),
                    "page": idx + 1
                })
                
        return all_questions
