"""Unit tests for ceiling/breakdown guards, determinism, and formatting."""

from __future__ import annotations

import math
import os
import subprocess
import sys
from fractions import Fraction
from typing import Any

import pytest

from aiuse.analysis.ceilings import (
    ceiling_binding_note,
    effective_remaining,
    split_ceiling,
    window_is_breakdown,
    window_is_ceiling,
)
from aiuse.models import QuotaWindow


def _win(label: str, window_id: str | None, remaining: float | None) -> QuotaWindow:
    return QuotaWindow(label=label, window_id=window_id, remaining_percent=remaining)


class _StubWindow:
    def __init__(self, label: Any, window_id: Any, remaining_value: Any) -> None:
        self.label = label
        self.window_id = window_id
        self._remaining_value = remaining_value

    def remaining(self) -> Any:
        return self._remaining_value


def test_split_ceiling_normal_binding_and_non_binding():
    total = _win("total", "primary", 29.0)
    auto = _win("auto", "secondary", 70.0)
    third = _win("third-party", "tertiary", 10.0)

    ceiling, sub_rows = split_ceiling("cursor", [total, auto, third])
    assert ceiling is total
    assert sub_rows == [auto, third]

    assert window_is_ceiling("cursor", "total") is True
    assert window_is_ceiling("cursor", "auto") is False
    assert window_is_ceiling("cursor", "third_party") is False
    assert window_is_breakdown("cursor", "auto") is True
    assert window_is_breakdown("cursor", "third_party") is True
    assert window_is_breakdown("cursor", "total") is False
    assert window_is_breakdown("cursor", "grok_bot") is False

    assert effective_remaining(auto, "cursor", [total, auto, third]) == (29.0, True)
    assert ceiling_binding_note(auto, "cursor", [total, auto, third]) == (
        "auto: own 70% left, capped by total at 29% — total binds"
    )
    assert effective_remaining(third, "cursor", [total, auto, third]) == (10.0, False)
    assert ceiling_binding_note(third, "cursor", [total, auto, third]) is None
    assert effective_remaining(total, "cursor", [total, auto, third]) == (29.0, False)
    assert ceiling_binding_note(total, "cursor", [total, auto, third]) is None


def test_split_ceiling_without_subrows_or_without_ceiling_or_unknown_provider():
    total = _win("total", "primary", 40.0)
    auto = _win("auto", "secondary", 70.0)
    third = _win("third-party", "tertiary", 20.0)

    assert split_ceiling("cursor", [total]) == (None, [total])
    assert split_ceiling("cursor", [auto, third]) == (None, [auto, third])
    assert split_ceiling("claude", [total, auto]) == (None, [total, auto])
    assert effective_remaining(auto, "cursor", [auto, third]) == (70.0, False)
    assert ceiling_binding_note(auto, "cursor", [auto, third]) is None


def test_split_ceiling_subrows_order_is_deterministic_and_last_wins():
    total = _win("total", "primary", 25.0)
    auto = _win("auto", "secondary", 70.0)
    third_first = _win("third-party", "tertiary", 10.0)
    third_last = _win("third-party", "tertiary", 15.0)

    ceiling_a, subs_a = split_ceiling("cursor", [third_first, auto, third_last, total])
    assert ceiling_a is total
    assert subs_a == [third_last, auto]

    ceiling_b, subs_b = split_ceiling("cursor", [auto, third_first, total])
    assert ceiling_b is total
    assert subs_b == [auto, third_first]

    script = (
        "from aiuse.analysis.ceilings import split_ceiling\n"
        "from aiuse.models import QuotaWindow\n"
        "ws = [\n"
        "    QuotaWindow(label='third-party', window_id='tertiary', remaining_percent=10.0),\n"
        "    QuotaWindow(label='auto', window_id='secondary', remaining_percent=70.0),\n"
        "    QuotaWindow(label='total', window_id='primary', remaining_percent=25.0),\n"
        "]\n"
        "_, subs = split_ceiling('cursor', ws)\n"
        "print(','.join(w.label for w in subs))\n"
    )
    for seed in ("0", "1", "42", "1337"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        out = subprocess.check_output([sys.executable, "-c", script], env=env, text=True, timeout=15)
        assert out.strip() == "third-party,auto"


def test_split_ceiling_equal_cap_and_missing_remaining():
    total = _win("total", "primary", 50.0)
    auto = _win("auto", "secondary", 50.0)
    assert effective_remaining(auto, "cursor", [total, auto]) == (50.0, False)
    assert ceiling_binding_note(auto, "cursor", [total, auto]) is None

    empty_auto = _win("auto", "secondary", None)
    assert effective_remaining(empty_auto, "cursor", [total, empty_auto]) == (None, False)
    assert ceiling_binding_note(empty_auto, "cursor", [total, empty_auto]) is None

    empty_total = _win("total", "primary", None)
    assert effective_remaining(auto, "cursor", [empty_total, auto]) == (50.0, False)
    assert ceiling_binding_note(auto, "cursor", [empty_total, auto]) is None


@pytest.mark.parametrize("bad", [None, "", 123, [], {}])
def test_non_str_unhashable_and_empty_provider_and_family(bad: Any):
    total = _win("total", "primary", 20.0)
    auto = _win("auto", "secondary", 70.0)

    assert window_is_ceiling(bad, "total") is False
    assert window_is_ceiling("cursor", bad) is False
    assert window_is_breakdown(bad, "auto") is False
    assert window_is_breakdown("cursor", bad) is False
    assert split_ceiling(bad, [total, auto]) == (None, [total, auto])
    assert effective_remaining(auto, bad, [total, auto]) == (70.0, False)
    assert ceiling_binding_note(auto, bad, [total, auto]) is None


@pytest.mark.parametrize("bad_windows", [None, "cursor", b"bytes", bytearray(b"raw"), memoryview(b"mv"), 42])
def test_invalid_windows_containers(bad_windows: Any):
    auto = _win("auto", "secondary", 70.0)

    assert split_ceiling("cursor", bad_windows) == (None, [])
    assert effective_remaining(auto, "cursor", bad_windows) == (70.0, False)
    assert ceiling_binding_note(auto, "cursor", bad_windows) is None


def test_generator_and_mixed_invalid_windows():
    class _MissingWindowId:
        label = "auto"

        def remaining(self) -> float:
            return 10.0

    total = _win("total", "primary", 20.0)
    auto = _win("auto", "secondary", 70.0)
    mixed: Any = [None, object(), _MissingWindowId(), total, auto]

    ceiling, subs = split_ceiling("cursor", (w for w in mixed))
    assert ceiling is total
    assert subs == [auto]

    non_match_ceiling, non_match_subs = split_ceiling("other", (w for w in [None, _MissingWindowId(), total, auto]))
    assert non_match_ceiling is None
    assert non_match_subs == [total, auto]


@pytest.mark.parametrize("bad_num", [True, False, float("nan"), float("inf"), float("-inf"), 10**400, "50", 1 + 2j])
def test_nonfinite_bool_overflow_and_nonreal_own_and_cap(bad_num: Any):
    valid_total = _win("total", "primary", 20.0)
    valid_auto = _win("auto", "secondary", 70.0)
    bad_auto: Any = _StubWindow("auto", "secondary", bad_num)
    bad_total: Any = _StubWindow("total", "primary", bad_num)

    assert effective_remaining(bad_auto, "cursor", [valid_total, bad_auto]) == (None, False)
    assert ceiling_binding_note(bad_auto, "cursor", [valid_total, bad_auto]) is None

    assert effective_remaining(valid_auto, "cursor", [bad_total, valid_auto]) == (70.0, False)
    assert ceiling_binding_note(valid_auto, "cursor", [bad_total, valid_auto]) is None


def test_negative_zero_normalized_and_fraction_supported():
    neg_zero_auto = _win("auto", "secondary", -0.0)
    pos_total = _win("total", "primary", 50.0)
    eff, binding = effective_remaining(neg_zero_auto, "cursor", [pos_total, neg_zero_auto])
    assert eff is not None and eff == 0.0
    assert math.copysign(1.0, eff) == 1.0
    assert binding is False

    neg_zero_total = _win("total", "primary", -0.0)
    eff_both, binding_both = effective_remaining(neg_zero_auto, "cursor", [neg_zero_total, neg_zero_auto])
    assert eff_both is not None and eff_both == 0.0
    assert math.copysign(1.0, eff_both) == 1.0
    assert binding_both is False

    pos_auto = _win("auto", "secondary", 50.0)
    eff_cap, binding_cap = effective_remaining(pos_auto, "cursor", [neg_zero_total, pos_auto])
    assert eff_cap is not None and eff_cap == 0.0
    assert math.copysign(1.0, eff_cap) == 1.0
    assert binding_cap is True
    note = ceiling_binding_note(pos_auto, "cursor", [neg_zero_total, pos_auto])
    assert note == "auto: own 50% left, capped by total at 0% — total binds"
    assert "-0%" not in note

    frac_auto: Any = _StubWindow("auto", "secondary", Fraction(141, 2))
    frac_total: Any = _StubWindow("total", "primary", Fraction(57, 2))
    assert effective_remaining(frac_auto, "cursor", [frac_total, frac_auto]) == (28.5, True)


def test_negative_finite_percentages_clamped_to_zero():
    from aiuse.models import AccountUsage
    from aiuse.report import _cursor_matrix_used_percent

    neg_auto = _win("auto", "secondary", -5.0)
    pos_total = _win("total", "primary", 50.0)
    eff_own, binding_own = effective_remaining(neg_auto, "cursor", [pos_total, neg_auto])
    assert eff_own is not None and eff_own == 0.0
    assert math.copysign(1.0, eff_own) == 1.0
    assert binding_own is False
    assert ceiling_binding_note(neg_auto, "cursor", [pos_total, neg_auto]) is None
    acc_own = AccountUsage(source="codexbar", provider="cursor", windows=[pos_total, neg_auto])
    assert _cursor_matrix_used_percent(acc_own, neg_auto, 100.0) == 100.0

    pos_auto = _win("auto", "secondary", 50.0)
    neg_total = _win("total", "primary", -5.0)
    eff_cap, binding_cap = effective_remaining(pos_auto, "cursor", [neg_total, pos_auto])
    assert eff_cap is not None and eff_cap == 0.0
    assert math.copysign(1.0, eff_cap) == 1.0
    assert binding_cap is True
    note_cap = ceiling_binding_note(pos_auto, "cursor", [neg_total, pos_auto])
    assert note_cap == "auto: own 50% left, capped by total at 0% — total binds"
    assert "-5%" not in note_cap and "-0%" not in note_cap
    acc_cap = AccountUsage(source="codexbar", provider="cursor", windows=[neg_total, pos_auto])
    assert _cursor_matrix_used_percent(acc_cap, pos_auto, 50.0) == 100.0

    deeper_neg_total = _win("total", "primary", -10.0)
    eff_both, binding_both = effective_remaining(neg_auto, "cursor", [deeper_neg_total, neg_auto])
    assert eff_both is not None and eff_both == 0.0
    assert math.copysign(1.0, eff_both) == 1.0
    assert binding_both is False
    assert ceiling_binding_note(neg_auto, "cursor", [deeper_neg_total, neg_auto]) is None

    neg_frac_auto: Any = _StubWindow("auto", "secondary", Fraction(-5, 2))
    eff_frac, binding_frac = effective_remaining(neg_frac_auto, "cursor", [pos_total, neg_frac_auto])
    assert eff_frac is not None and eff_frac == 0.0
    assert math.copysign(1.0, eff_frac) == 1.0
    assert binding_frac is False


def test_none_and_malformed_window_objects():
    class _MissingWindowId:
        label = "auto"

        def remaining(self) -> float:
            return 70.0

    class _NonCallableRemaining:
        label = "auto"
        window_id = "secondary"
        remaining = 70.0

    total = _win("total", "primary", 20.0)
    for bad_window in (None, object(), _MissingWindowId(), _NonCallableRemaining()):
        bad: Any = bad_window
        assert effective_remaining(bad, "cursor", [total]) == (None, False)
        assert ceiling_binding_note(bad, "cursor", [total]) is None


def test_ceiling_binding_note_sanitizes_control_chars_and_falls_back(monkeypatch: pytest.MonkeyPatch):
    total = _win("total", "primary", 20.0)
    noisy = _win("auto\n\r\tpool\x1b[31m\x7f  name", "secondary", 70.0)
    assert ceiling_binding_note(noisy, "cursor", [total, noisy]) == (
        "auto pool [31m name: own 70% left, capped by total at 20% — total binds"
    )

    blank_label = _win("\n\t\x00\x7f", "secondary", 70.0)
    assert ceiling_binding_note(blank_label, "cursor", [total, blank_label]) == (
        "window: own 70% left, capped by total at 20% — total binds"
    )

    non_str_label: Any = _StubWindow(123, "secondary", 70.0)
    assert ceiling_binding_note(non_str_label, "cursor", [total, non_str_label]) == (
        "window: own 70% left, capped by total at 20% — total binds"
    )

    class _NoLabel:
        def remaining(self) -> float:
            return 70.0

    monkeypatch.setattr("aiuse.analysis.ceilings.effective_remaining", lambda *_a: (20.0, True))
    no_label: Any = _NoLabel()
    assert ceiling_binding_note(no_label, "cursor", [total]) == (
        "window: own 70% left, capped by total at 20% — total binds"
    )
