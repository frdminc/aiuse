"""Contract tests for docs/agent-doc-map.md parity and link integrity."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = REPO_ROOT / "docs"
DOC_MAP_PATH = DOCS_DIR / "agent-doc-map.md"

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BACKTICK_DOCS_RE = re.compile(r"`(docs/[^`\s]+)`")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SLUG_STRIP_RE = re.compile(r"[^\w\s-]")


def strip_fenced_code_blocks(text: str) -> str:
    """Replace CommonMark backtick and tilde fenced code block lines with blank lines."""
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        if fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                marker, info = match.group(1), match.group(2)
                # CommonMark: backtick fence info strings cannot contain backticks.
                if marker[0] == "`" and "`" in info:
                    out.append(line)
                    continue
                fence_char = marker[0]
                fence_len = len(marker)
                out.append("")
                continue
            out.append(line)
        else:
            stripped = line.lstrip(" ")
            leading_spaces = len(line) - len(stripped)
            if leading_spaces <= 3 and re.fullmatch(rf"{re.escape(fence_char)}{{{fence_len},}}[ \t]*", stripped):
                fence_char = None
                fence_len = 0
            out.append("")
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def strip_inline_code_spans(text: str) -> str:
    """Replace CommonMark inline code spans with single spaces, honoring backtick counts and escapes."""
    result: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            result.append(text[i : i + 2])
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            search = j
            close_end: int | None = None
            while search < n:
                if text[search] == "`":
                    k = search
                    while k < n and text[k] == "`":
                        k += 1
                    if k - search == tick_len:
                        close_end = k
                        break
                    search = k
                else:
                    search += 1
            if close_end is not None:
                result.append(" ")
                i = close_end
                continue
            result.append(text[i:j])
            i = j
            continue
        result.append(ch)
        i += 1
    return "".join(result)


def find_doc_paths(text: str) -> set[str]:
    """Return all backtick `docs/...` path references outside fenced code blocks."""
    cleaned = strip_fenced_code_blocks(text)
    return set(_BACKTICK_DOCS_RE.findall(cleaned))


def is_doc_referenced(text: str, filename: str) -> bool:
    """Return True if filename appears outside fenced code blocks with word/dot boundaries."""
    cleaned = strip_fenced_code_blocks(text)
    pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(filename)}(?![A-Za-z0-9_.-])"
    return re.search(pattern, cleaned) is not None


def _clean_link_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")].strip()
    # Drop optional CommonMark link title after whitespace.
    parts = target.split(None, 1)
    return parts[0] if parts else ""


def find_relative_links(text: str) -> list[str]:
    """Return relative markdown link targets after stripping fenced and inline code."""
    without_fences = strip_fenced_code_blocks(text)
    without_code = strip_inline_code_spans(without_fences)
    links: list[str] = []
    for raw_target in _MD_LINK_RE.findall(without_code):
        target = _clean_link_target(raw_target)
        if not target or _URL_SCHEME_RE.match(target) or target.startswith("//"):
            continue
        links.append(target)
    return links


def slugify_heading(heading: str) -> str:
    """Convert markdown heading text into a GitHub-style anchor slug."""
    plain = _INLINE_LINK_RE.sub(r"\1", heading)
    plain = _INLINE_CODE_RE.sub(r"\1", plain)
    plain = _HTML_TAG_RE.sub("", plain)
    plain = plain.strip().lower()
    plain = _SLUG_STRIP_RE.sub("", plain)
    return plain.replace(" ", "-")


def extract_heading_anchors(text: str) -> set[str]:
    """Extract GitHub-style heading anchors from markdown outside fenced code blocks."""
    cleaned = strip_fenced_code_blocks(text)
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in cleaned.splitlines():
        match = _ATX_HEADING_RE.match(line)
        if not match:
            continue
        base = slugify_heading(match.group(1))
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        anchors.add(base if seen == 0 else f"{base}-{seen}")
    return anchors


def validate_relative_link(source_path: Path, target: str) -> str | None:
    """Return an error string if target file or #anchor does not resolve, else None."""
    decoded = unquote(target)
    if "#" in decoded:
        path_part, anchor = decoded.split("#", 1)
    else:
        path_part, anchor = decoded, ""
    resolved = source_path if not path_part else (source_path.parent / path_part).resolve()
    if not resolved.exists():
        return f"{target} -> missing path {resolved}"
    if anchor:
        if not resolved.is_file():
            return f"{target} -> anchor on non-file {resolved}"
        anchors = extract_heading_anchors(resolved.read_text(encoding="utf-8"))
        if anchor.lower() not in anchors:
            return f"{target} -> missing anchor #{anchor} in {resolved.name}"
    return None


def test_all_top_level_docs_referenced_in_agent_doc_map() -> None:
    doc_map = DOC_MAP_PATH.read_text(encoding="utf-8")
    top_level_md = sorted(p.name for p in DOCS_DIR.glob("*.md") if p.name != DOC_MAP_PATH.name)
    assert top_level_md, "Expected top-level markdown docs under docs/"
    missing = [name for name in top_level_md if not is_doc_referenced(doc_map, name)]
    assert missing == [], f"Top-level docs missing from docs/agent-doc-map.md: {missing}"


def test_all_backtick_docs_paths_exist() -> None:
    doc_map = DOC_MAP_PATH.read_text(encoding="utf-8")
    broken: list[str] = []
    for raw_ref in sorted(find_doc_paths(doc_map)):
        ref = raw_ref.split("#", 1)[0]
        target = REPO_ROOT / ref
        if not target.exists():
            broken.append(raw_ref)
    assert broken == [], f"Broken docs/... backtick references in docs/agent-doc-map.md: {broken}"


def test_all_relative_links_and_anchors_resolve() -> None:
    doc_map = DOC_MAP_PATH.read_text(encoding="utf-8")
    errors = [err for target in find_relative_links(doc_map) if (err := validate_relative_link(DOC_MAP_PATH, target))]
    assert errors == [], f"Broken relative links/anchors in docs/agent-doc-map.md: {errors}"


def test_strip_fenced_code_blocks_handles_backticks_tildes_and_nesting() -> None:
    sample = (
        "before\n"
        "```markdown\n"
        "- `docs/fake-backtick.md`\n"
        "[fake](missing-a.md)\n"
        "# Fake Heading\n"
        "```\n"
        "~~~python\n"
        "# comment inside tilde fence\n"
        "```\n"
        "still inside tilde fence\n"
        "~~~\n"
        "   ````\n"
        "   ```nested```\n"
        "   docs/fake-nested.md\n"
        "   ````\n"
        "inline fence-like ```code``` stays\n"
        "after\n"
    )
    stripped = strip_fenced_code_blocks(sample)
    assert "before" in stripped
    assert "after" in stripped
    assert "inline fence-like ```code``` stays" in stripped
    for hidden in ("fake-backtick.md", "missing-a.md", "Fake Heading", "comment inside tilde", "fake-nested.md"):
        assert hidden not in stripped


def test_strip_fenced_code_blocks_handles_unclosed_fence() -> None:
    sample = "visible\n~~~\nhidden docs/ghost.md\n# Hidden\n"
    stripped = strip_fenced_code_blocks(sample)
    assert "visible" in stripped
    assert "ghost.md" not in stripped
    assert "Hidden" not in stripped


def test_strip_inline_code_spans_handles_lengths_escapes_and_unmatched() -> None:
    sample = (
        "See `[ignored](missing.md)` and `` `[also-ignored](missing2.md)` `` "
        r"and \`[real](ok.md) and dangling ``[kept](ok2.md) "
        "and [`index.md`](index.md)."
    )
    links = find_relative_links(sample)
    assert links == ["ok.md", "ok2.md", "index.md"]


def test_module_and_doc_scans_ignore_fences_and_enforce_boundaries() -> None:
    sample = (
        "Real: `docs/real-doc.md`, [`index.md`](index.md)\n"
        "Near misses: `docs/my-other.md`, `other.md.bak`, `a.other.md`\n"
        "```\n"
        "Fenced: `docs/fenced-doc.md` and `docs/fenced-only.md`\n"
        "```\n"
    )
    assert find_doc_paths(sample) == {"docs/real-doc.md", "docs/my-other.md"}
    assert is_doc_referenced(sample, "real-doc.md") is True
    assert is_doc_referenced(sample, "index.md") is True
    assert is_doc_referenced(sample, "other.md") is False
    assert is_doc_referenced(sample, "fenced-doc.md") is False


def test_heading_anchors_strip_fences_normalize_and_deduplicate() -> None:
    sample = (
        "# `Alpha` & Beta\n"
        "```bash\n"
        "# not a heading\n"
        "```\n"
        "~~~md\n"
        "## also not a heading\n"
        "~~~\n"
        "## Overview\n"
        "## Overview\n"
        "### Read [more](other.md) ###\n"
    )
    anchors = extract_heading_anchors(sample)
    assert anchors == {"alpha--beta", "overview", "overview-1", "read-more"}


def test_validate_relative_link_checks_files_and_anchors(tmp_path: Path) -> None:
    doc = tmp_path / "map.md"
    target = tmp_path / "guide.md"
    doc.write_text("# Top\n", encoding="utf-8")
    target.write_text("# First Section\n\n```sh\n# fenced\n```\n", encoding="utf-8")

    assert validate_relative_link(doc, "guide.md") is None
    assert validate_relative_link(doc, "guide.md#first-section") is None
    assert validate_relative_link(doc, "#top") is None
    assert validate_relative_link(doc, "guide.md#fenced") is not None
    assert validate_relative_link(doc, "missing.md") is not None
