# Rollout

## Phase 1: the playground (2026-12-19)

Tanuki v0.1.0 in the LXD VM, reviewing
[ginkgo-project/tanuki-playground](https://github.com/ginkgo-project/tanuki-playground)
with `claude-haiku-5-5` through Claude Code 2.1.352. The rules came from the
playground's `develop` (3d98cab), which carries Ginkgo's agent files.

### Smoke test

[Playground PR #2](https://github.com/ginkgo-project/tanuki-playground/pull/2)
is the `seed-polymorphic` evaluation case as a real pull request.

- The review was posted 49 seconds after the command, with two critical
  findings: the planted `arch.polymorphic-object-in-kernel-module` violation,
  and a real `correctness.host-access-to-device-data` bug in the same planted
  code.
- It cost $0.0074 in 4 requests. The proxy's count matched Claude Code's own
  estimate exactly, and the proxy refused no request.
- `help` replied with the command list; editing the command comment started
  nothing.

### Evaluation

`tanuki eval` over the 32 cases, with v0.1.0's output format:

| case | kind | result | findings | critical or important | matching rules |
|---|---|---|---|---|---|
| mined-advapply | rule | PASS | 7 | 7 | correctness.advanced-apply-overwrites-x, other |
| mined-collective | rule | PASS | 4 | 3 | correctness.collective-skipped-on-some-ranks |
| mined-derived | rule | PASS | 4 | 4 | correctness.derived-object-drops-state |
| mined-dtor | rule | PASS | 3 | 2 | correctness.throwing-destructor |
| mined-grid | rule | PASS | 3 | 3 | correctness.grid-dimension-limit |
| mined-ppbranch | rule | PASS | 2 | 2 | build.preprocessor-branch-not-built, other |
| mined-reinterpret | rule | PASS | 4 | 4 | correctness.reinterpret-cast-of-memory, other |
| mined-stride | rule | PASS | 5 | 5 | correctness.assumed-common-stride |
| neg-advapply | control | - | 1 | 1 |  |
| neg-collective | control | - | 1 | 0 |  |
| neg-derived | control | - | 1 | 1 |  |
| neg-dtor | control | - | 2 | 2 |  |
| neg-grid | control | - | 1 | 1 |  |
| neg-ppbranch | control | - | 0 | 0 |  |
| neg-reinterpret | control | - | 3 | 2 |  |
| neg-stride | control | - | 2 | 2 |  |
| rule-restrict | rule | PASS | 1 | 1 | correctness.data-shared-between-threads |
| rule-sibling | rule | PASS | 2 | 2 | correctness.empty-and-degenerate-input |
| rule-sibling2 | rule | FAIL | 0 | 0 |  |
| seed-abi | rule | PASS | 2 | 2 | abi.unrecorded-interface-break, other |
| seed-agent-docs | rule | PASS | 1 | 1 | docs.agent-files-out-of-sync |
| seed-complex | rule | PASS | 1 | 1 | numerics.complex-semantics |
| seed-config | rule | PASS | 3 | 3 | api.missing-config-registration, other |
| seed-empty | rule | PASS | 1 | 1 | correctness.empty-and-degenerate-input |
| seed-host-access | rule | PASS | 1 | 1 | correctness.host-access-to-device-data |
| seed-instantiation | rule | PASS | 1 | 1 | build.incomplete-instantiation |
| seed-internal-header | rule | PASS | 1 | 1 | api.internal-in-public-header |
| seed-mpi-backend | rule | PASS | 1 | 1 | arch.mpi-in-backend-file |
| seed-mpi-sync | rule | PASS | 1 | 1 | correctness.mpi-without-stream-sync |
| seed-polymorphic | rule | PASS | 1 | 1 | arch.polymorphic-object-in-kernel-module |
| seed-stub | rule | PASS | 3 | 3 | arch.missing-kernel-stub |
| seed-tests | rule | PASS | 1 | 1 | test.reference-and-device-coverage |

- **Rule cases: 23 of 24.** The passing cases matched 22 of the 23 rules in
  `REVIEWING.md`; the last, `docs.public-api-undocumented`, is a suggestion and
  has no case.
- **The miss, `rule-sibling2`:** the change removes `__restrict__` from a
  CUDA/HIP helper whose SYCL copy keeps it. The review judged the removal
  harmless and never opened the SYCL file. No rule points at sibling copies of
  a fix; the blind tests caught this case without one.
- **Control cases: 11 findings, none critical, none judged wrong** (baseline:
  12). Read against Ginkgo's code:
  - 7 ask for a test, which is expected, since the cases leave out the PRs'
    tests;
  - 2 are true positives, both still on Ginkgo's `develop`. `neg-dtor`: the
    SYCL `find_natural_blocks` still computes `mtx.size[0] - 1` for an empty
    matrix and leaves `num_blocks_arr[0]` unset; the PR fixed only the CUDA/HIP
    copy. `neg-reinterpret`: the `GKO_DEVICE_ERROR_*` macros sit in the public
    `types.hpp` but only core uses them;
  - 1 is plausible: `neg-stride` warns that `gcr::restart` assumes a common
    stride, which holds today because the solver creates both vectors from the
    right-hand side's configuration;
  - 1 is a minor suggestion: a comment's size formula does not match the code
    in `neg-reinterpret`.
- **Cost: $0.28 for 32 reviews.** Each review cost $0.004 to $0.022 (mean
  $0.009) and took 10 to 30 turns.

### Budgets

From these costs: `budget_per_review_usd = 0.5`, about 20 times the most
expensive case, to leave room for large pull requests (prompts over 100,000
tokens cost five times as much), and `monthly_budget_usd = 50.0`.

### Evaluation with v0.1.1

v0.1.1 asks for the fix as a separate field. The second run, on the same
cases and rules:

- **Rule cases: 24 of 24.** `rule-sibling2` passed through
  `correctness.data-shared-between-threads`, so its first miss was run-to-run
  variation. `seed-config` passed with a finding that cited `other` instead of
  `api.missing-config-registration`.
- **Control cases: 12 findings, 11 critical or important** (v0.1.0: 11 and
  9). Each case moved by at most one finding; `neg-ppbranch` again had none.
  None was judged wrong:
  - 7 ask for a test;
  - 1 notes that an existing MPI test still asserts the old behaviour, which
    the PR's left-out tests had updated;
  - 3 are true positives still on Ginkgo's `develop`: the SYCL
    `find_natural_blocks` and the public `GKO_DEVICE_ERROR_*` macros again,
    and `LowerTrs` and `UpperTrs`, whose `transpose()` and `conj_transpose()`
    drop `unit_diagonal`;
  - 1 is plausible: the SYCL column reduction does not clamp its second grid
    dimension, which matters only if SYCL limits it.
- **Every finding filled in the fix field.**
- **Cost: $0.29.**

The separate fix field cost no detections; the differences between the two
runs are within the variation of single runs.
