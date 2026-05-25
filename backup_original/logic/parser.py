import pdfplumber
import re
import os
from typing import List, Dict, Any

class MetadataExtractor:
    @staticmethod
    def extract(file_name: str, first_page_text: str) -> dict:
        combined_text = file_name + " " + first_page_text
        metadata = {"grade": "未知", "subject": "未知", "semester": "未知", "year": "未知"}
        year_match = re.search(r'(\d{4}[—-]\d{4})', combined_text)
        if year_match: metadata["year"] = year_match.group(1)
        grade_match = re.search(r'([一二三四五六七八九]年级|[1-9]年级)', combined_text)
        if grade_match: metadata["grade"] = grade_match.group(1)
        subject_match = re.search(r'(语文|数学|英语)', combined_text)
        if subject_match: metadata["subject"] = subject_match.group(1)
        semester_match = re.search(r'(上册|下册|上学期|下学期)', combined_text)
        if semester_match: metadata["semester"] = semester_match.group(1)
        return metadata

class PDFParser:
    def __init__(self, file_path: str, media_dir: str = "media_cache"):
        self.file_path = file_path
        self.media_dir = media_dir
        if not os.path.exists(media_dir): os.makedirs(media_dir)

    def parse(self) -> List[Dict[str, Any]]:
        parsed_questions = []
        # 题号正则，放宽了匹配条件，允许后面有空格
        l1_reg = r'[一二三四五六七八九十]{1,2}[、.．]'
        l2_reg = r'\d{1,2}[.．]'
        l3_reg = r'(\(\d+\)|[①②③④⑤⑥⑦⑧⑨⑩])'
        anchor_reg = f'({l1_reg}|{l2_reg}|{l3_reg})'

        with pdfplumber.open(self.file_path) as pdf:
            for page_idx, page in enumerate(pdf.pages):
                text = page.extract_text() or ""
                words = page.extract_words()
                if not words: continue
                
                mid_x = page.width / 2
                
                # 1. 在文本中寻找所有题号并记录其物理位置
                matched_anchors = []
                for m in re.finditer(anchor_reg, text):
                    anchor_text = m.group(1).strip()
                    # 在 words 中寻找该题号的坐标
                    # 考虑到“11.”可能被拆分，我们取匹配到的第一个字符的位置
                    anchor_first_char = anchor_text[0]
                    found_words = [w for w in words if anchor_first_char in w['text']]
                    if found_words:
                        best_word = found_words[0]
                        # 简单的层级判定
                        level = 1
                        if re.match(l1_reg, anchor_text): level = 1
                        elif re.match(l2_reg, anchor_text): level = 2
                        elif re.match(l3_reg, anchor_text): level = 3
                        
                        matched_anchors.append({
                            "text": anchor_text,
                            "level": level,
                            "x0": best_word['x0'],
                            "top": best_word['top']
                        })

                # 2. 物理排序：左栏从上到下，右栏从上到下
                left_col = sorted([a for a in matched_anchors if a['x0'] < mid_x], key=lambda x: x['top'])
                right_col = sorted([a for a in matched_anchors if a['x0'] >= mid_x], key=lambda x: x['top'])
                all_sorted = left_col + right_col

                # 3. 按照坐标切割内容
                for i, anchor in enumerate(all_sorted):
                    y_start = anchor['top'] - 3
                    
                    # 确定 y_end：同栏的下一题起始点，或页底
                    y_end = page.height
                    if i + 1 < len(all_sorted):
                        next_a = all_sorted[i+1]
                        # 只有当下一题在同一栏时，才受其限制
                        if (anchor['x0'] < mid_x) == (next_a['x0'] < mid_x):
                            y_end = next_a['top'] - 3
                    
                    # 核心防御：防止 zero-area 报错
                    if y_end <= y_start + 5:
                        y_end = y_start + 30 # 给予最小 30 像素高度提取内容
                    
                    bbox = (
                        0 if anchor['x0'] < mid_x else mid_x,
                        y_start,
                        mid_x if anchor['x0'] < mid_x else page.width,
                        y_end
                    )
                    
                    try:
                        crop = page.within_bbox(bbox)
                        content = crop.extract_text() or ""
                        
                        media = []
                        for img in crop.images:
                            media_id = f"p{page_idx}_q{len(parsed_questions)}_{len(media)}"
                            img_path = os.path.join(self.media_dir, f"{media_id}.png")
                            try:
                                page.within_bbox((img['x0'], img['top'], img['x1'], img['bottom'])).to_image().save(img_path)
                                media.append({"id": media_id, "path": img_path, "type": "image"})
                            except: pass
                    except:
                        content = "区域提取受限"
                        media = []

                    parsed_questions.append({
                        "title": anchor['text'],
                        "level": anchor['level'],
                        "stem": content.replace(anchor['text'], "", 1).strip().split('\n')[0][:60],
                        "content": content.strip(),
                        "media": media,
                        "page": page_idx + 1
                    })

        return parsed_questions
