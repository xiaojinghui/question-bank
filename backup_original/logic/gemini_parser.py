import google.generativeai as genai
import time
import json
from PIL import Image
import io
import fitz  # PyMuPDF
from google.api_core import exceptions

class GeminiParser:
    def __init__(self, api_key: str, model_name: str = "gemini-1.5-flash", subject: str = "自动识别"):
        genai.configure(api_key=api_key)
        self.model = genai.GenerativeModel(model_name)
        self.subject = subject
        
        # 基础指令
        self.base_prompt = """
        你是一个专业的试卷解析助手。请解析提供的试卷图片，并以 JSON 数组的格式输出所有题目。
        要求：
        1. 结构化：提取题号(title)、题干(stem)、选项(options, 若有)、层级(level, 1-3级)。
        2. 图形描述：如果题目包含图形，请在题干中标记为 [图形]，并在 JSON 中增加一个 field "has_image": true。
        3. 格式：严格的 JSON，不要包含 Markdown 代码块标记。
        """
        
        # 学科专家指令
        self.math_ext = """
        数学专家模式开启：
        - 必须将所有数学公式、算式转换为标准的 LaTeX 格式，使用 $...$ 包裹。
        - 重点识别几何图形、坐标轴、函数图像，并在 stem 中准确标记 [图形] 位置。
        """
        
        self.chinese_ext = """
        语文专家模式开启：
        - 准确识别拼音（带声调），识别田字格和生字格。
        - 阅读理解题请保留完整的段落文本。
        """
        
        self.english_ext = """
        英语专家模式开启：
        - 针对完形填空和阅读理解，确保选项 A/B/C/D 与题干的对应关系。
        - 识别短文中的下划线和空白处。
        """

    def _get_prompt(self, is_first_page: bool) -> str:
        prompt = self.base_prompt
        if self.subject == "数学":
            prompt += self.math_ext
        elif self.subject == "语文":
            prompt += self.chinese_ext
        elif self.subject == "英语":
            prompt += self.english_ext
            
        if is_first_page:
            prompt += """
            特别要求：这是试卷的第一页，请额外提取试卷的元数据。
            输出格式必须为嵌套 JSON：
            {
              "metadata": {
                "year": "例如: 2021-2022",
                "grade": "例如: 一年级",
                "semester": "例如: 下册",
                "subject": "例如: 数学",
                "exam_title": "试卷完整标题"
              },
              "questions": [ ...题目列表... ]
            }
            """
        else:
            prompt += "请直接输出题目列表 JSON 数组 [ ... ]。"
            
        return prompt

    def parse_pdf(self, file_path: str):
        doc = fitz.open(file_path)
        all_questions = []
        metadata = {}
        
        for idx, page in enumerate(doc):
            if idx > 0: time.sleep(2)
            
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
            img_data = pix.tobytes("png")
            img = Image.open(io.BytesIO(img_data))
            
            prompt = self._get_prompt(is_first_page=(idx == 0))
            
            max_retries = 5
            retry_delay = 10
            
            for attempt in range(max_retries):
                try:
                    response = self.model.generate_content([prompt, img])
                    clean_text = response.text.strip()
                    if "```json" in clean_text:
                        clean_text = clean_text.split("```json")[1].split("```")[0]
                    elif "```" in clean_text:
                        clean_text = clean_text.split("```")[1].split("```")[0]
                    
                    data = json.loads(clean_text.strip())
                    
                    if idx == 0 and isinstance(data, dict) and "questions" in data:
                        metadata = data.get("metadata", {})
                        page_questions = data.get("questions", [])
                    elif isinstance(data, list):
                        page_questions = data
                    else:
                        page_questions = []
                        
                    for q in page_questions:
                        q['page'] = idx + 1
                    all_questions.extend(page_questions)
                    break
                    
                except exceptions.ResourceExhausted:
                    if attempt < max_retries - 1:
                        time.sleep(retry_delay)
                        retry_delay *= 2
                    else:
                        all_questions.append({"title": f"第{idx+1}页", "stem": "配额限制重试失败"})
                except Exception as e:
                    all_questions.append({"title": f"第{idx+1}页", "stem": f"解析异常: {str(e)}"})
                    break
        
        doc.close()
        return metadata, all_questions
