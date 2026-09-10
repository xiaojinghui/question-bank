"""Seed 小学/初中/高中 subjects, tag categories, tags and knowledge points.

幂等脚本：重复执行只会补建缺失项，不会重复插入。

Usage:
    cd backend
    uv run python scripts/seed_school_data.py
"""
import asyncio
import logging
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from slugify import slugify
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal, get_engine, dispose_engine
from app.models.subject import Subject
from app.models.tag import Tag
from app.models.tag_category import TagCategory
from app.models.knowledge_point import KnowledgePoint

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 数据定义：每个阶段 (stage) 下包含若干学科，每个学科带有知识点树。
# 标签分类与标签是跨学科通用的基础集合，会为每个学科分别创建（学科级隔离）。
# ---------------------------------------------------------------------------

# 通用标签分类（为每个学科创建一份）
TAG_CATEGORIES = [
    {"name": "题型", "sort_order": 1},
    {"name": "难度", "sort_order": 2},
    {"name": "来源", "sort_order": 3},
]

# 通用标签：按分类组织（为每个学科创建一份）
TAGS_BY_CATEGORY = {
    "题型": ["选择题", "填空题", "判断题", "简答题", "解答题", "计算题", "阅读理解", "写作题", "实验题", "探究题"],
    "难度": ["基础", "易", "中等", "较难", "难"],
    "来源": ["教材", "真题", "模拟题", "课堂练习", "课后作业", "单元测试", "期中", "期末", "竞赛"],
}

# 学科及其知识点树（三级树：一级 -> 二级 -> [三级知识点]）
# 为控制体量，这里给出各学科常用主干；可按需继续扩充。
# 学科 slug 映射（中文名 -> 稳定的英文 slug；避免 slugify 对中文返回空串）
SUBJECT_SLUGS = {
    "小学语文": "primary-chinese",
    "小学数学": "primary-math",
    "小学英语": "primary-english",
    "小学科学": "primary-science",
    "小学道德与法治": "primary-morality-law",
    "初中语文": "junior-chinese",
    "初中数学": "junior-math",
    "初中英语": "junior-english",
    "初中物理": "junior-physics",
    "初中化学": "junior-chemistry",
    "初中生物": "junior-biology",
    "初中历史": "junior-history",
    "初中地理": "junior-geography",
    "初中道德与法治": "junior-morality-law",
    "高中语文": "senior-chinese",
    "高中数学": "senior-math",
    "高中英语": "senior-english",
    "高中物理": "senior-physics",
    "高中化学": "senior-chemistry",
    "高中生物": "senior-biology",
    "高中历史": "senior-history",
    "高中地理": "senior-geography",
    "高中政治": "senior-politics",
}

SUBJECTS = {
    "小学": {
        "小学语文": {
            "汉语拼音": ["声母与韵母", "整体认读音节", "拼读规则", "声调与标调"],
            "汉字与词语": ["常用汉字", "偏旁部首", "多音字", "形近字", "近义词与反义词", "成语"],
            "句子与表达": ["句子成分", "句式转换", "扩句与缩句", "关联词", "标点符号"],
            "阅读理解": ["记叙文阅读", "说明文阅读", "古诗文阅读", "提取信息", "概括内容"],
            "写作": ["看图写话", "写人记事", "写景状物", "应用文", "想象作文"],
        },
        "小学数学": {
            "数与代数": ["整数与运算", "小数", "分数", "百分数", "比与比例", "四则运算"],
            "图形与几何": ["平面图形", "立体图形", "周长与面积", "体积与容积", "图形变换"],
            "统计与概率": ["数据收集与整理", "平均数", "可能性"],
            "量与计量": ["长度单位", "质量单位", "时间单位", "人民币单位", "面积单位"],
            "解决问题": ["和差问题", "倍比问题", "行程问题", "工程问题", "盈亏问题"],
        },
        "小学英语": {
            "语音": ["字母与发音", "音标基础", "重音与语调"],
            "词汇": ["日常单词", "数字与颜色", "家庭成员", "食物与饮料", "动物与植物", "学校生活"],
            "语法": ["名词", "代词", "动词与时态", "形容词与副词", "介词", "疑问句"],
            "句型": ["陈述句", "一般疑问句", "特殊疑问句", "祈使句", "There be 句型"],
            "阅读与写作": ["短文阅读", "情景对话", "看图表达", "简单写作"],
        },
        "小学科学": {
            "生命科学": ["植物", "动物", "人体与健康", "生态系统"],
            "物质科学": ["物体的性质", "力与运动", "声音", "光", "热", "电与磁"],
            "地球与宇宙": ["天气与气候", "水循环", "地球与太阳系", "岩石与矿物"],
            "技术与工程": ["简单机械", "工程设计", "材料与工具"],
        },
        "小学道德与法治": {
            "自我成长": ["认识自我", "良好习惯", "情绪管理"],
            "家庭与生活": ["家庭关系", "生活自理", "安全常识"],
            "学校与社会": ["班级集体", "规则意识", "公共生活"],
            "国家与法治": ["国旗国歌", "公民意识", "法律常识"],
        },
    },
    "初中": {
        "初中语文": {
            "基础知识": ["字音字形", "词语运用", "病句修改", "标点符号", "文学常识", "名句默写"],
            "现代文阅读": ["记叙文", "说明文", "议论文", "小说", "散文"],
            "古诗文阅读": ["古诗词鉴赏", "文言文阅读", "文言实词与虚词", "文言句式"],
            "写作": ["命题作文", "材料作文", "话题作文", "记叙文写作", "议论文写作"],
            "名著阅读": ["名著导读", "人物形象", "主题探究"],
        },
        "初中数学": {
            "数与式": ["有理数", "实数", "整式", "分式", "二次根式"],
            "方程与不等式": ["一元一次方程", "二元一次方程组", "一元二次方程", "不等式与不等式组"],
            "函数": ["一次函数", "反比例函数", "二次函数", "函数图像"],
            "图形的性质": ["三角形", "四边形", "圆", "相似与全等", "解直角三角形"],
            "统计与概率": ["数据的收集", "平均数与方差", "概率初步"],
        },
        "初中英语": {
            "语音": ["音标", "单词重音", "句子语调"],
            "词汇": ["课标词汇", "词性转换", "短语搭配"],
            "语法": ["名词与冠词", "代词", "形容词与副词", "介词", "连词", "动词时态", "被动语态", "非谓语动词", "情态动词", "宾语从句", "定语从句", "状语从句"],
            "句法": ["简单句", "并列句", "复合句", "特殊句式"],
            "阅读与写作": ["完形填空", "阅读理解", "任务型阅读", "书面表达", "补全对话"],
        },
        "初中物理": {
            "声学": ["声音的产生与传播", "声音的特性", "噪声控制"],
            "光学": ["光的直线传播", "光的反射", "光的折射", "透镜及其应用"],
            "力学": ["机械运动", "质量与密度", "力与运动", "压强", "浮力", "简单机械", "功与机械能"],
            "热学": ["物态变化", "内能", "比热容", "热机"],
            "电学": ["电流与电路", "电压与电阻", "欧姆定律", "电功率", "家庭电路", "电与磁"],
        },
        "初中化学": {
            "物质的变化": ["物理变化与化学变化", "质量守恒定律", "化学反应类型"],
            "身边的化学物质": ["空气与氧气", "水与溶液", "碳及其氧化物", "金属", "酸碱盐"],
            "物质构成的奥秘": ["分子与原子", "元素", "化学式与化合价", "物质的分类"],
            "化学实验": ["常用仪器", "基本操作", "实验探究", "气体的制取"],
            "化学与社会": ["燃料与能源", "化学与生活", "环境保护"],
        },
        "初中生物": {
            "生物与细胞": ["认识生物", "细胞的结构", "细胞的生活", "细胞分裂"],
            "植物学": ["绿色植物的结构", "光合作用", "呼吸作用", "蒸腾作用"],
            "动物学": ["动物的类群", "运动与行为", "营养与消化"],
            "人体生理": ["呼吸系统", "循环系统", "泌尿系统", "神经系统", "内分泌系统", "生殖与发育"],
            "遗传与进化": ["遗传基础", "生物的变异", "生命的起源与进化"],
            "生态与环境": ["生态系统", "生物圈", "环境保护"],
        },
        "初中历史": {
            "中国古代史": ["史前时期", "夏商周时期", "秦汉时期", "三国两晋南北朝", "隋唐时期", "宋元时期", "明清时期"],
            "中国近代史": ["鸦片战争", "太平天国运动", "洋务运动", "甲午战争", "辛亥革命", "新民主主义革命"],
            "中国现代史": ["新中国成立", "社会主义建设", "改革开放", "中国特色社会主义"],
            "世界古代史": ["古代亚非文明", "古代欧洲文明", "中古时期"],
            "世界近现代史": ["资本主义制度的确立", "两次工业革命", "两次世界大战", "冷战与世界格局"],
        },
        "初中地理": {
            "地球与地图": ["地球的形状与大小", "经纬网", "地图的阅读", "地形图的判读"],
            "世界地理": ["陆地和海洋", "天气与气候", "居民与聚落", "发展与合作", "大洲与大洋"],
            "中国地理": ["疆域与行政区划", "人口与民族", "地形与地势", "气候", "河流", "自然资源", "农业与工业"],
            "乡土地理": ["家乡的自然环境", "家乡的人文特征"],
        },
        "初中道德与法治": {
            "成长中的我": ["认识自我", "情绪情感", "自尊自强", "规则与法律"],
            "我与他人和集体": ["交往礼仪", "师生关系", "同学友谊", "家庭关系", "集体生活"],
            "我与国家和社会": ["公民权利与义务", "依法治国", "国情国策", "社会责任", "文化传承"],
            "时事政治": ["时事热点", "价值观教育"],
        },
    },
    "高中": {
        "高中语文": {
            "语言文字运用": ["字音字形", "词语成语", "病句", "语言表达", "连贯得体", "图文转换"],
            "现代文阅读": ["论述类文本", "实用类文本", "文学类文本", "小说", "散文", "诗歌"],
            "古诗文阅读": ["文言文阅读", "古代诗歌鉴赏", "名篇名句默写"],
            "写作": ["任务驱动型作文", "材料作文", "命题作文", "议论文", "记叙文"],
            "文化常识": ["文学常识", "文化常识", "名著阅读"],
        },
        "高中数学": {
            "集合与常用逻辑": ["集合", "常用逻辑用语"],
            "函数": ["函数的概念", "基本初等函数", "函数的应用", "导数及其应用"],
            "三角函数": ["任意角与弧度制", "三角函数", "三角恒等变换", "解三角形"],
            "数列": ["数列的概念", "等差数列", "等比数列", "数列求和"],
            "不等式": ["一元二次不等式", "基本不等式", "线性规划"],
            "平面向量": ["向量的概念", "向量的运算", "向量的应用"],
            "解析几何": ["直线与圆", "圆锥曲线", "曲线与方程"],
            "立体几何": ["空间几何体", "点线面的位置关系", "空间向量"],
            "概率与统计": ["计数原理", "概率", "统计", "随机变量及其分布"],
            "复数": ["复数的概念", "复数的运算"],
        },
        "高中英语": {
            "词汇": ["课标词汇", "高频词汇", "词义辨析", "短语搭配"],
            "语法": ["时态语态", "非谓语动词", "情态动词", "虚拟语气", "名词性从句", "定语从句", "状语从句", "特殊句式"],
            "阅读理解": ["阅读理解", "七选五", "完形填空"],
            "写作": ["应用文写作", "读后续写", "概要写作", "书面表达"],
            "语言运用": ["语法填空", "短文改错", "情景交际"],
        },
        "高中物理": {
            "力学": ["运动的描述", "匀变速直线运动", "相互作用", "牛顿运动定律", "曲线运动", "万有引力", "机械能", "动量"],
            "电磁学": ["静电场", "恒定电流", "磁场", "电磁感应", "交变电流", "传感器"],
            "热学": ["分子动理论", "热力学定律", "气体"],
            "光学": ["几何光学", "物理光学"],
            "原子与近代物理": ["原子结构", "原子核", "波粒二象性", "相对论"],
            "振动与波": ["机械振动", "机械波", "电磁波"],
        },
        "高中化学": {
            "化学基本概念": ["物质的量", "氧化还原反应", "离子反应", "化学计量"],
            "元素化合物": ["金属及其化合物", "非金属及其化合物", "无机推断"],
            "化学反应原理": ["化学反应与能量", "化学反应速率", "化学平衡", "水溶液中的离子平衡", "电化学"],
            "有机化学": ["烃", "烃的衍生物", "有机合成", "营养物质", "高分子化合物"],
            "物质结构与性质": ["原子结构", "分子结构", "晶体结构", "化学键"],
            "化学实验": ["实验基本操作", "物质的制备", "实验探究", "综合实验"],
        },
        "高中生物": {
            "分子与细胞": ["细胞的分子组成", "细胞的结构", "细胞的代谢", "细胞的增殖与分化", "细胞的衰老与凋亡"],
            "遗传与进化": ["遗传的分子基础", "遗传的基本规律", "生物的变异", "生物的进化"],
            "稳态与环境": ["人体的内环境", "神经调节", "体液调节", "免疫调节", "植物激素", "生态系统", "生态环境的保护"],
            "生物技术与工程": ["基因工程", "细胞工程", "胚胎工程", "发酵工程"],
        },
        "高中历史": {
            "政治史": ["古代中国的政治制度", "近代中国的民主革命", "现代中国的政治建设", "古代希腊罗马政治", "欧美代议制"],
            "经济史": ["古代中国经济", "近代中国经济", "现代中国经济", "资本主义世界市场", "苏联经济", "经济全球化"],
            "文化史": ["古代中国思想", "近代中国思想", "现代中国思想", "西方人文精神", "科学技术"],
            "改革与战争": ["中外改革", "两次世界大战", "冷战格局"],
        },
        "高中地理": {
            "自然地理": ["宇宙中的地球", "大气", "水", "地表形态", "自然环境的整体性与差异性"],
            "人文地理": ["人口", "城市", "农业", "工业", "交通运输", "人类与地理环境"],
            "区域地理": ["区域可持续发展", "中国区域地理", "世界区域地理"],
            "地理信息技术": ["遥感", "全球定位系统", "地理信息系统"],
        },
        "高中政治": {
            "经济与社会": ["生活与消费", "生产与经济制度", "收入与分配", "社会主义市场经济", "新发展理念"],
            "政治与法治": ["公民的政治生活", "政府的职能", "人民代表大会制度", "中国共产党的领导", "依法治国"],
            "哲学与文化": ["辩证唯物论", "唯物辩证法", "认识论", "历史唯物主义", "文化传承与创新"],
            "当代国际社会": ["国际关系", "我国外交政策"],
        },
    },
}


# ---------------------------------------------------------------------------
# 幂等创建辅助函数
# ---------------------------------------------------------------------------

async def get_or_create_subject(db: AsyncSession, name: str, slug: str, description: str) -> Subject:
    # 优先按 slug 匹配；若已存在同名但不同 slug 的学科，则复用避免触发 UNIQUE(name)。
    result = await db.execute(select(Subject).where(Subject.slug == slug))
    existing = result.scalars().first()
    if existing:
        return existing
    result = await db.execute(select(Subject).where(Subject.name == name))
    existing = result.scalars().first()
    if existing:
        return existing
    obj = Subject(
        name=name,
        slug=slug,
        description=description,
        required_review_count=1,
    )
    db.add(obj)
    await db.commit()
    await db.refresh(obj)
    logger.info("  创建学科: %s (%s)", name, slug)
    return obj


async def get_or_create_tag_category(db: AsyncSession, name: str, subject_id: int, sort_order: int) -> TagCategory:
    result = await db.execute(
        select(TagCategory).where(
            TagCategory.subject_id == subject_id,
            TagCategory.name == name,
        )
    )
    existing = result.scalars().first()
    if existing:
        return existing
    obj = TagCategory(name=name, subject_id=subject_id, sort_order=sort_order, is_active=True)
    db.add(obj)
    await db.commit()
    await db.refresh(obj)
    return obj


async def get_or_create_tag(db: AsyncSession, name: str, subject_id: int, category_id: int | None) -> Tag:
    result = await db.execute(
        select(Tag).where(
            Tag.subject_id == subject_id,
            Tag.name == name,
        )
    )
    existing = result.scalars().first()
    if existing:
        return existing
    obj = Tag(name=name, subject_id=subject_id, category_id=category_id, color="#grey")
    db.add(obj)
    await db.commit()
    await db.refresh(obj)
    return obj


async def get_or_create_knowledge_point(
    db: AsyncSession, name: str, subject_id: int, parent_id: int | None = None
) -> KnowledgePoint:
    result = await db.execute(
        select(KnowledgePoint).where(
            KnowledgePoint.subject_id == subject_id,
            KnowledgePoint.parent_id == parent_id,
            KnowledgePoint.name == name,
        )
    )
    existing = result.scalars().first()
    if existing:
        return existing

    base_slug = slugify(name) or "kp"
    slug = base_slug
    counter = 1
    while True:
        result = await db.execute(
            select(KnowledgePoint).where(
                KnowledgePoint.subject_id == subject_id,
                KnowledgePoint.slug == slug,
            )
        )
        if not result.scalars().first():
            break
        slug = f"{base_slug}-{counter}"
        counter += 1

    obj = KnowledgePoint(name=name, slug=slug, subject_id=subject_id, parent_id=parent_id)
    db.add(obj)
    await db.commit()
    await db.refresh(obj)
    return obj


async def seed_subject_with_content(
    db: AsyncSession, stage: str, subject_name: str, tree: dict
) -> Subject:
    subject_slug = SUBJECT_SLUGS.get(subject_name) or slugify(subject_name) or "subject"
    subject = await get_or_create_subject(
        db,
        name=subject_name,
        slug=subject_slug,
        description=f"{stage}阶段 {subject_name}",
    )

    # 标签分类 + 标签
    cat_id_map: dict[str, int] = {}
    for cat in TAG_CATEGORIES:
        cat_obj = await get_or_create_tag_category(db, cat["name"], subject.id, cat["sort_order"])
        cat_id_map[cat["name"]] = cat_obj.id
        for tag_name in TAGS_BY_CATEGORY.get(cat["name"], []):
            await get_or_create_tag(db, tag_name, subject.id, cat_obj.id)

    # 知识点树（一级 -> 二级知识点列表）
    for level1_name, level2_names in tree.items():
        level1 = await get_or_create_knowledge_point(db, level1_name, subject.id)
        for level2_name in level2_names:
            await get_or_create_knowledge_point(db, level2_name, subject.id, level1.id)

    return subject


async def main() -> None:
    created_subjects = 0
    skipped_subjects = 0

    async with SessionLocal() as db:
        for stage, subjects in SUBJECTS.items():
            logger.info("=== 初始化「%s」阶段 ===", stage)
            for subject_name, tree in subjects.items():
                subject = await seed_subject_with_content(db, stage, subject_name, tree)
                # 判断是否本次新建（通过一个粗粒度日志即可）
                created_subjects += 1
                logger.info("  完成学科: %s", subject.name)

    await dispose_engine()
    logger.info("初始化完成。可重复运行，脚本会自动跳过已存在的数据。")


if __name__ == "__main__":
    asyncio.run(main())
