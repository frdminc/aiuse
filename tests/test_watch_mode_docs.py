"""Contract tests keeping docs/watch-mode.md aligned with the CLI and repo."""

from __future__ import annotations

import re
from pathlib import Path

from aiuse import cli

REPO_ROOT = Path(__file__).resolve().parents[1]
WATCH_DOC = REPO_ROOT / "docs" / "watch-mode.md"

_LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)]+)\)")
_CHECKBOX_RE = re.compile(r"^- \[([ xX])\] (.*)$")
_FLAG_RE = re.compile(r"(--?[A-Za-z0-9][A-Za-z0-9-]*)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)


def _strip_fenced_blocks(text: str) -> str:
    """Drop fenced code blocks so regex scans ignore examples."""
    lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(line)
    return "\n".join(lines)


def _section(text: str, heading_prefix: str) -> str:
    """Return the body of the H2 section whose header starts with heading_prefix."""
    lines = text.splitlines()
    start: int | None = None
    in_fence = False
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if start is None:
            if line.startswith(heading_prefix):
                start = idx + 1
        elif line.startswith("## "):
            return "\n".join(lines[start:idx])
    assert start is not None, f"missing section starting with {heading_prefix!r} in {WATCH_DOC}"
    return "\n".join(lines[start:])


def _parser_flags() -> set[str]:
    flags: set[str] = set()
    for action in cli.build_parser()._actions:
        flags.update(action.option_strings)
    return flags


def _github_slug(heading: str) -> str:
    plain = re.sub(r"`([^`]+)`", r"\1", heading)
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    plain = plain.lower()
    plain = re.sub(r"[^a-z0-9\s-]", "", plain)
    return re.sub(r"\s+", "-", plain.strip())


def _parse_cli_table_flags(section: str) -> list[str]:
    """Extract every flag token from the first column of the CLI surface table."""
    table_lines = [line for line in section.splitlines() if line.strip().startswith("|")]
    assert len(table_lines) >= 3, "expected a markdown table under ## CLI surface"
    flags: list[str] = []
    for row in table_lines[2:]:
        first_cell = row.split("|")[1].strip()
        for span in re.findall(r"`([^`]+)`", first_cell):
            match = _FLAG_RE.match(span.strip())
            if match:
                flags.append(match.group(1))
    return flags


def _parse_acceptance_items(section: str) -> list[tuple[bool, str]]:
    """Parse markdown task items and their indented continuation lines."""
    items: list[tuple[bool, str]] = []
    current_checked: bool | None = None
    current_lines: list[str] = []

    for line in section.splitlines():
        match = _CHECKBOX_RE.match(line)
        if match:
            if current_checked is not None:
                items.append((current_checked, " ".join(current_lines)))
            current_checked = match.group(1).lower() == "x"
            current_lines = [match.group(2).strip()]
        elif current_checked is not None and line.strip():
            current_lines.append(line.strip())

    if current_checked is not None:
        items.append((current_checked, " ".join(current_lines)))
    return items


def test_watch_mode_cli_table_flags_exist_in_parser() -> None:
    doc = WATCH_DOC.read_text(encoding="utf-8")
    section = _section(doc, "## CLI surface")
    doc_flags = _parse_cli_table_flags(section)
    parser_flags = _parser_flags()

    assert doc_flags, "no CLI flags parsed from ## CLI surface table"
    missing = [flag for flag in doc_flags if flag not in parser_flags]
    assert not missing, f"flags in docs/watch-mode.md missing from cli.build_parser(): {missing}"


def test_watch_mode_relative_links_resolve() -> None:
    doc = _strip_fenced_blocks(WATCH_DOC.read_text(encoding="utf-8"))
    links = _LINK_RE.findall(doc)
    relative_links: list[str] = []

    for raw_target in links:
        target = raw_target.strip()
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        relative_links.append(target)
        path_part, _, fragment = target.partition("#")
        resolved = (WATCH_DOC.parent / path_part).resolve()
        assert resolved.exists(), f"broken relative link {target!r} in docs/watch-mode.md"
        if fragment and resolved.suffix == ".md":
            slugs = {_github_slug(h) for h in _HEADING_RE.findall(resolved.read_text(encoding="utf-8"))}
            assert fragment.lower() in slugs, f"broken heading anchor {target!r} in docs/watch-mode.md"

    assert relative_links, "expected at least one relative link in docs/watch-mode.md"


def test_watch_mode_checked_acceptance_items_match_repo() -> None:
    doc = WATCH_DOC.read_text(encoding="utf-8")
    items = _parse_acceptance_items(_section(doc, "## Docs / acceptance"))
    assert len(items) == 6, f"expected 6 acceptance items, found {len(items)}"

    verified_checked: set[str] = set()
    for checked, text in items:
        if not checked:
            continue
        if "pretty-display.md" in text:
            content = (REPO_ROOT / "docs" / "pretty-display.md").read_text(encoding="utf-8")
            assert "watch mode exception" in content.lower()
            assert "aiuse watch" in content
            verified_checked.add("pretty-display.md")
        elif "scheduling.md" in text:
            content = (REPO_ROOT / "docs" / "scheduling.md").read_text(encoding="utf-8")
            assert "aiuse watch" in content
            assert "persist_snapshots" in content
            assert "history" in content.lower()
            verified_checked.add("scheduling.md")
        elif "completions/aiuse.bash" in text and "aiuse.zsh" in text:
            bash = (REPO_ROOT / "completions" / "aiuse.bash").read_text(encoding="utf-8")
            zsh = (REPO_ROOT / "completions" / "aiuse.zsh").read_text(encoding="utf-8")
            assert "watch" in bash and "--interval" in bash
            assert "watch" in zsh and "--interval" in zsh
            verified_checked.add("completions")
        elif "json-contract.md" in text:
            content = (REPO_ROOT / "docs" / "json-contract.md").read_text(encoding="utf-8")
            assert "aiuse watch" in content
            assert "does **not** emit" in content or "does not emit" in content.lower()
            assert "aiuse --json" in content and "aiuse serve" in content
            verified_checked.add("json-contract.md")
        elif "companion-stack.md" in text:
            content = (REPO_ROOT / "docs" / "companion-stack.md").read_text(encoding="utf-8")
            assert re.search(r"^#{2,3}\s+In-terminal board\b", content, re.MULTILINE | re.IGNORECASE)
            verified_checked.add("companion-stack.md")
        elif text.startswith("README:"):
            readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
            assert "aiuse watch" in readme
            assert re.search(r"asciinema|\.(?:gif|png|cast)\b", readme)
            verified_checked.add("readme")
        else:
            raise AssertionError(f"unrecognized checked acceptance item: {text!r}")

    assert {"pretty-display.md", "scheduling.md", "completions", "json-contract.md"}.issubset(verified_checked)
