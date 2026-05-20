from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .constants import JOB_DIRS, PLUGIN_NAME
from .editor import SvgEditorService
from .image_adapter import GeminiToolImageAdapter
from .job_store import JobSnapshot, JobStatus, JobStore
from .resources import ResourceManager
from .runtime import PptMasterRuntime
from .source_pipeline import SourcePipeline
from .upstream import PptMasterUpstream

ACTIVE_STATUSES = {
    JobStatus.QUEUED,
    JobStatus.RUNNING,
    JobStatus.AWAITING_CONFIRMATION,
    JobStatus.WAITING_MANUAL_IMAGE,
}


class PptMasterRunner:
    def __init__(
        self,
        context: Any,
        config: dict[str, Any] | None = None,
        data_root: str | Path | None = None,
        plugin_root: str | Path | None = None,
    ) -> None:
        self.context = context
        self.config = config or {}
        self.data_root = Path(data_root) if data_root else self._default_data_root()
        self.jobs_root = self.data_root / "jobs"
        self.uploads_root = self.data_root / "uploads"
        self.jobs = JobStore()
        self.runtime = PptMasterRuntime(Path(plugin_root) if plugin_root else None)
        self.upstream = PptMasterUpstream(self.runtime)
        self.image_adapter = GeminiToolImageAdapter(context)
        self.resource_manager = ResourceManager(self.config, self.data_root)
        self._tasks: dict[str, asyncio.Task] = {}
        self._job_semaphore = asyncio.Semaphore(
            self._positive_int("max_concurrent_jobs", 1)
        )

    async def initialize(self) -> None:
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.uploads_root.mkdir(parents=True, exist_ok=True)
        self.resource_manager.initialize()
        if self._bool_config("auto_download_resources", False):
            logger.warning(
                "PPT Master auto_download_resources is ignored. Resource packs are "
                "downloaded only from configuration or dashboard actions."
            )

    async def terminate(self) -> None:
        for task in self._tasks.values():
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    def create_job(
        self,
        *,
        title: str,
        prompt: str,
        source_paths: list[str | Path] | None = None,
        event: Any | None = None,
        start_task: bool = True,
        page_count: int | None = None,
        template_path: str | None = None,
        locale: str | None = None,
    ) -> JobSnapshot:
        job_id = uuid.uuid4().hex
        clean_title = self._slug(title or "ppt_master")
        project_root = (
            self.jobs_root
            / f"{clean_title}_ppt169_{time.strftime('%Y%m%d')}_{job_id[:8]}"
        )
        for dirname in JOB_DIRS:
            (project_root / dirname).mkdir(parents=True, exist_ok=True)
        args = {
            "title": title or "PPT Master Deck",
            "prompt": prompt,
            "page_count": page_count or self._positive_int("default_page_count", 3),
            "template_path": template_path or "",
            "locale": locale or "",
            "source_paths": [str(path) for path in (source_paths or [])],
        }
        job = self.jobs.create("ppt_master", project_root, args, job_id=job_id)
        self._write_json(project_root / "job.json", job.to_dict())
        if start_task:
            self._tasks[job.job_id] = asyncio.create_task(
                self._run_job(job.job_id, event)
            )
        return job

    def cancel_job(self, job_id: str) -> JobSnapshot:
        task = self._tasks.get(job_id)
        if task and not task.done():
            task.cancel()
        self.jobs.mark_cancelled(job_id)
        return self.jobs.get(job_id)  # type: ignore[return-value]

    async def prepare_confirmation(
        self,
        job_ref: str,
        *,
        event: Any | None = None,
    ) -> JobSnapshot:
        job = self.resolve_job(job_ref)
        if job is None:
            raise ValueError("No PPT Master job was found.")
        if job.status is JobStatus.AWAITING_CONFIRMATION:
            return job
        if job.status not in {JobStatus.QUEUED, JobStatus.FAILED}:
            raise ValueError(
                f"Job {job.job_id} cannot prepare confirmation from {job.status.value}."
            )
        await self._run_job(job.job_id, event)
        latest = self.jobs.get(job.job_id)
        if latest is None:
            raise ValueError("PPT Master job disappeared.")
        return latest

    async def confirm_job(
        self,
        job_ref: str | None = None,
        *,
        event: Any | None = None,
        modifications: str = "",
        start_task: bool = True,
    ) -> JobSnapshot:
        job = self.resolve_job(job_ref)
        if job is None:
            raise ValueError("No PPT Master job was found.")
        if job.status is not JobStatus.AWAITING_CONFIRMATION:
            raise ValueError(f"Job {job.job_id} is not waiting for confirmation.")
        confirmation = dict(job.confirmation or {})
        confirmation["user_confirmed"] = True
        confirmation["user_modifications"] = modifications.strip()
        job.confirmation = confirmation
        self.jobs.append_log(job.job_id, "Strategy confirmation accepted.")
        self._write_json(job.project_root / "job.json", job.to_dict())
        if start_task:
            self._tasks[job.job_id] = asyncio.create_task(
                self._run_confirmed_job(job.job_id, event)
            )
            return job
        await self._run_confirmed_job(job.job_id, event)
        latest = self.jobs.get(job.job_id)
        if latest is None:
            raise ValueError("Confirmed job disappeared.")
        return latest

    def format_job_status(self, job_ref: str | None = None) -> str:
        job = self.resolve_job(job_ref)
        if job is None:
            return "没有找到 PPT Master 任务。"
        lines = [
            f"PPT 任务：{job.args.get('title') or job.job_id}",
            f"状态：{job.status.value}",
            f"进度：{job.progress.percent}% - {job.progress.label}",
        ]
        if job.error:
            lines.append(f"错误：{job.error}")
        if job.status is JobStatus.AWAITING_CONFIRMATION and job.confirmation:
            lines.append("等待八项确认：使用 /ppt confirm 继续生成。")
            lines.extend(self._format_eight_confirmations(job.confirmation))
        if job.result and job.result.get("pptx"):
            lines.append(f"PPTX：{job.result['pptx']}")
        if job.confirmation and job.confirmation.get("missing_images"):
            lines.append(
                "等待手动补图：" + ", ".join(job.confirmation["missing_images"])
            )
        return "\n".join(lines)

    def format_confirmation_message(self, job: JobSnapshot) -> str:
        if job.status is JobStatus.FAILED:
            return (
                "PPT 创建尚未开始，前置阻塞需要先解决。\n"
                f"任务：{job.args.get('title') or job.job_id}\n"
                f"原因：{job.error or '未知错误'}"
            )
        if job.status is not JobStatus.AWAITING_CONFIRMATION or not job.confirmation:
            return self.format_job_status(job.job_id)

        confirmation = job.confirmation
        lines = [
            "资料已读取完成，等待八项确认。",
            f"任务：{job.args.get('title') or job.job_id}",
            f"任务 ID：{job.job_id}",
        ]
        if confirmation.get("strategy_summary"):
            lines.extend(["", f"策略摘要：{confirmation['strategy_summary']}"])
        source_excerpt = str(confirmation.get("source_excerpt") or "").strip()
        if source_excerpt:
            lines.extend(["", "资料摘要：", self._compact_text(source_excerpt, 500)])
        degradations = confirmation.get("resource_degradations") or []
        if degradations:
            lines.append("")
            lines.append("资源缺失导致的能力降级：")
            for item in degradations:
                lines.append(
                    f"- {item.get('name')}: {item.get('message') or '能力降级'}"
                )
        lines.extend(["", "八项确认："])
        lines.extend(self._format_eight_confirmations(confirmation))
        lines.extend(
            [
                "",
                f"确认后开始自动生成：/ppt confirm {job.job_id}",
                f"需要调整时直接追加修改意见：/ppt confirm {job.job_id} 修改意见",
            ]
        )
        return "\n".join(lines)

    def format_job_started_message(self, job: JobSnapshot) -> str:
        return (
            f"正在读取资料并生成八项确认：{job.args.get('title')}\n"
            f"任务 ID：{job.job_id}\n"
            "完成前不会进入 PPT 自动生成。"
        )

    def format_tool_job_submitted_message(self, job: JobSnapshot) -> str:
        return self.format_confirmation_message(job)

    def resolve_job(self, job_ref: str | None = None) -> JobSnapshot | None:
        jobs = self.jobs.list()
        if not jobs:
            return None
        ref = (job_ref or "").strip()
        if not ref:
            active = [job for job in jobs if job.status in ACTIVE_STATUSES]
            return active[0] if active else jobs[0]
        for job in jobs:
            if job.job_id.startswith(ref) or str(job.args.get("title")) == ref:
                return job
        return None

    def resource_status_text(self) -> str:
        status = self.resource_manager.status()
        lines = [
            f"Manifest loaded: {status['manifest_loaded']}",
            f"Resources root: {status['resources_root']}",
        ]
        packs = status.get("packs") or []
        if not packs:
            lines.append(
                "No resource packs are known. Configure resource_manifest_url first."
            )
        for pack in packs:
            lines.append(
                f"- {pack['name']}: {pack['status']} "
                f"provides={', '.join(pack.get('provides') or [])}"
            )
        degradations = status.get("capabilities") or []
        if degradations:
            lines.append("Degraded capabilities:")
            for item in degradations:
                lines.append(f"- {item['name']}: {item['message']}")
        return "\n".join(lines)

    def download_resource_pack(self, pack_name: str) -> dict[str, Any]:
        return self.resource_manager.install_pack(pack_name.strip())

    def list_templates(self) -> dict[str, Any]:
        resources = self.resource_manager.status()
        layouts_root = self.runtime.skill_root / "templates" / "layouts"
        charts_root = self.runtime.skill_root / "templates" / "charts"
        icons_root = self.runtime.skill_root / "templates" / "icons"
        return {
            "layouts": self._with_collision_flags(
                [
                    *self._list_template_files(
                        layouts_root,
                        base=self.runtime.skill_root,
                        source="bundled",
                    ),
                    *self.resource_manager.list_files(
                        "layouts", {".svg", ".md", ".json", ".pptx"}
                    ),
                ]
            ),
            "charts": self._with_collision_flags(
                [
                    *self._list_template_files(
                        charts_root,
                        base=self.runtime.skill_root,
                        source="bundled",
                    ),
                    *self.resource_manager.list_files(
                        "charts", {".svg", ".md", ".json", ".pptx"}
                    ),
                ]
            ),
            "icons": self._with_collision_flags(
                [
                    *self._list_template_files(
                        icons_root,
                        base=self.runtime.skill_root,
                        source="bundled",
                    ),
                    *self.resource_manager.list_files("icons", {".svg", ".md"}),
                ]
            ),
            "resource_degradations": resources.get("capabilities", []),
            "explicit_template_path_required": True,
        }

    async def resume_job(
        self, job_ref: str | None = None, *, event: Any | None = None
    ) -> JobSnapshot:
        job = self.resolve_job(job_ref)
        if job is None:
            raise ValueError("No PPT Master job was found.")
        if not (job.project_root / "design_spec.md").is_file():
            raise ValueError("Cannot resume: design_spec.md is missing.")
        if not (job.project_root / "spec_lock.json").is_file():
            raise ValueError("Cannot resume: spec_lock.json is missing.")
        self._tasks[job.job_id] = asyncio.create_task(
            self._resume_execution(job.job_id, event)
        )
        return job

    async def apply_annotations(self, job_ref: str | None = None) -> JobSnapshot:
        job = self.resolve_job(job_ref)
        if job is None:
            raise ValueError("No PPT Master job was found.")
        editor = SvgEditorService(job.project_root)
        pending = editor.pending_annotations()
        if not pending:
            self.jobs.append_log(job.job_id, "No pending annotations to apply.")
            latest = self.jobs.get(job.job_id)
            if latest is None:
                raise ValueError("PPT Master job disappeared.")
            return latest
        originals = self._snapshot_annotation_slides(job, pending)
        try:
            result = editor.apply_deterministic_annotations()
            applied = list(result["applied"])
            unresolved = list(result["unresolved"])
            if unresolved:
                applied.extend(
                    await self._apply_llm_annotation_patches(job, editor, unresolved)
                )
            await self._run_required_command(
                job,
                [
                    sys.executable,
                    str(self.runtime.quality_checker_script),
                    str(job.project_root),
                ],
                "annotation_svg_quality_checker",
            )
        except Exception as exc:
            self._restore_annotation_slides(originals)
            diagnostic = {
                "status": "annotation_apply_failed",
                "error": str(exc),
                "pending_annotations": pending,
            }
            self._write_json(
                job.project_root / "logs" / "annotation_apply_failed.json",
                diagnostic,
            )
            raise
        self._write_json(
            job.project_root / "logs" / "annotations_applied.json",
            {"applied": applied},
        )
        self.jobs.append_log(job.job_id, f"Applied {len(applied)} annotation(s).")
        await self._export_existing_project(job)
        latest = self.jobs.get(job.job_id)
        if latest is None:
            raise ValueError("PPT Master job disappeared.")
        return latest

    async def _apply_llm_annotation_patches(
        self,
        job: JobSnapshot,
        editor: SvgEditorService,
        annotations: list[dict[str, str]],
    ) -> list[dict[str, str]]:
        applied: list[dict[str, str]] = []
        for item in annotations:
            slide = item["slide"]
            element_id = item["element_id"]
            annotation = item["annotation"]
            patched_xml = await self._generate_annotation_patch(
                job,
                slide,
                element_id,
                annotation,
                editor.element_xml(slide, element_id),
            )
            editor.apply_element_patch(slide, element_id, patched_xml)
            applied.append(
                {
                    "slide": slide,
                    "element_id": element_id,
                    "annotation": annotation,
                    "mode": "llm_patch",
                }
            )
        return applied

    async def _generate_annotation_patch(
        self,
        job: JobSnapshot,
        slide_name: str,
        element_id: str,
        annotation: str,
        element_xml: str,
    ) -> str:
        prompt = (
            "Return strict JSON only with key `element`. The value must be one "
            "complete SVG element XML string replacing the target element only. "
            "Keep the same id, do not include markdown, and remove any "
            "data-edit-target/data-edit-annotation attributes.\n\n"
            f"Slide: {slide_name}\n"
            f"Target element id: {element_id}\n"
            f"User annotation: {annotation}\n\n"
            "Current element XML:\n"
            f"{element_xml}"
        )
        retries = max(1, self._positive_int("annotation_patch_max_retries", 2))
        last_error: Exception | None = None
        for _attempt in range(retries):
            try:
                text = await self._llm_generate_required(
                    provider_key="annotation_patch_provider_id",
                    fallback_provider_key="provider_id",
                    job=job,
                    prompt=prompt,
                    system_prompt=(
                        "You patch one SVG element for PPT Master preview "
                        "annotations. Return strict JSON only."
                    ),
                )
                return self._extract_annotation_patch_element(text, element_id)
            except Exception as exc:
                last_error = exc
        raise RuntimeError(f"LLM annotation patch failed: {last_error}") from last_error

    def _extract_annotation_patch_element(self, text: str, element_id: str) -> str:
        stripped = text.strip()
        element_xml = ""
        try:
            data = self.upstream.parse_json_object(stripped)
            element_xml = str(
                data.get("element") or data.get("patched_element") or ""
            ).strip()
        except Exception:
            match = re.search(r"<[A-Za-z][\s\S]*?</[A-Za-z0-9:_-]+>", stripped)
            if match:
                element_xml = match.group(0).strip()
        if not element_xml:
            raise ValueError("LLM patch response did not include element XML.")
        if (
            f'id="{element_id}"' not in element_xml
            and f"id='{element_id}'" not in element_xml
        ):
            raise ValueError(f"LLM patch response must preserve id {element_id}.")
        if "data-edit-annotation" in element_xml or "data-edit-target" in element_xml:
            raise ValueError("LLM patch response must remove editor annotation attrs.")
        return element_xml

    def _snapshot_annotation_slides(
        self,
        job: JobSnapshot,
        annotations: list[dict[str, str]],
    ) -> dict[Path, str]:
        snapshots: dict[Path, str] = {}
        for item in annotations:
            slide_name = Path(str(item.get("slide") or "")).name
            path = (job.project_root / "svg_output" / slide_name).resolve()
            root = (job.project_root / "svg_output").resolve()
            if path != root and root in path.parents and path.is_file():
                snapshots[path] = path.read_text(encoding="utf-8", errors="replace")
        return snapshots

    def _restore_annotation_slides(self, snapshots: dict[Path, str]) -> None:
        for path, text in snapshots.items():
            path.write_text(text, encoding="utf-8")

    async def generate_audio(self, job_ref: str | None = None) -> JobSnapshot:
        job = self.resolve_job(job_ref)
        if job is None:
            raise ValueError("No PPT Master job was found.")
        provider = str(self.config.get("tts_provider") or "edge").strip()
        voice = str(self.config.get("tts_voice") or "").strip()
        command = [
            sys.executable,
            str(self.runtime.scripts_root / "notes_to_audio.py"),
            str(job.project_root),
            "--provider",
            provider,
            "-o",
            str(job.project_root / "audio"),
        ]
        if voice:
            command.extend(["--voice", voice])
        await self._run_required_command(job, command, "notes_to_audio")
        await self._export_existing_project(job)
        latest = self.jobs.get(job.job_id)
        if latest is None:
            raise ValueError("PPT Master job disappeared.")
        return latest

    async def configure_animations(
        self,
        job_ref: str | None = None,
        *,
        settings: dict[str, Any] | None = None,
    ) -> JobSnapshot:
        job = self.resolve_job(job_ref)
        if job is None:
            raise ValueError("No PPT Master job was found.")
        animation_config = job.project_root / "animation_config.json"
        payload = settings or {
            "animation": self.config.get("default_animation") or "fade",
            "trigger": self.config.get("animation_trigger") or "after_previous",
            "duration": self.config.get("animation_duration") or 0.5,
        }
        self._write_json(animation_config, payload)
        await self._export_existing_project(job)
        latest = self.jobs.get(job.job_id)
        if latest is None:
            raise ValueError("PPT Master job disappeared.")
        return latest

    async def acquire_images_for_prompts(
        self,
        *,
        job_id: str,
        project_root: Path,
        prompts: list[dict[str, str]],
        event: Any | None,
    ) -> dict[str, Any]:
        images_dir = project_root / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        if not prompts:
            return {"mode": "none", "items": []}

        items: list[dict[str, Any]] = []
        modes: set[str] = set()
        for item in prompts:
            method = str(
                item.get("acquire_via")
                or item.get("source")
                or item.get("mode")
                or "ai"
            ).lower()
            filename = Path(
                str(item.get("filename") or f"image_{len(items) + 1}.png")
            ).name
            prompt = str(item.get("prompt") or item.get("query") or filename)
            if method == "placeholder":
                modes.add("placeholder")
                items.append(
                    {
                        "filename": filename,
                        "prompt": prompt,
                        "status": "Ready",
                        "path": None,
                        "url": None,
                        "mode": "placeholder",
                    }
                )
                continue
            if method == "user":
                modes.add("manual")
                path = images_dir / filename
                items.append(
                    {
                        "filename": filename,
                        "prompt": prompt,
                        "status": "Ready" if path.is_file() else "Needs-Manual",
                        "path": str(path) if path.is_file() else None,
                        "url": None,
                        "mode": "user",
                        "error": None
                        if path.is_file()
                        else f"Upload the required user image as images/{filename}.",
                    }
                )
                continue
            if method == "web":
                if self._bool_config("enable_web_image_search", False):
                    modes.add("web_search")
                    result = await self._run_web_image_search(project_root, item)
                    items.append(result)
                else:
                    modes.add("manual")
                    items.append(
                        {
                            "filename": filename,
                            "prompt": prompt,
                            "status": "Needs-Manual",
                            "path": None,
                            "url": None,
                            "mode": "web",
                            "error": "Web image search is disabled.",
                        }
                    )
                continue
            if event is not None and self.image_adapter.tool() is not None:
                modes.add("gemini_tool")
                result = await self.image_adapter.generate(
                    prompt=prompt,
                    event=event,
                    output_dir=images_dir,
                    filename=filename,
                    aspect_ratio=item.get("aspect_ratio") or "16:9",
                    resolution=item.get("resolution") or "1K",
                )
                items.append(
                    {
                        "filename": filename,
                        "prompt": prompt,
                        "status": "Ready" if result.available else "Needs-Manual",
                        "path": result.path,
                        "url": result.url,
                        "mode": "ai",
                        "error": result.error,
                    }
                )
                continue
            if self._bool_config("enable_external_image_backend", False):
                modes.add("external_backend")
                result = await self._run_external_image_backend(project_root, [item])
                items.extend(result["items"])
                continue
            modes.add("manual")
            items.append(
                {
                    "filename": filename,
                    "prompt": prompt,
                    "status": "Needs-Manual",
                    "path": None,
                    "url": None,
                    "mode": "ai",
                    "error": "No AstrBot event is available for Gemini tool calls.",
                }
            )
        self._write_json(images_dir / "image_prompts.json", {"images": items})
        if any(item.get("status") == "Needs-Manual" for item in items):
            self._write_manual_image_markdown(images_dir / "image_prompts.md", items)
            if job_id in {job.job_id for job in self.jobs.list()}:
                self.jobs.append_log(job_id, "Image acquisition requires manual files.")
        return {"mode": ",".join(sorted(modes)) or "none", "items": items}

    async def _run_job(self, job_id: str, event: Any | None) -> None:
        async with self._job_semaphore:
            job = self.jobs.get(job_id)
            if job is None:
                return
            try:
                self.runtime.require_ready()
                self.jobs.mark_running(job_id)
                self.jobs.set_progress(job_id, "source", "Preparing source files.", 10)
                self.jobs.append_log(job_id, "Preparing PPT Master project.")
                source_text = await asyncio.to_thread(self._prepare_sources, job)
                await asyncio.to_thread(self._prepare_template_option, job)

                self.jobs.set_progress(
                    job_id, "spec", "Preparing strategy confirmation.", 25
                )
                confirmation = await self._build_confirmation_package(job, source_text)
                self.jobs.mark_waiting_confirmation(job_id, confirmation)
                self.jobs.append_log(job_id, "Waiting for Eight Confirmations.")
            except asyncio.CancelledError:
                self.jobs.mark_cancelled(job_id)
            except Exception as exc:
                logger.error(f"PPT Master job failed: {exc}", exc_info=True)
                self.jobs.mark_failed(job_id, str(exc))
            finally:
                latest = self.jobs.get(job_id)
                if latest is not None:
                    self._write_json(latest.project_root / "job.json", latest.to_dict())

    async def _run_confirmed_job(self, job_id: str, event: Any | None) -> None:
        async with self._job_semaphore:
            job = self.jobs.get(job_id)
            if job is None:
                return
            try:
                self.runtime.require_ready()
                self.jobs.mark_running(job_id)
                confirmation = dict(job.confirmation or {})
                source_text = self._read_source_text(job)
                self.jobs.set_progress(
                    job_id, "spec", "Writing confirmed design spec.", 35
                )
                strategy = await self._build_final_strategy(
                    job,
                    confirmation,
                    source_text,
                )
                spec_lock = dict(strategy["spec_lock"])

                self.jobs.set_progress(job_id, "images", "Acquiring image assets.", 40)
                image_manifest = await self.acquire_images_for_prompts(
                    job_id=job_id,
                    project_root=job.project_root,
                    prompts=self._image_requirements(spec_lock),
                    event=event,
                )
                missing = [
                    item["filename"]
                    for item in image_manifest["items"]
                    if item.get("status") == "Needs-Manual"
                ]
                if missing:
                    self.jobs.mark_waiting_manual_image(
                        job_id,
                        {
                            "message": "Manual image files are required before export.",
                            "missing_images": missing,
                            "image_prompts": str(
                                job.project_root / "images" / "image_prompts.md"
                            ),
                        },
                    )
                    self._write_json(job.project_root / "job.json", job.to_dict())
                    return

                self.jobs.set_progress(job_id, "svg", "Generating SVG slides.", 60)
                await self._write_svg_deck(job, spec_lock)

                self.jobs.set_progress(job_id, "quality", "Checking SVG output.", 75)
                await self._run_required_command(
                    job,
                    [
                        sys.executable,
                        str(self.runtime.quality_checker_script),
                        str(job.project_root),
                    ],
                    "svg_quality_checker",
                )
                await self._run_chart_verification(job, spec_lock)
                await self._run_required_command(
                    job,
                    [
                        sys.executable,
                        str(self.runtime.scripts_root / "total_md_split.py"),
                        str(job.project_root),
                    ],
                    "total_md_split",
                )

                self.jobs.set_progress(job_id, "export", "Finalizing SVG.", 84)
                icon_options = self._icon_cli_options(job)
                await self._run_required_command(
                    job,
                    [
                        sys.executable,
                        str(self.runtime.finalize_svg_script),
                        str(job.project_root),
                        *icon_options,
                    ],
                    "finalize_svg",
                )
                self.jobs.set_progress(job_id, "export", "Exporting native PPTX.", 92)
                await self._run_required_command(
                    job,
                    [
                        sys.executable,
                        str(self.runtime.svg_to_pptx_script),
                        str(job.project_root),
                        "-f",
                        "ppt169",
                        *icon_options,
                        *self._pptx_export_options(job),
                    ],
                    "svg_to_pptx",
                )
                result = self._collect_result(job)
                self.jobs.mark_finished(job_id, result)
                self.jobs.append_log(job_id, "PPTX export complete.")
            except asyncio.CancelledError:
                self.jobs.mark_cancelled(job_id)
            except Exception as exc:
                logger.error(f"PPT Master job failed: {exc}", exc_info=True)
                self.jobs.mark_failed(job_id, str(exc))
            finally:
                latest = self.jobs.get(job_id)
                if latest is not None:
                    self._write_json(latest.project_root / "job.json", latest.to_dict())

    def _prepare_sources(self, job: JobSnapshot) -> str:
        pipeline = SourcePipeline(self.runtime, self._run_sync_command)
        return pipeline.prepare(job)

    def _prepare_template_option(self, job: JobSnapshot) -> None:
        template_value = str(job.args.get("template_path") or "").strip()
        explicit = bool(template_value)
        if not explicit:
            prompt_path = self._extract_prompt_template_path(
                str(job.args.get("prompt") or "")
            )
            if prompt_path is not None:
                template_value = str(prompt_path)
                explicit = True

        if not explicit:
            job.args["template_step3"] = {
                "mode": "free_design",
                "message": "No explicit template directory path was supplied.",
            }
            self.jobs.append_log(job.job_id, "Template Step 3: free design.")
            return

        template_dir = self._resolve_template_dir(template_value, strict=True)
        if template_dir is None:
            raise RuntimeError(f"Explicit template path is invalid: {template_value}")
        manifest = self._copy_template_dir(job, template_dir)
        job.args["template_path"] = template_value
        job.args["resolved_template_path"] = str(template_dir)
        job.args["template_step3"] = manifest
        self._write_json(job.project_root / "template_manifest.json", manifest)
        self.jobs.append_log(
            job.job_id,
            f"Template Step 3 copied explicit template path: {template_dir}",
        )

    def _extract_prompt_template_path(self, prompt: str) -> Path | None:
        candidates: list[str] = []
        candidates.extend(re.findall(r"`([^`]+)`", prompt))
        candidates.extend(re.findall(r'"([^"]+[/\\][^"]+)"', prompt))
        candidates.extend(re.findall(r"'([^']+[/\\][^']+)'", prompt))
        candidates.extend(re.findall(r"(?<!\w)([A-Za-z]:[/\\][^\s，。；;]+)", prompt))
        candidates.extend(
            re.findall(r"(?<!\w)([^\s，。；;]+[/\\][^\s，。；;]+)", prompt)
        )
        for candidate in candidates:
            resolved = self._resolve_template_dir(candidate, strict=False)
            if resolved is not None:
                return resolved
        return None

    def _resolve_template_dir(self, raw_path: str, *, strict: bool) -> Path | None:
        cleaned = raw_path.strip().strip("`\"'").rstrip("。.,;；")
        if not cleaned:
            return None
        original = Path(cleaned)
        candidates: list[Path]
        if original.is_absolute():
            candidates = [original]
        else:
            candidates = [
                self.runtime.plugin_root / cleaned,
                self.runtime.skill_root / cleaned,
                self.resource_manager.resources_root / cleaned,
                self.data_root / cleaned,
                Path.cwd() / cleaned,
            ]
        for candidate in candidates:
            resolved = candidate.resolve()
            if not resolved.is_dir():
                continue
            if not self._is_allowed_template_path(resolved):
                if strict:
                    raise RuntimeError(
                        f"Explicit template path is outside trusted template roots: {resolved}"
                    )
                continue
            if self._template_dir_is_valid(resolved):
                return resolved
            if strict:
                raise RuntimeError(
                    "Explicit template path is invalid: directory must contain "
                    "design_spec.md and at least one root-level SVG file."
                )
        return None

    def _is_allowed_template_path(self, path: Path) -> bool:
        trusted = [
            self.runtime.plugin_root.resolve(),
            self.data_root.resolve(),
            self.resource_manager.resources_root.resolve(),
        ]
        for raw in self._config_list("trusted_template_roots"):
            trusted.append(Path(raw).expanduser().resolve())
        resolved = path.resolve()
        return any(
            resolved == root or root in resolved.parents
            for root in trusted
            if str(root)
        )

    def _template_dir_is_valid(self, path: Path) -> bool:
        return (path / "design_spec.md").is_file() and any(path.glob("*.svg"))

    def _copy_template_dir(
        self, job: JobSnapshot, template_dir: Path
    ) -> dict[str, Any]:
        templates_dir = job.project_root / "templates"
        images_dir = job.project_root / "images"
        templates_dir.mkdir(parents=True, exist_ok=True)
        images_dir.mkdir(parents=True, exist_ok=True)
        copied_templates: list[str] = []
        copied_images: list[str] = []
        image_suffixes = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"}
        for child in sorted(template_dir.iterdir()):
            if child.is_dir():
                target = templates_dir / child.name
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(child, target)
                copied_templates.extend(
                    str(path.relative_to(job.project_root).as_posix())
                    for path in sorted(target.glob("**/*"))
                    if path.is_file()
                )
                continue
            if child.name == "design_spec.md" or child.suffix.lower() == ".svg":
                target = templates_dir / child.name
                shutil.copy2(child, target)
                copied_templates.append(target.relative_to(job.project_root).as_posix())
                continue
            if child.suffix.lower() in image_suffixes:
                target = images_dir / child.name
                shutil.copy2(child, target)
                copied_images.append(target.relative_to(job.project_root).as_posix())
                continue
            target = templates_dir / child.name
            shutil.copy2(child, target)
            copied_templates.append(target.relative_to(job.project_root).as_posix())

        return {
            "mode": "copied",
            "template_id": template_dir.name,
            "source_path": str(template_dir),
            "project_templates_dir": str(templates_dir),
            "copied_template_files": copied_templates,
            "copied_image_files": copied_images,
        }

    async def _build_confirmation_package(
        self,
        job: JobSnapshot,
        source_text: str,
    ) -> dict[str, Any]:
        prompt = self.upstream.strategist_confirmation_prompt(
            job,
            source_text,
            self._resource_status_for_prompt(job),
        )
        text = await self._llm_generate_required(
            provider_key="provider_id",
            job=job,
            prompt=prompt,
            system_prompt=(
                "You are the PPT Master Strategist. Return strict JSON for the "
                "Eight Confirmations only."
            ),
        )
        confirmation = self.upstream.parse_confirmation(text)
        confirmation["source_excerpt"] = source_text[:4000]
        confirmation["resource_degradations"] = self._resource_status_for_prompt(
            job
        ).get(
            "capabilities",
            [],
        )
        return confirmation

    async def _build_final_strategy(
        self,
        job: JobSnapshot,
        confirmation: dict[str, Any],
        source_text: str,
    ) -> dict[str, Any]:
        prompt = self.upstream.strategist_final_prompt(
            job,
            source_text,
            confirmation,
            self._resource_status_for_prompt(job),
        )
        text = await self._llm_generate_required(
            provider_key="provider_id",
            job=job,
            prompt=prompt,
            system_prompt=(
                "You are the PPT Master Strategist. Return strict JSON containing "
                "design_spec and spec_lock."
            ),
        )
        strategy = self.upstream.parse_final_strategy(text)
        self._write_design_files(job, strategy)
        return strategy

    def _write_design_files(self, job: JobSnapshot, strategy: dict[str, Any]) -> None:
        design_spec = str(strategy["design_spec"]).strip()
        spec_lock = dict(strategy["spec_lock"])
        spec_lock.setdefault("image_resources", strategy.get("image_resources") or [])
        (job.project_root / "design_spec.md").write_text(
            design_spec + "\n",
            encoding="utf-8",
        )
        self._write_json(job.project_root / "spec_lock.json", spec_lock)
        (job.project_root / "spec_lock.md").write_text(
            json.dumps(spec_lock, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _resource_status_for_prompt(self, job: JobSnapshot) -> dict[str, Any]:
        status = dict(self.resource_manager.status())
        status["resource_search_roots"] = self._resource_search_root_summary(job)
        status["template_inventory"] = {
            "layouts": self._template_directory_inventory(),
            "charts": self._chart_template_inventory(),
        }
        return status

    def _template_directory_inventory(self) -> list[dict[str, str]]:
        roots = [
            ("bundled", self.runtime.skill_root / "templates" / "layouts"),
            (
                "resource",
                self.resource_manager.resources_root / "templates" / "layouts",
            ),
        ]
        items: list[dict[str, str]] = []
        for source, root in roots:
            if not root.is_dir():
                continue
            for path in sorted(root.iterdir()):
                if path.is_dir() and (path / "design_spec.md").is_file():
                    items.append(
                        {
                            "source": source,
                            "name": path.name,
                            "path": str(path),
                        }
                    )
        return items[:160]

    def _chart_template_inventory(self) -> list[dict[str, str]]:
        roots = [
            ("bundled", self.runtime.skill_root / "templates" / "charts"),
            ("resource", self.resource_manager.resources_root / "templates" / "charts"),
        ]
        items: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for source, root in roots:
            if not root.is_dir():
                continue
            for path in sorted(root.glob("*.svg")):
                key = (source, path.stem)
                if key in seen:
                    continue
                seen.add(key)
                items.append(
                    {
                        "source": source,
                        "name": path.stem,
                        "path": str(path),
                    }
                )
        return items[:200]

    async def _write_svg_deck(
        self, job: JobSnapshot, spec_lock: dict[str, Any]
    ) -> None:
        svg_dir = job.project_root / "svg_output"
        notes_dir = job.project_root / "notes"
        svg_dir.mkdir(exist_ok=True)
        notes_dir.mkdir(exist_ok=True)
        slides = self._page_plan(spec_lock)
        design_spec = (job.project_root / "design_spec.md").read_text(
            encoding="utf-8",
            errors="replace",
        )
        source_text = (job.project_root / "sources" / "total.md").read_text(
            encoding="utf-8",
            errors="replace",
        )
        for index, slide in enumerate(slides, 1):
            spec_lock_text = (job.project_root / "spec_lock.md").read_text(
                encoding="utf-8",
                errors="ignore",
            )
            self.jobs.append_log(job.job_id, f"Read spec_lock.md before slide {index}.")
            resource_context = self._executor_resource_context(job, spec_lock, index)
            stem = f"{index:02d}_{self._slug(str(slide.get('title') or 'slide'))[:40]}"
            (svg_dir / f"{stem}.svg").write_text(
                await self._executor_svg(
                    job,
                    slide,
                    index,
                    design_spec,
                    spec_lock_text,
                    source_text,
                    resource_context,
                ),
                encoding="utf-8",
            )
            (notes_dir / f"{stem}.md").write_text(
                str(slide.get("notes") or ""),
                encoding="utf-8",
            )
        (notes_dir / "total.md").write_text(
            "\n\n".join(str(slide.get("notes") or "") for slide in slides),
            encoding="utf-8",
        )

    async def _executor_svg(
        self,
        job: JobSnapshot,
        slide: dict[str, Any],
        index: int,
        design_spec: str,
        spec_lock_text: str,
        source_text: str,
        resource_context: dict[str, Any],
    ) -> str:
        prompt = self.upstream.executor_prompt(
            job,
            slide,
            index,
            design_spec,
            spec_lock_text,
            source_text,
            resource_context,
        )
        text = await self._llm_generate_required(
            provider_key="executor_provider_id",
            fallback_provider_key="provider_id",
            job=job,
            prompt=prompt,
            system_prompt=(
                "You are the PPT Master Executor. Return one complete SVG document "
                "only. Do not include markdown fences."
            ),
        )
        return self.upstream.extract_svg(text)

    async def _run_external_image_backend(
        self,
        project_root: Path,
        prompts: list[dict[str, str]],
    ) -> dict[str, Any]:
        images_dir = project_root / "images"
        manifest = {
            "images": [
                {
                    "filename": item["filename"],
                    "prompt": item["prompt"],
                    "status": "Pending",
                }
                for item in prompts
            ]
        }
        manifest_path = images_dir / "image_prompts.json"
        self._write_json(manifest_path, manifest)
        env = None
        backend = str(self.config.get("external_image_backend") or "").strip()
        command = [
            sys.executable,
            str(self.runtime.scripts_root / "image_gen.py"),
            "--manifest",
            str(manifest_path),
            "-o",
            str(images_dir),
        ]
        if backend:
            command.extend(["--backend", backend])
        proc = await asyncio.to_thread(
            subprocess.run,
            command,
            cwd=str(self.runtime.skill_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self._positive_int("command_timeout_seconds", 600),
            env=env,
        )
        if proc.returncode != 0:
            items = [
                {
                    "filename": item["filename"],
                    "prompt": item["prompt"],
                    "status": "Needs-Manual",
                    "error": proc.stderr or proc.stdout,
                }
                for item in prompts
            ]
            self._write_manual_image_markdown(images_dir / "image_prompts.md", items)
            return {"mode": "manual", "items": items}
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return {"mode": "external_backend", "items": data.get("images", [])}

    async def _run_web_image_search(
        self,
        project_root: Path,
        item: dict[str, Any],
    ) -> dict[str, Any]:
        images_dir = project_root / "images"
        filename = Path(str(item.get("filename") or "web_image.jpg")).name
        prompt = str(item.get("prompt") or item.get("query") or filename)
        command = [
            sys.executable,
            str(self.runtime.scripts_root / "image_search.py"),
            prompt,
            "--filename",
            filename,
            "-o",
            str(images_dir),
            "--orientation",
            str(item.get("orientation") or "landscape"),
        ]
        provider = str(self.config.get("web_image_provider") or "").strip()
        if provider:
            command.extend(["--provider", provider])
        if self._bool_config("web_image_strict_no_attribution", False):
            command.append("--strict-no-attribution")
        proc = await asyncio.to_thread(
            subprocess.run,
            command,
            cwd=str(self.runtime.skill_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self._positive_int("command_timeout_seconds", 600),
        )
        path = images_dir / filename
        if proc.returncode == 0 and path.is_file():
            return {
                "filename": filename,
                "prompt": prompt,
                "status": "Ready",
                "path": str(path),
                "url": None,
                "mode": "web",
            }
        return {
            "filename": filename,
            "prompt": prompt,
            "status": "Needs-Manual",
            "path": None,
            "url": None,
            "mode": "web",
            "error": (proc.stderr or proc.stdout or "Web image search failed.").strip(),
        }

    async def _run_required_command(
        self,
        job: JobSnapshot,
        command: list[str],
        label: str,
    ) -> None:
        proc = await self._run_command(job, command, label)
        if proc.returncode != 0:
            raise RuntimeError(
                f"{label} failed with exit code {proc.returncode}: "
                f"{(proc.stderr or proc.stdout).strip()}"
            )

    async def _run_optional_command(
        self,
        job: JobSnapshot,
        command: list[str],
        label: str,
    ) -> None:
        proc = await self._run_command(job, command, label)
        if proc.returncode != 0:
            self.jobs.append_log(
                job.job_id,
                f"{label} warning: {(proc.stderr or proc.stdout).strip()}",
            )

    async def _run_command(
        self,
        job: JobSnapshot,
        command: list[str],
        label: str,
    ) -> subprocess.CompletedProcess[str]:
        self.jobs.append_log(job.job_id, f"Running {label}: {' '.join(command)}")
        proc = await asyncio.to_thread(
            subprocess.run,
            command,
            cwd=str(self.runtime.skill_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self._positive_int("command_timeout_seconds", 600),
        )
        if proc.stdout.strip():
            self.jobs.append_log(job.job_id, proc.stdout.strip()[-2000:])
        if proc.stderr.strip():
            self.jobs.append_log(job.job_id, proc.stderr.strip()[-2000:])
        return proc

    def _run_sync_command(
        self,
        job: JobSnapshot,
        command: list[str],
        label: str,
    ) -> subprocess.CompletedProcess[str]:
        self.jobs.append_log(job.job_id, f"Running {label}: {' '.join(command)}")
        proc = subprocess.run(
            command,
            cwd=str(self.runtime.skill_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self._positive_int("command_timeout_seconds", 600),
        )
        if proc.stdout.strip():
            self.jobs.append_log(job.job_id, proc.stdout.strip()[-2000:])
        if proc.stderr.strip():
            self.jobs.append_log(job.job_id, proc.stderr.strip()[-2000:])
        if proc.returncode != 0:
            raise RuntimeError(
                f"{label} failed with exit code {proc.returncode}: "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        return proc

    async def _llm_generate_required(
        self,
        *,
        provider_key: str,
        job: JobSnapshot,
        prompt: str,
        system_prompt: str,
        fallback_provider_key: str | None = None,
    ) -> str:
        provider_id = str(self.config.get(provider_key) or "").strip()
        if not provider_id and fallback_provider_key:
            provider_id = str(self.config.get(fallback_provider_key) or "").strip()
        if not provider_id:
            raise RuntimeError(
                f"LLM provider is required for PPT Master production path: {provider_key}."
            )
        if self.context is None or not hasattr(self.context, "llm_generate"):
            raise RuntimeError(
                "LLM provider is required but AstrBot context cannot generate."
            )
        response = await self.context.llm_generate(
            chat_provider_id=provider_id,
            prompt=prompt,
            system_prompt=system_prompt,
        )
        text = getattr(response, "completion_text", None) or str(response)
        if not str(text).strip():
            raise RuntimeError("LLM provider returned an empty response.")
        return str(text)

    def _read_source_text(self, job: JobSnapshot) -> str:
        path = job.project_root / "sources" / "total.md"
        if not path.is_file():
            raise RuntimeError("sources/total.md is missing; run source import first.")
        return path.read_text(encoding="utf-8", errors="replace")

    def _executor_resource_context(
        self,
        job: JobSnapshot,
        spec_lock: dict[str, Any],
        page_index: int,
    ) -> dict[str, Any]:
        page_key = f"P{page_index:02d}"
        context: dict[str, Any] = {
            "page_key": page_key,
            "search_roots": self._resource_search_root_summary(job),
            "template_step3": job.args.get("template_step3") or {},
            "resource_degradations": self.resource_manager.status().get(
                "capabilities",
                [],
            ),
        }
        layout_name = self._mapping_value(spec_lock.get("page_layouts"), page_key)
        if layout_name:
            layout_basename = self._safe_resource_name(layout_name)
            layout_path = job.project_root / "templates" / f"{layout_basename}.svg"
            if not layout_path.is_file():
                raise RuntimeError(
                    f"Missing layout template for {page_key}: {layout_basename}.svg"
                )
            context["layout_svg"] = self._svg_reference_payload(
                layout_basename,
                layout_path,
            )

        chart_name = self._mapping_value(spec_lock.get("page_charts"), page_key)
        if chart_name:
            chart_path = self._resolve_chart_template(job, chart_name)
            if chart_path is None:
                raise RuntimeError(
                    f"Missing chart template for {page_key}: {chart_name}.svg"
                )
            context["chart_svg"] = self._svg_reference_payload(chart_name, chart_path)
            chart_index = chart_path.parent / "charts_index.json"
            if chart_index.is_file():
                context["charts_index_excerpt"] = chart_index.read_text(
                    encoding="utf-8",
                    errors="replace",
                )[:12000]
        return context

    def _mapping_value(self, mapping: Any, key: str) -> str:
        if not isinstance(mapping, dict):
            return ""
        value = mapping.get(key) or mapping.get(key.lower()) or mapping.get(str(key))
        return str(value or "").strip()

    def _svg_reference_payload(self, basename: str, path: Path) -> dict[str, Any]:
        return {
            "basename": basename,
            "path": str(path),
            "relative_path": self._relative_display_path(path),
            "content": path.read_text(encoding="utf-8", errors="replace")[:30000],
        }

    def _resolve_chart_template(self, job: JobSnapshot, chart_name: str) -> Path | None:
        safe_name = self._safe_resource_name(chart_name)
        candidates = [
            job.project_root / "templates" / "charts" / f"{safe_name}.svg",
            job.project_root / "templates" / f"{safe_name}.svg",
            self.resource_manager.resources_root
            / "templates"
            / "charts"
            / f"{safe_name}.svg",
            self.runtime.skill_root / "templates" / "charts" / f"{safe_name}.svg",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()
        return None

    def _safe_resource_name(self, value: str) -> str:
        cleaned = str(value).strip().replace("\\", "/")
        if "/" in cleaned or cleaned in {"", ".", ".."} or ".." in Path(cleaned).parts:
            raise RuntimeError(f"Unsafe resource name: {value}")
        name = Path(cleaned).stem
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise RuntimeError(f"Unsafe resource name: {value}")
        return name

    def _resource_search_root_summary(self, job: JobSnapshot) -> list[dict[str, str]]:
        roots = [
            ("project", job.project_root / "templates"),
            ("resource", self.resource_manager.resources_root / "templates"),
            ("bundled", self.runtime.skill_root / "templates"),
        ]
        return [
            {"source": source, "path": str(path)}
            for source, path in roots
            if path.exists()
        ]

    def _image_requirements(self, spec_lock: dict[str, Any]) -> list[dict[str, Any]]:
        resources = spec_lock.get("image_resources") or []
        prompts: list[dict[str, Any]] = []
        if not isinstance(resources, list):
            return prompts
        for index, item in enumerate(resources, 1):
            if not isinstance(item, dict):
                continue
            method = str(
                item.get("acquire_via")
                or item.get("source")
                or item.get("mode")
                or "ai"
            ).lower()
            if method == "placeholder":
                continue
            prompts.append(
                {
                    "filename": Path(
                        str(
                            item.get("filename")
                            or item.get("name")
                            or f"image_{index}.png"
                        )
                    ).name,
                    "prompt": str(item.get("prompt") or item.get("query") or ""),
                    "query": str(item.get("query") or item.get("prompt") or ""),
                    "aspect_ratio": str(item.get("aspect_ratio") or "16:9"),
                    "resolution": str(item.get("resolution") or "1K"),
                    "orientation": str(item.get("orientation") or "landscape"),
                    "acquire_via": method,
                }
            )
        return prompts

    def _page_plan(self, spec_lock: dict[str, Any]) -> list[dict[str, Any]]:
        page_plan = spec_lock.get("page_plan")
        if not isinstance(page_plan, list) or not page_plan:
            raise RuntimeError("spec_lock.page_plan is required before SVG execution.")
        return [dict(item) for item in page_plan if isinstance(item, dict)]

    async def _run_chart_verification(
        self,
        job: JobSnapshot,
        spec_lock: dict[str, Any],
    ) -> None:
        receipt_path = job.project_root / "logs" / "verify_charts.md"
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        design_spec = (job.project_root / "design_spec.md").read_text(
            encoding="utf-8",
            errors="replace",
        )
        if not self._design_spec_has_visualization_section(design_spec):
            receipt = (
                "verify-charts: design_spec.md has no §VII Visualization "
                "Reference List - verify-charts skipped"
            )
            receipt_path.write_text(receipt, encoding="utf-8")
            (job.project_root / "logs" / "verify_charts.txt").write_text(
                receipt,
                encoding="utf-8",
            )
            self.jobs.append_log(job.job_id, receipt)
            return
        chart_specs = self._chart_specs_from_design_spec(design_spec, spec_lock)
        if not chart_specs:
            receipt = "verify-charts: spec declares no data-driven chart geometry, nothing to verify"
            receipt_path.write_text(receipt, encoding="utf-8")
            (job.project_root / "logs" / "verify_charts.txt").write_text(
                receipt, encoding="utf-8"
            )
            self.jobs.append_log(job.job_id, receipt)
            return
        lines = [
            "# verify-charts",
            "",
            "chart pages declared in design_spec.md §VII; running chart verification.",
            "",
            "| page | chart | mode | svg | status | diagnostics |",
            "|---|---|---|---|---|---|",
        ]
        threshold = self._positive_int("chart_verify_max_delta_px", 50)
        failures: list[str] = []
        for spec in chart_specs:
            page_key = spec["page"]
            chart_name = spec["chart"]
            mode = self._chart_verification_mode(chart_name)
            svg = self._svg_for_page(job, page_key)
            if svg is None:
                failures.append(f"{page_key}: SVG file not found")
                lines.append(
                    f"| {page_key} | {chart_name} | {mode} | missing | fail | SVG file not found |"
                )
                continue
            diagnostics: list[str] = []
            if mode in {"direct-calc", "decomposable-calc", "partial-calc"}:
                commands = self._chart_calc_commands(chart_name, mode, svg)
                for index, command in enumerate(commands, 1):
                    proc = await self._run_command(
                        job,
                        command,
                        f"verify_charts_{page_key}_{svg.stem}_{index}",
                    )
                    diagnostic = (proc.stdout or proc.stderr or "").strip()
                    if proc.returncode != 0:
                        raise RuntimeError(
                            f"verify-charts failed for {svg.name}: "
                            f"{(proc.stderr or proc.stdout).strip()}"
                        )
                    diagnostics.append(diagnostic or "calc ran")
                    comparison = self._compare_chart_svg_coordinates(
                        chart_name,
                        svg,
                        diagnostic,
                    )
                    if comparison:
                        diagnostics.append(comparison)
            elif mode == "formula-verify":
                diagnostics.append(self._chart_formula_diagnostic(chart_name, svg))
            else:
                diagnostics.append(
                    f"manual inspection required for {chart_name}; current calculator has no complete layout model"
                )
            diagnostic = " | ".join(part for part in diagnostics if part).strip()
            max_delta = self._extract_chart_delta(diagnostic)
            status = "ok"
            if max_delta is not None and max_delta > threshold:
                status = "fail"
                failures.append(
                    f"{page_key} {chart_name}: chart verification drift "
                    f"{max_delta:g}px exceeds threshold {threshold}px"
                )
            lines.append(
                f"| {page_key} | {chart_name} | {mode} | {svg.name} | {status} | "
                f"{self._markdown_cell(diagnostic or 'analyzed')} |"
            )
        receipt = "\n".join(lines)
        receipt_path.write_text(receipt, encoding="utf-8")
        (job.project_root / "logs" / "verify_charts.txt").write_text(
            receipt,
            encoding="utf-8",
        )
        if failures:
            raise RuntimeError("; ".join(failures))

    def _design_spec_has_visualization_section(self, design_spec: str) -> bool:
        return bool(
            re.search(
                r"^\s*#{1,4}\s*(?:VII\.|7\.|七[、.])?.*Visualization",
                design_spec,
                flags=re.IGNORECASE | re.MULTILINE,
            )
            or "§VII" in design_spec
            or "Visualization Reference List" in design_spec
        )

    def _chart_entries(self, charts: Any) -> list[tuple[str, str]]:
        if not isinstance(charts, dict):
            return []
        entries = []
        for key, value in sorted(charts.items()):
            page_key = str(key).upper()
            if re.fullmatch(r"\d+", page_key):
                page_key = f"P{int(page_key):02d}"
            entries.append((page_key, str(value)))
        return entries

    def _chart_specs_from_design_spec(
        self,
        design_spec: str,
        spec_lock: dict[str, Any],
    ) -> list[dict[str, str]]:
        locked_charts = dict(self._chart_entries(spec_lock.get("page_charts")))
        specs: list[dict[str, str]] = []
        seen: set[str] = set()
        for line in design_spec.splitlines():
            if "|" not in line:
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) < 2:
                continue
            if all(set(cell) <= {"-", ":"} for cell in cells if cell):
                continue
            page = self._normalize_page_key(cells[0])
            if not page:
                continue
            chart = self._chart_name_from_cells(cells, locked_charts.get(page, ""))
            if not chart:
                continue
            if page in seen:
                continue
            seen.add(page)
            specs.append({"page": page, "chart": chart})
        return specs

    def _normalize_page_key(self, value: str) -> str:
        match = re.search(r"(?:P|page\s*)?(\d{1,3})", value, flags=re.IGNORECASE)
        if not match:
            return ""
        return f"P{int(match.group(1)):02d}"

    def _chart_name_from_cells(self, cells: list[str], locked_chart: str) -> str:
        for cell in cells[1:]:
            clean = self._normalize_chart_key(cell)
            if clean and clean not in {"chart", "path", "use", "type"}:
                return clean
        return self._normalize_chart_key(locked_chart)

    def _normalize_chart_key(self, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        text = text.replace("\\", "/")
        if ".svg" in text.lower() or "/" in text:
            text = Path(text).stem
        text = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_").lower()
        return text.replace("-", "_")

    def _chart_verification_mode(self, chart_name: str) -> str:
        chart = self._normalize_chart_key(chart_name)
        direct = {
            "bar_chart",
            "horizontal_bar_chart",
            "line_chart",
            "area_chart",
            "scatter_chart",
            "pie_chart",
            "donut_chart",
            "radar_chart",
        }
        decomposable = {
            "stacked_bar_chart",
            "stacked_area_chart",
            "grouped_bar_chart",
            "dumbbell_chart",
            "pareto_chart",
            "dual_axis_line_chart",
            "bullet_chart",
            "butterfly_chart",
            "waterfall_chart",
            "box_plot_chart",
            "gantt_chart",
        }
        if chart in direct:
            return "direct-calc"
        if chart == "bubble_chart":
            return "partial-calc"
        if chart in decomposable:
            return "decomposable-calc"
        if chart in {"progress_bar_chart", "gauge_chart", "funnel_chart"}:
            return "formula-verify"
        return "manual-verify"

    def _chart_calc_commands(
        self,
        chart_name: str,
        mode: str,
        svg: Path,
    ) -> list[list[str]]:
        chart = self._normalize_chart_key(chart_name)
        script = str(self.runtime.scripts_root / "svg_position_calculator.py")
        area = self._chart_area(svg)
        if chart in {"pie_chart", "donut_chart"}:
            command = [
                sys.executable,
                script,
                "calc",
                "pie",
                "--data",
                self._chart_label_data(svg),
                "--center",
                self._chart_center(svg),
                "--radius",
                self._chart_radius(svg),
            ]
            if chart == "donut_chart":
                command.extend(["--inner-radius", "120"])
            return [command]
        if chart == "radar_chart":
            return [
                [
                    sys.executable,
                    script,
                    "calc",
                    "radar",
                    "--data",
                    self._chart_label_data(svg),
                    "--center",
                    self._chart_center(svg),
                    "--radius",
                    self._chart_radius(svg),
                ]
            ]
        if chart in {"line_chart", "area_chart", "scatter_chart", "bubble_chart"}:
            return [
                [
                    sys.executable,
                    script,
                    "calc",
                    "line",
                    "--data",
                    self._chart_xy_data(svg),
                    "--canvas",
                    "ppt169",
                    "--area",
                    area,
                ]
            ]
        if mode == "decomposable-calc" and chart in {
            "dumbbell_chart",
            "pareto_chart",
            "dual_axis_line_chart",
            "gantt_chart",
        }:
            return [
                [
                    sys.executable,
                    script,
                    "calc",
                    "line",
                    "--data",
                    self._chart_xy_data(svg),
                    "--canvas",
                    "ppt169",
                    "--area",
                    area,
                ]
            ]
        command = [
            sys.executable,
            script,
            "calc",
            "bar",
            "--data",
            self._chart_label_data(svg),
            "--canvas",
            "ppt169",
            "--area",
            area,
            "--bar-width",
            "80",
        ]
        if chart in {"horizontal_bar_chart", "bullet_chart", "butterfly_chart"}:
            command.append("--horizontal")
        return [command]

    def _chart_label_data(self, svg: Path) -> str:
        text = svg.read_text(encoding="utf-8", errors="replace")
        pairs = re.findall(
            r"([A-Za-z\u4e00-\u9fff][^:：,<>\n]{0,30})[:：]\s*(-?\d+(?:\.\d+)?)%?",
            text,
        )
        if pairs:
            return ",".join(f"{label.strip()}:{value}" for label, value in pairs[:12])
        values = re.findall(r">\s*(-?\d+(?:\.\d+)?)%?\s*<", text)
        if values:
            return ",".join(
                f"Value{index}:{value}" for index, value in enumerate(values[:12], 1)
            )
        return "Value:1"

    def _chart_xy_data(self, svg: Path) -> str:
        values = [
            float(value)
            for value in re.findall(
                r">\s*(-?\d+(?:\.\d+)?)%?\s*<",
                svg.read_text(encoding="utf-8", errors="replace"),
            )
        ]
        if not values:
            return "0:1,1:2"
        if len(values) == 1:
            return f"0:{values[0]}"
        return ",".join(f"{index}:{value:g}" for index, value in enumerate(values[:12]))

    def _chart_area(self, svg: Path) -> str:
        text = svg.read_text(encoding="utf-8", errors="replace")
        marker = re.search(
            r"chart-plot-area\s*:\s*([0-9.,\s-]+)",
            text,
            flags=re.IGNORECASE,
        )
        if marker:
            values = re.findall(r"-?\d+(?:\.\d+)?", marker.group(1))
            if len(values) >= 4:
                return ",".join(values[:4])
        x, y, width, height = self._svg_viewbox(svg)
        return f"{x + 140:g},{y + 150:g},{x + width - 120:g},{y + height - 120:g}"

    def _chart_center(self, svg: Path) -> str:
        x, y, width, height = self._svg_viewbox(svg)
        return f"{x + width / 2:g},{y + height / 2:g}"

    def _chart_radius(self, svg: Path) -> str:
        _x, _y, width, height = self._svg_viewbox(svg)
        return f"{min(width, height) / 4:g}"

    def _svg_viewbox(self, svg: Path) -> tuple[float, float, float, float]:
        text = svg.read_text(encoding="utf-8", errors="replace")
        match = re.search(
            r'viewBox=["\']\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)',
            text,
            flags=re.IGNORECASE,
        )
        if not match:
            return 0.0, 0.0, 1600.0, 900.0
        return tuple(float(match.group(index)) for index in range(1, 5))  # type: ignore[return-value]

    def _chart_formula_diagnostic(self, chart_name: str, svg: Path) -> str:
        chart = self._normalize_chart_key(chart_name)
        text = svg.read_text(encoding="utf-8", errors="replace")
        if chart == "progress_bar_chart":
            percent_match = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
            widths = [
                float(value)
                for value in re.findall(r'width=["\'](\d+(?:\.\d+)?)', text)
            ]
            percent = float(percent_match.group(1)) if percent_match else 0.0
            track = max(widths) if widths else 0.0
            actual = min(widths) if len(widths) > 1 else 0.0
            expected = track * percent / 100 if track else 0.0
            delta = abs(actual - expected) if actual else 0.0
            return (
                "formula-verify progress "
                f"formula={percent:g}/100x{track:g}={expected:g}px "
                f"actual={actual:g}px max_delta_px={delta:g}"
            )
        if chart == "gauge_chart":
            return "formula-verify gauge needle_angle=start+value/max*sweep; manual angle extraction required"
        if chart == "funnel_chart":
            return "formula-verify funnel bottom_width=top_width*next/current; manual segment extraction required"
        return f"formula-verify {chart}"

    def _compare_chart_svg_coordinates(
        self,
        chart_name: str,
        svg: Path,
        calc_output: str,
    ) -> str:
        chart = self._normalize_chart_key(chart_name)
        if chart in {
            "bar_chart",
            "horizontal_bar_chart",
            "stacked_bar_chart",
            "grouped_bar_chart",
            "bullet_chart",
            "butterfly_chart",
            "waterfall_chart",
            "box_plot_chart",
        }:
            expected_rects = self._expected_rects_from_calc(calc_output)
            actual_rects = self._actual_chart_rects(svg)
            return self._coordinate_compare_diagnostic(
                expected_rects,
                actual_rects,
                "rect",
            )
        if chart in {
            "line_chart",
            "area_chart",
            "scatter_chart",
            "bubble_chart",
            "radar_chart",
            "dumbbell_chart",
            "pareto_chart",
            "dual_axis_line_chart",
            "gantt_chart",
        }:
            expected_points = self._expected_points_from_calc(calc_output)
            actual_points = self._actual_chart_points(svg)
            return self._coordinate_compare_diagnostic(
                expected_points,
                actual_points,
                "point",
            )
        return ""

    def _expected_rects_from_calc(self, calc_output: str) -> list[tuple[float, ...]]:
        rects = []
        for line in calc_output.splitlines():
            numbers = self._numeric_tail(line.split(), 4)
            if numbers is not None:
                rects.append(numbers)
        return rects

    def _expected_points_from_calc(self, calc_output: str) -> list[tuple[float, ...]]:
        points = []
        for line in calc_output.splitlines():
            numbers = self._numeric_tail(line.split(), 2)
            if numbers is not None:
                points.append(numbers)
        return points

    def _actual_chart_rects(self, svg: Path) -> list[tuple[float, ...]]:
        rects = []
        for elem in self._svg_elements(svg):
            if self._local_name(elem.tag) != "rect":
                continue
            if elem.get("data-chart-role") not in {"bar", "segment", "band"}:
                continue
            rect = self._attrs_tuple(elem, ("x", "y", "width", "height"))
            if rect is not None:
                rects.append(rect)
        return rects

    def _actual_chart_points(self, svg: Path) -> list[tuple[float, ...]]:
        points = []
        for elem in self._svg_elements(svg):
            role = elem.get("data-chart-role")
            if role not in {"point", "marker", "vertex"}:
                continue
            if self._local_name(elem.tag) in {"circle", "ellipse"}:
                point = self._attrs_tuple(elem, ("cx", "cy"))
            else:
                point = self._attrs_tuple(elem, ("x", "y"))
            if point is not None:
                points.append(point)
        return points

    def _coordinate_compare_diagnostic(
        self,
        expected: list[tuple[float, ...]],
        actual: list[tuple[float, ...]],
        label: str,
    ) -> str:
        if not expected or not actual:
            return ""
        count = min(len(expected), len(actual))
        max_delta = 0.0
        worst = 0
        for index in range(count):
            deltas = [
                abs(actual[index][part] - expected[index][part])
                for part in range(min(len(expected[index]), len(actual[index])))
            ]
            item_delta = max(deltas) if deltas else 0.0
            if item_delta > max_delta:
                max_delta = item_delta
                worst = index
        return (
            f"svg_compare=matched {count}/{len(expected)} {label}s "
            f"max_delta_px={max_delta:g} "
            f"expected={self._format_tuple(expected[worst])} "
            f"actual={self._format_tuple(actual[worst])}"
        )

    def _svg_elements(self, svg: Path) -> list[ET.Element]:
        text = svg.read_text(encoding="utf-8", errors="replace")
        try:
            return list(ET.fromstring(text).iter())
        except ET.ParseError:
            return []

    def _attrs_tuple(
        self,
        elem: ET.Element,
        attrs: tuple[str, ...],
    ) -> tuple[float, ...] | None:
        values = []
        for attr in attrs:
            value = self._float_attr(elem, attr)
            if value is None:
                return None
            values.append(value)
        return tuple(values)

    def _float_attr(self, elem: ET.Element, attr: str) -> float | None:
        raw = elem.get(attr)
        if raw is None:
            return None
        match = re.search(r"-?\d+(?:\.\d+)?", raw)
        if not match:
            return None
        return float(match.group(0))

    def _numeric_tail(
        self,
        tokens: list[str],
        count: int,
    ) -> tuple[float, ...] | None:
        values = []
        for token in reversed(tokens):
            if not re.fullmatch(r"-?\d+(?:\.\d+)?", token):
                continue
            values.append(float(token))
            if len(values) == count:
                return tuple(reversed(values))
        return None

    def _format_tuple(self, values: tuple[float, ...]) -> str:
        return "(" + ",".join(f"{value:g}" for value in values) + ")"

    def _local_name(self, tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    def _svg_for_page(self, job: JobSnapshot, page_key: str) -> Path | None:
        match = re.search(r"(\d+)", page_key)
        if not match:
            return None
        page_num = int(match.group(1))
        svgs = sorted((job.project_root / "svg_output").glob("*.svg"))
        prefix = f"{page_num:02d}"
        for svg in svgs:
            if svg.stem.startswith(prefix):
                return svg
        if 1 <= page_num <= len(svgs):
            return svgs[page_num - 1]
        return None

    def _extract_chart_delta(self, diagnostic: str) -> float | None:
        patterns = [
            r"max_delta_px\s*[=:]\s*([0-9]+(?:\.[0-9]+)?)",
            r"max[_ -]?delta\s*[=:]\s*([0-9]+(?:\.[0-9]+)?)\s*px",
        ]
        for pattern in patterns:
            match = re.search(pattern, diagnostic, flags=re.IGNORECASE)
            if match:
                return float(match.group(1))
        return None

    def _markdown_cell(self, text: str) -> str:
        return re.sub(r"\s+", " ", text).replace("|", "\\|")[:500]

    def _prepare_icon_overlay(self, job: JobSnapshot) -> Path | None:
        icon_names = self._collect_data_icon_names(job.project_root / "svg_output")
        if not icon_names:
            return None
        overlay = job.project_root / ".resource_overlay" / "icons"
        if overlay.exists():
            shutil.rmtree(overlay)
        overlay.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        missing: list[str] = []
        for icon_name in sorted(icon_names):
            resolved = self._resolve_icon_resource(job, icon_name)
            if resolved is None:
                missing.append(icon_name)
                continue
            source_path, overlay_relative = resolved
            target = overlay / overlay_relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target)
            copied.append(target.relative_to(overlay).as_posix())
        if missing:
            raise RuntimeError(
                "Missing icon resource(s): " + ", ".join(sorted(set(missing)))
            )
        self._write_json(
            job.project_root / ".resource_overlay" / "icons_manifest.json",
            {"icons_dir": str(overlay), "copied": copied},
        )
        return overlay

    def _collect_data_icon_names(self, svg_dir: Path) -> set[str]:
        names: set[str] = set()
        for svg in sorted(svg_dir.glob("*.svg")):
            text = svg.read_text(encoding="utf-8", errors="ignore")
            for value in re.findall(r"data-icon=[\"']([^\"']+)[\"']", text):
                cleaned = value.strip()
                if cleaned:
                    names.add(cleaned)
        return names

    def _resolve_icon_resource(
        self,
        job: JobSnapshot,
        icon_name: str,
    ) -> tuple[Path, Path] | None:
        icon_relatives = self._icon_relative_candidates(icon_name)
        roots = [
            job.project_root / "templates" / "icons",
            self.resource_manager.resources_root / "templates" / "icons",
            self.runtime.skill_root / "templates" / "icons",
        ]
        for root in roots:
            for relative in icon_relatives:
                candidate = root / relative
                if candidate.is_file():
                    return candidate.resolve(), relative
        return None

    def _icon_relative_candidates(self, icon_name: str) -> list[Path]:
        cleaned = icon_name.strip().replace("\\", "/")
        if cleaned in {"", ".", ".."}:
            raise RuntimeError(f"Unsafe icon resource name: {icon_name}")
        parts = [part for part in cleaned.split("/") if part]
        if any(part in {".", ".."} for part in parts):
            raise RuntimeError(f"Unsafe icon resource name: {icon_name}")
        if any(not re.fullmatch(r"[A-Za-z0-9._-]+", part) for part in parts):
            raise RuntimeError(f"Unsafe icon resource name: {icon_name}")
        if len(parts) >= 2:
            library = parts[0]
            name = Path(parts[-1]).stem
            if library == "chunk":
                library = "chunk-filled"
            return [Path(library) / f"{name}.svg"]
        name = Path(parts[0]).stem
        return [Path("chunk-filled") / f"{name}.svg", Path(f"{name}.svg")]

    def _icon_cli_options(self, job: JobSnapshot) -> list[str]:
        icons_dir = self._prepare_icon_overlay(job)
        return ["--icons-dir", str(icons_dir)] if icons_dir is not None else []

    def _pptx_export_options(self, job: JobSnapshot) -> list[str]:
        options: list[str] = []
        transition = str(self.config.get("default_transition") or "").strip()
        if transition:
            options.extend(["--transition", transition])
        animation = str(self.config.get("default_animation") or "").strip()
        if animation:
            options.extend(["--animation", animation])
        animation_config = job.project_root / "animation_config.json"
        if animation_config.is_file():
            options.extend(["--animation-config", str(animation_config)])
        audio_dir = job.project_root / "audio"
        if audio_dir.is_dir():
            options.extend(["--narration-audio-dir", str(audio_dir)])
            if self._bool_config("use_narration_timings", True):
                options.append("--use-narration-timings")
        return options

    async def _resume_execution(self, job_id: str, event: Any | None) -> None:
        async with self._job_semaphore:
            job = self.jobs.get(job_id)
            if job is None:
                return
            try:
                self.runtime.require_ready()
                self.jobs.mark_running(job_id)
                spec_lock = json.loads(
                    (job.project_root / "spec_lock.json").read_text(
                        encoding="utf-8",
                        errors="replace",
                    )
                )
                image_manifest = await self.acquire_images_for_prompts(
                    job_id=job_id,
                    project_root=job.project_root,
                    prompts=self._image_requirements(spec_lock),
                    event=event,
                )
                missing = [
                    item["filename"]
                    for item in image_manifest["items"]
                    if item.get("status") == "Needs-Manual"
                ]
                if missing:
                    self.jobs.mark_waiting_manual_image(
                        job_id,
                        {
                            "message": "Manual image files are required before resume.",
                            "missing_images": missing,
                            "image_prompts": str(
                                job.project_root / "images" / "image_prompts.md"
                            ),
                        },
                    )
                    return
                await self._write_svg_deck(job, spec_lock)
                await self._run_chart_verification(job, spec_lock)
                await self._export_existing_project(job)
            except asyncio.CancelledError:
                self.jobs.mark_cancelled(job_id)
            except Exception as exc:
                logger.error(f"PPT Master resume failed: {exc}", exc_info=True)
                self.jobs.mark_failed(job_id, str(exc))
            finally:
                latest = self.jobs.get(job_id)
                if latest is not None:
                    self._write_json(latest.project_root / "job.json", latest.to_dict())

    async def _export_existing_project(self, job: JobSnapshot) -> None:
        await self._run_required_command(
            job,
            [
                sys.executable,
                str(self.runtime.quality_checker_script),
                str(job.project_root),
            ],
            "svg_quality_checker",
        )
        await self._run_required_command(
            job,
            [
                sys.executable,
                str(self.runtime.scripts_root / "total_md_split.py"),
                str(job.project_root),
            ],
            "total_md_split",
        )
        icon_options = self._icon_cli_options(job)
        await self._run_required_command(
            job,
            [
                sys.executable,
                str(self.runtime.finalize_svg_script),
                str(job.project_root),
                *icon_options,
            ],
            "finalize_svg",
        )
        await self._run_required_command(
            job,
            [
                sys.executable,
                str(self.runtime.svg_to_pptx_script),
                str(job.project_root),
                "-f",
                "ppt169",
                *icon_options,
                *self._pptx_export_options(job),
            ],
            "svg_to_pptx",
        )
        self.jobs.mark_finished(job.job_id, self._collect_result(job))

    def _list_template_files(
        self,
        root: Path,
        *,
        base: Path,
        source: str,
    ) -> list[dict[str, Any]]:
        if not root.is_dir():
            return []
        items = []
        for path in sorted(root.glob("**/*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".svg", ".md", ".json", ".pptx"}:
                continue
            relative_path = path.relative_to(base).as_posix()
            items.append(
                {
                    "name": path.stem,
                    "path": str(path),
                    "absolute_path": str(path),
                    "relative_path": relative_path,
                    "display_path": relative_path,
                    "source": source,
                    "type": path.suffix.lower().lstrip("."),
                    "provides": [],
                    "capabilities": [],
                    "degraded": False,
                    "collision": False,
                }
            )
        return items

    def _with_collision_flags(
        self, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for item in items:
            key = str(item.get("relative_path") or "").replace("\\", "/")
            counts[key] = counts.get(key, 0) + 1
        for item in items:
            key = str(item.get("relative_path") or "").replace("\\", "/")
            item["collision"] = counts.get(key, 0) > 1
        return items

    def _relative_display_path(self, path: Path) -> str:
        resolved = path.resolve()
        for root in (
            self.runtime.skill_root.resolve(),
            self.resource_manager.resources_root.resolve(),
        ):
            try:
                return resolved.relative_to(root).as_posix()
            except ValueError:
                pass
        return str(path)

    def _config_list(self, key: str) -> list[str]:
        value = self.config.get(key)
        if value is None:
            return []
        if isinstance(value, str):
            return [part.strip() for part in value.split(";") if part.strip()]
        if isinstance(value, list):
            return [str(part).strip() for part in value if str(part).strip()]
        return []

    def _collect_result(self, job: JobSnapshot) -> dict[str, Any]:
        exports = sorted(
            (job.project_root / "exports").glob("*.pptx"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        backups = sorted((job.project_root / "backup").glob("**/*.pptx"))
        if not exports and not backups:
            raise RuntimeError("PPTX export did not produce any .pptx file.")
        return {
            "pptx": str(exports[0] if exports else backups[0]),
            "exports": [str(path) for path in exports],
            "preview_pptx": str(backups[0]) if backups else "",
            "project_root": str(job.project_root),
        }

    def _format_eight_confirmations(
        self,
        confirmation: dict[str, Any],
    ) -> list[str]:
        lines = []
        for index, item in enumerate(confirmation.get("eight_confirmations") or [], 1):
            label = item.get("label") or item.get("key") or "Item"
            lines.append(f"{index}. {label}: {item.get('recommendation')}")
            if item.get("reason"):
                lines.append(f"   理由：{item['reason']}")
            if item.get("impact"):
                lines.append(f"   影响：{item['impact']}")
            choices = item.get("choices") or []
            if choices:
                if isinstance(choices, list):
                    choice_text = " / ".join(str(choice) for choice in choices)
                else:
                    choice_text = str(choices)
                lines.append(f"   可选：{choice_text}")
        return lines

    def _compact_text(self, value: str, limit: int) -> str:
        text = re.sub(r"\s+", " ", value).strip()
        if len(text) <= limit:
            return text
        return text[: limit - 1].rstrip() + "…"

    def _default_data_root(self) -> Path:
        return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _write_manual_image_markdown(
        self,
        path: Path,
        items: list[dict[str, Any]],
    ) -> None:
        lines = ["# Manual image prompts", ""]
        for item in items:
            lines.extend(
                [
                    f"## {item['filename']}",
                    "",
                    str(item.get("prompt") or ""),
                    "",
                    f"Save the image as `images/{item['filename']}`.",
                    "",
                ]
            )
        path.write_text("\n".join(lines), encoding="utf-8")

    def _next_available_path(self, root: Path, filename: str) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        clean = Path(filename).name
        candidate = root / clean
        if not candidate.exists():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        for index in range(1, 1000):
            candidate = root / f"{stem}_{index}{suffix}"
            if not candidate.exists():
                return candidate
        raise RuntimeError(f"Could not allocate filename for {filename}")

    def _slug(self, value: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("_")
        return slug[:80] or "deck"

    def _bool_config(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _positive_int(self, key: str, default: int) -> int:
        return self._positive_int_from_value(self.config.get(key), default)

    def _positive_int_from_value(self, value: Any, default: int) -> int:
        try:
            return max(1, int(value or default))
        except (TypeError, ValueError):
            return default
