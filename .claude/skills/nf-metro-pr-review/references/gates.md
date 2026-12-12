# Gates a PR owes

The gates themselves are defined by fix-issue. This file maps change types to
them and adds what is different when you review rather than author.

## Start from what CI proved

`gh pr checks <N>` lists every job. Check that each one ran on the current head
SHA and that the head commit is not a skip-ci commit. In a fail-fast matrix,
one red job with the rest cancelled usually means a single real failure. CI
runs the full suite, so locally you run only:

- gates CI does not run, such as rendering touched fixtures with `--validate`,
  which matters because `_VALIDATE_DEFAULT = False`;
- everything your own suggestion blocks touch, on a scratch branch.

When asked "did we run everything fix-issue would?", answer with a table: each
gate, then head-SHA CI, then your scratch branch. Close any gap before saying
yes.

## Which gates, by change type

| Change touches | Gates | Home |
|---|---|---|
| Anything | ruff check, ruff format --check, full `mypy` (not a file subset), `test_layout_invariants.py` and its corpus checks (`test_corpus_sweep.py --corpus-check test_layout_invariants`) | [`verify_candidate.sh`](../../fix-issue/scripts/verify_candidate.sh), [environment.md, "Verifier environment"](../../fix-issue/references/environment.md) |
| Layout or routing geometry | An invariant test that fails at `$BASE` (check the test file out onto the base worktree and run it), a runtime validator, guard golden, topology validation, determinism | [tests-and-validators.md, Steps 4 and 5](../../fix-issue/references/tests-and-validators.md), [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md) |
| `layout/routing/` | Gate-coverage ratchet on Python 3.11 | [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md) |
| A new fixture or example | Guard golden, corpus digest, an entry in the render-diff, glob-swept modules with `-k` | [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md), [writer-steps.md, "Generated-artifact gates"](../../fix-issue/references/writer-steps.md) |
| Parser model, shared orchestration | The full suite: confirm the head-SHA CI run covered it, rather than rerunning it locally | [writer-steps.md, Step 7](../../fix-issue/references/writer-steps.md) |
| Any visual change | CI render-diff with a verdict per changed stem; evidence for "fixed" | [visual-review.md](../../fix-issue/references/visual-review.md) |

## Review-only checks

- **Byte-identity claims.** Extract the base with
  `git archive $BASE src | tar -x -C <dir>`. Render the same inputs with
  `PYTHONPATH=<base>/src` and `PYTHONPATH=<head>/src` into two directories,
  then `diff -rq` them. Cover every `examples/*.mmd`, a topology sample, and
  variants for each option or output mode the PR touches (for example
  `--format html`, `--animate`, `--bare`, dark mode).
- **A clean render-diff on a fix** is not success if the corpus has no case of
  the bug. Ask for a committed fixture that shows it; the diff renders every
  `.mmd` under `examples/` and `tests/fixtures/`.
- **Options and CLI** (if the PR adds one). A bad value should warn as a directive and error as a
  CLI flag. Check precedence too (`tests/test_options_parity.py`).
- **Chrome and CSS.** A PNG bakes colours and drops the `<style>` block, so it
  cannot show a cascade defect. Use the CI diff or a targeted test.
- **Playground and `edits/`** (if touched). Run `tests/test_playground_dom_contract.py` and
  the Playwright spec. Compare `check-edits` with `render --edits`, and an edit
  with the equivalent directive: each pair must agree.
- **Planned and legacy code** (any diff under `layout/` or `render/`). Apply
  [coordinator.md, "Planned and legacy layout code"](../../fix-issue/references/coordinator.md).
  For each function the PR changes, grep its name in
  `tests/data/layout_iteration_allowlist.json` and look for `LEGACY` or
  `COMPATIBILITY` beside it, then look for the same rule in mirrored passes
  and under `layout/inactive/`. Findings: a rule fixed in one copy with no
  reason in the PR body; a heuristic added to code with a `removed_by` owner;
  a planned piece left complete but not activated, with no #2094 record of
  the activation as the next planning PR; an allowlist row added or a ceiling
  raised (`tests/test_layout_iteration_guard.py`); live code importing from
  `layout/inactive/`.

## Tools to reuse

[`render_pairs.sh`](../../fix-issue/scripts/render_pairs.sh),
[`visual_preview.sh`](../../fix-issue/scripts/visual_preview.sh),
[`corpus_map.py`](../../fix-issue/scripts/corpus_map.py),
`scripts/build_render_diff.py`, and
[`probe_layout.py <mmd> --json`](../../nf-metro-stress-render/scripts/probe_layout.py). Each documents its own usage (`--help` or
`--self-test`), and [diagnosis.md](../../fix-issue/references/diagnosis.md)
covers the diagnostic tooling.
