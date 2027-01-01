# Codex / OpenAI credits: expiry countdown

The matrix `codex-credits` row is the Codex CLI `credits` balance, not the Platform API wallet. CodexBar reports a
remaining figure and no date, so by default the row reads `monthly grant, date unset` on a
ChatGPT Pro or Business plan (the API subscription benefit refills at renewal) and
`prepaid (no reset)` otherwise. Record the date yourself in the config to get a day
countdown.

The `codex` row's `N limit resets` tail (`codexResetCredits`, "Codex limit resets: N
available." in notes) counts Codex usage-limit resets. It is not money and not this
balance; before 2026-12-19 it read `N reset credits`.

## When do the credits lapse? (checked 2026-12-05)

- **ChatGPT Pro / Business API-credit benefit** (up to $500 a month; "API subscription
  benefit" in ChatGPT Settings → Billing): _monthly_. Unused credits expire at the end of
  the billing cycle and do not roll over, so the date is the plan's renewal day (ChatGPT
  Settings → Billing, "auto-renews on ..."). The first grant is prorated to the cycle end.
  [API credits for ChatGPT subscribers](https://developers.openai.com/api/docs/guides/chatgpt-api-credits).
  platform.openai.com → Billing → Credit grants shows `Expires -` for these, so the console
  is no source for the date.
- **Purchased credits** (ChatGPT flexible credits, prepaid API billing): expire **12 months
  from purchase** (180 days for purchases in Japan after 2026-11-13), no rollover; each
  purchase has its own date. [Using credits for flexible usage in
  ChatGPT](https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans),
  [prepaid API billing](https://help.openai.com/en/articles/8264644-setting-up-and-managing-prepaid-api-billing).
- **Promotions**: per the offer terms.

## Config

```toml
[credits.codex]
expires_at = "2026-12-16"   # static anchor: a plan renewal day, UTC midnight when date-only
repeat_months = 1           # default; 12 = yearly, 0 = one-off (purchased credits, promos)

[credits.codex."me@example.com"]   # optional per-account override
monthly_day = 3             # shorthand: only the day of the month is known
```

The date is written once and never needs editing for a monthly lapse: when `expires_at` has
passed, whole months are added (`repeat_months` at a time, counted from the configured date so
a 31st clamps to Feb 28 and returns to Mar 31; the time of day is kept) until the result is
in the future. With `repeat_months = 0` a past date is a one-off: a note says it has lapsed
and the row falls back to its default text. A fixed future `expires_at` wins over
`monthly_day`.

The row then reads `↓ 62.55 credits · expires in ~11d 8h` (`~` marks a date-only estimate;
the renewal time of day is unknown), recomputed on every render. Code:
`codex_credits_expiry` (`config.py`), `_apply_codex_credits_expiry`
(`collectors/codexbar.py`), `_prepaid_expiry_note` (`report.py`).

Open question: the code comment on the `codex-api-credits` window calls the Codex CLI
balance "OpenAI API prepaid credits"; whether CodexBar's figure is the subscription benefit,
purchased ChatGPT credits or both is not established, which is why both date kinds exist.

## Other static dates in the config (surveyed 2026-12-05)

Only a date that recurs should roll forward. The rest are one-offs, and rolling them would
hide a real lapse, so they stay fixed:

- `[credits.omp] expires_at` / `next_credit_at` (Claude API grant): a lapsed grant must drop
  the balance (`grant_expired`, fail-closed routing); rolling it would resurrect spent credit.
- `[[plans.<provider>.<account>.phases]] ends_at`: a one-time price change.
- `[[collectors.google_developer.welcome_credits]] expires`: a free-trial credit.
