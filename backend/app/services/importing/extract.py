"""抽取策略:AIExtractor(provider 配置 → prompt → 抽取 → KP 富化 → temp_id)。

产出"legacy 字符串形态"的 dict 列表(RawQuestion),喂给归一化漏斗;不产出 v2。
"""
from __future__ import annotations

import logging
import uuid
from typing import Optional, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.ai import AIQuestion
from app.services.ai_provider import get_ai_provider
from app.services.structured_parser import parse_structured

from .enrich import KnowledgePointEnricher
from .image_mask import mask_images, restore_figures, restore_images
from .ingest import FigureImage
from .prompt import PromptBuilder
from .provider_config import resolve_active_provider

logger = logging.getLogger(__name__)


class ExtractionStrategy(Protocol):
    """把归一化前的"原始内容 → RawQuestion 列表"抽象成可插拔策略。"""

    async def extract(
        self,
        content: str,
        db: AsyncSession,
        *,
        image_data: bytes | None = None,
        images: list[bytes] | None = None,
        figures: list[FigureImage] | None = None,
        filename: str | None = None,
        mode: str = "extract",
        subject_id: Optional[int] = None,
    ) -> list[dict]: ...



def _assign_temp_ids(items: list[dict], parent_temp_id: Optional[str] = None) -> list[dict]:
    """给抽取结果分配临时 id 并递归处理材料题 children 的 parent_id。"""
    processed = []
    for item in items:
        if "id" not in item or not item["id"]:
            item["id"] = str(uuid.uuid4())
        if parent_temp_id:
            item["parent_id"] = parent_temp_id
        if item.get("children"):
            item["children"] = _assign_temp_ids(item["children"], item["id"])
        processed.append(item)
    return processed


class AIExtractor:
    def __init__(
        self,
        prompt_builder: Optional[PromptBuilder] = None,
        enricher: Optional[KnowledgePointEnricher] = None,
    ) -> None:
        self.prompt_builder = prompt_builder or PromptBuilder()
        self.enricher = enricher or KnowledgePointEnricher()

    async def extract(
        self,
        content: str,
        db: AsyncSession,
        *,
        image_data: bytes | None = None,
        images: list[bytes] | None = None,
        figures: list[FigureImage] | None = None,
        filename: str | None = None,
        mode: str = "extract",
        subject_id: Optional[int] = None,
    ) -> list[dict]:
        has_images = bool(image_data or images)
        provider_name, config = await resolve_active_provider(db, is_vision=has_images)
        if provider_name is None:
            logger.warning("No active AI provider configuration found.")
            return []

        config["AI_EXTRACT_PROMPT"] = await self.prompt_builder.build(
            db, mode=mode, subject_id=subject_id, is_vision=has_images
        )

        provider = get_ai_provider(provider_name)

        # 视觉抽取没有 markdown 文本可遮罩;文本抽取才需要把图片 token 换成占位符再喂给 AI。
        masked_content = content
        image_map: dict[str, str] = {}
        if not has_images and content:
            masked_content, image_map = mask_images(content)

        # PDF 题图:小图按随附顺序编号 @@FIG1@@/@@FIG2@@/…,还原成 ![图](url)。
        # 页码只随 legend 提示模型(便于跨页对齐),不进入占位符本身。
        fig_items: list[tuple[str, bytes, int]] = []
        fig_map: dict[str, str] = {}
        if has_images and figures:
            for index, figure in enumerate(figures, start=1):
                placeholder = f"@@FIG{index}@@"
                fig_items.append((placeholder, figure.data, figure.page))
                fig_map[placeholder] = f"![图]({figure.url})"

        final_content = masked_content
        if filename:
            final_content = f"文件名: {filename}\n\n{masked_content}"

        try:
            questions = await provider.extract_questions(
                final_content,
                image_data,
                images=images,
                config=config,
                figs=fig_items or None,
            )
            # 文本路径无论是否遮罩到图片都跑还原,以清掉 AI 凭空写出的裸露占位符;视觉路径不涉及。
            if not has_images:
                questions = self._restore_images(questions, image_map)
                # 文本路径不应出现 PDF 题图占位符,兜底清空,避免裸 @@FIGn@@ 落库。
                questions = self._restore_figures(questions, {})
            else:
                questions = self._restore_figures(questions, fig_map)
            await self.enricher.enrich(
                questions, subject_id=subject_id, provider=provider, config=config
            )
            extracted = [q.model_dump() for q in questions]
            return _assign_temp_ids(extracted)
        except Exception as e:
            logger.error(f"AI Provider error: {e}")
            raise

    @staticmethod
    def _restore_images(
        questions: list[AIQuestion], image_map: dict[str, str]
    ) -> list[AIQuestion]:
        """把 AI 返回题目里的 @@IMGn@@ 占位符换回真实图片 token(容忍编号写错)，并记录异常。"""
        dumped = [q.model_dump() for q in questions]
        restored, dropped, unresolved = restore_images(dumped, image_map)
        if dropped:
            logger.warning(
                "AI extraction referenced %d more image placeholder(s) than exist; extras stripped",
                dropped,
            )
        if unresolved:
            logger.warning(
                "AI extraction result is missing %d/%d image placeholder(s)",
                unresolved, len(image_map),
            )
        return [AIQuestion(**item) for item in restored]

    @staticmethod
    def _restore_figures(
        questions: list[AIQuestion], fig_map: dict[str, str]
    ) -> list[AIQuestion]:
        """把视觉路径里的 @@FIGn@@ 占位符换回题图 token(编号容错 + 清空多余占位符)。

        策略与 ``_restore_images`` 一致,但用 PDF 题图自己的映射,不吃文档图片的 ``@@IMGn@@``。
        传空映射时等价于清空所有 @@FIGn@@。
        """
        if not questions and not fig_map:
            return questions
        dumped = [q.model_dump() for q in questions]
        restored, dropped, unresolved = restore_figures(dumped, fig_map)
        if dropped:
            logger.warning(
                "AI extraction referenced %d more figure placeholder(s) than exist; extras stripped",
                dropped,
            )
        if unresolved:
            logger.warning(
                "AI extraction result is missing %d/%d figure placeholder(s)",
                unresolved, len(fig_map),
            )
        return [AIQuestion(**item) for item in restored]


class TemplateExtractor:
    """确定性、无 AI 的标签模板解析(【题目】【选项】【答案】…)。忽略图像/学科。"""

    async def extract(
        self,
        content: str,
        db: AsyncSession,
        *,
        image_data: bytes | None = None,
        images: list[bytes] | None = None,
        figures: list[FigureImage] | None = None,
        filename: str | None = None,
        mode: str = "extract",
        subject_id: Optional[int] = None,
    ) -> list[dict]:
        return parse_structured(content)
