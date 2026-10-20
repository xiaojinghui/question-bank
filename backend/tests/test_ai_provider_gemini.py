"""Gemini provider 视觉路径(页图 + PDF 题图小图)的请求组装。"""

import sys
import types

from app.services.ai_provider import GeminiProvider


def _install_fake_genai(monkeypatch):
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

            class _Response:
                text = "[]"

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
