"""根据用例正文自动注入上传资源，免写 Markdown「资源定义」区块。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_UPLOAD_FILE_NAME = "sample.docx"
DEFAULT_REF_KEY = "upload_file"

# 出现以下语义且未手写 resources 时，自动注入上传资源
_UPLOAD_TRIGGER = re.compile(
    r"上传|导入|附件|选择文件|添加文件|文件上传|附带文件|导入文件|本地上传",
)

_FILENAME_WITH_EXT = re.compile(
    r"([\w\u4e00-\u9fff\-+_（）()\s·]+?\.(?:pdf|docx|doc|xlsx|xls|png|jpe?g|zip))\b",
    re.IGNORECASE,
)

_EXT_HINTS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\.pdf\b|(?<![a-zA-Z])pdf(?![a-zA-Z])|PDF文件"), ".pdf"),
    (re.compile(r"\.xlsx\b|\bExcel\b|电子表格|xlsx文件"), ".xlsx"),
    (re.compile(r"\.xls\b"), ".xls"),
    (re.compile(r"\.docx\b|Word文档|\bWord\b|word文档"), ".docx"),
    (re.compile(r"\.doc\b(?!\w)"), ".doc"),
    (re.compile(r"\.png\b|PNG图片|\bPNG\b"), ".png"),
    (re.compile(r"\.jpe?g\b|JPEG|JPG|jpg图片|jpeg图片|图片文件"), ".jpg"),
]


def _gather_case_text(case_data: Dict[str, Any]) -> str:
    chunks: List[str] = []
    for key in ("steps", "expectations", "preconditions", "case_dependencies"):
        val = case_data.get(key) or []
        if isinstance(val, list):
            chunks.extend(str(x) for x in val)
        else:
            chunks.append(str(val))
    return "\n".join(chunks)


def _pick_first_by_extension(library_dir: Path, ext: str) -> Optional[str]:
    if not library_dir.is_dir():
        return None
    ext_l = ext.lower()
    if not ext_l.startswith("."):
        ext_l = f".{ext_l}"
    files = sorted(
        (p for p in library_dir.iterdir() if p.is_file() and p.suffix.lower() == ext_l),
        key=lambda p: p.name.lower(),
    )
    return files[0].name if files else None


def infer_upload_file_name(case_text: str, library_dir: Path, default_file_name: str) -> str:
    """
    1) 正文中出现完整文件名且库中存在 → 使用该文件；
    2) 否则按类型关键词在库中选该类型的第一个文件；
    3) 否则使用 default_file_name。
    """
    lib_ok = library_dir.is_dir()

    for m in _FILENAME_WITH_EXT.finditer(case_text):
        raw = m.group(1).strip()
        base = Path(raw).name
        if lib_ok and (library_dir / base).is_file():
            return base

    for pat, ext in _EXT_HINTS:
        if pat.search(case_text):
            picked = _pick_first_by_extension(library_dir, ext) if lib_ok else None
            if picked:
                return picked
            break

    return default_file_name


def maybe_apply_auto_upload_resources(
    case_data: Dict[str, Any],
    *,
    library_dir: Optional[Path],
    default_file_name: str = DEFAULT_UPLOAD_FILE_NAME,
    ref_key: str = DEFAULT_REF_KEY,
) -> bool:
    """
    若用例未手写 resources，且正文存在上传类语义，则注入 upload ref。

    Returns:
        是否注入了资源。
    """
    existing = case_data.get("resources")
    if isinstance(existing, dict) and len(existing) > 0:
        return False

    text = _gather_case_text(case_data)
    if not _UPLOAD_TRIGGER.search(text):
        return False

    lib = library_dir if library_dir is not None else Path()
    file_name = infer_upload_file_name(text, lib, default_file_name)

    case_data["resources"] = {
        ref_key: {
            "source": "assets",
            "file_name": file_name,
            "path": file_name,
        }
    }
    logger.info(
        "已自动注入上传资源 | ref=%s | file_name=%s | asset_dir=%s",
        ref_key,
        file_name,
        str(library_dir) if library_dir else "(未配置)",
    )
    return True


__all__ = [
    "DEFAULT_UPLOAD_FILE_NAME",
    "DEFAULT_REF_KEY",
    "infer_upload_file_name",
    "maybe_apply_auto_upload_resources",
]
