from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .job_store import JobSnapshot
from .runtime import PptMasterRuntime


class PptMasterUpstream:
    def __init__(self, runtime: PptMasterRuntime) -> None:
        self.runtime = runtime

    def strategist_confirmation_prompt(
        self,
        job: JobSnapshot,
        source_text: str,
        resource_status: dict[str, Any],
    ) -> str:
        payload = {
            "task": "PPT Master Strategist Eight Confirmations",
            "title": job.args.get("title"),
            "page_count": job.args.get("page_count"),
            "template_path": job.args.get("template_path") or "",
            "resolved_template_path": job.args.get("resolved_template_path") or "",
            "template_step3": job.args.get("template_step3") or {},
            "locale": job.args.get("locale") or "",
            "source_material": source_text[:60000],
            "resource_status": resource_status,
            "required_output": {
                "strategy_summary": "string",
                "split_mode_note": "string",
                "eight_confirmations": [
                    {
                        "key": "canvas",
                        "label": "Canvas",
                        "recommendation": "string",
                        "reason": "string",
                        "impact": "string",
                        "choices": ["recommended option", "alternative option"],
                    }
                ],
            },
            "hard_rules": [
                "Return strict JSON only.",
                "Return exactly eight confirmation objects.",
                "Every confirmation object must include recommendation, reason, impact, and 2-4 choices.",
                "Do not generate page SVGs before user confirmation.",
                "Use explicit template_path only; never fuzzy-match a template name.",
            ],
        }
        return self._prompt_with_references(
            payload,
            [
                "references/strategist.md",
                "templates/design_spec_reference.md",
                "templates/spec_lock_reference.md",
                "references/shared-standards.md",
            ],
        )

    def strategist_final_prompt(
        self,
        job: JobSnapshot,
        source_text: str,
        confirmation: dict[str, Any],
        resource_status: dict[str, Any],
    ) -> str:
        payload = {
            "task": "PPT Master confirmed design_spec.md and spec_lock.md",
            "title": job.args.get("title"),
            "page_count": job.args.get("page_count"),
            "template_path": job.args.get("template_path") or "",
            "resolved_template_path": job.args.get("resolved_template_path") or "",
            "template_step3": job.args.get("template_step3") or {},
            "source_material": source_text[:60000],
            "resource_status": resource_status,
            "confirmed_eight_items": confirmation.get("eight_confirmations") or [],
            "user_modifications": confirmation.get("user_modifications") or "",
            "required_output": {
                "design_spec": "complete markdown text",
                "spec_lock": {
                    "title": "string",
                    "canvas": "ppt169",
                    "page_plan": [
                        {
                            "index": 1,
                            "title": "string",
                            "page_rhythm": "string",
                            "notes": "speaker notes markdown",
                        }
                    ],
                    "image_resources": [],
                    "page_layouts": {},
                    "page_charts": {},
                    "image_system": {},
                },
                "image_resources": [],
            },
            "hard_rules": [
                "Return strict JSON only.",
                "design_spec must follow design_spec_reference.md.",
                "spec_lock must be machine-readable and complete enough for Executor.",
                "Every page in page_plan is generated serially by Executor later.",
            ],
        }
        return self._prompt_with_references(
            payload,
            [
                "references/strategist.md",
                "templates/design_spec_reference.md",
                "templates/spec_lock_reference.md",
                "references/shared-standards.md",
                "references/image-base.md",
                "references/image-generator.md",
                "references/image-searcher.md",
            ],
        )

    def executor_prompt(
        self,
        job: JobSnapshot,
        slide: dict[str, Any],
        index: int,
        design_spec: str,
        spec_lock: str,
        source_text: str,
        resource_context: dict[str, Any] | None = None,
    ) -> str:
        payload = {
            "task": "PPT Master Executor single-slide SVG",
            "title": job.args.get("title"),
            "slide_index": index,
            "slide_plan": slide,
            "design_spec": design_spec[:50000],
            "spec_lock": spec_lock[:50000],
            "source_material": source_text[:40000],
            "resource_context": resource_context or {},
            "hard_rules": [
                "Return one complete SVG document only.",
                "Re-read and obey spec_lock for this slide.",
                "Use the resolved template/chart/icon resources in resource_context when specified.",
                "Do not batch-generate multiple pages.",
                "Do not include markdown fences or commentary.",
            ],
        }
        return self._prompt_with_references(
            payload,
            [
                "references/executor-base.md",
                "references/executor-general.md",
                "references/shared-standards.md",
                "references/svg-image-embedding.md",
                "references/image-layout-spec.md",
                "references/image-layout-patterns.md",
            ],
        )

    def parse_confirmation(self, text: str) -> dict[str, Any]:
        data = self.parse_json_object(text)
        confirmations = data.get("eight_confirmations")
        if not isinstance(confirmations, list) or len(confirmations) != 8:
            raise ValueError(
                "Strategist response must include exactly eight confirmations."
            )
        for index, item in enumerate(confirmations, 1):
            if not isinstance(item, dict):
                raise ValueError(f"Eight confirmation item {index} is not an object.")
            if not str(item.get("key") or item.get("label") or "").strip():
                raise ValueError(
                    f"Eight confirmation item {index} has no key or label."
                )
            if not str(item.get("recommendation") or "").strip():
                raise ValueError(
                    f"Eight confirmation item {index} has no recommendation."
                )
            if not str(item.get("reason") or "").strip():
                raise ValueError(f"Eight confirmation item {index} has no reason.")
            if not str(item.get("impact") or "").strip():
                raise ValueError(f"Eight confirmation item {index} has no impact.")
            choices = item.get("choices")
            if not isinstance(choices, list) or not choices:
                raise ValueError(f"Eight confirmation item {index} has no choices.")
        data.setdefault(
            "message", "Confirm the PPT Master strategy before SVG generation."
        )
        data["requires_confirmation"] = True
        return data

    def parse_final_strategy(self, text: str) -> dict[str, Any]:
        data = self.parse_json_object(text)
        design_spec = str(data.get("design_spec") or "").strip()
        spec_lock = data.get("spec_lock")
        if not design_spec:
            raise ValueError("Strategist final response did not include design_spec.")
        if not isinstance(spec_lock, dict):
            raise ValueError("Strategist final response did not include spec_lock.")
        page_plan = spec_lock.get("page_plan")
        if not isinstance(page_plan, list) or not page_plan:
            raise ValueError("spec_lock.page_plan must contain at least one page.")
        data.setdefault("image_resources", spec_lock.get("image_resources") or [])
        return data

    def parse_json_object(self, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{[\s\S]*\}", cleaned)
            if match is None:
                raise ValueError(
                    "LLM response did not contain a JSON object."
                ) from None
            data = json.loads(match.group(0))
        if not isinstance(data, dict):
            raise ValueError("LLM response JSON must be an object.")
        return data

    def extract_svg(self, text: str) -> str:
        match = re.search(r"<svg[\s\S]*?</svg>", text)
        if match is None:
            raise ValueError("Executor response did not contain an SVG document.")
        svg = match.group(0)
        if "viewBox" not in svg:
            raise ValueError("Executor SVG is missing viewBox.")
        return svg

    def _prompt_with_references(
        self,
        payload: dict[str, Any],
        reference_paths: list[str],
    ) -> str:
        sections = [
            "# PPT Master Upstream References",
            "",
            json.dumps(payload, ensure_ascii=False, indent=2),
        ]
        for rel_path in reference_paths:
            path = self.runtime.skill_root / rel_path
            sections.extend(
                [
                    "",
                    f"## {rel_path}",
                    self._read_reference(path),
                ]
            )
        return "\n".join(sections)

    def _read_reference(self, path: Path) -> str:
        if not path.is_file():
            return f"[Missing reference: {path.name}]"
        return path.read_text(encoding="utf-8", errors="replace")[:40000]
