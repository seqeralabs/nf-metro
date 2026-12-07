---
name: nf-metro-pr-review
description: Adversarial review of a seqeralabs/nf-metro pull request, ours or a contributor's, that tests the PR's claims, verifies every finding, and drafts or posts a concise GitHub review with tested suggestion blocks. Use when the user asks to review, critique or "give adversarial review on" an nf-metro PR, wants review comments on one, asks whether one is safe to merge or goes against the layout planning strategy, or wants /simplify plus review on someone's PR. Not for fixing an issue (`fix-issue`), vetting our own stacked chain (`pr-chain-vet`), or PRs on other repos such as Nextflow pipelines.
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

Conventions: run from a checkout of this repo (commands assume
`~/projects/nf-metro`), env via `source ~/.local/bin/mm-activate nf-metro`
with `PYTHONPATH=<worktree>/src` (not an editable install), and a session
scratch directory for `<scratch>`. CI runs the full pytest suite; locally,
name test files, use `-k`, cap at `-n 4`. Requires the `pinin4fjords:simplify`
skill (also used by `fix-issue-simplifier`) and `gh` authenticated for the repo.

## Step 1: Set up against the true base

```bash
gh pr view <N> --json title,body,author,headRefName,headRefOid,baseRefName,files,commits
git -C ~/projects/nf-metro fetch origin main +pull/<N>/head:pr-<N>-review
git -C ~/projects/nf-metro worktree add ~/projects/nf-metro-pr<N>-review pr-<N>-review
BASE=$(git -C ~/projects/nf-metro-pr<N>-review merge-base HEAD origin/main)
git -C ~/projects/nf-metro-pr<N>-review diff $BASE HEAD > <scratch>/pr<N>.diff
gh pr checks <N>
gh api repos/seqeralabs/nf-metro/pulls/<N>/reviews
gh api repos/seqeralabs/nf-metro/pulls/<N>/comments
```

- On a re-review the worktree exists: reuse it and `git checkout` the
  refetched `pr-<N>-review` (the `+` survives an author's force-push).
- Diff and compare against the **merge-base**, not the local main checkout,
  which is often detached at an old commit. Before/after renders use the
  merge-base too.
- Read every existing review thread, human or bot. A point already raised is
  not repeated; if you have something to add, it becomes a reply on that
  thread.
- Note who wrote it. On an outside contributor's PR, nothing gets pushed to
  their branch without the user's say-so; fixes travel as suggestion blocks.
- List the PR description's claims. Each becomes a check.
- Take subsystem facts from `origin/main`'s `AGENTS.md` and the `docs/dev/`
  deep dive for each touched subsystem, not from memory.

## Step 2: Fan out the reviewers in one turn

Briefs are in [reviewer-briefs.md](references/reviewer-briefs.md):

- **The `pinin4fjords:simplify` review phases** for reuse, quality and
  efficiency, with an nf-metro focus. Do not run its apply phase on someone
  else's PR.
- **One adversarial correctness agent.** It tries to break every claim with
  repro `.mmd` files and renders, byte-diffs the corpus against the base,
  probes edge values and runs the touched test modules.

Put the user's own focus, if they gave one, into every brief. For a docs-only
or very small diff, skip the fan-out and do Steps 3 and 4 yourself: the agents
pay off when the diff changes `src/` logic or makes claims about behaviour.

## Step 3: Check the PR against the blockers and the strategy

While the reviewers run, read the diff yourself against
[blockers.md](references/blockers.md). The most often missed:
- iteration or repair under a friendly name;
- render-time patches;
- a second decider for something already owned;
- geometry that depends on set order.

Classify each loop, fallback or "what if" computation the PR adds or extends
as new, extended or pre-existing, following "Applying the planning rules to a
diff" in that file.

Then decide which gates the change type owes, from [gates.md](references/gates.md).
CI on the head SHA covers most of them; run locally only the gaps and what
your own suggestions change.

## Step 4: Verify every finding

Aggregate the reviewers' reports, dedupe against each other and against the
existing threads, then put each surviving point through the check that fits
it:

| Finding type | Verification |
|---|---|
| Bug | Reproduce it on the PR head with a minimal inline `.mmd` or edits file. Render it and look at the image. Note observed vs expected. Check it is not a main-lag artifact (a feature the base lacks). |
| Suggestion block | Apply it on a scratch branch in the review worktree (`git switch -c verify-review-<N>`), add any import it needs, then run ruff check, ruff format --check, mypy, the touched test modules, and a byte-diff of affected renders against the PR head. A suggestion that changes output must say so. |
| "Duplicates X" / "decided in N places" | Open both sites; confirm they compute the same thing today and could drift. |
| Performance figure | Time it yourself at a realistic size; report the measured number, not the agent's. Drop it if it does not matter at real sizes. |
| Type-system or tooling claim | Check the repo config (`pyproject.toml` mypy section) supports it. |
| "Pre-existing" vs "new" | `git show $BASE:<file>` to see whether main already had it. |

Drop what fails. Reword what partly survives with the evidence you found (a
concrete divergence beats an abstract "could drift"). Keep a short
verified/dropped list for the user; it is how they trust the rest.

## Step 5: Answer, or draft the review

If the user asked a question ("is this safe to merge?", "does this go
backwards on the planning work?"), answer it in chat with the verified list
and a recommendation, and offer to turn it into a review. Draft a GitHub
review only when they asked for a review or comments.

To draft one, read [writing.md](references/writing.md) first: each comment
names a change and a reason, there is no preamble, inline comments sit only
inside diff hunks, suggestion blocks only when verified, blockers first, and
cut from the bottom past about five comments.

Write the review as `<scratch>/review_spec.json`: `body`, `event`
(`COMMENT` unless the user says to request changes) and `comments` (`path`,
`line`, optional `start_line`, `body`). Then build the payload, which checks
every anchor against the live PR diff and pins the head SHA:

```bash
python .claude/skills/nf-metro-pr-review/scripts/review_payload.py \
  --pr <N> --spec <scratch>/review_spec.json --out <scratch>/review_payload.json
```

Show the user the review as the script prints it, and wait for their go-ahead
and tone notes. Apply the notes to the spec, then rerun the script right
before posting, so the anchors and `commit_id` match the head at that moment:

```bash
gh api repos/seqeralabs/nf-metro/pulls/<N>/reviews --input <scratch>/review_payload.json
```

Afterwards confirm every inline comment landed (none with `position: null`). A
later addition to an existing point goes as a reply on that thread
(`pulls/<N>/comments/<id>/replies`), not a new review.

## Step 6: Clean up

Tell the user where the review worktree and scratch branch are. Remove them
once the PR settles, after checking for uncommitted work:
`git worktree remove ~/projects/nf-metro-pr<N>-review`. Deleting the
`pr-<N>-review` and `verify-review-<N>` branches with `-D` needs the user's
OK.
