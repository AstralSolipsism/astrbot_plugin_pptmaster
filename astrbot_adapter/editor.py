from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

EDIT_ID_RE = re.compile(r"^_edit_\d+$")
VISUAL_TAGS = {
    "circle",
    "ellipse",
    "g",
    "image",
    "line",
    "path",
    "polygon",
    "polyline",
    "rect",
    "text",
}


class SvgEditorService:
    def __init__(self, project_root: str | Path) -> None:
        self.project_root = Path(project_root)
        self.svg_dir = self.project_root / "svg_output"

    def list_slides(self) -> list[dict[str, Any]]:
        slides = []
        for index, path in enumerate(sorted(self.svg_dir.glob("*.svg")), 1):
            slides.append(
                {
                    "index": index,
                    "name": path.name,
                    "stem": path.stem,
                    "path": str(path),
                    "annotation_count": len(self.list_annotations(path.name)),
                    "size": path.stat().st_size,
                    "updated_at": path.stat().st_mtime,
                }
            )
        return slides

    def read_slide(self, slide_name: str, *, editable: bool = True) -> dict[str, Any]:
        path = self._slide_path(slide_name)
        if editable:
            self.ensure_editable_ids(slide_name)
        return {
            "name": path.name,
            "svg": path.read_text(encoding="utf-8", errors="replace"),
            "annotations": self.list_annotations(path.name),
        }

    def ensure_editable_ids(self, slide_name: str) -> dict[str, Any]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        root = tree.getroot()
        next_id = self._next_temp_id(root)
        added = 0
        for elem in root.iter():
            if elem is root or self._local_name(elem.tag) not in VISUAL_TAGS:
                continue
            if elem.get("id"):
                continue
            elem.set("id", f"_edit_{next_id}")
            next_id += 1
            added += 1
        if added:
            self._write_tree(path, tree)
        return {"slide": path.name, "added": added}

    def list_annotations(self, slide_name: str) -> list[dict[str, str]]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        annotations = []
        for elem in tree.getroot().iter():
            annotation = elem.get("data-edit-annotation")
            if not annotation:
                continue
            element_id = elem.get("data-edit-target") or elem.get("id") or ""
            annotations.append(
                {
                    "slide": path.name,
                    "element_id": element_id,
                    "annotation": annotation,
                    "preview": self._preview(elem),
                }
            )
        return annotations

    def all_annotations(self) -> list[dict[str, str]]:
        return self.pending_annotations()

    def pending_annotations(self) -> list[dict[str, str]]:
        pending = []
        for slide in sorted(self.svg_dir.glob("*.svg")):
            pending.extend(self.list_annotations(slide.name))
        return pending

    def element_attributes(self, slide_name: str, element_id: str) -> dict[str, Any]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        elem = self._find_by_id(tree, element_id)
        if elem is None:
            raise ValueError(f"SVG element not found: {element_id}")
        return self._element_payload(path, elem)

    def element_xml(self, slide_name: str, element_id: str) -> str:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        elem = self._find_by_id(tree, element_id)
        if elem is None:
            raise ValueError(f"SVG element not found: {element_id}")
        return ET.tostring(elem, encoding="unicode")

    def selected_elements(
        self,
        slide_name: str,
        element_ids: list[str],
    ) -> dict[str, Any]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        elements = []
        missing = []
        for element_id in element_ids:
            clean = str(element_id).strip()
            if not clean:
                continue
            elem = self._find_by_id(tree, clean)
            if elem is None:
                missing.append(clean)
                continue
            elements.append(self._element_payload(path, elem))
        return {"slide": path.name, "elements": elements, "missing": missing}

    def save_annotation(
        self,
        slide_name: str,
        element_id: str,
        annotation: str,
    ) -> dict[str, str]:
        if not element_id.strip():
            raise ValueError("element_id is required.")
        if not annotation.strip():
            raise ValueError("annotation is required.")
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        elem = self._find_by_id(tree, element_id)
        if elem is None:
            raise ValueError(f"SVG element not found: {element_id}")
        elem.set("data-edit-target", element_id)
        elem.set("data-edit-annotation", annotation.strip())
        self._write_tree(path, tree)
        return {
            "slide": path.name,
            "element_id": element_id,
            "annotation": annotation.strip(),
            "preview": self._preview(elem),
        }

    def remove_annotation(self, slide_name: str, element_id: str) -> dict[str, str]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        elem = self._find_by_id(tree, element_id)
        if elem is None:
            raise ValueError(f"SVG element not found: {element_id}")
        elem.attrib.pop("data-edit-target", None)
        elem.attrib.pop("data-edit-annotation", None)
        self._write_tree(path, tree)
        return {"slide": path.name, "element_id": element_id, "status": "removed"}

    def cleanup_slide(self, slide_name: str) -> dict[str, Any]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        removed = 0
        for elem in tree.getroot().iter():
            element_id = elem.get("id")
            if (
                element_id
                and EDIT_ID_RE.match(element_id)
                and not elem.get("data-edit-annotation")
            ):
                elem.attrib.pop("id", None)
                removed += 1
        if removed:
            self._write_tree(path, tree)
        return {"slide": path.name, "removed": removed}

    def cleanup_all(self) -> dict[str, Any]:
        slides = []
        removed = 0
        for slide in sorted(self.svg_dir.glob("*.svg")):
            result = self.cleanup_slide(slide.name)
            slides.append(result)
            removed += int(result.get("removed") or 0)
        return {"slides": len(slides), "removed": removed, "details": slides}

    def apply_deterministic_annotations(self) -> dict[str, list[dict[str, str]]]:
        applied = []
        unresolved = []
        for slide in sorted(self.svg_dir.glob("*.svg")):
            tree = self._parse(slide)
            changed = False
            for elem in tree.getroot().iter():
                annotation = elem.get("data-edit-annotation")
                if not annotation:
                    continue
                element_id = elem.get("data-edit-target") or elem.get("id") or ""
                replacement = self._deterministic_text_replacement(annotation)
                if replacement is None:
                    unresolved.append(
                        {
                            "slide": slide.name,
                            "element_id": element_id,
                            "annotation": annotation,
                            "preview": self._preview(elem),
                        }
                    )
                    continue
                self._replace_text(elem, replacement)
                applied.append(
                    {
                        "slide": slide.name,
                        "element_id": element_id,
                        "annotation": annotation,
                    }
                )
                elem.attrib.pop("data-edit-target", None)
                elem.attrib.pop("data-edit-annotation", None)
                changed = True
            if changed:
                self._write_tree(slide, tree)
        return {"applied": applied, "unresolved": unresolved}

    def apply_text_annotations(self) -> list[dict[str, str]]:
        result = self.apply_deterministic_annotations()
        unresolved = result["unresolved"]
        if unresolved:
            item = unresolved[0]
            raise RuntimeError(
                "Annotation requires LLM SVG patch support: "
                f"{item['slide']}#{item['element_id']}: {item['annotation']}"
            )
        return result["applied"]

    def apply_element_patch(
        self,
        slide_name: str,
        element_id: str,
        patched_element_xml: str,
    ) -> dict[str, str]:
        path = self._slide_path(slide_name)
        tree = self._parse(path)
        root = tree.getroot()
        parent, index, current = self._find_parent(root, element_id)
        if current is None:
            raise ValueError(f"SVG element not found: {element_id}")
        replacement = ET.fromstring(patched_element_xml.strip())
        patched_id = replacement.get("id")
        if patched_id != element_id:
            raise ValueError(
                f"Patched SVG element must keep id {element_id}; got {patched_id}."
            )
        replacement.attrib.pop("data-edit-target", None)
        replacement.attrib.pop("data-edit-annotation", None)
        if parent is None:
            raise ValueError("Patching the root SVG element is not supported.")
        parent[index] = replacement
        self._write_tree(path, tree)
        return {"slide": path.name, "element_id": element_id, "status": "patched"}

    def _slide_path(self, slide_name: str) -> Path:
        clean = Path(str(slide_name)).name
        if not clean.endswith(".svg"):
            raise ValueError("Slide name must end with .svg.")
        path = (self.svg_dir / clean).resolve()
        root = self.svg_dir.resolve()
        if path != root and root not in path.parents:
            raise ValueError(f"Unsafe slide path: {slide_name}")
        if not path.is_file():
            raise FileNotFoundError(f"Slide not found: {clean}")
        return path

    def _parse(self, path: Path) -> ET.ElementTree:
        text = path.read_text(encoding="utf-8", errors="replace")
        if "xmlns=" in text:
            match = re.search(r'xmlns="([^"]+)"', text)
            if match:
                ET.register_namespace("", match.group(1))
        return ET.ElementTree(ET.fromstring(text))

    def _write_tree(self, path: Path, tree: ET.ElementTree) -> None:
        tree.write(path, encoding="unicode", xml_declaration=False)

    def _find_by_id(self, tree: ET.ElementTree, element_id: str) -> ET.Element | None:
        for elem in tree.getroot().iter():
            if elem.get("id") == element_id:
                return elem
        return None

    def _find_parent(
        self,
        root: ET.Element,
        element_id: str,
    ) -> tuple[ET.Element | None, int, ET.Element | None]:
        if root.get("id") == element_id:
            return None, 0, root
        for parent in root.iter():
            for index, child in enumerate(list(parent)):
                if child.get("id") == element_id:
                    return parent, index, child
        return None, -1, None

    def _next_temp_id(self, root: ET.Element) -> int:
        current = 0
        for elem in root.iter():
            element_id = elem.get("id") or ""
            if not EDIT_ID_RE.match(element_id):
                continue
            current = max(current, int(element_id.rsplit("_", 1)[1]))
        return current + 1

    def _preview(self, elem: ET.Element) -> str:
        text = " ".join(part.strip() for part in elem.itertext() if part.strip())
        return re.sub(r"\s+", " ", text).strip()[:120]

    def _element_payload(self, path: Path, elem: ET.Element) -> dict[str, Any]:
        return {
            "slide": path.name,
            "element_id": elem.get("id") or "",
            "tag": self._local_name(elem.tag),
            "attributes": dict(elem.attrib),
            "text": self._preview(elem),
            "annotation": elem.get("data-edit-annotation") or "",
        }

    def _deterministic_text_replacement(self, annotation: str) -> str | None:
        patterns = [
            r"^\s*replace\s+text\s*:\s*(.+)$",
            r"^\s*text\s*:\s*(.+)$",
            r"^\s*set\s+text\s+to\s+(.+)$",
            r"^\s*(?:改为|替换为|文字改为|文本改为)\s*[:：]?\s*(.+)$",
        ]
        for pattern in patterns:
            match = re.search(pattern, annotation, flags=re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return None

    def _replace_text(self, elem: ET.Element, replacement: str) -> None:
        for child in list(elem):
            elem.remove(child)
        elem.text = replacement

    def _local_name(self, tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag
