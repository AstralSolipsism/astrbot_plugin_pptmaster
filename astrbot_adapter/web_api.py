from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from astrbot.core.star import Context
from quart import Response as QuartResponse
from quart import jsonify, request, send_file

from .constants import PLUGIN_DISPLAY_NAME, PLUGIN_NAME
from .editor import SvgEditorService
from .job_store import JobStatus
from .runner import PptMasterRunner


class PptMasterWebApi:
    def __init__(self, context: Context, runner: PptMasterRunner) -> None:
        self.context = context
        self.runner = runner

    def register(self) -> None:
        for route, handler, methods, desc in self.routes():
            self.context.register_web_api(route, handler, methods, desc)

    def routes(self):
        prefix = f"/{PLUGIN_NAME}"
        return [
            (f"{prefix}/status", self.status, ["GET"], "Read PPT Master status"),
            (f"{prefix}/jobs", self.jobs, ["GET"], "List PPT jobs"),
            (f"{prefix}/jobs/start", self.start_job, ["POST"], "Start PPT job"),
            (
                f"{prefix}/jobs/upload-source",
                self.upload_source,
                ["POST"],
                "Upload source",
            ),
            (f"{prefix}/jobs/<job_id>", self.get_job, ["GET"], "Get PPT job"),
            (
                f"{prefix}/jobs/<job_id>/cancel",
                self.cancel_job,
                ["POST"],
                "Cancel PPT job",
            ),
            (
                f"{prefix}/jobs/<job_id>/confirm",
                self.confirm_job,
                ["POST"],
                "Confirm PPT strategy",
            ),
            (
                f"{prefix}/jobs/<job_id>/resume",
                self.resume_job,
                ["POST"],
                "Resume PPT execution",
            ),
            (
                f"{prefix}/jobs/<job_id>/events",
                self.job_events,
                ["GET"],
                "Subscribe PPT job events",
            ),
            (
                f"{prefix}/jobs/<job_id>/download",
                self.download,
                ["GET"],
                "Download PPTX",
            ),
            (
                f"{prefix}/jobs/<job_id>/preview",
                self.preview,
                ["GET"],
                "Preview SVG slide",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides",
                self.slides,
                ["GET"],
                "List SVG slides",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides/<slide_name>",
                self.slide_svg,
                ["GET"],
                "Read editable SVG slide",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides/<slide_name>/annotations",
                self.slide_annotations,
                ["GET", "POST"],
                "Read or save SVG slide annotations",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides/<slide_name>/annotations/<element_id>",
                self.delete_slide_annotation,
                ["DELETE"],
                "Delete SVG slide annotation",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides/<slide_name>/cleanup",
                self.cleanup_slide,
                ["POST"],
                "Clean temporary SVG editor ids",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides/<slide_name>/selection",
                self.slide_selection,
                ["POST"],
                "Read multiple selected SVG elements",
            ),
            (
                f"{prefix}/jobs/<job_id>/slides/<slide_name>/elements/<element_id>",
                self.slide_element,
                ["GET"],
                "Read SVG element attributes",
            ),
            (
                f"{prefix}/jobs/<job_id>/preview/exit",
                self.preview_exit,
                ["POST"],
                "Exit live preview and clean temporary ids",
            ),
            (
                f"{prefix}/jobs/<job_id>/preview/events",
                self.job_events,
                ["GET"],
                "Subscribe live preview events",
            ),
            (
                f"{prefix}/jobs/<job_id>/spec",
                self.spec_file,
                ["GET"],
                "Read generated spec file",
            ),
            (
                f"{prefix}/jobs/<job_id>/annotations",
                self.annotations,
                ["GET", "POST"],
                "Save annotations",
            ),
            (
                f"{prefix}/jobs/<job_id>/apply-annotations",
                self.apply_annotations,
                ["POST"],
                "Apply saved annotations",
            ),
            (
                f"{prefix}/jobs/<job_id>/audio",
                self.generate_audio,
                ["POST"],
                "Generate narration audio",
            ),
            (
                f"{prefix}/jobs/<job_id>/animations",
                self.configure_animations,
                ["POST"],
                "Configure PPT animations",
            ),
            (
                f"{prefix}/jobs/<job_id>/manual-image",
                self.manual_image,
                ["POST"],
                "Upload manual image",
            ),
            (
                f"{prefix}/templates",
                self.templates,
                ["GET"],
                "List PPT Master templates",
            ),
            (
                f"{prefix}/resources/status",
                self.resource_status,
                ["GET"],
                "Read remote resource status",
            ),
            (
                f"{prefix}/resources/verify",
                self.resource_verify,
                ["POST"],
                "Verify installed resource packs",
            ),
            (
                f"{prefix}/resources/refresh",
                self.resource_refresh,
                ["POST"],
                "Refresh remote resource manifest",
            ),
            (
                f"{prefix}/resources/download/<pack_name>",
                self.resource_download,
                ["POST"],
                "Download remote resource pack",
            ),
        ]

    async def status(self):
        return jsonify(
            {
                "status": "ok",
                "data": {
                    "plugin": {
                        "name": PLUGIN_NAME,
                        "display_name": PLUGIN_DISPLAY_NAME,
                    },
                    "runtime": self.runner.runtime.status(),
                    "resources": self.runner.resource_manager.status(),
                    "image_tool": {
                        "gemini_tool_available": self.runner.image_adapter.tool()
                        is not None,
                    },
                    "config": {
                        "external_image_backend": bool(
                            self.runner.config.get("external_image_backend")
                        ),
                        "max_concurrent_jobs": self.runner.config.get(
                            "max_concurrent_jobs",
                            1,
                        ),
                    },
                },
            }
        )

    async def jobs(self):
        return jsonify(
            {
                "status": "ok",
                "data": {"jobs": [job.to_dict() for job in self.runner.jobs.list()]},
            }
        )

    async def start_job(self):
        try:
            body = await self._json_body()
            job = self.runner.create_job(
                title=str(body.get("title") or "PPT Master Deck"),
                prompt=str(body.get("prompt") or body.get("topic") or ""),
                source_paths=[
                    str(path)
                    for path in body.get("source_paths", [])
                    if isinstance(path, str)
                ],
                start_task=True,
                event=None,
                page_count=self._int_or_none(body.get("page_count")),
                template_path=self._string_or_none(body.get("template_path")),
                locale=self._request_locale(body),
            )
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def upload_source(self):
        try:
            files = await request.files
            file = files.get("file")
            if not file:
                raise ValueError("Missing upload field: file")
            filename = Path(file.filename or "source.md").name
            target = self.runner._next_available_path(
                self.runner.uploads_root, filename
            )
            await file.save(target)
            return jsonify(
                {"status": "ok", "data": {"path": str(target), "filename": filename}}
            )
        except Exception as exc:
            return self._error(exc)

    async def get_job(self, job_id: str):
        job = self.runner.jobs.get(job_id)
        if job is None:
            return jsonify({"status": "error", "message": "Job not found"}), 404
        return jsonify({"status": "ok", "data": job.to_dict()})

    async def cancel_job(self, job_id: str):
        try:
            job = self.runner.cancel_job(job_id)
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def confirm_job(self, job_id: str):
        try:
            body = await self._json_body()
            job = await self.runner.confirm_job(
                job_id,
                event=None,
                modifications=str(body.get("modifications") or ""),
                start_task=True,
            )
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def resume_job(self, job_id: str):
        try:
            job = await self.runner.resume_job(job_id, event=None)
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def job_events(self, job_id: str):
        job = self.runner.jobs.get(job_id)
        if job is None:
            return jsonify({"status": "error", "message": "Job not found"}), 404

        async def stream():
            last_updated_at = -1.0
            while True:
                current = self.runner.jobs.get(job_id)
                if current is None:
                    yield 'event: error\ndata: {"message":"Job not found"}\n\n'
                    return
                if current.updated_at != last_updated_at:
                    last_updated_at = current.updated_at
                    payload = json.dumps(current.to_dict(), ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                if current.status in {
                    JobStatus.FINISHED,
                    JobStatus.FAILED,
                    JobStatus.CANCELLED,
                }:
                    return
                await asyncio.sleep(1)

        return QuartResponse(stream(), content_type="text/event-stream")

    async def download(self, job_id: str):
        job = self.runner.jobs.get(job_id)
        if job is None:
            return jsonify({"status": "error", "message": "Job not found"}), 404
        result = job.result or {}
        pptx = Path(str(result.get("pptx") or ""))
        if not pptx.is_file():
            return jsonify({"status": "error", "message": "PPTX not ready"}), 404
        return await send_file(pptx, as_attachment=True, attachment_filename=pptx.name)

    async def preview(self, job_id: str):
        job = self.runner.jobs.get(job_id)
        if job is None:
            return jsonify({"status": "error", "message": "Job not found"}), 404
        slide = self._int_or_none(request.args.get("slide")) or 1
        svgs = sorted((job.project_root / "svg_output").glob("*.svg"))
        if slide < 1 or slide > len(svgs):
            return jsonify({"status": "error", "message": "Slide not found"}), 404
        return await send_file(svgs[slide - 1], mimetype="image/svg+xml")

    async def slides(self, job_id: str):
        try:
            job = self._require_job(job_id)
            return jsonify(
                {
                    "status": "ok",
                    "data": {
                        "slides": SvgEditorService(job.project_root).list_slides()
                    },
                }
            )
        except Exception as exc:
            return self._error(exc)

    async def slide_svg(self, job_id: str, slide_name: str):
        try:
            job = self._require_job(job_id)
            editor = SvgEditorService(job.project_root)
            editable = str(request.args.get("editable") or "1").lower() not in {
                "0",
                "false",
                "no",
            }
            return jsonify(
                {
                    "status": "ok",
                    "data": editor.read_slide(slide_name, editable=editable),
                }
            )
        except Exception as exc:
            return self._error(exc)

    async def slide_annotations(self, job_id: str, slide_name: str):
        try:
            job = self._require_job(job_id)
            editor = SvgEditorService(job.project_root)
            if request.method == "GET":
                data = {"annotations": editor.list_annotations(slide_name)}
            else:
                body = await self._json_body()
                data = editor.save_annotation(
                    slide_name,
                    str(body.get("element_id") or ""),
                    str(body.get("annotation") or ""),
                )
                self.runner.jobs.append_log(
                    job_id,
                    f"Saved slide annotation: {slide_name}#{data['element_id']}",
                )
            return jsonify({"status": "ok", "data": data})
        except Exception as exc:
            return self._error(exc)

    async def delete_slide_annotation(
        self,
        job_id: str,
        slide_name: str,
        element_id: str,
    ):
        try:
            job = self._require_job(job_id)
            data = SvgEditorService(job.project_root).remove_annotation(
                slide_name,
                element_id,
            )
            return jsonify({"status": "ok", "data": data})
        except Exception as exc:
            return self._error(exc)

    async def cleanup_slide(self, job_id: str, slide_name: str):
        try:
            job = self._require_job(job_id)
            data = SvgEditorService(job.project_root).cleanup_slide(slide_name)
            return jsonify({"status": "ok", "data": data})
        except Exception as exc:
            return self._error(exc)

    async def slide_selection(self, job_id: str, slide_name: str):
        try:
            job = self._require_job(job_id)
            body = await self._json_body()
            raw_ids = body.get("element_ids") or body.get("ids") or []
            if isinstance(raw_ids, str):
                element_ids = [part.strip() for part in raw_ids.split(",")]
            elif isinstance(raw_ids, list):
                element_ids = [str(item) for item in raw_ids]
            else:
                element_ids = []
            data = SvgEditorService(job.project_root).selected_elements(
                slide_name,
                element_ids,
            )
            return jsonify({"status": "ok", "data": data})
        except Exception as exc:
            return self._error(exc)

    async def slide_element(self, job_id: str, slide_name: str, element_id: str):
        try:
            job = self._require_job(job_id)
            data = SvgEditorService(job.project_root).element_attributes(
                slide_name,
                element_id,
            )
            return jsonify({"status": "ok", "data": data})
        except Exception as exc:
            return self._error(exc)

    async def preview_exit(self, job_id: str):
        try:
            job = self._require_job(job_id)
            data = SvgEditorService(job.project_root).cleanup_all()
            self.runner.jobs.append_log(job_id, "Live preview exited.")
            return jsonify({"status": "ok", "data": data})
        except Exception as exc:
            return self._error(exc)

    async def spec_file(self, job_id: str):
        job = self.runner.jobs.get(job_id)
        if job is None:
            return jsonify({"status": "error", "message": "Job not found"}), 404
        spec_name = request.args.get("file") or "design_spec"
        allowed = {
            "design_spec": job.project_root / "design_spec.md",
            "spec_lock": job.project_root / "spec_lock.md",
            "image_prompts": job.project_root / "images" / "image_prompts.md",
        }
        path = allowed.get(spec_name)
        if path is None or not path.is_file():
            return jsonify({"status": "error", "message": "Spec file not found"}), 404
        return jsonify(
            {
                "status": "ok",
                "data": {
                    "file": spec_name,
                    "path": str(path),
                    "content": path.read_text(encoding="utf-8", errors="replace"),
                },
            }
        )

    async def annotations(self, job_id: str):
        try:
            job = self.runner.jobs.get(job_id)
            if job is None:
                return jsonify({"status": "error", "message": "Job not found"}), 404
            if request.method == "GET":
                data = {
                    "annotations": SvgEditorService(job.project_root).all_annotations()
                }
                return jsonify({"status": "ok", "data": data})
            body = await self._json_body()
            target = (
                job.project_root
                / "annotations"
                / f"{int(asyncio.get_running_loop().time() * 1000)}.json"
            )
            target.write_text(
                json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self.runner.jobs.append_log(job_id, f"Saved annotation file: {target.name}")
            return jsonify({"status": "ok", "data": {"path": str(target)}})
        except Exception as exc:
            return self._error(exc)

    async def apply_annotations(self, job_id: str):
        try:
            job = await self.runner.apply_annotations(job_id)
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def generate_audio(self, job_id: str):
        try:
            job = await self.runner.generate_audio(job_id)
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def configure_animations(self, job_id: str):
        try:
            body = await self._json_body()
            settings = (
                body.get("settings") if isinstance(body.get("settings"), dict) else body
            )
            job = await self.runner.configure_animations(job_id, settings=settings)
            return jsonify({"status": "ok", "data": job.to_dict()})
        except Exception as exc:
            return self._error(exc)

    async def manual_image(self, job_id: str):
        try:
            job = self.runner.jobs.get(job_id)
            if job is None:
                return jsonify({"status": "error", "message": "Job not found"}), 404
            files = await request.files
            file = files.get("file")
            if not file:
                raise ValueError("Missing upload field: file")
            filename = Path(
                request.args.get("filename") or file.filename or "manual_image.png"
            ).name
            target = job.project_root / "images" / filename
            await file.save(target)
            self.runner.jobs.append_log(job_id, f"Manual image uploaded: {filename}")
            return jsonify({"status": "ok", "data": {"path": str(target)}})
        except Exception as exc:
            return self._error(exc)

    async def resource_status(self):
        return jsonify({"status": "ok", "data": self.runner.resource_manager.status()})

    async def templates(self):
        return jsonify({"status": "ok", "data": self.runner.list_templates()})

    async def resource_verify(self):
        try:
            body = await self._json_body()
            pack_name = self._string_or_none(body.get("pack_name"))
            result = await asyncio.to_thread(
                self.runner.resource_manager.verify,
                pack_name,
            )
            return jsonify({"status": "ok", "data": result})
        except Exception as exc:
            return self._error(exc)

    async def resource_refresh(self):
        try:
            manifest = await asyncio.to_thread(
                self.runner.resource_manager.load_manifest
            )
            return jsonify(
                {
                    "status": "ok",
                    "data": {
                        "manifest": manifest,
                        "resources": self.runner.resource_manager.status(),
                    },
                }
            )
        except Exception as exc:
            return self._error(exc)

    async def resource_download(self, pack_name: str):
        try:
            result = await asyncio.to_thread(
                self.runner.resource_manager.install_pack,
                pack_name,
            )
            return jsonify(
                {
                    "status": "ok",
                    "data": {
                        "result": result,
                        "resources": self.runner.resource_manager.status(),
                    },
                }
            )
        except Exception as exc:
            return self._error(exc)

    def _require_job(self, job_id: str):
        job = self.runner.jobs.get(job_id)
        if job is None:
            raise ValueError("Job not found")
        return job

    async def _json_body(self) -> dict[str, Any]:
        body = await request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    def _request_locale(self, body: dict[str, Any]) -> str | None:
        return self._string_or_none(body.get("locale") or request.args.get("locale"))

    def _int_or_none(self, value: Any) -> int | None:
        try:
            return int(value) if value not in {None, ""} else None
        except (TypeError, ValueError):
            return None

    def _string_or_none(self, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _error(self, exc: Exception):
        return jsonify({"status": "error", "message": str(exc)}), 400
