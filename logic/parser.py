import pdfplumber
import re
from typing import List, Dict, Any

class MetadataExtractor:
    @staticmethod
    def extract(file_name: str, first_page_text: str) -> dict:
        combined_text = file_name + " " + first_page_text
        metadata = {"grade": "未知", "subject": "未知", "semester": "未知", "year": "未知"}
        
        grade_match = re.search(r'([一二三四五六七八九]年级|\d年级)', combined_text)
        if grade_match: metadata["grade"] = grade_match.group(1)
            
        subject_match = re.search(r'(语文|数学|英语|物理|化学)', combined_text)
        if subject_match: metadata["subject"] = subject_match.group(1)
            
        semester_match = re.search(r'(上册|下册|上学期|下学期)', combined_text)
        if semester_match: metadata["semester"] = semester_match.group(1)
            
        year_match = re.search(r'(\d{2})[秋春]', combined_text)
        if year_match: metadata["year"] = "20" + year_match.group(1)
            
        return metadata

class PDFParser:
    def __init__(self, file_path: str):
        self.file_path = file_path

    def parse(self) -> List[Dict[str, Any]]:
        questions = []
        with pdfplumber.open(self.file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if not text: continue
                
                # 增强版正则：
                # 1. 支持行首(^)或换行符(\n)
                # 2. 支持中文大写题号 一二三...
                # 3. 支持常见的点号或顿号
                pattern = r'(?:^|\n)([一二三四五六七八九十]{1,2}[、.．])'
                
                # 使用 re.split 分割，并捕获分隔符
                parts = re.split(pattern, text)
                
                # split 的结果：[前导文本, 题号1, 内容1, 题号2, 内容2, ...]
                # 所以我们从 index 1 开始步进 2
                for i in range(1, len(parts), 2):
                    header = parts[i].strip()
                    content = parts[i+1].strip() if i+1 < len(parts) else ""
                    
                    if header:
                        questions.append({
                            "title": header,
                            "stem": content.split('\n')[0][:100], # 取内容第一行作为预览
                            "content": header + content,
                            "page": page.page_number
                        })
        
        # 如果还是没解析出题目，至少把整页内容作为一题，防止列表为空
        if not questions:
            questions.append({
                "title": "未识别",
                "stem": "未能自动拆分题目，请检查PDF格式",
                "content": "无法识别结构",
                "page": 1
            })
            
        return questions
