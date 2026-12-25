def test_antigravity_paseo_labels_map_to_pool_families() -> None:
    """Paseo's wording must not drop a window into the "default" family."""
    from aiuse.analysis.selfdescribe import pool_family_id
    from aiuse.collectors.paseo import _label

    for raw, family in (
        ("Claude and GPT · Weekly", "claude_gpt"),
        ("Gemini · Weekly", "gemini"),
        ("Gemini 4 Argon · Weekly", "gemini_argon"),
    ):
        label = _label("antigravity", "weekly", raw)
        assert pool_family_id("antigravity", label) == family, label
