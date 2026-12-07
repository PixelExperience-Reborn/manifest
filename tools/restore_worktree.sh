#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run by `repo forall` in every project of the CI tree after repo sync: puts
# back the tracked files of a working tree that differs from its commit.
#
# repo sync leaves a project alone once its HEAD is at the pinned revision,
# even when files of it were never written: a checkout cut short by a
# cancelled job keeps HEAD at the new commit with part of the tree missing,
# and every later sync builds that incomplete tree. The tree belongs to CI
# only, so local changes to tracked files are discarded as well. Untracked
# files (the proprietary files and Gboard reproduced from the official OTAs)
# are kept.
set -euo pipefail

name="${REPO_PATH:-$PWD}"
gitdir="$(git rev-parse --git-dir)"
stale_lock=""
# No other git process runs in the tree during the job: an index lock here
# was left by an interrupted checkout.
if [[ -e "$gitdir/index.lock" ]]; then
    rm -f "$gitdir/index.lock"
    stale_lock="yes"
fi
if [[ -n "$stale_lock" ]] || ! git diff --quiet HEAD --; then
    git reset -q --hard HEAD
    echo "restored: $name"
fi
