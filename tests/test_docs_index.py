"""Contract tests for docs/index.md link completeness and resolution."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOCS_DIR = _REPO_ROOT / "docs"
_INDEX_PATH = _DOCS_DIR / "index.md"

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\((<[^>]+>|[^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_ATX_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)(?:\s+#+)?\s*$")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LINK_TEXT_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_SLUG_STRIP_RE = re.compile(r"[^\w\s-]")


def _strip_fenced_blocks(text: str) -> str:
    """Drop fenced code blocks so example syntax is not parsed as links or headings."""
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        match = _FENCE_RE.match(line)
        if not fence_char:
            if match:
                token = match.group(1)
                fence_char = token[0]
                fence_len = len(token)
            else:
                kept.append(line)
        elif match:
            token = match.group(1)
            if token[0] == fence_char and len(token) >= fence_len:
                fence_char = ""
                fence_len = 0
    return "\n".join(kept)


def _extract_relative_links(markdown: str) -> list[str]:
    """Extract non-scheme inline Markdown link targets outside code blocks and inline code."""
    without_fences = _strip_fenced_blocks(markdown)
    without_inline_code = _INLINE_CODE_RE.sub("", without_fences)
    targets: list[str] = []
    for raw in _MD_LINK_RE.findall(without_inline_code):
        target = raw[1:-1] if raw.startswith("<") and raw.endswith(">") else raw
        if not target or _SCHEME_RE.match(target):
            continue
        targets.append(target)
    return targets


def _heading_anchors(md_path: Path) -> set[str]:
    """Compute GitHub-style heading anchors for a Markdown file."""
    counts: dict[str, int] = {}
    anchors: set[str] = set()
    body = _strip_fenced_blocks(md_path.read_text(encoding="utf-8"))
    for line in body.splitlines():
        match = _ATX_HEADING_RE.match(line)
        if not match:
            continue
        heading = match.group(1)
        heading = _LINK_TEXT_RE.sub(r"\1", heading)
        heading = _HTML_TAG_RE.sub("", heading)
        heading = heading.replace("`", "").strip().lower()
        heading = _SLUG_STRIP_RE.sub("", heading)
        slug = heading.replace(" ", "-")
        seen = counts.get(slug, 0)
        counts[slug] = seen + 1
        anchors.add(slug if seen == 0 else f"{slug}-{seen}")
    return anchors


def test_docs_index_links_every_top_level_doc() -> None:
    index_text = _INDEX_PATH.read_text(encoding="utf-8")
    linked_files: set[Path] = set()
    for target in _extract_relative_links(index_text):
        path_part = unquote(target.split("#", 1)[0])
        if path_part:
            linked_files.add((_DOCS_DIR / path_part).resolve())

    top_level_docs = {path.resolve() for path in _DOCS_DIR.glob("*.md") if path.name != "index.md"}
    missing = sorted(path.name for path in top_level_docs - linked_files)
    assert missing == [], f"Top-level docs/*.md missing from docs/index.md: {missing}"


def test_docs_index_relative_md_links_resolve() -> None:
    index_text = _INDEX_PATH.read_text(encoding="utf-8")
    broken: list[str] = []
    anchor_cache: dict[Path, set[str]] = {}

    for target in _extract_relative_links(index_text):
        path_part, _, fragment = target.partition("#")
        path_part = unquote(path_part)
        fragment = unquote(fragment)

        if path_part == "":
            resolved = _INDEX_PATH.resolve()
        elif path_part.endswith(".md"):
            resolved = (_DOCS_DIR / path_part).resolve()
        else:
            continue

        if not resolved.is_relative_to(_REPO_ROOT):
            broken.append(f"{target} (escapes repository root)")
            continue
        if not resolved.is_file():
            broken.append(f"{target} (missing file: {resolved.relative_to(_REPO_ROOT)})")
            continue
        if fragment:
            anchors = anchor_cache.setdefault(resolved, _heading_anchors(resolved))
            if fragment.lower() not in anchors:
                broken.append(f"{target} (missing heading anchor #{fragment} in {resolved.relative_to(_REPO_ROOT)})")

    assert broken == [], f"Broken relative Markdown links in docs/index.md: {broken}"
