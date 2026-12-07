#!/usr/bin/env bash
# Verify a candidate SHA against a frozen checkout. Prints VERIFY OK on success;
# an absent VERIFY OK is a failure whatever the exit status looked like.
#
# A script, not a documented block: `set -e` does fire here, so every guard bites
# without needing to be written defensively, and the frozen worktree is created
# and removed in the same process that asserts against it.
set -euo pipefail

die() { echo "VERIFY FAILED: $*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
usage: verify_candidate.sh --candidate SHA [--selector K] [--repo DIR] [--art DIR]
       verify_candidate.sh --self-test

--selector names a test, a corpus check or a map of the layout invariant suite
(pytest -k on its own tests and on the corpus sweep's maps, --corpus-check on
its corpus checks); omit it to run the whole suite.
USAGE
}

CANDIDATE=""
SELECTOR=""
REPO="$HOME/projects/nf-metro"
ART=""
SELF_TEST=0
while [ $# -gt 0 ]; do
  case "$1" in
    --candidate) CANDIDATE=$2; shift 2 ;;
    --selector) SELECTOR=$2; shift 2 ;;
    --repo) REPO=$2; shift 2 ;;
    --art) ART=$2; shift 2 ;;
    --self-test) SELF_TEST=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument $1" ;;
  esac
done

if [ "$SELF_TEST" = 1 ]; then
  rc=0
  # The point of the script is that a failed guard stops the run. Prove it.
  want=a; got=b
  ( set -euo pipefail; [ "$got" = "$want" ] || die "mismatch"; echo "PAST GUARD" ) >/dev/null 2>&1 \
    && { echo "  FAIL  a failed guard did not stop the run"; rc=1; } \
    || echo "  ok    a failed guard stops the run"
  # An empty `git status` from a failed git must not read as a clean tree.
  if (cd /tmp && git status --porcelain >/dev/null 2>&1); then st=ok; else st=failed; fi
  [ "$st" = failed ] && echo "  ok    git failure is distinguishable from clean" \
    || { echo "  FAIL  git failure looks like a clean tree"; rc=1; }
  [ $rc -eq 0 ] && echo "verify_candidate.sh self-test OK" || echo "verify_candidate.sh self-test FAILED"
  exit $rc
fi

[ -n "$CANDIDATE" ] || { usage; die "missing --candidate"; }
: "${ART:=/tmp/nf-metro-verify-$CANDIDATE-$$}"
mkdir -p "$ART/tmp" || die "cannot create $ART"
export PYTHONDONTWRITEBYTECODE=1 TMPDIR="$ART/tmp" XDG_CACHE_HOME="$ART/xdg-cache"

root="$ART/src"
git -C "$REPO" worktree prune
[ ! -e "$root" ] || die "stale verify worktree at $root; remove it first"
git -C "$REPO" worktree add --detach "$root" "$CANDIDATE" >/dev/null || die "worktree add"
cleanup() { cd "$HOME"; git -C "$REPO" worktree remove --force "$root" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cd "$root"

[ "$(git rev-parse HEAD)" = "$(git rev-parse "$CANDIDATE")" ] || die "HEAD is not the candidate"
st=$(git status --porcelain) || die "git status failed"
[ -z "$st" ] || die "tree dirty before checks"

ruff check --no-cache src/ tests/ || die "ruff check"
ruff format --check --no-cache src/ tests/ || die "ruff format"
# mypy needs no target: pyproject sets files = ["src"]. Cache lives outside the
# per-SHA dir so verification is not cold every time.
mypy --cache-dir=/tmp/nf-metro-verify-mypy-cache || die "mypy"

# The suite's corpus checks run inside test_corpus_sweep.py, one test per map,
# so a selector may name an ordinary test, a corpus check or a map. Each step
# tolerates selecting nothing (exit 5, or every map skipped); the selector as a
# whole must still make something pass.
passed_any=0
pytest_step() {
  local log="$ART/pytest-step.log" rc=0
  PYTHONPATH=src python3 -m pytest "$@" -q --no-header -p no:cacheprovider \
    -p no:warnings --basetemp="$ART/pytest-tmp" 2>&1 | tee "$log" || rc=$?
  [ "$rc" -eq 0 ] || [ "$rc" -eq 5 ] || die "pytest $*"
  if grep -Eq '[0-9]+ passed' "$log"; then passed_any=1; fi
}

if [ -n "$SELECTOR" ]; then
  pytest_step tests/test_layout_invariants.py -k "$SELECTOR"
  pytest_step tests/test_corpus_sweep.py --corpus-check "test_layout_invariants and ($SELECTOR)"
  pytest_step tests/test_corpus_sweep.py --corpus-check test_layout_invariants -k "$SELECTOR"
else
  pytest_step tests/test_layout_invariants.py
  pytest_step tests/test_corpus_sweep.py --corpus-check test_layout_invariants
fi
[ "$passed_any" = 1 ] || die "pytest selected nothing for selector '$SELECTOR'"

git diff --exit-code "$CANDIDATE" || die "checks modified tracked files"
st=$(git status --porcelain) || die "git status failed"
[ -z "$st" ] || die "tree dirty after checks"
echo "VERIFY OK $CANDIDATE"
