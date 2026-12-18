# Writing the review

The reader is the PR author, often an outside contributor reading on a phone.
They should be able to act on each comment without asking what you meant.

## Voice

- Plain and direct, in the voice of the maintainer posting it. No corporate
  tone, and no assumed expertise the maintainer has not shown.
- No opener thanking them or listing what you tested, and no "happy to help"
  sign-off. These read as machine-written, and they push the first real point
  down the page. If the verification work matters (a byte-identity claim you
  confirmed), the user can say so in their own words.
- No em dashes. Hyphens, commas or parentheses instead.
- Questions where the author owns the design ("Could we decide this once?").
  Plain requests where it is a bug ("`check-edits` should report this as
  skipped").

## Every comment: the change, then why

An observation is not a review comment. Rewrite until each one names the
change and the reason.

Weak:
> `check-edits` reports a `logo_scale` difference in px, and `--tolerance`
> doesn't apply to it.

Strong:
> `check-edits` should show a `logo_scale` difference as a ratio, not
> "1.0px off", and say `--tolerance` doesn't apply to it. A scale has no pixel
> unit, so the message misleads. The formatter in `cli.py` needs a
> `LogoScaleEdit` case next to the `BundleOrderEdit` / `LabelSideEdit` ones.

Weak:
> `_balanced` is O(n^4).

Strong (or drop it): give the measured cost at a realistic size and the fix,
and drop it if the cost does not matter.

A concrete divergence beats an abstract risk. "These parse the same syntax
separately and could drift" is easy to shrug off. "They already drift:
`legend: 400,10 | canvas` warns and keeps the coordinates, but
`logo_position: 400,10 | canvas` throws the whole value away" gets fixed.

For a rendering bug, give the repro and what the user sees: "draws the logo over
both sections and the title goes off the canvas".

## Placement

- Inline comments go on RIGHT-side lines inside a diff hunk. A multi-line
  comment (`start_line` to `line`) must stay inside one hunk.
  `scripts/review_payload.py` enforces this against the live diff.
- Anchor each comment where the fix goes, not where you noticed the symptom.
- Findings on unchanged lines go in the review body, with the file and
  approximate line and a code snippet in a plain fenced block (suggestion
  blocks only work inline).
- One concern per comment. Group the review body by nothing fancier than a
  short lead line.
- Blockers and bugs first. Past about five comments, cut from the bottom:
  a long review buries its important points.

## Suggestion blocks

- Only for a replacement you applied and tested (lint, mypy, touched tests,
  render byte-diff). Say if it changes output.
- The block replaces exactly the anchored lines, so match their indentation
  and cover the whole statement.
- If it needs an import outside the anchored lines, say so in the comment
  text.
- Comment and test-name rewrites make good suggestion blocks. Check that the
  new comment's claim is true in the code.

## What to leave out

- Pre-existing patterns the PR only touches. Note them for your own backlog,
  not the author's.
- Points that did not survive verification. Do not keep them as "maybe" lines.
- Low-value nits once the review already asks for real changes.
- Anything the CI render-diff or a linter already tells the author.

## Event and follow-ups

- `COMMENT` by default. `REQUEST_CHANGES` only when the user says so; offer
  it when there is a real rendering break or a blocker.
- Show the user the full rendered review first and wait for their go-ahead.
  They will often trim tone. Apply their notes across every comment, not just
  the one they quoted.
- A later point that belongs to an existing comment goes as a thread reply.
- After posting, confirm each inline comment landed (`position` not null) and
  give the user the review URL.
