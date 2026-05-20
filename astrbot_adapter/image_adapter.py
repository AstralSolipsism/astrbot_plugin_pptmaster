from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext

from .constants import GEMINI_TOOL_NAME


@dataclass(slots=True)
class ImageGenerationResult:
    available: bool
    filename: str
    path: str | None = None
    url: str | None = None
    error: str | None = None
    raw: str = ""


class GeminiToolImageAdapter:
    def __init__(self, context: Any, tool_name: str = GEMINI_TOOL_NAME) -> None:
        self.context = context
        self.tool_name = tool_name

    def tool(self):
        if self.context is None or not hasattr(self.context, "get_llm_tool_manager"):
            return None
        manager = self.context.get_llm_tool_manager()
        if manager is None or not hasattr(manager, "get_func"):
            return None
        return manager.get_func(self.tool_name)

    async def generate(
        self,
        *,
        prompt: str,
        event: Any,
        output_dir: Path,
        filename: str,
        aspect_ratio: str | None = None,
        resolution: str | None = None,
    ) -> ImageGenerationResult:
        tool = self.tool()
        if tool is None:
            return ImageGenerationResult(
                available=False,
                filename=filename,
                error=f"LLM tool {self.tool_name} is not registered.",
            )
        if event is None:
            return ImageGenerationResult(
                available=False,
                filename=filename,
                error="Gemini image tool requires an AstrBot message event.",
            )

        kwargs: dict[str, Any] = {"prompt": prompt, "for_forum": True}
        if aspect_ratio:
            kwargs["aspect_ratio"] = aspect_ratio
        if resolution:
            kwargs["resolution"] = resolution

        try:
            agent_context = AstrAgentContext(context=self.context, event=event)
        except Exception:
            agent_context = SimpleNamespace(context=self.context, event=event)
        run_context = ContextWrapper(agent_context)
        result = await tool.call(run_context, **kwargs)
        parsed = self._parse_result_text(str(result), filename)
        if parsed.path:
            source_path = Path(parsed.path)
            if source_path.is_file():
                output_dir.mkdir(parents=True, exist_ok=True)
                target = output_dir / filename
                if source_path.resolve() != target.resolve():
                    shutil.copy2(source_path, target)
                parsed.path = str(target)
        return parsed

    def _parse_result_text(self, text: str, filename: str) -> ImageGenerationResult:
        path_match = re.search(
            r"(?:本地路径|Local path|path)[^:：\n]*[:：]\s*(.+)",
            text,
            re.I,
        )
        if path_match:
            return ImageGenerationResult(
                available=True,
                filename=filename,
                path=path_match.group(1).strip(),
                raw=text,
            )
        url_match = re.search(r"(https?://\S+)", text)
        if url_match:
            return ImageGenerationResult(
                available=True,
                filename=filename,
                url=url_match.group(1).strip(),
                raw=text,
            )
        return ImageGenerationResult(
            available=False,
            filename=filename,
            error=text.strip() or "Gemini image tool returned no image path or URL.",
            raw=text,
        )
