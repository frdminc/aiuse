"""Contract tests keeping docs/provider-identity.md in sync with live PR #98 values."""

from __future__ import annotations

from pathlib import Path

from aiuse.analysis.pace import POOL_SCOPE_LABELS, matrix_pool_scope
from aiuse.models import provider_display_name
from aiuse.report import _FUNDING_BALANCE, _FUNDING_SPEND, _MatrixRow, _pair_openai_funding

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "provider-identity.md"


def _derived_provider_rows(text: str) -> dict[str, tuple[str, str]]:
    """Return {canonical_id: (display_cell, scope_cell)} from the derived-providers table."""
    section_header = "## Providers derived from another vendor's row"
    assert section_header in text
    after = text.split(section_header, 1)[1]
    rows: dict[str, tuple[str, str]] = {}
    for line in after.splitlines():
        if line.startswith("## "):
            break
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 5 or cells[0] in ("Canonical id", "") or set(cells[0]) <= {"-"}:
            continue
        canonical_id = cells[0].strip("`")
        rows[canonical_id] = (cells[1], cells[4])
    return rows


def test_derived_provider_table_matches_live_display_names_and_scopes() -> None:
    text = DOC.read_text(encoding="utf-8")
    rows = _derived_provider_rows(text)

    for pid in ("omp", "pi", "codex"):
        assert pid in rows
        assert rows[pid][0] == f"`{provider_display_name(pid)}`"

    omp_scope = matrix_pool_scope("", provider="omp")
    pi_scope = POOL_SCOPE_LABELS["pi_codex_api"]
    codex_scope = matrix_pool_scope("", provider="codex")
    codex_api_scope = POOL_SCOPE_LABELS["codex_openai_api"]

    assert omp_scope == POOL_SCOPE_LABELS["omp_claude"]
    assert pi_scope == matrix_pool_scope("", provider="pi")
    assert rows["omp"][1] == f"`{omp_scope}` / `omp_claude`"
    assert rows["pi"][1] == f"`{pi_scope}` / `pi_codex_api`"
    assert rows["codex"][1] == f"`{codex_scope}` / `—`; API credits `{codex_api_scope}` / `codex_openai_api`"

    assert "`—` / `pi_codex_api`" not in text
    assert "`openai-api` / `codex_openai_api`" not in text


def test_openai_funding_pairing_constants_and_behavior_match_doc() -> None:
    text = DOC.read_text(encoding="utf-8")

    assert _FUNDING_SPEND == POOL_SCOPE_LABELS["pi_codex_api"] == matrix_pool_scope("", provider="pi")
    assert _FUNDING_BALANCE == POOL_SCOPE_LABELS["codex_openai_api"]

    pi_display = provider_display_name("pi")
    codex_display = provider_display_name("codex")
    bal = _MatrixRow(
        sort_key=(0,),
        band=0,
        queue_score=None,
        service=codex_display,
        account="you",
        account_full="you@example.com",
        scope=_FUNDING_BALANCE,
        note="↓ 0 credits",
    )
    sp = _MatrixRow(
        sort_key=(1,),
        band=1,
        queue_score=None,
        service=pi_display,
        account="CodexBar",
        account_full="CodexBar",
        scope=_FUNDING_SPEND,
        note="200u",
    )
    rows = [bal, sp]
    _pair_openai_funding(rows)

    assert rows == [sp, bal]
    assert sp.account == "—"
    assert bal.service == sp.service == pi_display
    assert sp.note == f"200u · same funds as {_FUNDING_BALANCE}"
    assert bal.note == f"↓ 0 credits · same funds as {_FUNDING_SPEND}"

    unpaired_sp = _MatrixRow(
        sort_key=(1,),
        band=1,
        queue_score=None,
        service=pi_display,
        account="CodexBar",
        account_full="codexbar",
        scope=_FUNDING_SPEND,
    )
    unpaired_sp2 = _MatrixRow(
        sort_key=(2,),
        band=1,
        queue_score=None,
        service=pi_display,
        account="other",
        account_full="other",
        scope=_FUNDING_SPEND,
    )
    unpaired_rows = [unpaired_sp, unpaired_sp2]
    _pair_openai_funding(unpaired_rows)
    assert unpaired_sp.account == "—"
    assert unpaired_sp.tail_note is None

    for required in (
        "_pair_openai_funding",
        f"`POOL={pi_display}`",
        "`ACCT=CodexBar`",
        f"`same funds as {_FUNDING_SPEND}`",
        f"`same funds as {_FUNDING_BALANCE}`",
        "`provider`",
        "`vendor`",
        "`pool_id`",
        "`pool_family`",
        "`window_id`",
    ):
        assert required in text
