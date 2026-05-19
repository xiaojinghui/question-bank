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
                
                # 增强版解析逻辑：识别一、二、三、等大题
                parts = re.split(r'(\n[一二三四五六七八九十]、)', text)
                header = ""
                for part in parts:
                    if re.match(r'\n[一二三四五六七八九十]、', part):
                        header = part.strip()
                    elif header:
                        questions.append({
                            "title": header,
                            "stem": part.strip().split('\n')[0],
                            "content": part.strip(),
                            "page": page.page_number
                        })
        return questions
