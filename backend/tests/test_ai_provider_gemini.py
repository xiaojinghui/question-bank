"""Gemini provider 视觉路径(页图 + PDF 题图小图)的请求组装。"""

import sys
import types

import pytest

from app.services.ai_provider import GeminiProvider
from app.services.importing.figure_vision import FIGURE_DETECT_PROMPT


def _install_fake_genai(monkeypatch, text="[]", exc=None):
    """用 sys.modules 假 google.genai 捕获 contents/config,避免真实网络调用。"""
    captured = {}

    class _Part:
        @staticmethod
        def from_bytes(data, mime_type):
            return {"data": data, "mime_type": mime_type}

    class _Models:
        def generate_content(self, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config

            if exc is not None:
                raise exc

            class _Response:
                pass

            _Response.text = text
            return _Response()

    class _Client:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs
            self.models = _Models()

    genai = types.ModuleType("google.genai")
    genai.Client = _Client
    types_mod = types.ModuleType("google.genai.types")
    types_mod.Part = _Part
    types_mod.GenerateContentConfig = lambda **kwargs: kwargs
    google = types.ModuleType("google")
    google.genai = genai

    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", types_mod)
    return captured


async def test_gemini_extract_appends_figure_images_after_pages_with_page_numbers(
    monkeypatch,
):
    captured = _install_fake_genai(monkeypatch)

    provider = GeminiProvider()
    result = await provider.extract_questions(
        "",
        None,
        {"API_KEY": "k", "AI_EXTRACT_PROMPT": "PROMPT{content}"},
        images=[b"\x89PNG-page-1"],
        figs=[
            ("@@FIG1@@", b"\x89PNG-fig-1", 2),
            ("@@FIG2@@", b"\x89PNG-fig-2", 5),
        ],
    )

    contents = captured["contents"]
    assert result == []
    assert isinstance(contents, list)

    legend = contents[0]
    assert legend.startswith("PROMPT")
    assert "前 1 张图片是整页截图" in legend
    assert "@@FIG1@@（第2页）" in legend
    assert "@@FIG2@@（第5页）" in legend

    # 顺序:页图在前,题图小图按序在后。
    assert [part["data"] for part in contents[1:]] == [
        b"\x89PNG-page-1",
        b"\x89PNG-fig-1",
        b"\x89PNG-fig-2",
    ]


async def test_gemini_extract_without_figures_has_no_legend(monkeypatch):
    """非 PDF 视觉路径(单图导入)不追加题图说明。"""
    captured = _install_fake_genai(monkeypatch)

    provider = GeminiProvider()
    await provider.extract_questions(
        "",
        b"\x89PNG-single",
        {"API_KEY": "k", "AI_EXTRACT_PROMPT": "PROMPT{content}"},
    )

    contents = captured["contents"]
    assert contents[0] == "PROMPT"
    assert "题图小图" not in contents[0]
    assert [part["data"] for part in contents[1:]] == [b"\x89PNG-single"]


async def test_gemini_detect_figures_parses_normalized_bboxes(monkeypatch):
    """detect_figures 走独立定位 prompt,返回归一化 bbox(自包含,非 AIQuestion)。"""
    captured = _install_fake_genai(
        monkeypatch,
        text='```json\n{"figures": [{"bbox": [0.1, 0.2, 0.4, 0.5], "confidence": 0.9}]}\n```',
    )

    provider = GeminiProvider()
    boxes = await provider.detect_figures(
        b"\x89PNG-page", {"API_KEY": "k", "MODEL_NAME": "gemini-x"}
    )

    assert [box.as_tuple() for box in boxes] == [(0.1, 0.2, 0.4, 0.5)]
    assert boxes[0].confidence == 0.9
    # 请求:定位 prompt 在前,整页图在后。
    assert captured["contents"][0] == FIGURE_DETECT_PROMPT
    assert captured["contents"][1]["data"] == b"\x89PNG-page"


async def test_gemini_detect_figures_reraises_429(monkeypatch):
    """429 / RESOURCE_EXHAUSTED 必须向上抛,不可吞。"""
    _install_fake_genai(monkeypatch, exc=ValueError("429 RESOURCE_EXHAUSTED"))

    provider = GeminiProvider()
    with pytest.raises(ValueError):
        await provider.detect_figures(b"\x89PNG-page", {"API_KEY": "k"})
