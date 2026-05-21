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
        grade_match = re.search(r'([一二三四五六七八九]年级|\d年级)', combined_text)
        if grade_match: metadata["grade"] = grade_match.group(1)
        subject_match = re.search(r'(语文|数学|英语|物理|化学)', combined_text)
        if subject_match: metadata["subject"] = subject_match.group(1)
        semester_match = re.search(r'(上册|下册|上学期|下学期|（下册）|\(下册\))', combined_text)
        if semester_match: metadata["semester"] = semester_match.group(1).strip('（）()')
        return metadata

class PDFParser:
    def __init__(self, file_path: str, media_dir: str = "media"):
        self.file_path = file_path
        self.media_dir = media_dir
        if not os.path.exists(media_dir):
            os.makedirs(media_dir)

    def _get_page_visual_elements(self, page):
        """获取页面中所有的非文字元素（图片、矢量图）的坐标"""
        elements = []
        # 1. 提取位图图片
        for img in page.images:
            elements.append({
                "bbox": (img["x0"], img["top"], img["x1"], img["bottom"]),
                "type": "image"
            })
        # 2. 提取矢量图形（如三角形、圆等）
        for obj in page.rects + page.curves:
            elements.append({
                "bbox": (obj["x0"], obj["top"], obj["x1"], obj["bottom"]),
                "type": "vector"
            })
        return elements

    def parse(self) -> List[Dict[str, Any]]:
        parsed_questions = []
        l1_reg = r'[一二三四五六七八九十]{1,2}[、.．]'
        l2_reg = r'\d+[.．]'
        l3_reg = r'\(\d+\)|[①②③④⑤⑥⑦⑧⑨⑩]'
        pattern = f'((?:^|\\n)\\s*({l1_reg})|(?:^|\\n|\\s)({l2_reg})|(?:^|\\n|\\s)({l3_reg}))'

        with pdfplumber.open(self.file_path) as pdf:
            for page_idx, page in enumerate(pdf.pages):
                # 1. 获取物理元素
                visual_elements = self._get_page_visual_elements(page)
                
                # 2. 处理双栏文本和坐标映射
                # 为了简单起见，我们先按单页全文本处理，实际复杂场景需按 column 裁剪
                text = page.extract_text() or ""
                words = page.extract_words()
                
                # 3. 识别题目及坐标
                matches = list(re.finditer(pattern, text))
                for i in range(len(matches)):
                    match = matches[i]
                    header = (match.group(2) or match.group(3) or match.group(4)).strip()
                    
                    # 尝试寻找该题号在页面中的起始 $y$ 坐标
                    header_words = [w for w in words if header in w["text"]]
                    y_top = header_words[0]["top"] if header_words else 0
                    
                    # 获取下一题的起始坐标，作为本题的结束边界
                    y_bottom = page.height
                    if i + 1 < len(matches):
                        next_header = (matches[i+1].group(2) or matches[i+1].group(3) or matches[i+1].group(4)).strip()
                        next_words = [w for w in words if next_header in w["text"]]
                        if next_words: y_bottom = next_words[0]["top"]

                    # 4. 关联落在 [y_top, y_bottom] 范围内的视觉元素
                    associated_media = []
                    for elem in visual_elements:
                        e_bbox = elem["bbox"]
                        # 如果视觉元素的中心点在题目垂直范围内
                        e_mid_y = (e_bbox[1] + e_bbox[3]) / 2
                        if y_top <= e_mid_y <= y_bottom:
                            # 自动裁剪该区域图片
                            media_id = f"p{page_idx}_q{i}_{len(associated_media)}"
                            img_path = os.path.join(self.media_dir, f"{media_id}.png")
                            
                            try:
                                # 裁剪并保存
                                page.within_bbox(e_bbox).to_image(resolution=150).save(img_path)
                                associated_media.append({
                                    "id": media_id,
                                    "path": img_path,
                                    "type": elem["type"]
                                })
                            except:
                                pass

                    # 5. 构建题目对象
                    parsed_questions.append({
                        "title": header,
                        "level": 1 if match.group(2) else (2 if match.group(3) else 3),
                        "content": text[match.start():(matches[i+1].start() if i+1 < len(matches) else len(text))].strip(),
                        "media": associated_media,
                        "page": page_idx + 1
                    })

        return parsed_questions
