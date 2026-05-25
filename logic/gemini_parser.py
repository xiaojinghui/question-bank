import google.generativeai as genai
import json
import PIL.Image
import io

class GeminiParser:
    def __init__(self, api_key: str, model_name: str = "gemini-3-flash-preview"):
        genai.configure(api_key=api_key)
        # 根据用户需求支持最新的模型系列
        self.model_name = model_name
        self.model = genai.GenerativeModel(self.model_name)

    async def parse_question_image(self, image_bytes: bytes, subject: str):
        prompt = f"""
        你是一个专业的教师助手。请分析这张包含{subject}题目的图片。
        图片中可能包含一道或多道题目。请识别出每一道题。
        
        请严格按以下 JSON 格式返回结果（一个列表，每个元素代表一题）：
        [
          {{
            "content": "题目完整文字内容",
            "answer": "标准答案",
            "analysis": "详细解析",
            "tags": ["知识点1", "知识点2"],
            "difficulty": "简单/中等/困难"
          }}
        ]
        
        注意：
        1. 仅返回 JSON，不要有任何其他文字。
        2. 如果是多道题，请分开。
        3. 尽量保持文字的排版，公式使用 LaTeX 格式。
        """
        
        img = PIL.Image.open(io.BytesIO(image_bytes))
        # 调用指定模型
        response = self.model.generate_content([prompt, img])
        
        try:
            text = response.text.strip()
            if text.startswith("```json"):
                text = text[7:-3].strip()
            elif text.startswith("```"):
                text = text[3:-3].strip()
            
            return json.loads(text)
        except Exception as e:
            print(f"解析 {self.model_name} 返回出错: {e}")
            return [{"content": f"模型 {self.model_name} 识别失败", "answer": "", "analysis": str(e), "tags": [], "difficulty": "未知"}]
