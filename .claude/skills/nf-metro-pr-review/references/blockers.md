# What blocks an nf-metro PR, and what to eyeball

Most of these rules have a home elsewhere in the repo. This file links to each
home and adds only what a reviewer needs on top: how to apply the rule to
someone else's diff.

## Blockers

| Rule | Home | Reviewer's addition |
|---|---|---|
| Plan-time from stated inputs, no iteration or repair in any form, one owner per decision, both copies of a rule fixed, no heuristic on code with a `removed_by` owner | [coordinator.md, "Planned and legacy layout code"](../../fix-issue/references/coordinator.md) | See "Applying the planning rules" below. |
| Render-time patch where a plan-time fix exists needs a concrete blocker | [diagnosis.md, Classify](../../fix-issue/references/diagnosis.md) | "Simpler" or "it renders clean" in the PR description is not a blocker. |
| Station-as-elbow | [AGENTS.md](../../../../AGENTS.md) | Check every new or moved perpendicular port. |
| Reproducer edited to dodge an engine bug | [diagnosis.md, frozen evidence](../../fix-issue/references/diagnosis.md) | This covers a PR that "fixes" a fixture by changing its `.mmd`. |
| Generated artifacts edited by hand, goldens churned beyond the intended fixtures | [gate-ratchet.md](../../fix-issue/references/gate-ratchet.md) | `git log -p` the artifact: was it regenerated or typed? |
| xfail as an escape hatch, deleted checks | [regression-locks.md](../../fix-issue/references/regression-locks.md) | |
| Ratchet baseline raised; a new one-sided LR/RL or TB/BT branch instead of `AxisFrame` | [CONTRACT.md, TB policy](../../../../src/nf_metro/layout/CONTRACT.md) | The ratchet tests' docstrings name the sanctioned helper to ask for. |
| Anchor moved or live geometry read in a content-placement phase | [CONTRACT.md, "Anchor invariant" and "Content-placement purity"](../../../../src/nf_metro/layout/CONTRACT.md) | |
| Set iteration or `next(iter(...))` choosing geometry | [determinism.mdx](../../../../docs/dev/determinism.mdx) | |
| Fallout deferred to a follow-up instead of fixed in the PR | [scope-discipline.md, "The snowball checkpoint"](../../fix-issue/references/scope-discipline.md) | Applies to our own PRs. For an outside contributor, ask for bounded fallout, not our backlog. |

Not written down elsewhere in the repo:

- **Hand-formed corners.** Mutating `rp.points` line by line, or sizing a
  corner radius anywhere but `corner_radii` (`routing/corners.py`), instead of
  using the corner machinery (`build_concentric_bundle`) is a blocker. Curves must be correct by
  construction.
- **Tightening a live Tier-A guard without a fuzz abort-rate measurement.** A
  clean corpus does not prove novel input won't abort. The strict bar belongs
  in a corpus-wide test instead.
- **History-narrating comments, docstrings, test names and living docs**
  ("as before", "no longer", "previously", "renamed from",
  `test_the_defaults_render_as_before`). They mean nothing to a reader who
  never saw the old code.
- **Committed planning or design-scratch docs.**

## Applying the planning rules to a diff

The coordinator block is written for fix authors. A reviewer has to find the
same shapes in code someone else wrote, often under friendlier names:

- **The five shapes to look for:** a retry or fallback ladder; a look-ahead on a
  copy; refuse-if-a-later-pass-would-break-it; a rule fitted to reproduce a
  repair pass's output; and a later pass overriding a planned decision. A
  "what would X have been without Y" helper that undoes an earlier decision
  and works it out again belongs to this family.
- **Classify each one** as new, extending main's pattern to more cases, or
  pre-existing and merely touched (`git show $BASE:<file>`). New is a blocker.
  Extended deserves a plain note. Pre-existing goes on our own removal list, not
  the author's.
- **Check where it sits.** Layout and routing are strict. In chrome placement
  (legend, logo) and the post-render `edits/` layer, a single deterministic
  fallback step or a bounded search over a pure function is milder. Name it
  anyway.
- **Watch the fixes you ask for.** A review comment asking for a bug fix can
  invite a render-time re-layout. Point the author at the existing plan-time
  rule the directive path already uses.
- **The guard test.** `tests/test_layout_iteration_guard.py` catches the
  shapes its AST can see. Its allowlist may only shrink: an added row or a
  raised ceiling is a blocker, and a PR that deletes legacy code lowers the
  ceiling in the same PR. Shapes the AST cannot see need reading.

## Changed renders

Classify every changed render as improvement, neutral or detrimental, using
[pr-chain-vet, Step 8](../../pr-chain-vet/SKILL.md) and
[visual-review.md](../../fix-issue/references/visual-review.md). Open every
one, not just the biggest deltas. The bar is "no example got worse", not
"identical to main", because main can be the defective side.

These hard invariants are not listed in those files. A render that breaks one
is detrimental, whatever it gains elsewhere:

- bundle line order is preserved across a section boundary;
- no planned lane swap partway along a straight run;
- one line never takes two lanes of one same-direction bundle, and two branches
  of one line never share a grid row;
- never route across a section to reach its far-side port;
- every direction change is a formed curve with a full-radius runway, but
  without over-reserving; a single line keeps the base radius;
- opposite-direction runs are separate, visibly distinct bundles;
- bundles stay together until a detour forces the split;
- a station pill spans every line that stops there, and no line passes through
  a station it does not stop at;
- bypasses move by whole grid units, and a bypass helper is an ordinary peer
  station in its column.

Over-the-top routing is fine when the wider layout makes sense.

## Conventions worth a comment

These are repo-specific, but not blockers:

- **One decision, one place.** A rule computed separately by layout and render
  (or by render and `edits/`) will drift. Ask for it to be computed once and
  stored on the plan.
- **Options.** Each option is one `LayoutOption` in `options.py`
  (`tests/test_options_parity.py`). `LayoutOption(choices=...)` already
  validates values, and overrides arrive through `setattr`, so do not claim
  mypy would catch a bad value without checking the mypy config.
- **Inter-phase state.** Every `graph._*` field must be registered
  (`tests/test_phase_state_registry.py`).
- **Post-render only.** `src/nf_metro/edits/` must never change engine
  layout.
- **Downstream readers.** A claim that a value is "only used for X" needs a
  check of what downstream stages actually read.
- **Commodity libraries** over hand-rolled code, and superseded constructs
  deleted rather than layered over.
