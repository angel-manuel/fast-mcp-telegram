#!/usr/bin/env bash
# Rebase the fork's commits onto an upstream fast-mcp-telegram release.
#
#   scripts/fork/rebase-onto-upstream.sh [TARGET]
#
# TARGET is an upstream tag or branch (default: the latest upstream release).
# The fork's commits are those on BASE_REF (default origin/master) since the
# newest upstream release tag below it. They are replayed onto TARGET in
# branch upstream-rebase/<target>, which is left checked out. Nothing is
# pushed and BASE_REF is never changed. Onto a release, one more commit sets
# the release-please base and `Release-As: <target>-overslash.1`.
#
# Upstream refs are fetched into their own namespaces (refs/upstream-tags/*,
# refs/remotes/upstream/*), so upstream can never move a tag of ours.
#
# Conflicts are reported, never resolved: the rebase is aborted and the
# conflicting files are listed. Results go to stdout as key=value lines (and
# to $GITHUB_OUTPUT when set):
#
#   status=up_to_date|rebased|conflict|error
#   old=<upstream tag the fork sits on>   new=<target>   branch=<rebase branch>
#   commits=<number of fork commits>      conflicts=<space-separated files>
#   new_workflows=<upstream workflow files added since old>
set -euo pipefail

UPSTREAM_REPO=${UPSTREAM_REPO:-leshchenko1979/fast-mcp-telegram}
UPSTREAM_URL=${UPSTREAM_URL:-https://github.com/${UPSTREAM_REPO}.git}
BASE_REF=${BASE_REF:-origin/master}
TAGS=refs/upstream-tags

out() {
  echo "$1=$2"
  if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "$1=$2" >> "$GITHUB_OUTPUT"; fi
}

is_release() { [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; }

git remote get-url upstream >/dev/null 2>&1 || git remote add upstream "$UPSTREAM_URL"
git fetch --quiet --no-tags upstream \
  '+refs/heads/*:refs/remotes/upstream/*' "+refs/tags/*:${TAGS}/*"

target=${1:-}
if [ -z "$target" ]; then
  if command -v gh >/dev/null 2>&1 && target=$(gh api "repos/${UPSTREAM_REPO}/releases/latest" --jq .tag_name 2>/dev/null); then
    :
  else
    target=$(git for-each-ref --sort=-v:refname --format='%(refname:lstrip=2)' "${TAGS}/" |
      while read -r t; do if is_release "$t"; then echo "$t"; break; fi; done)
  fi
fi
if git rev-parse -q --verify "${TAGS}/${target}^{commit}" >/dev/null; then
  target_ref="${TAGS}/${target}"
elif git rev-parse -q --verify "refs/remotes/upstream/${target}^{commit}" >/dev/null; then
  target_ref="refs/remotes/upstream/${target}"
else
  echo "unknown upstream target: ${target}" >&2
  exit 2
fi

# The newest upstream release that BASE_REF contains is what it sits on.
old=""
while read -r t; do
  if is_release "$t" && git merge-base --is-ancestor "${TAGS}/${t}" "$BASE_REF"; then
    old=$t
    break
  fi
done < <(git for-each-ref --sort=-v:refname --format='%(refname:lstrip=2)' "${TAGS}/")
if [ -z "$old" ]; then
  echo "${BASE_REF} contains no upstream release tag" >&2
  exit 2
fi
old_ref="${TAGS}/${old}"

commits=$(git rev-list --count "${old_ref}..${BASE_REF}")
branch="upstream-rebase/${target//\//-}"
out old "$old"
out new "$target"
out commits "$commits"
out branch "$branch"

new_workflows=$(comm -13 \
  <(git ls-tree --name-only "$old_ref" .github/workflows/ | sort) \
  <(git ls-tree --name-only "$target_ref" .github/workflows/ | sort) | tr '\n' ' ')
out new_workflows "${new_workflows% }"

if [ "$(git rev-parse "${old_ref}^{commit}")" = "$(git rev-parse "${target_ref}^{commit}")" ]; then
  out status up_to_date
  out conflicts ""
  exit 0
fi

# On a new upstream release, the next fork release is <target>-overslash.1,
# and release-please must not read upstream's history as ours: one commit
# sets both (see fork/release-please-config.json and FORK.md).
mark_release_base() {
  local cfg=fork/release-please-config.json sha
  [ -f "$cfg" ] || return 0
  sha=$(git rev-parse "${target_ref}^{commit}")
  sed -E "s/(\"last-release-sha\": *)\"[0-9a-f]*\"/\1\"${sha}\"/" "$cfg" > "$cfg.tmp"
  mv "$cfg.tmp" "$cfg"
  git add "$cfg"
  git commit --quiet -m "chore(fork): rebase onto upstream ${target}" \
    -m "Release-As: ${target}-overslash.1"
}

git checkout --quiet -B "$branch" "$BASE_REF"
if git rebase --quiet --onto "$target_ref" "$old_ref" "$branch" >/dev/null 2>&1; then
  if is_release "$target"; then mark_release_base; fi
  out status rebased
  out conflicts ""
  exit 0
fi

conflicts=$(git diff --name-only --diff-filter=U | tr '\n' ' ')
stopped_at=$(git rev-parse --short REBASE_HEAD 2>/dev/null || echo unknown)
git rebase --abort >/dev/null 2>&1 || true
if [ -n "${conflicts// /}" ]; then
  out status conflict
else
  out status error
fi
out conflicts "${conflicts% }"
out stopped_at "$stopped_at"
