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
        full_text = ""
        with pdfplumber.open(self.file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    full_text += text + "\n"
        
        if not full_text:
            return [{"title": "错误", "stem": "未能提取到文本", "content": "", "page": 1, "level": 1}]

        # 匹配不同层级的正则
        l1_reg = r'[一二三四五六七八九十]{1,2}[、.．]'
        l2_reg = r'\d+[.．]'
        l3_reg = r'\(\d+\)|[①②③④⑤⑥⑦⑧⑨⑩]'

        # 组合模式，使用捕获组来识别层级
        # 注意：这里我们捕获题号本身
        pattern = f'((?:^|\\n)\\s*({l1_reg})|(?:^|\\n|\\s)\\s*({l2_reg})(?=\\s|$)|(?:^|\\n|\\s)\\s*({l3_reg}))'
        
        matches = list(re.finditer(pattern, full_text))
        
        parsed_questions = []
        for i in range(len(matches)):
            match = matches[i]
            start_pos = match.start()
            end_pos = matches[i+1].start() if i+1 < len(matches) else len(full_text)
            
            # 确定层级和清洗后的题号
            header = ""
            level = 1
            if match.group(2):
                header = match.group(2).strip()
                level = 1
            elif match.group(3):
                header = match.group(3).strip()
                level = 2
            elif match.group(4):
                header = match.group(4).strip()
                level = 3
            
            content = full_text[start_pos:end_pos].strip()
            
            # 提取题干预览
            # 从内容中去掉匹配到的整个题号部分（包括前导空白）
            matched_str = match.group(0)
            stem_raw = content[len(matched_str.strip('\n')):].strip()
            stem_preview = stem_raw.split('\n')[0][:100] if stem_raw else "无题干内容"
            
            parsed_questions.append({
                "title": header,
                "stem": stem_preview,
                "content": content,
                "level": level,
                "page": 1 
            })

        if not parsed_questions:
            parsed_questions.append({
                "title": "未识别",
                "stem": "未能自动拆分题目，请检查PDF文本提取质量",
                "content": full_text[:500],
                "level": 1,
                "page": 1
            })
            
        return parsed_questions
