"""OpenAI 兼容 provider 的 JSON 解析容错(app.services.ai_provider.OpenAIProvider)。"""

import sys
import types

import pytest

from app.services.ai_provider import OpenAIProvider


class _FakeMessage:
    def __init__(self, content):
        self.content = content


class _FakeChoice:
    def __init__(self, content):
        self.message = _FakeMessage(content)


class _FakeResponse:
    def __init__(self, content):
        self.choices = [_FakeChoice(content)]


class _FakeCompletions:
    def __init__(self, content):
        self._content = content
        self.last_kwargs = None

    async def create(self, **kwargs):
        self.last_kwargs = kwargs
        return _FakeResponse(self._content)


class _FakeChat:
    def __init__(self, content):
        self.completions = _FakeCompletions(content)


class _FakeAsyncOpenAI:
    def __init__(self, response_content):
        self._content = response_content

    def __call__(self, *args, **kwargs):
        self.chat = _FakeChat(self._content)
        return self


def _install_fake_openai(monkeypatch, response_content):
    module = types.ModuleType("openai")
    fake_client = _FakeAsyncOpenAI(response_content)
    module.AsyncOpenAI = fake_client
    module._fake_client = fake_client
    monkeypatch.setitem(sys.modules, "openai", module)
    return module


@pytest.mark.parametrize(
    "response_content,expected",
    [
        # 标准包裹形态
        ('{"questions": [{"q_type": "single_choice", "content": "a"}, {"q_type": "single_choice", "content": "b"}]}', 2),
        # 裸列表
        ('[{"q_type": "single_choice", "content": "a"}]', 1),
        # 裸单题对象(dashscope/Qwen 实测会这样返回)
        ('{"q_type": "free_response", "content": "Q", "thinking": "t"}', 1),
    ],
)
async def test_openai_extract_normalizes_response_shapes(monkeypatch, response_content, expected):
    _install_fake_openai(monkeypatch, response_content)

    provider = OpenAIProvider()
    result = await provider.extract_questions("内容", None, {"API_KEY": "k"})

    assert len(result) == expected


async def test_openai_extract_sends_multiple_images(monkeypatch):
    module = _install_fake_openai(
        monkeypatch,
        '{"questions": [{"q_type": "single_choice", "content": "Q"}]}',
    )

    provider = OpenAIProvider()
    result = await provider.extract_questions(
        "内容",
        None,
        images=[b"\x89PNG-page-1", b"\x89PNG-page-2"],
        config={"API_KEY": "k"},
    )

    request_kwargs = module._fake_client.chat.completions.last_kwargs
    user_message = request_kwargs["messages"][1]
    image_parts = [
        part for part in user_message["content"] if part["type"] == "image_url"
    ]

    assert len(result) == 1
    assert user_message["content"][0]["text"].endswith("这组图片")
    assert len(image_parts) == 2


async def test_openai_extract_appends_figure_images_after_pages_with_legend(monkeypatch):
    """PDF 题图小图按序附在页图之后,并在 prompt 里声明 @@FIGn@@ 编号对应关系。"""
    module = _install_fake_openai(
        monkeypatch,
        '{"questions": [{"q_type": "single_choice", "content": "Q"}]}',
    )

    provider = OpenAIProvider()
    await provider.extract_questions(
        "内容",
        None,
        images=[b"\x89PNG-page-1"],
        figs=[
            ("@@FIG1@@", b"\x89PNG-fig-1", 2),
            ("@@FIG2@@", b"\x89PNG-fig-2", 5),
        ],
        config={"API_KEY": "k"},
    )

    user_message = module._fake_client.chat.completions.last_kwargs["messages"][1]
    text = user_message["content"][0]["text"]
    image_parts = [
        part for part in user_message["content"] if part["type"] == "image_url"
    ]

    assert len(image_parts) == 3
    assert "前 1 张图片是整页截图" in text
    # 编号带页码便于跨页对齐,页码只出现在说明文字里。
    assert "@@FIG1@@（第2页）" in text
    assert "@@FIG2@@（第5页）" in text


async def test_openai_detect_figures_parses_normalized_bboxes(monkeypatch):
    """detect_figures 解析模型返回的归一化 bbox JSON。"""
    _install_fake_openai(
        monkeypatch,
        '{"figures": [{"bbox": [0.1, 0.2, 0.4, 0.5], "confidence": 0.9}]}',
    )

    provider = OpenAIProvider()
    boxes = await provider.detect_figures(b"\x89PNG-page", {"API_KEY": "k"})

    assert [box.as_tuple() for box in boxes] == [(0.1, 0.2, 0.4, 0.5)]
    assert boxes[0].confidence == 0.9


async def test_openai_detect_figures_reraises_429(monkeypatch):
    """429 / RESOURCE_EXHAUSTED 必须向上抛,不可吞。"""
    module = types.ModuleType("openai")

    class _Completions:
        async def create(self, **kwargs):
            raise ValueError("429 rate limit exceeded")

    class _Chat:
        completions = _Completions()

    class _Client:
        def __init__(self, *args, **kwargs):
            self.chat = _Chat()

    module.AsyncOpenAI = _Client
    monkeypatch.setitem(sys.modules, "openai", module)

    provider = OpenAIProvider()
    with pytest.raises(ValueError):
        await provider.detect_figures(b"\x89PNG-page", {"API_KEY": "k"})
