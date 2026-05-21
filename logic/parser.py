import pdfplumber
import re
import os
from typing import List, Dict, Any

class MetadataExtractor:
    @staticmethod
    def extract(file_name: str, first_page_text: str) -> dict:
        combined_text = file_name + " " + first_page_text
        metadata = {"grade": "未知", "subject": "未知", "semester": "未知", "year": "未知"}
        
        # 优化年份匹配
        year_match = re.search(r'(\d{4}[—-]\d{4})', combined_text)
        if year_match: metadata["year"] = year_match.group(1)
        
        # 优化年级匹配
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
        if not os.path.exists(media_dir):
            os.makedirs(media_dir)

    def parse(self) -> List[Dict[str, Any]]:
        parsed_questions = []
        l1_reg = r'^[一二三四五六七八九十]{1,2}[、.．]'
        l2_reg = r'^\d+[.．]'
        l3_reg = r'^(\(\d+\)|[①②③④⑤⑥⑦⑧⑨⑩])'

        with pdfplumber.open(self.file_path) as pdf:
            for page_idx, page in enumerate(pdf.pages):
                # 1. 提取所有文字块及其坐标
                words = page.extract_words()
                if not words: continue
                
                # 2. 识别题号位置
                matched_anchors = []
                for word in words:
                    text = word['text'].strip()
                    level = 0
                    if re.match(l1_reg, text): level = 1
                    elif re.match(l2_reg, text): level = 2
                    elif re.match(l3_reg, text): level = 3
                    
                    if level > 0:
                        matched_anchors.append({
                            "text": text,
                            "level": level,
                            "x0": word['x0'],
                            "top": word['top'],
                            "bottom": word['bottom']
                        })

                # 3. 物理排序算法：双栏适配
                # 将题号分为左栏(x < width/2)和右栏(x > width/2)，分别按 top 排序
                mid_x = page.width / 2
                left_col = sorted([a for a in matched_anchors if a['x0'] < mid_x], key=lambda x: x['top'])
                right_col = sorted([a for a in matched_anchors if a['x0'] >= mid_x], key=lambda x: x['top'])
                sorted_anchors = left_col + right_col

                # 4. 根据题号坐标切割内容
                for i in range(len(sorted_anchors)):
                    anchor = sorted_anchors[i]
                    next_anchor = sorted_anchors[i+1] if i+1 < len(sorted_anchors) else None
                    
                    # 定义本题的物理边界
                    bbox = (
                        0 if anchor['x0'] < mid_x else mid_x,
                        anchor['top'] - 2,
                        mid_x if anchor['x0'] < mid_x else page.width,
                        next_anchor['top'] - 2 if next_anchor and ((anchor['x0'] < mid_x) == (next_anchor['x0'] < mid_x)) else page.height
                    )
                    
                    # 提取该区域文本
                    crop = page.within_bbox(bbox)
                    content = crop.extract_text() or ""
                    
                    # 提取该区域图形
                    media = []
                    for img in crop.images + crop.rects:
                        media_id = f"p{page_idx}_q{len(parsed_questions)}_{len(media)}"
                        img_path = os.path.join(self.media_dir, f"{media_id}.png")
                        try:
                            # 仅保存足够大的图形，过滤掉装饰线
                            if img.get('width', 0) > 10 or img.get('height', 0) > 10:
                                page.within_bbox((img['x0'], img['top'], img['x1'], img['bottom'])).to_image().save(img_path)
                                media.append({"id": media_id, "path": img_path, "type": "visual"})
                        except: pass

                    parsed_questions.append({
                        "title": anchor['text'],
                        "level": anchor['level'],
                        "stem": content.replace(anchor['text'], "").strip().split('\n')[0][:50],
                        "content": content.strip(),
                        "media": media,
                        "page": page_idx + 1
                    })

        return parsed_questions
