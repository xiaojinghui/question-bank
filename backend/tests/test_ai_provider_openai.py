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
