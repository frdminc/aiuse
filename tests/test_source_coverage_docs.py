"""Contract tests keeping docs/source-coverage.md aligned with shipped collectors."""

from __future__ import annotations

import ast
import re
import unicodedata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COLLECTORS_DIR = REPO_ROOT / "src" / "aiuse" / "collectors"
RUNNER_PATH = COLLECTORS_DIR / "runner.py"
SOURCE_COVERAGE_DOC = REPO_ROOT / "docs" / "source-coverage.md"

# Non-collector infrastructure/helper modules under src/aiuse/collectors/,
# verified against runner.py (none are dispatched via a collect_* import).
INTERNAL_HELPER_MODULES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "base.py",
        "bedrock_cost.py",
        "bedrock_gate.py",
        "opencode_keys.py",
        "runner.py",
        "throttle.py",
    }
)

_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_ATX_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_INLINE_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_LABEL_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _strip_fenced_code_blocks(markdown: str) -> str:
    """Drop CommonMark backtick/tilde fenced code blocks while keeping line layout."""
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in markdown.splitlines():
        match = _FENCE_RE.match(line)
        if fence_char is None:
            if match is not None:
                marker = match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            kept.append(line)
        else:
            stripped = line.lstrip(" \t")
            if stripped.startswith(fence_char * fence_len) and stripped.lstrip(fence_char).strip() == "":
                fence_char = None
                fence_len = 0
    return "\n".join(kept)


def _github_slug(heading_text: str) -> str:
    """Approximate GitHub's ATX heading anchor slugification."""
    text = _MD_LINK_LABEL_RE.sub(r"\1", heading_text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = text.strip().lower()
    chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in {" ", "-"} or cat.startswith(("L", "N")) or ch == "_":
            chars.append(ch)
    return "".join(chars).replace(" ", "-")


def _heading_anchors(markdown: str) -> set[str]:
    """Return GitHub-style heading anchors from markdown with code fences stripped."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in _strip_fenced_code_blocks(markdown).splitlines():
        match = _ATX_HEADING_RE.match(line)
        if match is None:
            continue
        base = _github_slug(match.group(1))
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        anchors.add(base if seen == 0 else f"{base}-{seen}")
    return anchors


def _runner_collector_modules() -> set[str]:
    """Return sibling collector filenames imported with a collect_* entry point in runner.py."""
    tree = ast.parse(RUNNER_PATH.read_text(encoding="utf-8"), filename=str(RUNNER_PATH))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            if any(alias.name.startswith("collect_") for alias in node.names):
                modules.add(f"{node.module}.py")
    return modules


def _extract_relative_doc_links(markdown: str) -> list[tuple[str, str]]:
    """Return (path_part, anchor) pairs for local .md and same-file #anchor links."""
    links: list[tuple[str, str]] = []
    stripped = _strip_fenced_code_blocks(markdown)
    for match in _INLINE_LINK_RE.finditer(stripped):
        raw = match.group(1).strip()
        if not raw:
            continue
        # Strip optional title (`path "title"`).
        target = raw.split(maxsplit=1)[0].strip("<>")
        if _SCHEME_RE.match(target):
            continue
        path_part, sep, anchor = target.partition("#")
        if not path_part and sep:
            links.append(("", anchor))
        elif path_part.endswith(".md"):
            links.append((path_part, anchor))
    return links


def test_internal_helpers_match_runner_dispatch() -> None:
    all_modules = {p.name for p in COLLECTORS_DIR.glob("*.py")}
    dispatched = _runner_collector_modules()

    assert dispatched, "Expected runner.py to import at least one collect_* module"
    assert INTERNAL_HELPER_MODULES.isdisjoint(dispatched), (
        f"Dispatched collectors listed as helpers: {sorted(INTERNAL_HELPER_MODULES & dispatched)}"
    )
    assert all_modules - INTERNAL_HELPER_MODULES == dispatched, (
        f"Unclassified modules in src/aiuse/collectors/: {sorted((all_modules - INTERNAL_HELPER_MODULES) ^ dispatched)}"
    )


def test_every_collector_module_is_referenced_in_source_coverage() -> None:
    doc_text = SOURCE_COVERAGE_DOC.read_text(encoding="utf-8")
    all_modules = {p.name for p in COLLECTORS_DIR.glob("*.py")}
    collector_modules = sorted(all_modules - INTERNAL_HELPER_MODULES)

    missing = [name for name in collector_modules if not re.search(rf"(?<![\w.]){re.escape(name)}(?![\w.])", doc_text)]
    assert not missing, f"Collector modules missing from docs/source-coverage.md: {missing}"


def test_source_coverage_relative_md_links_and_anchors_resolve() -> None:
    doc_text = SOURCE_COVERAGE_DOC.read_text(encoding="utf-8")
    links = _extract_relative_doc_links(doc_text)
    assert links, "Expected at least one relative markdown link in docs/source-coverage.md"

    broken: list[str] = []
    for path_part, anchor in links:
        target = SOURCE_COVERAGE_DOC if not path_part else (SOURCE_COVERAGE_DOC.parent / path_part).resolve()
        if not target.is_relative_to(REPO_ROOT) or not target.is_file():
            broken.append(f"{path_part}#{anchor}" if anchor else path_part)
            continue
        if anchor:
            anchors = _heading_anchors(target.read_text(encoding="utf-8"))
            if anchor not in anchors:
                broken.append(f"{path_part}#{anchor} (heading anchor not found)")

    assert not broken, f"Broken links in docs/source-coverage.md: {broken}"


def test_heading_anchor_scan_ignores_fenced_code_blocks() -> None:
    sample = "# Real heading\n\n```markdown\n# Fake heading\n```\n\n~~~md\n## Also fake\n~~~\n\n## Second heading\n"
    anchors = _heading_anchors(sample)
    assert anchors == {"real-heading", "second-heading"}
