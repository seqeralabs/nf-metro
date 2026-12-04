---
name: nf-metro-pr-review
description: Adversarial review of an nf-metro pull request (someone else's or our own) ending in a verified, concise GitHub review posted through the API with inline suggestion blocks. Use whenever the user asks to review, critique, sanity-check or "give adversarial review on" an nf-metro PR, wants review comments drafted or posted on one, asks whether a PR is safe to merge or goes against the layout planning strategy, or runs /simplify on a PR URL. Covers checking out the PR head in a worktree, turning each of the PR's claims into a test, parallel reuse/quality/efficiency/adversarial reviewers, the nf-metro blocker list (iteration/repair shapes, render-time patches, determinism, station-as-elbow, generated-artifact edits), the gate matrix per change type, verifying every finding before it reaches the review, and writing comments that say what to change and why. For driving our own stacked chain to merge use `pr-chain-vet`; for fixing an issue use `fix-issue`.
---

# Adversarial review of an nf-metro PR

The output is a GitHub review that a busy maintainer would be glad to receive:
few comments, each one true, each one saying what to change and why, posted
against the PR's head SHA. Getting there takes two attitudes held at once.

**Attack the PR.** Assume the description overclaims. "Nothing changes for
existing maps", "byte-identical", "covered by tests", "no performance cost":
each is a claim to test, not a fact to repeat. Look for the input that breaks
the feature, the edge the tests skip, the place layout and render can disagree.

**Attack your own findings just as hard.** Review agents overclaim in the same
confident voice as their real findings. In the review this skill was distilled
from, three of ten drafted points died on verification: a "mypy would catch
this" claim that the repo's mypy config cannot deliver, a 60x overstated
timing, and a "private import" complaint about a pattern main already had. A
finding you have not reproduced is a question at most; a suggestion block you
have not applied and tested does not get posted.

Conventions: checkout at `~/projects/nf-metro`, upstream `seqeralabs/nf-metro`,
env via `source ~/.local/bin/mm-activate nf-metro` with
`PYTHONPATH=<worktree>/src` (not an editable install). Never run the full
pytest suite locally; name test files, use `-k`, cap at `-n 4`.

## Step 1: Set up against the true base

```bash
gh pr view <N> --json title,body,author,headRefName,headRefOid,baseRefName,files,commits
git -C ~/projects/nf-metro fetch origin main pull/<N>/head:pr-<N>-review
git -C ~/projects/nf-metro worktree add ~/projects/nf-metro-pr<N>-review pr-<N>-review
BASE=$(git -C ~/projects/nf-metro-pr<N>-review merge-base HEAD origin/main)
git -C ~/projects/nf-metro-pr<N>-review diff $BASE HEAD > <scratch>/pr<N>.diff
gh pr checks <N>
```

- Diff and compare against the **merge-base**, not the local main checkout,
  which is often detached at an old commit. Before/after renders use the
  merge-base too.
- Note who wrote it. On an outside contributor's PR, nothing gets pushed to
  their branch without the user's say-so; fixes travel as suggestion blocks.
- List the PR description's claims. Each becomes a check in Step 3.
- Take subsystem facts from `origin/main`'s `CLAUDE.md` and the `docs/dev/`
  deep dive for each touched subsystem, not from memory.

## Step 2: Fan out the reviewers in one turn

Briefs are in [reviewer-briefs.md](references/reviewer-briefs.md):

- **The `pinin4fjords:simplify` review phases** for reuse, quality and
  efficiency, with an nf-metro focus. Do not run its apply phase on someone
  else's PR.
- **One adversarial correctness agent.** It tries to break every claim with
  repro `.mmd` files and renders, byte-diffs the corpus against the base,
  probes edge values and runs the touched test modules.

Put the user's own focus, if they gave one, into every brief.

## Step 3: Check the PR against the blockers and the strategy

While the reviewers run, read the diff yourself against
[blockers.md](references/blockers.md). Most often missed: iteration or repair
under a friendly name, render-time patches, a second decider for something
already owned, and set-order-dependent geometry. For every loop, fallback or
"what if" computation the PR adds or extends, note which of the five shapes it
matches.

Place each finding in one of three cases, because they lead to different
comments:
- **New:** block it, or ask for a change.
- **Extends an existing pattern to more cases:** say so plainly, usually as a
  non-blocking note.
- **Pre-existing and merely touched:** not the contributor's job; it goes on
  our own removal list. Asking an outside contributor to redesign a pattern
  main already has is outside their PR.

Then decide which gates the change type owes, from [gates.md](references/gates.md).
CI on the head SHA covers most of them; confirm with `gh pr checks` that every
job ran on that SHA and passed. Run locally only what CI does not cover or
what your own suggestions change.

## Step 4: Verify every finding

Aggregate the reviewers' reports, dedupe, then put each surviving point
through the check that fits it:

| Finding type | Verification |
|---|---|
| Bug | Reproduce it on the PR head with a minimal inline `.mmd` or edits file. Render it and look at the image. Note observed vs expected. Check it is not a main-lag artifact (a feature the base lacks). |
| Suggestion block | Apply it on a scratch branch in the review worktree (`git switch -c verify-review-<N>`), add any import it needs, then run ruff check, ruff format --check, mypy, the touched test modules, and a byte-diff of affected renders against the PR head. A suggestion that changes output must say so. |
| "Duplicates X" / "decided in N places" | Open both sites; confirm they compute the same thing today and could drift. |
| Performance figure | Time it yourself at a realistic size; report the measured number, not the agent's. Drop it if it does not matter at real sizes. |
| Type-system or tooling claim | Check the repo config (`pyproject.toml` mypy section) supports it. |
| "Pre-existing" vs "new" | `git show $BASE:<file>` to see whether main already had it. |
| Strategy concern | Re-read the code path; place it in new / extended / pre-existing. |

Drop what fails. Reword what partly survives with the evidence you found (a
concrete divergence beats an abstract "could drift"). Keep a short
verified/dropped list for the user; it is how they trust the rest.

If the user asks whether you ran "all the checks", answer with a table of
gate vs head-SHA CI vs your scratch branch, and close any gap before saying
yes.

## Step 5: Write the review

Read [writing.md](references/writing.md) before drafting. The short version:

- Every comment states **the change you want and why it matters**. "X prints
  px" is an observation; "show it as a ratio, because a scale has no unit and
  the message misleads" is a review comment.
- No preamble or sign-off: no thanks-and-what-I-tested opener, no "happy to
  help". Start with the first point.
- Inline comments only on lines inside the diff's hunks (RIGHT side). Findings
  on unchanged lines go in the review body with a code snippet.
- One concern per comment, anchored where the fix goes. Suggestion blocks only
  for verified, self-contained replacements; mention any import they need.
- Skip nits that do not earn the contributor's time.

Build the payload with the bundled script, which checks every anchor against
the live PR diff and pins the head SHA:

```bash
python .claude/skills/nf-metro-pr-review/scripts/review_payload.py \
  --pr <N> --spec <scratch>/review_spec.json --out <scratch>/review_payload.json
```

`review_spec.json` holds `body`, `event` (`COMMENT` unless the user says to
request changes) and `comments` (`path`, `line`, optional `start_line`,
`body`). The script prints the review as it will read; show that to the user
and wait for their go-ahead and tone notes before posting:

```bash
gh api repos/seqeralabs/nf-metro/pulls/<N>/reviews --input <scratch>/review_payload.json
```

Afterwards confirm every inline comment landed (none `position: null`). A
later addition to an existing point goes as a reply on that thread
(`pulls/<N>/comments/<id>/replies`), not a new review.

## Step 6: Clean up

Tell the user where the review worktree and scratch branch are. Remove them
once the PR settles (check for uncommitted work first):
`git worktree remove ~/projects/nf-metro-pr<N>-review && git branch -D pr-<N>-review verify-review-<N>`
needs the user's OK for `-D`.
