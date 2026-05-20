from __future__ import annotations

from pathlib import Path

PLUGIN_NAME = "astrbot_plugin_ppt_master"
PLUGIN_DISPLAY_NAME = "PPT Master"
GEMINI_TOOL_NAME = "gemini_image_generation"

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = PLUGIN_ROOT / "skills" / "ppt-master"
SCRIPTS_ROOT = SKILL_ROOT / "scripts"
DASHBOARD_PAGE_ROOT = PLUGIN_ROOT / "pages" / "dashboard"

JOB_DIRS = (
    "sources",
    "images",
    "svg_output",
    "svg_final",
    "exports",
    "logs",
    "annotations",
    "notes",
    "backup",
)

ALLOWED_SOURCE_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".xlsm",
    ".html",
    ".htm",
    ".epub",
}
