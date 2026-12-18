---
name: planning-step
description: Temporary, nf-metro only. Take the next open step of the layout planning plan in issue #2094 and land it on main as one small PR that activates the planned decision and deletes its legacy twin, using fix-issue's coordinator, agents and gates. Use when the user says "run the next planning step", "take the next #2094 chunk", "do the next step of the plan", "continue the planning work", "next Track A/B step", or names a #2094 step id (B1, 7rp-2, 7go-1m and so on). Not for a filed bug (`fix-issue`) or a bad render with no issue (`nf-metro-layout-fix`). Delete this skill when #2094 has no open steps.
---

# Planning step

**Temporary.** Delete this directory and its row in `.claude/skills/README.md`
in the PR that ticks the last open step of #2094.

This skill takes the next chunk of the #2094 plan, not an issue, and lands it
on `main` as one small PR. It is fix-issue with a different input. Everything
fix-issue says applies unless this file says otherwise: the tier table and
agent types, the worker brief template and contract, one writer with
independent readers, the two mandatory review gates, cost discipline, pause
and resume, push, merge and cleanup. Load fix-issue's
[`SKILL.md`](../fix-issue/SKILL.md) and its coordinator references first, and
follow "Planned and legacy layout code" in
[`coordinator.md`](../fix-issue/references/coordinator.md).

#2094 is the source of truth for the order, the bars, the verification tiers
and the process rules. Do not restate them in briefs; name the section.

Urgent fixes go to `main` through fix-issue and never wait for a planning step.

## Paths

| What | Where |
|---|---|
| Worktree | `~/projects/nf-metro-plan-<step-id>` off latest `origin/main`, `--no-track` |
| Branch | `plan/2094-<step-id>-<slug>` |
| Durable notes, ledger, `RESUME.md` | `~/nf-metro-scratch/2094/<step-id>/` |

## Step 0: Pick the step

Brief a LIGHT `fix-issue-investigator` to read #2094's body and its latest
comments, open PRs and `git worktree list`, and return:

- any activation recorded in "Current position" as the next planning PR.
  That goes first, and nothing jumps ahead of it;
- otherwise the first open step in #2094's order whose prerequisites have
  merged and that no open PR, worktree or claim comment already holds. Until
  B1 is ticked, B1 is that step;
- the step's binding text: the archive line or #2171 gate conditions it names;
- what it activates, from the "Inactive planning code" list, and what it
  deletes, from the "Legacy still live" list and the allowlist rows whose
  `removed_by` names it;
- whether a design round is owed.

Present the step to the user in a few lines and wait, unless autonomous work
is pre-authorised. Claim it with a one-line comment on #2094 naming the step
id and branch.

## Step 1: Stop for a ruling when one is needed

Stop and ask the maintainer, one question at a time, in the form
fix-issue's "Asking the user to decide" sets (several open questions with
renders go on one `decision-page` instead), when:

- #2094 says the step needs a design round or a gate before any writer, and
  none has passed. Run the round read-only: a HIGH `fix-issue-diagnostician`
  writes the design as a comment on the owning issue, a HIGH
  `fix-issue-reviewer` gates it, then the maintainer rules. No writer starts
  before that;
- the step hits a hard stop in #2094's "Process rules" (a new planner, record
  kind, render or observation stage, or clearance cycle), or a falsifying test
  says rewrite;
- the step would delete planner code, or a planned piece has no activating
  step;
- a curated render changes.

## Step 2: B1 and other no-source steps

B1 changes no source. A MID investigator runs every family witness and open
`bug` repro on `main`, and returns what is fixed, what is left keyed by
pipeline stage, an owner step for each `unassigned` allowlist row, and a
verdict for each definition reached only from tests: planned-inactive with
its activating step, or legacy with its deleting step. The coordinator then
closes what is fixed, rewrites Track B, and fills both #2094 lists. If B1
finds planned-inactive code, the next step is one byte-identical PR that
moves it under `layout/inactive/` and adds the import test.

## Step 3: Diagnose, then write

Brief the HIGH diagnostician with the step's binding text. Before any writer
starts it returns the planned decision to switch on, the legacy twin to
delete, and every test that names the removed code with a verdict each:
delete, rewrite or keep. Then the post-diagnosis gate.

The writer brief carries these rules on top of fix-issue's:

- **Land active.** The PR switches the live path to the planned decision and
  deletes its legacy twin together. If the deletion would pass the snowball
  brake in #2094's "Process rules", land the activation green and make the
  deletion the very next PR. Record it in "Current position"; nothing goes
  before it.
- **Inactive code moves, it is not deleted.** On activation, `git mv` the
  module out of `layout/inactive/` and wire it in. Never delete planned code
  for being inactive.
- **New inactive code** lands under `layout/inactive/` with one test that
  compares its record with the legacy decision on the curated corpus, in the
  style of `tests/cohort_shadow_oracle.py`. Prefer landing a record with its
  first reader.
- **Check the rule on the plan.** When the step moves a drawing rule's
  decision onto a plan, check that rule on the record under `validate`
  before its seal, naming the rule by its #2094 number, the way
  `seam_order_breaches` checks rule 5. Accept exactly what the record
  excuses, such as a recorded crossing. The drawn check stays as a backstop.
- **Count the rule kernel's trigger.** If the step writes a decision as
  candidates filtered by hard rules and then ranked in order, say so in the
  PR body and add one to the count in #2094 Q3 (the deferred rule kernel)
  at tie-off: its trigger is the third such step.
- **Remove the allowlist rows** the PR deletes and lower the ceiling in
  `tests/test_layout_iteration_guard.py` in the same PR. Remove the strict
  xfail of any witness the step fixes.

Fallout follows #2094's rule: fix what the step causes; a defect it did not
cause and no published render shows goes to its owner in Track B. Random and
fuzz-generated maps are outside the acceptance corpus: sweep or review them
only when the user asks for it in the session.

## Step 4: Gates

All of fix-issue's gates, including the `pinin4fjords:simplify` pass on every
step, the CI render diff and HIGH visual review of every changed render.
Then, from #2094's "Verification":

- no separate corpus sweep: CI's render diff and corpus-sweep tests cover the
  acceptance corpus (see AGENTS.md) on the pushed SHA. Run beyond CI only what
  a decision needs (fix-issue's cost discipline in
  `fix-issue/references/coordinator.md`);
- the iteration guard passes at the lowered ceiling, and no ceiling rose;
- the inactive import test passes;
- a step that changes how any map draws shows it in the render diff before
  merge approval is asked for. If the diff is empty, commit a fixture that
  shows the change and no other known defect (fix-issue's visual-review
  rules).

The PR body uses fix-issue's template with `Refs #2094`, not a closing
keyword, plus the step id, what it activates and deletes, the ceilings before
and after, and the render-diff and abort-count delta.

## Step 5: Tie-off

The maintainer approves every merge. After it, update #2094's body: tick the
step; set "Current position" to the merge SHA on `main` and the next step,
or the pending activation; take the scoreboard on `main`; update "Inactive
planning code" and "Legacy still live". A new debt goes on the issue that
owns it with a one-line pointer in #2094. Keep the body under its stated
size cap. Then clean up as fix-issue Step 12.
