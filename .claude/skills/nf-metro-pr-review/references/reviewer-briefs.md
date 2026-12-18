# Reviewer briefs

Two parts, launched in the same turn.

Treat every report as a lead, not a verdict. Step 4 of the skill verifies each
point before it reaches a review.

## 1. Reuse, quality, efficiency: the simplify pass

Invoke `pinin4fjords:simplify`, the same skill
[`fix-issue-simplifier`](../../../agents/fix-issue-simplifier.md) runs. Use the
qualified name, never the built-in. It launches the three review agents with
their own checklists. Run its review phases only: on a PR that is not ours,
stop before its apply phase. Accepted fixes go into the review as suggestion
blocks after verification, not into the author's branch.

Point it at the diff file and the review worktree, and pass this as its focus
area so all three agents carry it:

> nf-metro PR #N, diff vs the merge-base at <diff path>, worktree <path>
> (read-only). Before calling a pattern new, check whether main already has it
> (`git show <merge-base>:<file>`). Prioritise: one decision computed in several
> places (layout vs render vs `edits/`); private imports across packages;
> history-narrating comments, docstrings and test names; new cost on the
> default render path that maps not using the new options would pay; if the
> PR touches the playground, handlers that render per pointer move or leak
> listeners. Back any
> performance claim with a timing at a realistic size, and say what was timed.

## 2. Adversarial correctness

This is the part the simplify pass does not cover. Launch it as a
`general-purpose` agent in the same turn:

> Adversarial correctness review of nf-metro PR #N. Assume the description
> overclaims and try to break it. Worktree at <path>: you may run code there
> but not edit tracked files. Scratch files go under <scratch>. Diff at
> <diff path>; PR body via `gh pr view N`. Read `AGENTS.md`.
> Render with `source ~/.local/bin/mm-activate nf-metro; PYTHONPATH=<worktree>/src python -m nf_metro render <mmd> -o <png>`.
> Extract the merge-base source with `git archive <merge-base> src | tar -x -C <dir>`
> for before renders. Never run the full pytest suite; name files and use
> `-n 4` at most. Run one heavy job at a time.
> 1. For every claim in the description ("nothing changes", "byte-identical",
>    "warns", "keeps clear"), design the check that would prove it false and
>    run it. For byte-identity, follow "Review-only checks" in
>    `.claude/skills/nf-metro-pr-review/references/gates.md`.
> 2. Probe edge values for each new option or op: zero, negative, tiny, huge,
>    non-numeric, missing companions, conflicting combinations, empty
>    inputs.
> 3. Check that layout and render agree with each other. If the PR adds an
>    edit op, check that `edits/` agrees with the directive path
>    (`check-edits` vs `render --edits`, and an edit vs the equivalent
>    directive).
> 4. If the PR adds an option or directive, check precedence (CLI >
>    directive > theme > default) and error behaviour.
> 5. Run the touched test modules and report `gh pr checks N`.
> Report only confirmed defects, each with a minimal inline repro, observed vs
> expected, and the cause at file:line. List plausible-but-unconfirmed concerns
> separately, and list the claims you verified as true. Under 900 words.

## The strategy question stays with you

When the user asks whether the PR goes backwards on the planning work, do the
audit yourself, using "Applying the planning rules to a diff" in
[blockers.md](blockers.md). It needs judgment that does not survive a
hand-off: which loops are new and which are main's, and whether each sits in
layout or in chrome.
