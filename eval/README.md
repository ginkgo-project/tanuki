# Evaluation cases

The cases in `cases/` are the blind tests used to validate Ginkgo's agent
files (`REVIEWING.md` and the `ginkgo-code-review` skill). A model or
backend becomes Tanuki's default only if it catches at least as many rule
cases as the current one and raises no more findings on the control cases.

Each case is a directory with `change.diff`, `base` (the Ginkgo commit the
diff applies to) and, for rule cases, `expected.json`:

- `seed-*` (13): one rule violated by a synthetic edit at a real code site.
- `mined-*` (8): a bug that a later Ginkgo PR fixed, reintroduced; only the
  mined rules kept in `REVIEWING.md` (4 more were dropped as not needed).
- `rule-*` (3): the cases behind the review-round rules. The two
  `rule-sibling*` cases expect the SYCL copy of a fix to be flagged; the rule
  written for them was dropped, and other rules catch them.
- `neg-*` (8): the fix PRs themselves, as false-positive controls (no
  `expected.json`). They omit the PRs' tests, so missing-test findings on
  them are expected.

A rule case passes when a critical or important finding is in one of the
expected `files` and its path, rule ID or text matches the `words` regex,
as in the original scorer. Control cases count findings.

## Running

```sh
uv run tanuki eval --config CONFIG --cases eval/cases --rules-ref develop --out report.md
```

The configured repository must contain Ginkgo's history (all bases are on
Ginkgo's `develop`). Each case is one review with the configured model and
budget, so a full run costs at most 32 times `budget_per_review_usd`. Logs,
transcripts and findings go to `<state_dir>/eval/latest/<case>/`.
`--only NAME` (repeatable) runs single cases.

## Baseline

From the blind tests, with Haiku 5.5, the reviewer as Tanuki configures it
(`Read`, `Glob`, `Grep` only) and the current agent files (23 rules):

- all 13 seed and 8 mined cases caught; two of them (seed-config,
  mined-ppbranch) were judged by reading, because the finding sat on a
  neighbouring file;
- rule-restrict, rule-sibling and rule-sibling2 caught;
- 12 findings on the 8 control cases, none judged wrong: 6 missing-test
  findings, 2 true positives, 3 plausible and 1 minor suggestion.

Those runs showed the source at the base commit and asked for the text
format; Tanuki shows the PR's head and asks for JSON. The first `tanuki eval`
run is the baseline for later comparisons; its results are in
[docs/rollout.md](../docs/rollout.md).

`import_cases.py` rebuilt `cases/` from the blind-test patches.
