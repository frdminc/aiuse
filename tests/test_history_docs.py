"""Contract test keeping docs/history-learning.md aligned with live code."""

from pathlib import Path

from aiuse.models import PaceProfile, Urgency, UseOrLoseAlert
from aiuse.report import _action_plan_line, _conserve_line, _forecast_fragment, _Style

ROOT = Path(__file__).resolve().parents[1]
DOC_PATH = ROOT / "docs" / "history-learning.md"
REPORT_PATH = ROOT / "src" / "aiuse" / "report.py"
HISTORY_PATH = ROOT / "src" / "aiuse" / "analysis" / "history.py"

STALE_MARKER = "blended with history"
RENDERED_HISTORY_MARKERS = ("hist n=", "(history n=", "(history-blended)")


def _make_alert(kind: str, *, learned_sample_count: int = 5) -> UseOrLoseAlert:
    return UseOrLoseAlert(
        urgency=Urgency.MEDIUM,
        provider="codex",
        account=None,
        window_label="Weekly",
        remaining_percent=80.0,
        days_until_reset=2.0,
        plan=None,
        message="pace note",
        source="tokscale",
        score=50.0,
        kind=kind,
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.2,
            pace_ratio=0.4,
            projected_used_fraction=0.4,
            projected_waste_fraction=0.6,
            projected_waste_usd=2.0,
            projected_exhaust_at=None,
            learned_sample_count=learned_sample_count,
        ),
    )


def test_history_learning_doc_drops_stale_marker_and_lists_live_markers() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")

    assert STALE_MARKER not in doc.lower()
    for marker in RENDERED_HISTORY_MARKERS:
        assert marker in doc, f"docs/history-learning.md missing rendered marker: {marker!r}"
    assert "carried_forward" in doc
    assert "## Sampler cadence carry-forward" in doc


def test_history_learning_doc_markers_match_report_source_and_renderer() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    report_src = REPORT_PATH.read_text(encoding="utf-8")

    for marker in RENDERED_HISTORY_MARKERS:
        assert marker in doc
        assert marker in report_src, f"src/aiuse/report.py no longer contains marker: {marker!r}"

    burn_alert = _make_alert("burn", learned_sample_count=5)
    conserve_alert = _make_alert("conserve", learned_sample_count=5)
    style = _Style(False)

    forecast_full = _forecast_fragment(burn_alert, compact=False)
    forecast_compact = _forecast_fragment(burn_alert, compact=True)
    conserve_line = _conserve_line(conserve_alert, style)
    action_line = _action_plan_line(burn_alert, style)

    assert "hist n=5" in forecast_full
    assert "hist n=" not in forecast_compact
    assert "(history n=5)" in conserve_line
    assert "(history-blended)" in action_line
    for rendered in (forecast_full, forecast_compact, conserve_line, action_line):
        assert STALE_MARKER not in rendered.lower()


def test_history_learning_doc_carried_forward_matches_history_module() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    history_src = HISTORY_PATH.read_text(encoding="utf-8")

    for token in ("carried_forward", "latest.json", "collected_at", "carry_max_age_seconds"):
        assert token in doc, f"docs/history-learning.md missing carry-forward term: {token!r}"
        assert token in history_src, f"src/aiuse/analysis/history.py missing carry-forward term: {token!r}"
    assert 'row["carried_forward"] = True' in history_src
    assert 'a.get("carried_forward")' in history_src
