from __future__ import annotations

import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .constants import ALLOWED_SOURCE_SUFFIXES
from .job_store import JobSnapshot
from .runtime import PptMasterRuntime

SyncCommandRunner = Callable[[JobSnapshot, list[str], str], Any]


class SourcePipeline:
    def __init__(
        self,
        runtime: PptMasterRuntime,
        run_sync_command: SyncCommandRunner,
    ) -> None:
        self.runtime = runtime
        self.run_sync_command = run_sync_command

    def prepare(self, job: JobSnapshot) -> str:
        self._ensure_project_readme(job)
        staged_sources = self._stage_sources(job)
        if staged_sources:
            self.run_sync_command(
                job,
                [
                    sys.executable,
                    str(self.runtime.scripts_root / "project_manager.py"),
                    "import-sources",
                    str(job.project_root),
                    *[str(path) for path in staged_sources],
                    "--move",
                ],
                "project_manager_import_sources",
            )
        self.run_sync_command(
            job,
            [
                sys.executable,
                str(self.runtime.scripts_root / "project_manager.py"),
                "validate",
                str(job.project_root),
            ],
            "project_manager_validate",
        )
        self.run_sync_command(
            job,
            [
                sys.executable,
                str(self.runtime.scripts_root / "project_manager.py"),
                "info",
                str(job.project_root),
            ],
            "project_manager_info",
        )
        source_text = self._aggregate_markdown(job)
        if not source_text:
            raise ValueError(
                "No normalized source material was produced. Provide a prompt, "
                "supported file, or URL before generating PPT Master output."
            )
        return source_text

    def _stage_sources(self, job: JobSnapshot) -> list[Path]:
        staging_root = job.project_root / ".astrbot_source_staging"
        self._remove_staging(staging_root)
        staging_root.mkdir(parents=True, exist_ok=True)
        staged: list[Path] = []

        prompt = str(job.args.get("prompt") or "").strip()
        if prompt:
            prompt_file = staging_root / "astrbot_prompt.md"
            prompt_file.write_text(prompt, encoding="utf-8")
            staged.append(prompt_file)

        for raw_path in job.args.get("source_paths") or []:
            path = Path(raw_path).expanduser().resolve()
            if not path.is_file():
                raise ValueError(f"Source file does not exist: {path}")
            if path.suffix.lower() not in ALLOWED_SOURCE_SUFFIXES:
                raise ValueError(f"Unsupported source file type: {path.suffix}")
            target = self._next_available_path(staging_root, path.name)
            shutil.copy2(path, target)
            staged.append(target)
        return staged

    def _aggregate_markdown(self, job: JobSnapshot) -> str:
        sources_dir = job.project_root / "sources"
        parts: list[str] = []
        for path in sorted(sources_dir.glob("**/*")):
            if not path.is_file():
                continue
            if path.name == "total.md":
                continue
            if path.suffix.lower() not in {".md", ".markdown", ".txt"}:
                continue
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                parts.extend([f"# Source: {path.relative_to(sources_dir)}", "", text])
        combined = "\n\n".join(parts).strip()
        (sources_dir / "total.md").write_text(combined, encoding="utf-8")
        return combined

    def _ensure_project_readme(self, job: JobSnapshot) -> None:
        readme = job.project_root / "README.md"
        if readme.is_file():
            return
        readme.write_text(
            (
                f"# {job.args.get('title')}\n\n"
                "- Canvas format: ppt169\n"
                "- Created by AstrBot PPT Master adapter\n\n"
                "## Directories\n\n"
                "- `svg_output/`: raw SVG output\n"
                "- `svg_final/`: finalized SVG output\n"
                "- `images/`: presentation assets\n"
                "- `notes/`: speaker notes\n"
                "- `sources/`: normalized markdown source material\n"
                "- `exports/`: native editable PPTX exports\n"
            ),
            encoding="utf-8",
        )

    def _next_available_path(self, root: Path, filename: str) -> Path:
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
        raise RuntimeError(f"Could not allocate source filename for {filename}")

    def _remove_staging(self, staging_root: Path) -> None:
        if not staging_root.exists():
            return
        resolved = staging_root.resolve()
        project_root = staging_root.parent.resolve()
        if resolved != project_root and project_root in resolved.parents:
            shutil.rmtree(resolved)
            return
        raise ValueError(f"Unsafe staging path: {staging_root}")
