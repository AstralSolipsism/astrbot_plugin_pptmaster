# ruff: noqa: E402, I001

from __future__ import annotations

import json
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT.parent))
sys.path.insert(0, str(PLUGIN_ROOT))
if "astrbot_plugin_ppt_master" not in sys.modules:
    package = ModuleType("astrbot_plugin_ppt_master")
    package.__path__ = [str(PLUGIN_ROOT)]  # type: ignore[attr-defined]
    sys.modules["astrbot_plugin_ppt_master"] = package

from astrbot_adapter.editor import SvgEditorService
from astrbot_adapter.image_adapter import GeminiToolImageAdapter
from astrbot_adapter.job_store import JobStatus
from astrbot_adapter.resources import ResourceManager
from astrbot_adapter.runner import PptMasterRunner
from astrbot_adapter.runtime import PptMasterRuntime
from astrbot_adapter.web_api import PptMasterWebApi
from astrbot_plugin_ppt_master.main import PptMasterPlugin


class FakeLlmResponse:
    def __init__(self, text: str) -> None:
        self.completion_text = text


class FakeLlmContext:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    async def llm_generate(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("Fake LLM response queue is empty")
        return FakeLlmResponse(self.responses.pop(0))


def eight_confirmations_json() -> str:
    return json.dumps(
        {
            "strategy_summary": "Use the upstream serial PPT Master workflow.",
            "split_mode_note": "Use split-mode only after the eight confirmations.",
            "eight_confirmations": [
                {
                    "key": "canvas",
                    "label": "Canvas",
                    "recommendation": "ppt169",
                    "reason": "Matches the requested deck format.",
                    "impact": "Controls SVG canvas and PPTX export dimensions.",
                    "choices": ["ppt169", "ppt43", "vertical"],
                },
                {
                    "key": "audience",
                    "label": "Audience",
                    "recommendation": "AstrBot plugin maintainers",
                    "reason": "They evaluate integration quality.",
                    "impact": "Controls narrative density and terminology.",
                    "choices": [
                        "AstrBot plugin maintainers",
                        "end users",
                        "project sponsors",
                    ],
                },
                {
                    "key": "structure",
                    "label": "Structure",
                    "recommendation": "problem, workflow, export",
                    "reason": "Follows the source material.",
                    "impact": "Controls page order and section rhythm.",
                    "choices": [
                        "problem, workflow, export",
                        "current state, gaps, plan",
                    ],
                },
                {
                    "key": "visual_language",
                    "label": "Visual language",
                    "recommendation": "technical editorial",
                    "reason": "Keeps dense facts readable.",
                    "impact": "Controls layouts, contrast, and whitespace.",
                    "choices": ["technical editorial", "consulting", "product demo"],
                },
                {
                    "key": "template_path",
                    "label": "Template path",
                    "recommendation": "none",
                    "reason": "No explicit template path was supplied.",
                    "impact": "Controls whether Step 3 template reuse is enabled.",
                    "choices": ["none", "explicit local template path"],
                },
                {
                    "key": "image_plan",
                    "label": "Image plan",
                    "recommendation": "use text and diagrams only",
                    "reason": "No required photo assets.",
                    "impact": "Controls Gemini/Web/manual image acquisition.",
                    "choices": ["no images", "AI images", "Web images", "user images"],
                },
                {
                    "key": "chart_plan",
                    "label": "Chart plan",
                    "recommendation": "one process diagram",
                    "reason": "Workflow comparison is central.",
                    "impact": "Controls chart template matching and verification.",
                    "choices": ["one process diagram", "no charts", "data charts"],
                },
                {
                    "key": "export_plan",
                    "label": "Export plan",
                    "recommendation": "native editable PPTX",
                    "reason": "Required by PPT Master.",
                    "impact": "Controls final output and file delivery.",
                    "choices": ["native editable PPTX", "preview only"],
                },
            ],
        },
        ensure_ascii=False,
    )


def final_spec_json() -> str:
    return json.dumps(
        {
            "design_spec": "# Confirmed\n\n## I. Intent\nKeep the workflow faithful.\n\n## VIII. Images\nNo automatic images are needed.",
            "spec_lock": {
                "title": "Confirmed",
                "canvas": "ppt169",
                "page_plan": [
                    {
                        "index": 1,
                        "title": "Serial workflow",
                        "page_rhythm": "overview",
                    },
                    {
                        "index": 2,
                        "title": "Native export",
                        "page_rhythm": "evidence",
                    },
                ],
                "image_resources": [],
                "page_layouts": {},
                "page_charts": {},
                "image_system": {"policy": "none"},
            },
            "image_resources": [],
        },
        ensure_ascii=False,
    )


def svg_response(title: str) -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="900" '
        'viewBox="0 0 1600 900"><rect width="1600" height="900" '
        f'fill="#ffffff"/><text x="120" y="180">{title}</text></svg>'
    )


def write_template_dir(root: Path, name: str = "remote_theme") -> Path:
    template_dir = root / name
    template_dir.mkdir(parents=True, exist_ok=True)
    (template_dir / "design_spec.md").write_text(
        "---\ntemplate_id: remote_theme\n---\n# Remote Theme\n",
        encoding="utf-8",
    )
    (template_dir / "01_cover.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text>{{PAGE_TITLE}}</text></svg>',
        encoding="utf-8",
    )
    (template_dir / "logo.png").write_bytes(b"png")
    nested = template_dir / "assets"
    nested.mkdir()
    (nested / "texture.svg").write_text(
        '<svg viewBox="0 0 10 10"><rect width="10" height="10"/></svg>',
        encoding="utf-8",
    )
    return template_dir


def test_runtime_vendor_scope_keeps_required_runtime_and_excludes_large_examples() -> (
    None
):
    runtime = PptMasterRuntime(PLUGIN_ROOT)

    assert runtime.skill_root.name == "ppt-master"
    assert (runtime.skill_root / "scripts" / "svg_to_pptx.py").is_file()
    assert (runtime.skill_root / "templates" / "design_spec_reference.md").is_file()
    assert (runtime.skill_root / "references" / "strategist.md").is_file()
    assert (runtime.skill_root / "workflows" / "live-preview.md").is_file()
    assert not (PLUGIN_ROOT / "examples").exists()
    assert not (runtime.skill_root / "references" / "ai-image-comparison").exists()
    assert not (PLUGIN_ROOT / "index.html").exists()
    assert not (PLUGIN_ROOT / "viewer.html").exists()


def test_runner_creates_required_job_directories(tmp_path: Path) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]

    job = runner.create_job(
        title="Demo Deck",
        prompt="Build a concise deck",
        source_paths=[],
        start_task=False,
    )

    assert job.status is JobStatus.QUEUED
    assert job.args["title"] == "Demo Deck"
    assert job.project_root.parent == tmp_path / "jobs"
    for name in (
        "sources",
        "images",
        "svg_output",
        "svg_final",
        "exports",
        "logs",
        "annotations",
    ):
        assert (job.project_root / name).is_dir()


@pytest.mark.asyncio
async def test_runner_webui_job_degrades_image_generation_without_event(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(
        context=None,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"enable_external_image_backend": False},
    )

    result = await runner.acquire_images_for_prompts(
        job_id="manual",
        project_root=tmp_path,
        prompts=[{"filename": "hero.png", "prompt": "clean product hero"}],
        event=None,
    )

    assert result["mode"] == "manual"
    assert result["items"][0]["status"] == "Needs-Manual"
    assert result["items"][0]["filename"] == "hero.png"


@pytest.mark.asyncio
async def test_gemini_adapter_calls_registered_tool_with_for_forum() -> None:
    calls: list[dict[str, object]] = []

    class Tool:
        async def call(self, _context, **kwargs):
            calls.append(kwargs)
            return "[图像生成完成]\n图片1 (本地路径): D:/tmp/image.png"

    class ToolManager:
        def get_func(self, name: str):
            return Tool() if name == "gemini_image_generation" else None

    context = SimpleNamespace(get_llm_tool_manager=lambda: ToolManager())
    event = SimpleNamespace()
    adapter = GeminiToolImageAdapter(context)

    result = await adapter.generate(
        prompt="minimal geometric cover",
        event=event,
        output_dir=Path("D:/tmp"),
        filename="cover.png",
        aspect_ratio="16:9",
        resolution="1K",
    )

    assert result.available is True
    assert result.path == "D:/tmp/image.png"
    assert calls == [
        {
            "prompt": "minimal geometric cover",
            "for_forum": True,
            "aspect_ratio": "16:9",
            "resolution": "1K",
        }
    ]


def test_web_api_registers_dashboard_job_routes() -> None:
    registered: list[tuple[str, list[str], str]] = []

    class Context:
        def register_web_api(self, route, handler, methods, desc):
            registered.append((route, methods, desc))

    api = PptMasterWebApi(
        Context(),  # type: ignore[arg-type]
        PptMasterRunner(context=None, data_root=Path("D:/tmp/ppt-master-tests")),  # type: ignore[arg-type]
    )
    api.register()

    routes = {route: methods for route, methods, _desc in registered}
    assert routes["/astrbot_plugin_ppt_master/status"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/start"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/events"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/confirm"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/resume"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/spec"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/apply-annotations"] == [
        "POST"
    ]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/audio"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/animations"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/download"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/download"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/templates"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/slides"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/slides/<slide_name>"] == [
        "GET"
    ]
    assert routes[
        "/astrbot_plugin_ppt_master/jobs/<job_id>/slides/<slide_name>/annotations"
    ] == ["GET", "POST"]
    assert routes[
        "/astrbot_plugin_ppt_master/jobs/<job_id>/slides/<slide_name>/annotations/<element_id>"
    ] == ["DELETE"]
    assert routes[
        "/astrbot_plugin_ppt_master/jobs/<job_id>/slides/<slide_name>/cleanup"
    ] == ["POST"]
    assert routes[
        "/astrbot_plugin_ppt_master/jobs/<job_id>/slides/<slide_name>/selection"
    ] == ["POST"]
    assert routes[
        "/astrbot_plugin_ppt_master/jobs/<job_id>/slides/<slide_name>/elements/<element_id>"
    ] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/annotations"] == [
        "GET",
        "POST",
    ]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/preview/exit"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/jobs/<job_id>/preview/events"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/resources/status"] == ["GET"]
    assert routes["/astrbot_plugin_ppt_master/resources/verify"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/resources/refresh"] == ["POST"]
    assert routes["/astrbot_plugin_ppt_master/resources/download/<pack_name>"] == [
        "POST"
    ]


def test_job_snapshot_is_json_serializable(tmp_path: Path) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(
        title="Serializable",
        prompt="deck",
        source_paths=[],
        start_task=False,
    )
    runner.jobs.mark_finished(job.job_id, {"pptx": str(job.project_root / "x.pptx")})

    payload = runner.jobs.get(job.job_id).to_dict()  # type: ignore[union-attr]

    assert json.loads(json.dumps(payload, ensure_ascii=False))["status"] == "finished"


def test_job_store_records_waiting_confirmation(tmp_path: Path) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(
        title="Confirmable",
        prompt="deck",
        source_paths=[],
        start_task=False,
    )

    runner.jobs.mark_waiting_confirmation(
        job.job_id,
        {
            "message": "Confirm the strategy.",
            "eight_confirmations": [{"key": "canvas", "recommendation": "16:9"}],
        },
    )
    payload = runner.jobs.get(job.job_id).to_dict()  # type: ignore[union-attr]

    assert payload["status"] == "awaiting_confirmation"
    assert payload["progress"]["phase"] == "confirmation"
    assert payload["confirmation"]["eight_confirmations"][0]["key"] == "canvas"


@pytest.mark.asyncio
async def test_runner_fails_without_provider_in_production_path(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    job = runner.create_job(
        title="No Provider",
        prompt="Explain reliable PPT generation",
        source_paths=[],
        start_task=False,
        page_count=3,
    )

    await runner._run_job(job.job_id, event=None)
    updated = runner.jobs.get(job.job_id)

    assert updated is not None
    assert updated.status is JobStatus.FAILED
    assert updated.error is not None
    assert "LLM provider" in updated.error
    assert not (updated.project_root / "design_spec.md").exists()
    assert not list((updated.project_root / "svg_output").glob("*.svg"))
    assert not list((updated.project_root / "exports").glob("*.pptx"))


@pytest.mark.asyncio
async def test_prepare_confirmation_fails_before_reporting_create_success(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    job = runner.create_job(
        title="No Provider",
        prompt="Explain reliable PPT generation",
        source_paths=[],
        start_task=False,
        page_count=3,
    )

    prepared = await runner.prepare_confirmation(job.job_id, event=None)

    assert prepared.status is JobStatus.FAILED
    assert prepared.error is not None
    assert "LLM provider" in prepared.error
    assert "已创建" not in runner.format_confirmation_message(prepared)


@pytest.mark.asyncio
async def test_prepare_confirmation_formats_rich_confirmation_card(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext([eight_confirmations_json()])
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"provider_id": "fake-provider"},
    )
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    job = runner.create_job(
        title="High Fidelity",
        prompt="Explain reliable PPT generation",
        source_paths=[],
        start_task=False,
        page_count=3,
    )

    prepared = await runner.prepare_confirmation(job.job_id, event=None)
    message = runner.format_confirmation_message(prepared)

    assert prepared.status is JobStatus.AWAITING_CONFIRMATION
    assert "资料已读取完成，等待八项确认" in message
    assert f"/ppt confirm {job.job_id}" in message
    assert "Matches the requested deck format." in message
    assert "Controls SVG canvas and PPTX export dimensions." in message
    assert "可选：" in message
    assert "ppt169 / ppt43 / vertical" in message
    assert "资料摘要：" in message
    assert "Explain reliable PPT generation" in message


@pytest.mark.asyncio
async def test_runner_waits_for_eight_confirmations_before_export(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext([eight_confirmations_json()])
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"provider_id": "fake-provider"},
    )
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    job = runner.create_job(
        title="High Fidelity",
        prompt="Explain reliable PPT generation",
        source_paths=[],
        start_task=False,
        page_count=3,
    )

    await runner._run_job(job.job_id, event=None)
    updated = runner.jobs.get(job.job_id)

    assert updated is not None
    assert updated.status is JobStatus.AWAITING_CONFIRMATION
    assert updated.confirmation is not None
    assert len(updated.confirmation["eight_confirmations"]) == 8
    prompt = str(context.calls[0]["prompt"])
    assert "strategist.md" in prompt
    assert "design_spec_reference.md" in prompt
    assert "spec_lock_reference.md" in prompt
    assert (updated.project_root / "sources" / "total.md").is_file()
    assert not (updated.project_root / "design_spec.md").exists()
    assert not list((updated.project_root / "exports").glob("*.pptx"))


@pytest.mark.asyncio
async def test_runner_confirm_generates_spec_lock_and_svg_before_export(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext(
        [
            eight_confirmations_json(),
            final_spec_json(),
            svg_response("Serial workflow"),
            svg_response("Native export"),
        ]
    )
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={
            "provider_id": "fake-provider",
            "executor_provider_id": "fake-provider",
        },
    )
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]

    async def no_export(_job, _command, label):
        _job.project_root.joinpath("exports", f"{label}.pptx").write_bytes(b"pptx")

    runner._run_required_command = no_export  # type: ignore[method-assign]
    job = runner.create_job(
        title="Confirmed",
        prompt="Explain AstrBot plugin resource packaging",
        source_paths=[],
        start_task=False,
        page_count=2,
    )
    await runner._run_job(job.job_id, event=None)

    confirmed = await runner.confirm_job(job.job_id, event=None, start_task=False)

    assert confirmed.status is JobStatus.FINISHED
    spec_lock = json.loads((confirmed.project_root / "spec_lock.json").read_text())
    assert spec_lock["title"] == "Confirmed"
    assert spec_lock["page_plan"][0]["title"] == "Serial workflow"
    assert "## VIII. Images" in (confirmed.project_root / "design_spec.md").read_text(
        encoding="utf-8"
    )
    assert len(list((confirmed.project_root / "svg_output").glob("*.svg"))) == 2
    assert any("Read spec_lock.md before slide 1" in log for log in confirmed.logs)
    assert any("executor-base.md" in str(call["prompt"]) for call in context.calls)
    assert any("shared-standards.md" in str(call["prompt"]) for call in context.calls)


def test_pptx_file_chain_uses_astrbot_file_component(tmp_path: Path) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    pptx = tmp_path / "exported.pptx"
    pptx.write_bytes(b"pptx")
    job = runner.create_job(
        title="Finished",
        prompt="deck",
        source_paths=[],
        start_task=False,
    )
    runner.jobs.mark_finished(job.job_id, {"pptx": str(pptx)})
    finished = runner.jobs.get(job.job_id)

    chain = PptMasterPlugin._pptx_file_chain(finished)  # type: ignore[arg-type]

    assert len(chain) == 1
    assert chain[0].name == "exported.pptx"
    assert chain[0].file == str(pptx)


def test_chat_create_parser_extracts_explicit_template_option() -> None:
    raw, options = PptMasterPlugin._parse_create_options(
        'Deck Title --template "D:/templates/brand deck" -- Build from source'
    )

    assert options == {"template_path": "D:/templates/brand deck"}
    assert raw == "Deck Title -- Build from source"


def test_runner_imports_sources_through_upstream_project_manager(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    source = tmp_path / "input.md"
    source.write_text("# Imported\n\nSource body.", encoding="utf-8")
    job = runner.create_job(
        title="Sources",
        prompt="Use the attached source.",
        source_paths=[source],
        start_task=False,
    )
    commands: list[tuple[str, list[str]]] = []

    def fake_sync(_job, command, label):
        commands.append((label, command))
        if label == "project_manager_import_sources":
            (_job.project_root / "sources" / "input.md").write_text(
                "# Imported\n\nSource body.",
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    runner._run_sync_command = fake_sync  # type: ignore[method-assign]

    source_text = runner._prepare_sources(job)

    assert "Source body" in source_text
    assert any(
        label == "project_manager_import_sources"
        and "project_manager.py" in " ".join(command)
        and "import-sources" in command
        for label, command in commands
    )
    assert any(label == "project_manager_validate" for label, _command in commands)
    assert (job.project_root / "sources" / "total.md").is_file()


def test_resource_manager_rejects_zip_path_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../evil.txt", "no")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manager = ResourceManager(
        config={},
        cache_root=tmp_path / "cache",
        manifest={
            "version": "2026.05",
            "upstream_commit": "local",
            "packs": [
                {
                    "name": "bad",
                    "url": archive.as_uri(),
                    "sha256": digest,
                    "size": archive.stat().st_size,
                    "target_dir": "references/ai-image-comparison",
                    "required": False,
                    "provides": ["ai-image-comparison"],
                }
            ],
        },
    )

    with pytest.raises(ValueError, match="Unsafe archive member"):
        manager.install_pack("bad")


def test_resource_manager_installs_manifest_pack(tmp_path: Path) -> None:
    archive = tmp_path / "docs.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("README.md", "remote docs")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manager = ResourceManager(
        config={"resource_cache_max_mb": 10},
        cache_root=tmp_path / "cache",
        manifest={
            "version": "2026.05",
            "upstream_commit": "local",
            "packs": [
                {
                    "name": "docs",
                    "url": archive.as_uri(),
                    "sha256": digest,
                    "size": archive.stat().st_size,
                    "target_dir": "docs",
                    "required": False,
                    "provides": ["docs"],
                }
            ],
        },
    )

    result = manager.install_pack("docs")

    assert result["status"] == "installed"
    assert (tmp_path / "cache" / "resources" / "docs" / "README.md").read_text() == (
        "remote docs"
    )


def test_resource_manager_reports_capability_degradation(tmp_path: Path) -> None:
    manager = ResourceManager(
        config={},
        cache_root=tmp_path / "cache",
        manifest={
            "version": "2026.05",
            "upstream_commit": "local",
            "packs": [
                {
                    "name": "icons",
                    "url": "https://example.invalid/icons.zip",
                    "sha256": "0" * 64,
                    "size": 10,
                    "target_dir": "templates/icons",
                    "required": False,
                    "provides": ["templates-icons"],
                    "capabilities": ["icon-library", "executor-icon-reference"],
                    "degradation_message": "Icon library browsing is unavailable.",
                }
            ],
        },
    )

    status = manager.status()

    assert status["packs"][0]["status"] == "missing"
    assert status["capabilities"] == [
        {
            "name": "icon-library",
            "pack": "icons",
            "status": "degraded",
            "message": "Icon library browsing is unavailable.",
        },
        {
            "name": "executor-icon-reference",
            "pack": "icons",
            "status": "degraded",
            "message": "Icon library browsing is unavailable.",
        },
    ]


def test_resource_manager_lists_and_resolves_installed_template_assets(
    tmp_path: Path,
) -> None:
    manager = ResourceManager(
        config={},
        cache_root=tmp_path / "cache",
        manifest={
            "version": "2026.05",
            "upstream_commit": "local",
            "packs": [
                {
                    "name": "templates-layouts",
                    "url": "https://example.invalid/layouts.zip",
                    "sha256": "0" * 64,
                    "size": 10,
                    "target_dir": "templates/layouts",
                    "required": False,
                    "provides": ["templates-layouts"],
                    "capabilities": ["layout-template-library"],
                }
            ],
        },
    )
    manager.initialize()
    template_dir = write_template_dir(manager.resources_root / "templates" / "layouts")

    files = manager.list_files("layouts", {".svg", ".md"})
    resolved = manager.resolve_file(
        "templates/layouts/remote_theme/01_cover.svg",
    )

    assert resolved == template_dir / "01_cover.svg"
    assert any(
        item["source"] == "resource:templates-layouts"
        and item["relative_path"] == "templates/layouts/remote_theme/01_cover.svg"
        and item["absolute_path"] == str(template_dir / "01_cover.svg")
        for item in files
    )
    with pytest.raises(ValueError, match="Unsafe resource path"):
        manager.resolve_file("../outside.svg")


def test_runner_template_list_merges_bundled_and_resource_assets(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    runner.resource_manager.manifest = {
        "version": "2026.05",
        "upstream_commit": "local",
        "packs": [
            {
                "name": "templates-layouts",
                "url": "https://example.invalid/layouts.zip",
                "sha256": "0" * 64,
                "size": 10,
                "target_dir": "templates/layouts",
                "required": False,
                "provides": ["templates-layouts"],
                "capabilities": ["layout-template-library"],
            }
        ],
    }
    runner.resource_manager.initialize()
    template_dir = write_template_dir(
        runner.resource_manager.resources_root / "templates" / "layouts"
    )

    templates = runner.list_templates()

    assert any(
        item["source"] == "bundled"
        and item["relative_path"].startswith("templates/layouts/")
        for item in templates["layouts"]
    )
    assert any(
        item["source"] == "resource:templates-layouts"
        and item["absolute_path"] == str(template_dir / "01_cover.svg")
        and item["display_path"].endswith("templates/layouts/remote_theme/01_cover.svg")
        for item in templates["layouts"]
    )
    assert templates["explicit_template_path_required"] is True


def test_template_step3_copies_explicit_template_path_before_strategy(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path / "data")  # type: ignore[arg-type]
    runner.resource_manager.initialize()
    template_dir = write_template_dir(
        runner.resource_manager.resources_root / "templates" / "layouts"
    )
    job = runner.create_job(
        title="Template Copy",
        prompt="Use the explicit template path.",
        template_path=str(template_dir),
        start_task=False,
    )

    runner._prepare_template_option(job)

    manifest = json.loads(
        (job.project_root / "template_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["source_path"] == str(template_dir.resolve())
    assert (job.project_root / "templates" / "design_spec.md").is_file()
    assert (job.project_root / "templates" / "01_cover.svg").is_file()
    assert (job.project_root / "templates" / "assets" / "texture.svg").is_file()
    assert (job.project_root / "images" / "logo.png").read_bytes() == b"png"
    assert job.args["resolved_template_path"] == str(template_dir.resolve())
    assert job.args["template_step3"]["mode"] == "copied"


@pytest.mark.asyncio
async def test_invalid_explicit_template_path_blocks_confirmation(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext([eight_confirmations_json()])
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"provider_id": "fake-provider"},
    )
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    job = runner.create_job(
        title="Bad Template",
        prompt="Use a broken template path.",
        template_path=str(tmp_path / "missing_template"),
        start_task=False,
    )

    prepared = await runner.prepare_confirmation(job.job_id, event=None)

    assert prepared.status is JobStatus.FAILED
    assert prepared.error is not None
    assert "Explicit template path is invalid" in prepared.error
    assert context.calls == []
    assert not (prepared.project_root / "template_manifest.json").exists()


@pytest.mark.asyncio
async def test_bare_template_name_does_not_trigger_step3(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext([eight_confirmations_json()])
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"provider_id": "fake-provider"},
    )
    runner.runtime.require_ready = lambda: None  # type: ignore[method-assign]
    runner.resource_manager.initialize()
    write_template_dir(
        runner.resource_manager.resources_root / "templates" / "layouts",
        "unit_bare",
    )
    job = runner.create_job(
        title="Bare Name",
        prompt="请使用 unit_bare 模板做一个报告",
        start_task=False,
    )

    prepared = await runner.prepare_confirmation(job.job_id, event=None)

    assert prepared.status is JobStatus.AWAITING_CONFIRMATION
    assert not (prepared.project_root / "template_manifest.json").exists()
    assert prepared.args["template_step3"]["mode"] == "free_design"


def test_executor_resource_context_resolves_templates_and_charts(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    runner.resource_manager.initialize()
    job = runner.create_job(title="Context", prompt="deck", start_task=False)
    (job.project_root / "templates").mkdir(exist_ok=True)
    (job.project_root / "templates" / "03_content.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text>Layout marker</text></svg>',
        encoding="utf-8",
    )
    chart_dir = runner.resource_manager.resources_root / "templates" / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    (chart_dir / "flow.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text>Chart marker</text></svg>',
        encoding="utf-8",
    )

    context = runner._executor_resource_context(
        job,
        {
            "page_plan": [{"index": 1, "title": "Slide"}],
            "page_layouts": {"P01": "03_content"},
            "page_charts": {"P01": "flow"},
        },
        1,
    )

    assert context["layout_svg"]["basename"] == "03_content"
    assert "Layout marker" in context["layout_svg"]["content"]
    assert context["chart_svg"]["basename"] == "flow"
    assert "Chart marker" in context["chart_svg"]["content"]
    with pytest.raises(RuntimeError, match="Missing chart template"):
        runner._executor_resource_context(
            job,
            {"page_plan": [{"index": 1}], "page_charts": {"P01": "missing"}},
            1,
        )


def test_icon_overlay_uses_resource_search_order_and_blocks_missing_icons(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    runner.resource_manager.initialize()
    job = runner.create_job(title="Icons", prompt="deck", start_task=False)
    (job.project_root / "svg_output" / "01.svg").write_text(
        '<svg viewBox="0 0 1600 900"><use data-icon="custom/home"/></svg>',
        encoding="utf-8",
    )
    icon_dir = runner.resource_manager.resources_root / "templates" / "icons" / "custom"
    icon_dir.mkdir(parents=True, exist_ok=True)
    (icon_dir / "home.svg").write_text(
        '<svg viewBox="0 0 24 24"><path d="M0 0h24v24H0z"/></svg>',
        encoding="utf-8",
    )

    overlay = runner._prepare_icon_overlay(job)

    assert overlay == job.project_root / ".resource_overlay" / "icons"
    assert (overlay / "custom" / "home.svg").is_file()

    (job.project_root / "svg_output" / "02.svg").write_text(
        '<svg viewBox="0 0 1600 900"><use data-icon="custom/missing"/></svg>',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Missing icon resource"):
        runner._prepare_icon_overlay(job)


def test_svg_editor_service_injects_ids_and_persists_annotations(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    svg_dir = project / "svg_output"
    svg_dir.mkdir(parents=True)
    slide = svg_dir / "01_intro.svg"
    slide.write_text(
        '<svg viewBox="0 0 1600 900"><rect width="100" height="100"/>'
        '<text id="title">Old title</text></svg>',
        encoding="utf-8",
    )
    editor = SvgEditorService(project)

    listed = editor.list_slides()
    svg_text = editor.read_slide("01_intro.svg", editable=True)["svg"]
    saved = editor.save_annotation(
        "01_intro.svg",
        "title",
        "replace text: New title",
    )
    annotations = editor.list_annotations("01_intro.svg")

    assert listed[0]["name"] == "01_intro.svg"
    assert 'id="_edit_1"' in svg_text
    assert saved["element_id"] == "title"
    assert annotations == [
        {
            "slide": "01_intro.svg",
            "element_id": "title",
            "annotation": "replace text: New title",
            "preview": "Old title",
        }
    ]
    assert 'data-edit-target="title"' in slide.read_text(encoding="utf-8")
    editor.remove_annotation("01_intro.svg", "title")
    editor.cleanup_slide("01_intro.svg")
    cleaned = slide.read_text(encoding="utf-8")
    assert "data-edit-annotation" not in cleaned
    assert "_edit_1" not in cleaned
    assert 'id="title"' in cleaned


def test_svg_editor_service_supports_multi_select_attributes_and_exit_cleanup(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    svg_dir = project / "svg_output"
    svg_dir.mkdir(parents=True)
    slide = svg_dir / "01_intro.svg"
    slide.write_text(
        '<svg viewBox="0 0 1600 900"><g id="hero" transform="translate(10 20)">'
        '<text id="title" fill="#111111">Old title</text>'
        '<rect width="100" height="100"/></g></svg>',
        encoding="utf-8",
    )
    editor = SvgEditorService(project)

    editor.read_slide("01_intro.svg", editable=True)
    selected = editor.selected_elements("01_intro.svg", ["hero", "title"])
    attrs = editor.element_attributes("01_intro.svg", "title")
    editor.save_annotation("01_intro.svg", "title", "replace text: New title")
    all_annotations = editor.all_annotations()
    cleanup = editor.cleanup_all()

    assert [item["element_id"] for item in selected["elements"]] == ["hero", "title"]
    assert attrs["element_id"] == "title"
    assert attrs["tag"] == "text"
    assert attrs["attributes"]["fill"] == "#111111"
    assert attrs["text"] == "Old title"
    assert all_annotations[0]["slide"] == "01_intro.svg"
    assert cleanup["slides"] == 1
    cleaned = slide.read_text(encoding="utf-8")
    assert "_edit_" not in cleaned
    assert 'id="title"' in cleaned


@pytest.mark.asyncio
async def test_apply_annotations_updates_svg_and_reexports(tmp_path: Path) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(title="Annotations", prompt="deck", start_task=False)
    (job.project_root / "svg_output" / "01.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text id="title" '
        'data-edit-target="title" data-edit-annotation="replace text: New title">'
        "Old title</text></svg>",
        encoding="utf-8",
    )
    exports: list[str] = []

    async def fake_export(_job):
        exports.append(_job.job_id)
        _job.project_root.joinpath("exports", "updated.pptx").write_bytes(b"pptx")
        runner.jobs.mark_finished(
            _job.job_id, {"pptx": str(_job.project_root / "exports" / "updated.pptx")}
        )

    runner._export_existing_project = fake_export  # type: ignore[method-assign]

    updated = await runner.apply_annotations(job.job_id)

    svg = (updated.project_root / "svg_output" / "01.svg").read_text(encoding="utf-8")
    assert "New title" in svg
    assert "Old title" not in svg
    assert "data-edit-annotation" not in svg
    assert exports == [job.job_id]


@pytest.mark.asyncio
async def test_apply_annotations_uses_llm_patch_for_complex_edits_and_quality_gate(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext(
        [
            json.dumps(
                {
                    "element": '<text id="title">New LLM title</text>',
                }
            )
        ]
    )
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"provider_id": "fake-provider"},
    )
    job = runner.create_job(title="Annotations", prompt="deck", start_task=False)
    (job.project_root / "svg_output" / "01.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text id="title" '
        'data-edit-target="title" data-edit-annotation="make this sharper">'
        "Old title</text></svg>",
        encoding="utf-8",
    )
    command_labels: list[str] = []

    async def fake_required_command(_job, _command, label):
        command_labels.append(label)
        return subprocess.CompletedProcess(_command, 0, "", "")

    async def fake_export(_job):
        _job.project_root.joinpath("exports", "updated.pptx").write_bytes(b"pptx")
        runner.jobs.mark_finished(
            _job.job_id,
            {"pptx": str(_job.project_root / "exports" / "updated.pptx")},
        )

    runner._run_required_command = fake_required_command  # type: ignore[method-assign]
    runner._export_existing_project = fake_export  # type: ignore[method-assign]

    updated = await runner.apply_annotations(job.job_id)

    svg = (updated.project_root / "svg_output" / "01.svg").read_text(encoding="utf-8")
    assert "New LLM title" in svg
    assert "data-edit-annotation" not in svg
    assert context.calls[0]["chat_provider_id"] == "fake-provider"
    assert command_labels == ["annotation_svg_quality_checker"]


@pytest.mark.asyncio
async def test_apply_annotations_restores_svg_when_patch_quality_fails(
    tmp_path: Path,
) -> None:
    context = FakeLlmContext(
        [
            json.dumps(
                {
                    "element": '<text id="title">Broken title</text>',
                }
            )
        ]
    )
    runner = PptMasterRunner(
        context=context,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"provider_id": "fake-provider"},
    )
    job = runner.create_job(title="Annotations", prompt="deck", start_task=False)
    slide = job.project_root / "svg_output" / "01.svg"
    original = (
        '<svg viewBox="0 0 1600 900"><text id="title" '
        'data-edit-target="title" data-edit-annotation="make this sharper">'
        "Old title</text></svg>"
    )
    slide.write_text(original, encoding="utf-8")

    async def fail_required_command(_job, _command, _label):
        raise RuntimeError("quality failed")

    async def fail_export(_job):
        raise AssertionError("Failed annotation quality must not re-export")

    runner._run_required_command = fail_required_command  # type: ignore[method-assign]
    runner._export_existing_project = fail_export  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="quality failed"):
        await runner.apply_annotations(job.job_id)

    assert slide.read_text(encoding="utf-8") == original
    diagnostic = json.loads(
        (job.project_root / "logs" / "annotation_apply_failed.json").read_text(
            encoding="utf-8"
        )
    )
    assert diagnostic["status"] == "annotation_apply_failed"


@pytest.mark.asyncio
async def test_apply_annotations_without_pending_edits_does_not_reexport(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(title="No Annotations", prompt="deck", start_task=False)
    (job.project_root / "svg_output" / "01.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text id="title">Old title</text></svg>',
        encoding="utf-8",
    )

    async def fail_export(_job):
        raise AssertionError("No pending annotations should not re-export")

    runner._export_existing_project = fail_export  # type: ignore[method-assign]

    updated = await runner.apply_annotations(job.job_id)

    assert updated.status is JobStatus.QUEUED
    assert any("No pending annotations" in log for log in updated.logs)


@pytest.mark.asyncio
async def test_verify_charts_skips_when_design_spec_has_no_section_vii(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "# Spec\nNo charts.", encoding="utf-8"
    )
    (job.project_root / "svg_output" / "01.svg").write_text(
        '<svg viewBox="0 0 1600 900"></svg>',
        encoding="utf-8",
    )

    async def fail_command(*_args, **_kwargs):
        raise AssertionError("No §VII should skip calculator calls")

    runner._run_command = fail_command  # type: ignore[method-assign]

    await runner._run_chart_verification(job, {"page_charts": {"P01": "bar_chart"}})

    receipt = (job.project_root / "logs" / "verify_charts.md").read_text(
        encoding="utf-8"
    )
    assert "design_spec.md has no" in receipt
    assert "verify-charts skipped" in receipt


@pytest.mark.asyncio
async def test_verify_charts_receipt_records_direct_calc_pages(tmp_path: Path) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "## VII. Visualization Reference List\n\n"
        "| Page | Chart | Path | Use |\n"
        "|---|---|---|---|\n"
        "| P01 | bar_chart | templates/charts/bar_chart.svg | Revenue |\n",
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "01_revenue.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text>Revenue</text></svg>',
        encoding="utf-8",
    )
    commands: list[list[str]] = []

    async def fake_command(_job, command, _label):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "max_delta_px=0", "")

    runner._run_command = fake_command  # type: ignore[method-assign]

    await runner._run_chart_verification(job, {"page_charts": {"P01": "bar_chart"}})

    receipt = (job.project_root / "logs" / "verify_charts.md").read_text(
        encoding="utf-8"
    )
    assert "P01" in receipt
    assert "bar_chart" in receipt
    assert "direct-calc" in receipt
    assert "max_delta_px=0" in receipt
    assert any(command[-1] != "analyze" for command in commands)
    assert any(command[2:4] == ["calc", "bar"] for command in commands)


@pytest.mark.asyncio
async def test_verify_charts_compares_bar_rect_coordinates(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(
        context=None,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"chart_verify_max_delta_px": 5},
    )
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "## VII. Visualization Reference List\n\n"
        "| Page | Chart | Path | Use |\n"
        "|---|---|---|---|\n"
        "| P01 | bar_chart | templates/charts/bar_chart.svg | Revenue |\n",
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "01_revenue.svg").write_text(
        '<svg viewBox="0 0 1600 900">'
        '<rect data-chart-role="bar" x="100" y="200" width="80" height="300"/>'
        "<text>Q1:100</text></svg>",
        encoding="utf-8",
    )

    async def fake_command(_job, command, _label):
        return subprocess.CompletedProcess(
            command,
            0,
            "Index Label Value X Y Width Height\n"
            "---- ------ ----- --- --- ----- ------\n"
            "1 Q1 100 100 200 80 300\n",
            "",
        )

    runner._run_command = fake_command  # type: ignore[method-assign]

    await runner._run_chart_verification(job, {"page_charts": {"P01": "bar_chart"}})

    receipt = (job.project_root / "logs" / "verify_charts.md").read_text(
        encoding="utf-8"
    )
    assert "svg_compare=matched" in receipt
    assert "max_delta_px=0" in receipt


@pytest.mark.asyncio
async def test_verify_charts_fails_when_bar_coordinate_drift_exceeds_threshold(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(
        context=None,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"chart_verify_max_delta_px": 5},
    )
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "## VII. Visualization Reference List\n| P01 | bar_chart |\n",
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "01_revenue.svg").write_text(
        '<svg viewBox="0 0 1600 900">'
        '<rect data-chart-role="bar" x="100" y="260" width="80" height="300"/>'
        "<text>Q1:100</text></svg>",
        encoding="utf-8",
    )

    async def fake_command(_job, command, _label):
        return subprocess.CompletedProcess(
            command,
            0,
            "Index Label Value X Y Width Height\n"
            "---- ------ ----- --- --- ----- ------\n"
            "1 Q1 100 100 200 80 300\n",
            "",
        )

    runner._run_command = fake_command  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="chart verification drift"):
        await runner._run_chart_verification(job, {"page_charts": {"P01": "bar_chart"}})

    receipt = (job.project_root / "logs" / "verify_charts.md").read_text(
        encoding="utf-8"
    )
    assert "expected=(100,200,80,300)" in receipt
    assert "actual=(100,260,80,300)" in receipt


@pytest.mark.asyncio
async def test_verify_charts_compares_line_point_coordinates(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(
        context=None,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"chart_verify_max_delta_px": 5},
    )
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "## VII. Visualization Reference List\n| P01 | line_chart |\n",
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "01_growth.svg").write_text(
        '<svg viewBox="0 0 1600 900">'
        '<circle data-chart-role="point" cx="100" cy="200" r="4"/>'
        '<circle data-chart-role="point" cx="300" cy="260" r="4"/>'
        "<text>10</text><text>20</text></svg>",
        encoding="utf-8",
    )

    async def fake_command(_job, command, _label):
        return subprocess.CompletedProcess(
            command,
            0,
            "Index X_Value Y_Value SVG_X SVG_Y\n"
            "---- ------- ------- ----- -----\n"
            "1 0 10 100 200\n"
            "2 1 20 300 260\n",
            "",
        )

    runner._run_command = fake_command  # type: ignore[method-assign]

    await runner._run_chart_verification(job, {"page_charts": {"P01": "line_chart"}})

    receipt = (job.project_root / "logs" / "verify_charts.md").read_text(
        encoding="utf-8"
    )
    assert "svg_compare=matched" in receipt
    assert "max_delta_px=0" in receipt


@pytest.mark.asyncio
async def test_verify_charts_records_formula_and_manual_modes(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(context=None, data_root=tmp_path)  # type: ignore[arg-type]
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "## VII. Visualization Reference List\n\n"
        "| Page | Chart | Path | Use |\n"
        "|---|---|---|---|\n"
        "| P01 | progress_bar_chart | templates/charts/progress_bar_chart.svg | Progress |\n"
        "| P02 | heatmap_chart | templates/charts/heatmap_chart.svg | Heat |\n",
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "01_progress.svg").write_text(
        '<svg viewBox="0 0 1600 900"><rect id="track" width="800"/>'
        '<rect id="fill" width="544"/><text>68%</text></svg>',
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "02_heat.svg").write_text(
        '<svg viewBox="0 0 1600 900"><text>Heat</text></svg>',
        encoding="utf-8",
    )

    async def fail_command(*_args, **_kwargs):
        raise AssertionError("Formula and manual modes should not run calc commands")

    runner._run_command = fail_command  # type: ignore[method-assign]

    await runner._run_chart_verification(
        job,
        {
            "page_charts": {
                "P01": "progress_bar_chart",
                "P02": "heatmap_chart",
            }
        },
    )

    receipt = (job.project_root / "logs" / "verify_charts.md").read_text(
        encoding="utf-8"
    )
    assert "formula-verify" in receipt
    assert "manual-verify" in receipt
    assert "progress" in receipt
    assert "manual inspection" in receipt


@pytest.mark.asyncio
async def test_verify_charts_fails_when_delta_exceeds_threshold(
    tmp_path: Path,
) -> None:
    runner = PptMasterRunner(
        context=None,  # type: ignore[arg-type]
        data_root=tmp_path,
        config={"chart_verify_max_delta_px": 50},
    )
    job = runner.create_job(title="Charts", prompt="deck", start_task=False)
    (job.project_root / "design_spec.md").write_text(
        "## VII. Visualization Reference List\n| P01 | bar_chart |\n",
        encoding="utf-8",
    )
    (job.project_root / "svg_output" / "01_revenue.svg").write_text(
        '<svg viewBox="0 0 1600 900"></svg>',
        encoding="utf-8",
    )

    async def fake_command(_job, command, _label):
        return subprocess.CompletedProcess(command, 0, "max_delta_px=64", "")

    runner._run_command = fake_command  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="chart verification drift"):
        await runner._run_chart_verification(job, {"page_charts": {"P01": "bar_chart"}})
