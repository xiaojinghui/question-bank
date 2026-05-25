import re
import hashlib

class TextProcessor:
    @staticmethod
    def normalize_text(text: str) -> str:
        """
        对文本进行归一化处理：
        1. 去除所有空白字符。
        2. 将数字统一替换为 [N]。
        3. 转换统一的全角/半角符号（可选）。
        """
        if not text:
            return ""
        
        # 1. 去除 HTML 标签 (如果有)
        text = re.sub(r'<[^>]+>', '', text)
        
        # 2. 去除所有空白字符 (空格, 换行, 制表符)
        text = re.sub(r'\s+', '', text)
        
        # 3. 将数字替换为 [N]
        # 处理带小数点的数字, 分数(如果有特定格式)
        text = re.sub(r'\d+(\.\d+)?', '[N]', text)
        
        return text

    @classmethod
    def generate_fingerprint(cls, stem: str) -> str:
        """
        生成题目的语义指纹。
        """
        normalized = cls.normalize_text(stem)
        return hashlib.md5(normalized.encode('utf-8')).hexdigest()

    @staticmethod
    def is_similar(fingerprint1: str, fingerprint2: str) -> bool:
        """
        判断两个指纹是否相同。
        """
        return fingerprint1 == fingerprint2
