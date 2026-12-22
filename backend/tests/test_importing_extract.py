"""Phase 2 单测:抽取阶段拆分件(temp_id 分配、PromptBuilder tag 注入、图片遮罩还原)。"""

import io

import app.services.importing.extract as extract_module
from app.models.subject import Subject
from app.models.tag import Tag
from app.models.tag_category import TagCategory
from app.schemas.ai import AIQuestion
from app.services.importing.extract import AIExtractor, _assign_temp_ids
from app.services.importing.ingest import CanonicalDoc, FigureImage
from app.services.importing.prompt import PromptBuilder


def test_assign_temp_ids_fills_and_links_children():
    items = [
        {"content": "材料题", "children": [{"content": "子题1"}, {"content": "子题2"}]},
        {"content": "独立题", "id": "keep-me"},
    ]
    out = _assign_temp_ids(items)

    parent = out[0]
    assert parent["id"]
    for child in parent["children"]:
        assert child["id"]
        assert child["parent_id"] == parent["id"]
    # 已有 id 的题保持不变。
    assert out[1]["id"] == "keep-me"
    assert "parent_id" not in out[1]


async def test_prompt_builder_injects_tag_context(db_session):
    subject = Subject(name="数学", slug="math")
    db_session.add(subject)
    await db_session.commit()
    await db_session.refresh(subject)

    category = TagCategory(name="年份", subject_id=subject.id, sort_order=1)
    db_session.add(category)
    await db_session.commit()
    await db_session.refresh(category)
    db_session.add(Tag(name="2024", category_id=category.id, subject_id=subject.id))
    await db_session.commit()

    prompt = await PromptBuilder().build(db_session, mode="extract", subject_id=None)

    # 分类与标签都进入 prompt 上下文。
    assert "年份" in prompt
    assert "2024" in prompt


async def test_prompt_builder_uses_vision_prompt_and_skips_tag_context(db_session):
    """视觉路径改用精简视觉 prompt,且不注入 tag 上下文。"""
    subject = Subject(name="数学", slug="math")
    db_session.add(subject)
    await db_session.commit()
    await db_session.refresh(subject)

    category = TagCategory(name="年份", subject_id=subject.id, sort_order=1)
    db_session.add(category)
    await db_session.commit()
    await db_session.refresh(category)
    db_session.add(Tag(name="2024", category_id=category.id, subject_id=subject.id))
    await db_session.commit()

    prompt = await PromptBuilder().build(
        db_session, mode="extract", subject_id=subject.id, is_vision=True
    )

    # 走视觉默认 prompt:保留 @@FIGn@@ 题图规则与 JSON 结构,去掉 Markdown 措辞。
    assert prompt.startswith("你是一个专业的数学题目提取助手。请分析下面提供的图片")
    assert "@@FIG1@@" in prompt
    assert "knowledge_points" in prompt
    assert "Markdown" not in prompt
    # 视觉 prompt 无 {tags} 占位 → 不注入 tag 上下文,避免白增长度。
    assert "2024" not in prompt


async def test_prompt_builder_solve_ignores_is_vision(db_session):
    """solve 恒走解题 prompt,is_vision 不影响键选择。"""
    prompt = await PromptBuilder().build(
        db_session, mode="solve", subject_id=None, is_vision=True
    )

    assert "解题思路" in prompt
    assert "请分析下面提供的图片" not in prompt


async def test_extract_passes_is_vision_flag_to_prompt_builder(monkeypatch, db_session):
    """视觉抽取传 is_vision=True,文本抽取传 False(分流在 PromptBuilder 层)。"""
    stub_provider = _StubProvider([AIQuestion(q_type="single_choice", content="题干")])

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "openai", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    builder = _RecordingPromptBuilder()
    extractor = AIExtractor(prompt_builder=builder, enricher=_StubEnricher())

    await extractor.extract("", db_session, images=[b"page-1"], mode="extract", subject_id=None)
    await extractor.extract("纯文本", db_session, mode="extract", subject_id=None)

    assert builder.is_vision_calls == [True, False]


class _StubPromptBuilder:
    async def build(self, db, *, mode, subject_id, is_vision=False):
        return "STUB_PROMPT"


class _RecordingPromptBuilder:
    """记录 build 收到的 is_vision,用于验证调用点的视觉/文本分流。"""

    def __init__(self):
        self.is_vision_calls: list[bool] = []

    async def build(self, db, *, mode, subject_id, is_vision=False):
        self.is_vision_calls.append(is_vision)
        return "STUB_PROMPT"


class _StubEnricher:
    async def enrich(self, questions, *, subject_id, provider, config):
        return None


class _StubProvider:
    def __init__(self, questions):
        self._questions = questions
        self.received_content = None
        self.received_image_data = None
        self.received_images = None

    async def extract_questions(self, content, image_data=None, images=None, config=None, figs=None):
        self.received_content = content
        self.received_image_data = image_data
        self.received_images = images
        self.received_figs = figs
        return self._questions


async def test_extract_masks_images_before_ai_and_restores_after(monkeypatch, db_session):
    original_image = '![](/static/media/t1/a.png){width="1.59in" height="1.18in"}'
    doc_content = f"第一题：见图 {original_image}\n"

    stub_provider = _StubProvider(
        [AIQuestion(q_type="single_choice", content="第一题：见图 @@IMG0@@")]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "gemini", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(doc_content, db_session, mode="extract", subject_id=None)

    # AI 实际收到的内容不含真实图片路径/尺寸,只有占位符。
    assert original_image not in stub_provider.received_content
    assert "@@IMG0@@" in stub_provider.received_content

    # 还原后的题目 content 里包含完整原始图片 token。
    assert original_image in result[0]["content"]


async def test_extract_strips_hallucinated_placeholder_not_in_map(monkeypatch, db_session):
    """真实场景复现:文档只有 1 张图,但 AI 额外幻觉出一个不存在的 @@IMG1@@ 编号。"""
    original_image = "![](/static/media/t1/a.png)"
    doc_content = f"第一题：见图 {original_image}\n"

    stub_provider = _StubProvider(
        [
            AIQuestion(
                q_type="single_choice",
                content="第一题：见图 @@IMG0@@",
                options=["A. 正常选项", "B. 幻觉图 @@IMG1@@"],
            )
        ]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "gemini", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(doc_content, db_session, mode="extract", subject_id=None)

    # 真实存在的占位符被正确还原。
    assert result[0]["content"] == f"第一题：见图 {original_image}"
    # 幻觉出的占位符不会原样落库,只是被清掉。
    assert "@@IMG1@@" not in result[0]["options"][1]
    assert result[0]["options"][1] == "B. 幻觉图 "


async def test_extract_recovers_when_ai_writes_wrong_placeholder_number(monkeypatch, db_session):
    """真实场景复现:文档有 2 张图,AI 把第 2 张的编号写错(如 @@IMG1@@ → @@IMG2@@),
    但第一张编号是对的。应按出现顺序把写错编号的占位符补配给唯一未被引用的图。"""
    image_a = "![](/static/media/t1/a.png)"
    image_b = '![](/static/media/t1/b.png){width="3in"}'
    doc_content = f"第一题：见图 {image_a}\n\n第二题：见图 {image_b}\n"

    stub_provider = _StubProvider(
        [
            AIQuestion(q_type="single_choice", content="第一题：见图 @@IMG0@@"),
            # 正确编号应为 @@IMG1@@,这里模拟 AI 写错成不存在的 @@IMG2@@。
            AIQuestion(q_type="single_choice", content="第二题：见图 @@IMG2@@"),
        ]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "gemini", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(doc_content, db_session, mode="extract", subject_id=None)

    assert result[0]["content"] == f"第一题：见图 {image_a}"
    assert result[1]["content"] == f"第二题：见图 {image_b}"


async def test_extract_without_images_is_a_no_op_for_masking(monkeypatch, db_session):
    stub_provider = _StubProvider([AIQuestion(q_type="single_choice", content="没有图片的题目")])

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "gemini", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract("没有图片的内容", db_session, mode="extract", subject_id=None)

    assert "没有图片的内容" in stub_provider.received_content
    assert result[0]["content"] == "没有图片的题目"


async def test_extract_passes_multiple_images_to_provider(monkeypatch, db_session):
    stub_provider = _StubProvider([AIQuestion(q_type="single_choice", content="公式题")])
    resolved_vision = None

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        nonlocal resolved_vision
        resolved_vision = is_vision
        return "openai", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(
        "",
        db_session,
        images=[b"page-1", b"page-2", b"page-3"],
        mode="extract",
        subject_id=None,
    )

    assert resolved_vision is True
    assert stub_provider.received_image_data is None
    assert stub_provider.received_images == [b"page-1", b"page-2", b"page-3"]
    assert result[0]["content"] == "公式题"


async def test_extract_passes_pdf_figures_and_restores_placeholders(monkeypatch, db_session):
    """视觉路径把题图小图按序编号交给 provider,并把 @@FIGn@@ 还原成真实题图 markdown。"""
    figures = [
        FigureImage(page=2, data=b"fig-1", url="/static/media/t1/fig-2-1.png"),
        FigureImage(page=2, data=b"fig-2", url="/static/media/t1/fig-2-2.png"),
    ]
    stub_provider = _StubProvider(
        [AIQuestion(q_type="single_choice", content="函数图像见图 @@FIG2@@")]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "openai", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(
        "",
        db_session,
        images=[b"page-2"],
        figures=figures,
        mode="extract",
        subject_id=None,
    )

    # 小图按随附顺序编号(占位符, 图片字节, 页码)。
    assert stub_provider.received_figs == [
        ("@@FIG1@@", b"fig-1", 2),
        ("@@FIG2@@", b"fig-2", 2),
    ]
    assert stub_provider.received_images == [b"page-2"]
    assert result[0]["content"] == "函数图像见图 ![图](/static/media/t1/fig-2-2.png)"


async def test_extract_recovers_misnumbered_figure_and_drops_extra_placeholders(
    monkeypatch, db_session
):
    """题图编号写错时按出现顺序补配;补配不上的一律清空,绝不让裸 @@FIGn@@ 落库。"""
    figures = [FigureImage(page=3, data=b"fig-1", url="/static/media/t1/fig-3-1.png")]
    stub_provider = _StubProvider(
        [
            AIQuestion(q_type="free_response", content="见图 @@FIG5@@"),
            AIQuestion(
                q_type="free_response",
                content="另一处 @@FIG9@@",
                options=["A. 无图"],
                analysis="解析也提到 @@FIG9@@",
            ),
        ]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "openai", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(
        "",
        db_session,
        images=[b"page-3"],
        figures=figures,
        mode="extract",
        subject_id=None,
    )

    assert result[0]["content"] == "见图 ![图](/static/media/t1/fig-3-1.png)"
    assert result[1]["content"] == "另一处 "
    assert result[1]["analysis"] == "解析也提到 "
    assert "@@FIG" not in str(result)


async def test_extract_text_path_strips_stray_figure_placeholders(monkeypatch, db_session):
    """文本路径不存在 PDF 题图,残留的 @@FIGn@@ 兜底清空。"""
    stub_provider = _StubProvider(
        [AIQuestion(q_type="single_choice", content="题干 @@FIG1@@ 末尾")]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "gemini", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract("纯文本内容", db_session, mode="extract", subject_id=None)

    assert result[0]["content"] == "题干  末尾"
    assert "@@FIG" not in str(result)


async def test_extract_vision_without_figures_has_no_figure_kwargs(monkeypatch, db_session):
    """非 PDF 的视觉路径(单图导入)不传题图,行为不变。"""
    stub_provider = _StubProvider([AIQuestion(q_type="single_choice", content="题干")])

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "gemini", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(
        "", db_session, image_data=b"single-image", mode="extract", subject_id=None
    )

    assert stub_provider.received_figs is None
    assert stub_provider.received_image_data == b"single-image"
    assert result[0]["content"] == "题干"


async def test_extract_strips_page_suffix_copied_from_figure_legend(monkeypatch, db_session):
    """模型照抄 legend 时可能把页码后缀一起写进题干,还原后不得残留「（第N页）」。"""
    figures = [FigureImage(page=2, data=b"fig-1", url="/static/media/t1/fig-2-1.png")]
    stub_provider = _StubProvider(
        [
            AIQuestion(q_type="free_response", content="见图 @@FIG1@@（第2页）"),
            AIQuestion(q_type="free_response", content="无空格的 @@FIG1@@（第 2 页）"),
            AIQuestion(q_type="free_response", content="幻觉编号 @@FIG9@@（第3页）"),
            AIQuestion(q_type="free_response", content="正常引用 @@FIG1@@"),
        ]
    )

    async def _stub_resolve_active_provider(db, *, is_vision=False):
        return "openai", {}

    monkeypatch.setattr(extract_module, "resolve_active_provider", _stub_resolve_active_provider)
    monkeypatch.setattr(extract_module, "get_ai_provider", lambda name: stub_provider)

    extractor = AIExtractor(prompt_builder=_StubPromptBuilder(), enricher=_StubEnricher())
    result = await extractor.extract(
        "",
        db_session,
        images=[b"page-2"],
        figures=figures,
        mode="extract",
        subject_id=None,
    )

    image = "![图](/static/media/t1/fig-2-1.png)"
    # 页码后缀被折叠掉,占位符正常还原。
    assert result[0]["content"] == f"见图 {image}"
    assert result[1]["content"] == f"无空格的 {image}"
    # 幻觉编号(无可补配资源)连页码后缀一起清空。
    assert result[2]["content"] == "幻觉编号 "
    # 无后缀的纯占位符还原不受影响。
    assert result[3]["content"] == f"正常引用 {image}"
    for item in result:
        assert "页" not in item["content"]
        assert "@@FIG" not in item["content"]


async def test_process_image_passes_figures_to_extract(monkeypatch):
    """S4:process_image 把 ingest 产出的 doc.figures 与整图 image_data 一起交给 extract。"""
    from app.services.doc_processor import DocProcessor

    doc = CanonicalDoc(
        task_id="t-img",
        image_data=b"\x89PNG-full-image",
        image_url="/static/media/t-img/uploaded_image.png",
        figures=[FigureImage(page=1, data=b"fig-1", url="/static/media/t-img/fig-1-1.png")],
    )

    class _StubImageIngestor:
        async def ingest(self, image_file, *, task_id=None, db=None):
            self.received_db = db
            return doc

    class _RecordingAIExtractor:
        def __init__(self):
            self.received_figures = None
            self.received_image_data = None

        async def extract(
            self,
            content,
            db,
            *,
            image_data=None,
            images=None,
            figures=None,
            filename=None,
            mode="extract",
            subject_id=None,
        ):
            self.received_image_data = image_data
            self.received_figures = figures
            return [{"id": "q1", "content": "题干"}]

    processor = DocProcessor()
    processor._image_ingestor = _StubImageIngestor()
    recorder = _RecordingAIExtractor()
    processor._ai_extractor = recorder

    result = await processor.process_image(io.BytesIO(b"raw"), db=object())

    assert recorder.received_image_data == b"\x89PNG-full-image"
    assert recorder.received_figures == doc.figures
    assert result["questions"] == [{"id": "q1", "content": "题干"}]
    assert result["image_url"] == "/static/media/t-img/uploaded_image.png"
