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
| Anything | ruff check, ruff format --check, full `mypy` (not a file subset), `test_layout_invariants.py` | [`verify_candidate.sh`](../../fix-issue/scripts/verify_candidate.sh), [environment.md, "Verifier environment"](../../fix-issue/references/environment.md) |
| Layout or routing geometry | An invariant test that fails at `$BASE` (check the test file out onto the base worktree and run it), a runtime validator, guard golden, topology validation, determinism | [tests-and-validators.md, Steps 4 and 5](../../fix-issue/references/tests-and-validators.md), [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md) |
| `layout/routing/` | Gate-coverage ratchet on Python 3.11 | [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md) |
| A new fixture or example | Guard golden, corpus digest, `gallery.yaml` row, glob-swept modules with `-k` | [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md), [writer-steps.md, "Generated-artifact gates"](../../fix-issue/references/writer-steps.md) |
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
  the bug. Ask for a gallery fixture that shows it.
- **Options and CLI** (if the PR adds one). A bad value should warn as a directive and error as a
  CLI flag. Check precedence too (`tests/test_options_parity.py`).
- **Chrome and CSS.** A PNG bakes colours and drops the `<style>` block, so it
  cannot show a cascade defect. Use the CI diff or a targeted test.
- **Playground and `edits/`** (if touched). Run `tests/test_playground_dom_contract.py` and
  the Playwright spec. Compare `check-edits` with `render --edits`, and an edit
  with the equivalent directive: each pair must agree.
- **The #2015 question** (only when the user asks about the planning
  strategy; delete this item when #2015 merges). Render the PR's new fixtures on the #2015 head with
  `--validate`, and diff the touched files against that branch. Expect textual
  conflicts and main-lag errors (features #2015 predates); neither is a
  finding. The finding to look for is a new iteration shape or a second
  decider ([blockers.md](blockers.md)).

## Tools to reuse

[`render_pairs.sh`](../../fix-issue/scripts/render_pairs.sh),
[`visual_preview.sh`](../../fix-issue/scripts/visual_preview.sh),
[`corpus_map.py`](../../fix-issue/scripts/corpus_map.py),
`scripts/build_render_diff.py`, and
[`probe_layout.py <mmd> --json`](../../nf-metro-stress-render/scripts/probe_layout.py). Each documents its own usage (`--help` or
`--self-test`), and [diagnosis.md](../../fix-issue/references/diagnosis.md)
covers the diagnostic tooling.
