from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File
from astrbot.api.star import Context, Star

from .astrbot_adapter.constants import PLUGIN_NAME
from .astrbot_adapter.job_store import JobStatus
from .astrbot_adapter.runner import PptMasterRunner
from .astrbot_adapter.web_api import PptMasterWebApi


class PptMasterPlugin(Star):
    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | dict | None = None,
    ) -> None:
        super().__init__(context)
        self.config = dict(config or {})
        self.runner = PptMasterRunner(context, self.config)
        self.web_api = PptMasterWebApi(context, self.runner)
        self.web_api.register()

    async def initialize(self) -> None:
        await self.runner.initialize()
        logger.info("PPT Master plugin initialized.")

    async def terminate(self) -> None:
        await self.runner.terminate()
        logger.info("PPT Master plugin terminated.")

    @filter.command_group("ppt")
    def ppt_commands(self):
        """PPT Master command group."""
        pass

    @ppt_commands.command("create")
    async def ppt_create(self, event: AstrMessageEvent):
        """Create a PPT Master job from chat text."""
        yield event.plain_result(
            "正在读取资料并生成八项确认，完成前不会进入 PPT 自动生成。"
        )
        try:
            raw = self._args(event, "ppt create")
            raw, create_options = self._parse_create_options(raw)
            title, prompt = self._split_title_prompt(raw)
            job = self.runner.create_job(
                title=title,
                prompt=prompt,
                source_paths=await self._source_paths_from_event(event),
                event=event,
                start_task=False,
                template_path=create_options.get("template_path"),
            )
            prepared = await self.runner.prepare_confirmation(job.job_id, event=event)
            yield event.plain_result(self.runner.format_confirmation_message(prepared))
        except Exception as exc:
            yield event.plain_result(
                f"PPT 创建尚未开始，前置阻塞需要先解决。\n原因：{exc}"
            )

    @ppt_commands.command("status")
    async def ppt_status(self, event: AstrMessageEvent):
        """Show PPT Master job status."""
        yield event.plain_result(
            self.runner.format_job_status(self._args(event, "ppt status"))
        )

    @ppt_commands.command("cancel")
    async def ppt_cancel(self, event: AstrMessageEvent):
        """Cancel a PPT Master job."""
        job_ref = self._args(event, "ppt cancel")
        job = self.runner.resolve_job(job_ref)
        if job is None:
            yield event.plain_result("没有找到可取消的 PPT 任务。")
            return
        self.runner.cancel_job(job.job_id)
        yield event.plain_result(f"已取消 PPT 任务：{job.job_id}")

    @ppt_commands.command("confirm")
    async def ppt_confirm(self, event: AstrMessageEvent):
        """Confirm PPT Master strategy and continue generation."""
        raw = self._args(event, "ppt confirm")
        job_ref, modifications = self._split_job_ref_and_notes(raw)
        try:
            yield event.plain_result("已确认策略，开始自动生成 PPT。")
            job = await self.runner.confirm_job(
                job_ref,
                event=event,
                modifications=modifications,
                start_task=False,
            )
            if job.status is JobStatus.FINISHED:
                yield event.plain_result("PPTX 已生成，正在发送文件。")
                yield event.chain_result(self._pptx_file_chain(job))
                return
            if job.status is JobStatus.WAITING_MANUAL_IMAGE:
                yield event.plain_result(self.runner.format_job_status(job.job_id))
                return
            if job.status is JobStatus.FAILED:
                yield event.plain_result(f"PPT 生成失败：{job.error}")
                return
            yield event.plain_result(self.runner.format_job_status(job.job_id))
        except Exception as exc:
            yield event.plain_result(f"确认失败：{exc}")

    @ppt_commands.command("download")
    async def ppt_download(self, event: AstrMessageEvent):
        """Send the generated PPTX file when available."""
        job = self.runner.resolve_job(self._args(event, "ppt download"))
        if job is None or not job.result or not job.result.get("pptx"):
            yield event.plain_result("PPTX 尚未生成。")
            return
        yield event.chain_result(self._pptx_file_chain(job))

    @ppt_commands.command("preview")
    async def ppt_preview(self, event: AstrMessageEvent):
        """Show where SVG previews are stored."""
        job = self.runner.resolve_job(self._args(event, "ppt preview"))
        if job is None:
            yield event.plain_result("没有找到 PPT 任务。")
            return
        yield event.plain_result(
            "请在 AstrBot Dashboard 的 PPT Master 插件页打开 Live Preview。\n"
            f"任务 ID：{job.job_id}\n"
            "预览会读取该任务的 svg_output，本流程不会启动独立 Flask 端口。"
        )

    @ppt_commands.command("apply-annotations")
    async def ppt_apply_annotations(self, event: AstrMessageEvent):
        """Apply saved preview annotations and re-export."""
        job = self.runner.resolve_job(self._args(event, "ppt apply-annotations"))
        if job is None:
            yield event.plain_result("没有找到 PPT 任务。")
            return
        try:
            updated = await self.runner.apply_annotations(job.job_id)
            yield event.plain_result(
                f"已应用批注并重新导出：{updated.result.get('pptx') if updated.result else ''}"
            )
        except Exception as exc:
            yield event.plain_result(f"批注应用失败：{exc}")

    @ppt_commands.command("resources")
    async def ppt_resources(self, event: AstrMessageEvent):
        """Show resource pack status and degraded capabilities."""
        yield event.plain_result(self.runner.resource_status_text())

    @ppt_commands.command("resource-download")
    async def ppt_resource_download(self, event: AstrMessageEvent):
        """Download one configured resource pack."""
        pack_name = self._args(event, "ppt resource-download").strip()
        if not pack_name:
            yield event.plain_result("请提供资源包名称。")
            return
        try:
            result = self.runner.download_resource_pack(pack_name)
            yield event.plain_result(json.dumps(result, ensure_ascii=False, indent=2))
        except Exception as exc:
            yield event.plain_result(f"资源包下载失败：{exc}")

    @ppt_commands.command("template-list")
    async def ppt_template_list(self, event: AstrMessageEvent):
        """List explicit template paths."""
        templates = self.runner.list_templates()
        lines = ["可用模板路径必须显式传入："]
        for key in ("layouts", "charts", "icons"):
            lines.append(f"{key}: {len(templates.get(key) or [])}")
            for item in (templates.get(key) or [])[:20]:
                lines.append(f"- {item['relative_path']}")
        degradations = templates.get("resource_degradations") or []
        if degradations:
            lines.append("资源缺失导致的能力降级：")
            for item in degradations:
                lines.append(f"- {item['name']}: {item['message']}")
        yield event.plain_result("\n".join(lines))

    @ppt_commands.command("resume")
    async def ppt_resume(self, event: AstrMessageEvent):
        """Resume a confirmed PPT Master job."""
        try:
            job = await self.runner.resume_job(
                self._args(event, "ppt resume"),
                event=event,
            )
            yield event.plain_result(f"已恢复执行任务：{job.job_id}")
        except Exception as exc:
            yield event.plain_result(f"恢复失败：{exc}")

    @ppt_commands.command("audio")
    async def ppt_audio(self, event: AstrMessageEvent):
        """Generate narration audio and re-export PPTX."""
        try:
            job = await self.runner.generate_audio(self._args(event, "ppt audio"))
            yield event.plain_result(
                f"旁白音频处理完成：{job.result.get('pptx') if job.result else ''}"
            )
        except Exception as exc:
            yield event.plain_result(f"旁白音频生成失败：{exc}")

    @ppt_commands.command("animations")
    async def ppt_animations(self, event: AstrMessageEvent):
        """Apply animation defaults and re-export PPTX."""
        try:
            job_ref, raw_settings = self._split_job_ref_and_notes(
                self._args(event, "ppt animations")
            )
            settings = (
                json.loads(raw_settings)
                if raw_settings.strip().startswith("{")
                else None
            )
            job = await self.runner.configure_animations(job_ref, settings=settings)
            yield event.plain_result(
                f"动画配置完成：{job.result.get('pptx') if job.result else ''}"
            )
        except Exception as exc:
            yield event.plain_result(f"动画配置失败：{exc}")

    @filter.llm_tool(name="ppt_master_create")
    async def ppt_master_create(
        self,
        event: AstrMessageEvent,
        title: str,
        prompt: str,
        page_count: int = 3,
        template_path: str = "",
    ):
        """Create a PPT Master deck generation job.

        Args:
            title(string): Deck title.
            prompt(string): Source topic, outline, or generation instructions.
            page_count(number): Desired slide count.
            template_path(string): Optional explicit template directory path.
        """
        job = self.runner.create_job(
            title=title,
            prompt=prompt,
            source_paths=await self._source_paths_from_event(event),
            event=event,
            start_task=False,
            page_count=page_count,
            template_path=template_path,
        )
        prepared = await self.runner.prepare_confirmation(job.job_id, event=event)
        return self.runner.format_tool_job_submitted_message(prepared)

    @filter.llm_tool(name="ppt_master_status")
    async def ppt_master_status(self, event: AstrMessageEvent, job_ref: str = ""):
        """Get PPT Master job status.

        Args:
            job_ref(string): Optional job id prefix or exact deck title.
        """
        return self.runner.format_job_status(job_ref)

    @filter.llm_tool(name="ppt_master_confirm")
    async def ppt_master_confirm(
        self,
        event: AstrMessageEvent,
        job_ref: str = "",
        modifications: str = "",
    ):
        """Confirm a PPT Master strategy and continue generation.

        Args:
            job_ref(string): Optional job id prefix or exact deck title.
            modifications(string): Optional user changes to apply to the strategy.
        """
        job = await self.runner.confirm_job(
            job_ref,
            event=event,
            modifications=modifications,
            start_task=False,
        )
        if job.status is JobStatus.FINISHED:
            await self._send_pptx_file(event, job)
            return f"PPT Master job {job.job_id} finished and the PPTX file was sent."
        if job.status is JobStatus.WAITING_MANUAL_IMAGE:
            return self.runner.format_job_status(job.job_id)
        if job.status is JobStatus.FAILED:
            return f"PPT Master generation failed: {job.error}"
        return self.runner.format_job_status(job.job_id)

    @filter.llm_tool(name="ppt_master_download")
    async def ppt_master_download(self, event: AstrMessageEvent, job_ref: str = ""):
        """Get the generated PPTX path for a finished PPT Master job.

        Args:
            job_ref(string): Optional job id prefix or exact deck title.
        """
        job = self.runner.resolve_job(job_ref)
        if job is None:
            return "No PPT Master job was found."
        if not job.result or not job.result.get("pptx"):
            return "The PPTX is not ready yet. Call ppt_master_status first."
        return str(job.result["pptx"])

    @filter.llm_tool(name="ppt_master_resources")
    async def ppt_master_resources(self, event: AstrMessageEvent):
        """Get PPT Master remote resource pack status."""
        return self.runner.resource_status_text()

    @filter.llm_tool(name="ppt_master_template_list")
    async def ppt_master_template_list(self, event: AstrMessageEvent):
        """List explicit PPT Master template paths."""
        return json.dumps(self.runner.list_templates(), ensure_ascii=False)

    @filter.llm_tool(name="ppt_master_resume")
    async def ppt_master_resume(self, event: AstrMessageEvent, job_ref: str = ""):
        """Resume a confirmed PPT Master job.

        Args:
            job_ref(string): Optional job id prefix or exact deck title.
        """
        job = await self.runner.resume_job(job_ref, event=event)
        return f"PPT Master job {job.job_id} resumed."

    @filter.llm_tool(name="ppt_master_apply_annotations")
    async def ppt_master_apply_annotations(
        self,
        event: AstrMessageEvent,
        job_ref: str = "",
    ):
        """Apply saved WebUI annotations and re-export.

        Args:
            job_ref(string): Optional job id prefix or exact deck title.
        """
        job = await self.runner.apply_annotations(job_ref)
        return f"PPT Master annotations applied. Job {job.job_id} exported."

    def _args(self, event: AstrMessageEvent, prefix: str) -> str:
        text = (
            event.get_message_str()
            if hasattr(event, "get_message_str")
            else event.message_str
        )
        stripped = text.strip()
        slash_prefix = "/" + prefix
        if stripped.startswith(slash_prefix):
            return stripped[len(slash_prefix) :].strip()
        if stripped.startswith(prefix):
            return stripped[len(prefix) :].strip()
        return stripped

    def _split_title_prompt(self, raw: str) -> tuple[str, str]:
        text = raw.strip()
        if not text:
            return "PPT Master Deck", "Create a concise presentation."
        if "\n" in text:
            title, prompt = text.split("\n", 1)
            return title.strip() or "PPT Master Deck", prompt.strip() or title.strip()
        if " -- " in text:
            title, prompt = text.split(" -- ", 1)
            return title.strip() or "PPT Master Deck", prompt.strip() or title.strip()
        return text[:60], text

    @staticmethod
    def _parse_create_options(raw: str) -> tuple[str, dict[str, str]]:
        options: dict[str, str] = {}
        pattern = re.compile(
            r"(^|\s)--template(?:-path)?(?:=|\s+)(`[^`]+`|\"[^\"]+\"|'[^']+'|\S+)"
        )
        match = pattern.search(raw)
        if match:
            value = match.group(2).strip().strip("`\"'")
            options["template_path"] = value
            raw = re.sub(
                r"\s{2,}", " ", raw[: match.start()] + " " + raw[match.end() :]
            ).strip()
        return raw, options

    def _split_job_ref_and_notes(self, raw: str) -> tuple[str, str]:
        text = raw.strip()
        if not text:
            return "", ""
        first, _, rest = text.partition(" ")
        if self.runner.resolve_job(first) is not None:
            return first, rest.strip()
        return "", text

    async def _source_paths_from_event(self, event: AstrMessageEvent) -> list[Path]:
        messages = (
            event.get_messages()
            if hasattr(event, "get_messages")
            else getattr(getattr(event, "message_obj", None), "message", [])
        )
        paths: list[Path] = []
        for component in messages or []:
            if not isinstance(component, File):
                continue
            path = await component.get_file()
            if path:
                paths.append(Path(path))
        return paths

    @staticmethod
    def _pptx_file_chain(job: Any) -> list[File]:
        if job is None or not job.result or not job.result.get("pptx"):
            raise ValueError("PPTX 尚未生成。")
        pptx = Path(str(job.result["pptx"]))
        return [File(name=pptx.name, file=str(pptx))]

    async def _send_pptx_file(self, event: AstrMessageEvent, job: Any) -> None:
        if hasattr(event, "send"):
            await event.send(MessageChain(chain=self._pptx_file_chain(job)))


__all__ = ["PptMasterPlugin", "PLUGIN_NAME"]
