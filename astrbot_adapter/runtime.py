from __future__ import annotations

from pathlib import Path

from .constants import PLUGIN_ROOT, SCRIPTS_ROOT, SKILL_ROOT


class PptMasterRuntime:
    def __init__(self, plugin_root: Path | None = None) -> None:
        self.plugin_root = Path(plugin_root or PLUGIN_ROOT)
        self.skill_root = self.plugin_root / "skills" / "ppt-master"
        self.scripts_root = self.skill_root / "scripts"

    def status(self) -> dict[str, object]:
        required = {
            "skill": self.skill_root,
            "scripts": self.scripts_root,
            "svg_to_pptx": self.scripts_root / "svg_to_pptx.py",
            "finalize_svg": self.scripts_root / "finalize_svg.py",
            "quality_checker": self.scripts_root / "svg_quality_checker.py",
            "design_spec_reference": self.skill_root
            / "templates"
            / "design_spec_reference.md",
            "strategist_reference": self.skill_root / "references" / "strategist.md",
            "live_preview_workflow": self.skill_root / "workflows" / "live-preview.md",
        }
        return {
            "ready": all(path.exists() for path in required.values()),
            "paths": {name: str(path) for name, path in required.items()},
            "exists": {name: path.exists() for name, path in required.items()},
            "excluded": {
                "examples": not (self.plugin_root / "examples").exists(),
                "ai_image_comparison": not (
                    self.skill_root / "references" / "ai-image-comparison"
                ).exists(),
                "top_level_index": not (self.plugin_root / "index.html").exists(),
                "top_level_viewer": not (self.plugin_root / "viewer.html").exists(),
            },
        }

    def require_ready(self) -> None:
        status = self.status()
        if status["ready"]:
            return
        missing = [
            name
            for name, exists in status["exists"].items()  # type: ignore[union-attr]
            if not exists
        ]
        raise RuntimeError(f"PPT Master runtime is incomplete: {', '.join(missing)}")

    @property
    def svg_to_pptx_script(self) -> Path:
        return self.scripts_root / "svg_to_pptx.py"

    @property
    def finalize_svg_script(self) -> Path:
        return self.scripts_root / "finalize_svg.py"

    @property
    def quality_checker_script(self) -> Path:
        return self.scripts_root / "svg_quality_checker.py"


__all__ = ["PptMasterRuntime", "PLUGIN_ROOT", "SCRIPTS_ROOT", "SKILL_ROOT"]
