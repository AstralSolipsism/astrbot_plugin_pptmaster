from __future__ import annotations

import hashlib
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

RESOURCE_CATEGORIES = {
    "layouts": "templates/layouts",
    "charts": "templates/charts",
    "icons": "templates/icons",
}


class ResourceManager:
    def __init__(
        self,
        config: dict[str, Any] | None,
        cache_root: str | Path,
        manifest: dict[str, Any] | None = None,
    ) -> None:
        self.config = config or {}
        self.cache_root = Path(cache_root)
        self.resources_root = self.cache_root / "resources"
        self.archives_root = self.cache_root / "resource_archives"
        self.manifest_path = self.cache_root / "resource_manifest.json"
        self.manifest = manifest

    def initialize(self) -> None:
        self.resources_root.mkdir(parents=True, exist_ok=True)
        self.archives_root.mkdir(parents=True, exist_ok=True)
        if self.manifest is None and self.manifest_path.is_file():
            self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def load_manifest(self) -> dict[str, Any]:
        url = str(self.config.get("resource_manifest_url") or "").strip()
        if not url:
            raise ValueError("resource_manifest_url is not configured.")
        payload = self._download_bytes(url)
        manifest = json.loads(payload.decode("utf-8"))
        if not isinstance(manifest.get("packs"), list):
            raise ValueError("Resource manifest must contain a packs array.")
        self.manifest = manifest
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return manifest

    def install_required_packs(self) -> list[dict[str, Any]]:
        manifest = self.manifest or self.load_manifest()
        results = []
        for pack in manifest.get("packs", []):
            if pack.get("required"):
                results.append(self.install_pack(str(pack.get("name") or "")))
        return results

    def install_pack(self, name: str) -> dict[str, Any]:
        pack = self._pack(name)
        self._validate_pack(pack)
        url = self._resolve_url(str(pack["url"]))
        payload = self._download_bytes(url)
        self._validate_size(pack, len(payload))
        digest = hashlib.sha256(payload).hexdigest()
        expected = str(pack["sha256"]).lower()
        if digest.lower() != expected:
            raise ValueError(f"Resource pack {name} sha256 mismatch.")

        self.archives_root.mkdir(parents=True, exist_ok=True)
        archive_path = self.archives_root / f"{name}-{digest[:12]}.zip"
        archive_path.write_bytes(payload)

        target_dir = self._safe_target_dir(str(pack["target_dir"]))
        tmp_dir = target_dir.parent / f".{target_dir.name}.tmp"
        self._remove_inside_cache(tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(archive_path) as archive:
                for member in archive.infolist():
                    self._safe_member_path(tmp_dir, member.filename)
                archive.extractall(tmp_dir)
            self._remove_inside_cache(target_dir)
            tmp_dir.replace(target_dir)
        except Exception:
            self._remove_inside_cache(tmp_dir)
            raise

        return {
            "name": name,
            "status": "installed",
            "target_dir": str(target_dir),
            "sha256": digest,
            "provides": pack.get("provides", []),
        }

    def status(self) -> dict[str, Any]:
        manifest = self.manifest
        packs = []
        capabilities = []
        for pack in (manifest or {}).get("packs", []):
            target_dir = self._safe_target_dir(
                str(pack.get("target_dir") or pack.get("name") or "")
            )
            installed = target_dir.exists()
            pack_status = "installed" if installed else "missing"
            packs.append(
                {
                    "name": pack.get("name"),
                    "required": bool(pack.get("required")),
                    "provides": pack.get("provides", []),
                    "capabilities": pack.get("capabilities", []),
                    "degradation_message": pack.get("degradation_message", ""),
                    "target_dir": str(target_dir),
                    "installed": installed,
                    "status": pack_status,
                    "size": pack.get("size"),
                }
            )
            if not installed:
                message = str(
                    pack.get("degradation_message")
                    or f"Resource pack {pack.get('name')} is not installed."
                )
                for capability in pack.get("capabilities", []):
                    capabilities.append(
                        {
                            "name": str(capability),
                            "pack": str(pack.get("name") or ""),
                            "status": "degraded",
                            "message": message,
                        }
                    )
        return {
            "manifest_url": str(self.config.get("resource_manifest_url") or ""),
            "manifest_loaded": manifest is not None,
            "version": (manifest or {}).get("version"),
            "upstream_commit": (manifest or {}).get("upstream_commit"),
            "cache_root": str(self.cache_root),
            "resources_root": str(self.resources_root),
            "packs": packs,
            "capabilities": capabilities,
        }

    def installed_roots(self) -> list[dict[str, Any]]:
        roots = []
        for pack in (self.manifest or {}).get("packs", []):
            raw_target = str(pack.get("target_dir") or pack.get("name") or "")
            target_dir = self._safe_target_dir(raw_target)
            if not target_dir.exists():
                continue
            roots.append(
                {
                    "name": str(pack.get("name") or raw_target),
                    "root": target_dir,
                    "relative_root": raw_target.replace("\\", "/").strip("/"),
                    "provides": pack.get("provides", []),
                    "capabilities": pack.get("capabilities", []),
                }
            )
        return roots

    def list_files(
        self,
        category: str,
        suffixes: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        relative_root = self._category_root(category)
        root = self._safe_target_dir(relative_root)
        if not root.is_dir():
            return []
        suffixes = {suffix.lower() for suffix in (suffixes or set())}
        items: list[dict[str, Any]] = []
        for path in sorted(root.glob("**/*")):
            if not path.is_file():
                continue
            if suffixes and path.suffix.lower() not in suffixes:
                continue
            rel_path = path.relative_to(self.resources_root).as_posix()
            pack = self._pack_for_path(path)
            pack_name = str(pack.get("name") if pack else "resources")
            items.append(
                {
                    "name": path.stem,
                    "absolute_path": str(path),
                    "path": str(path),
                    "relative_path": rel_path,
                    "display_path": f"resources/{rel_path}",
                    "source": f"resource:{pack_name}",
                    "type": path.suffix.lower().lstrip("."),
                    "provides": pack.get("provides", []) if pack else [],
                    "capabilities": pack.get("capabilities", []) if pack else [],
                    "degraded": False,
                    "collision": False,
                }
            )
        return items

    def resolve_file(self, relative_path: str) -> Path:
        raw = relative_path.replace("\\", "/").strip().lstrip("/")
        if not raw:
            raise ValueError("Unsafe resource path: empty")
        target = (self.resources_root / raw).resolve()
        root = self.resources_root.resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"Unsafe resource path: {relative_path}")
        return target

    def installed_category_roots(self, category: str) -> list[Path]:
        relative_root = self._category_root(category)
        root = self._safe_target_dir(relative_root)
        return [root] if root.is_dir() else []

    def verify(self, name: str | None = None) -> dict[str, Any]:
        manifest = self.manifest or self.load_manifest()
        selected = []
        for pack in manifest.get("packs", []):
            pack_name = str(pack.get("name") or "")
            if name and pack_name != name:
                continue
            target_dir = self._safe_target_dir(
                str(pack.get("target_dir") or pack.get("name") or "")
            )
            selected.append(
                {
                    "name": pack_name,
                    "target_dir": str(target_dir),
                    "installed": target_dir.exists(),
                    "status": "installed" if target_dir.exists() else "missing",
                    "provides": pack.get("provides", []),
                    "capabilities": pack.get("capabilities", []),
                    "degradation_message": pack.get("degradation_message", ""),
                }
            )
        if name and not selected:
            raise ValueError(f"Resource pack not found: {name}")
        return {
            "manifest_loaded": True,
            "packs": selected,
            "resources": self.status(),
        }

    def _category_root(self, category: str) -> str:
        try:
            return RESOURCE_CATEGORIES[category]
        except KeyError:
            raise ValueError(f"Unknown resource category: {category}") from None

    def _pack_for_path(self, path: Path) -> dict[str, Any] | None:
        resolved = path.resolve()
        best: tuple[int, dict[str, Any]] | None = None
        for pack in (self.manifest or {}).get("packs", []):
            raw_target = str(pack.get("target_dir") or pack.get("name") or "")
            target = self._safe_target_dir(raw_target)
            if not target.exists():
                continue
            target_resolved = target.resolve()
            if resolved != target_resolved and target_resolved not in resolved.parents:
                continue
            depth = len(target_resolved.parts)
            if best is None or depth > best[0]:
                best = (depth, pack)
        return best[1] if best else None

    def _pack(self, name: str) -> dict[str, Any]:
        if self.manifest is None:
            self.load_manifest()
        for pack in (self.manifest or {}).get("packs", []):
            if str(pack.get("name") or "") == name:
                return pack
        raise ValueError(f"Resource pack not found: {name}")

    def _validate_pack(self, pack: dict[str, Any]) -> None:
        for key in ("name", "url", "sha256", "target_dir"):
            if not str(pack.get(key) or "").strip():
                raise ValueError(f"Resource pack is missing {key}.")

    def _validate_size(self, pack: dict[str, Any], actual_size: int) -> None:
        expected = int(pack.get("size") or 0)
        if expected and expected != actual_size:
            raise ValueError(f"Resource pack {pack['name']} size mismatch.")
        max_mb = self._positive_int("resource_cache_max_mb", 0)
        if max_mb and actual_size > max_mb * 1024 * 1024:
            raise ValueError(f"Resource pack {pack['name']} exceeds cache limit.")

    def _resolve_url(self, url: str) -> str:
        manifest_url = str(self.config.get("resource_manifest_url") or "")
        return urljoin(manifest_url, url) if manifest_url else url

    def _download_bytes(self, url: str) -> bytes:
        timeout = self._positive_int("resource_download_timeout_seconds", 120)
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read()

    def _safe_target_dir(self, raw_target: str) -> Path:
        target = (self.resources_root / raw_target).resolve()
        root = self.resources_root.resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"Unsafe resource target: {raw_target}")
        return target

    def _safe_member_path(self, root: Path, member_name: str) -> Path:
        member = (root / member_name).resolve()
        root_resolved = root.resolve()
        if member != root_resolved and root_resolved not in member.parents:
            raise ValueError(f"Unsafe archive member: {member_name}")
        return member

    def _remove_inside_cache(self, path: Path) -> None:
        resolved = path.resolve()
        root = self.cache_root.resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError(f"Refusing to remove path outside resource cache: {path}")
        if resolved.is_dir():
            shutil.rmtree(resolved)
        elif resolved.exists():
            resolved.unlink()

    def _positive_int(self, key: str, default: int) -> int:
        try:
            return max(0, int(self.config.get(key) or default))
        except (TypeError, ValueError):
            return default
