#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run by `repo forall` in every project of the CI tree after repo sync: puts
# back the tracked files that are missing from a working tree.
#
# repo sync leaves a project alone once its HEAD is at the pinned revision,
# even when files of it were never written: a checkout cut short by a
# cancelled job keeps HEAD at the new commit with part of the tree missing,
# and every later sync builds that incomplete tree.
#
# Changes to tracked files are kept: the build server patches build/soong
# itself (ui/build/config.go runs its ninja, CUSTOM_NINJA_BIN, which is its
# build scheduler) and stops builds that go around it. Untracked files (the
# proprietary files, Gboard and the Google apps reproduced from the official
# OTAs) are kept.
set -euo pipefail

name="${REPO_PATH:-$PWD}"
gitdir="$(git rev-parse --git-dir)"

# No other git process runs in the tree during the job: an index lock here
# was left by a checkout cut short, and a first checkout cut short leaves no
# index at all. Nothing of such a tree can be trusted: put it back to HEAD.
if [[ -e "$gitdir/index.lock" || ! -e "$gitdir/index" ]]; then
    rm -f "$gitdir/index.lock"
    git reset -q --hard HEAD
    echo "restored: $name (interrupted checkout)"
    exit 0
fi

missing=$(git ls-files -z --deleted | tr -cd '\0' | wc -c)
if ((missing > 0)); then
    # Paths go through stdin: a large project can miss more files than fit
    # on a command line.
    git ls-files -z --deleted | git checkout-index -f -z --stdin
    echo "restored: $name ($missing missing files)"
fi
