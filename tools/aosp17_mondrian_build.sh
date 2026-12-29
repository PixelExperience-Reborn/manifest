#!/usr/bin/env bash
# Real AOSP 17 build of aosp_mondrian (PE product of mondrian) on the project's ServerHive runner.
#
# STAGE=graph : repo sync + lunch + `m nothing` (full Soong/Kati analysis)
# STAGE=vendor: ... + `m vendorimage`
# STAGE=full  : ... + `m` (all images)
# STAGE=bacon : ... + `m bacon` (the PixelExperience release package)
# STAGE=recovery: ... + `m recoveryimage` (the PE recovery and its modules)
# STAGE=verify: no sync, no build: check the images of the last build in out/
#               (AVB chain and hashtrees, boot and vendor_boot ramdisks)
# STAGE=keys  : no sync, no build: create the release keys of the server once
#               (tools/pe_release_keys.py; an existing key is never replaced)
#
# PE_SIGNING=release: the bacon stage signs the build with the release keys
# of the server (tools/pe_release_sign.py: sign_target_files_apks, the OTA
# package from the signed target-files, and a check of what was signed)
# instead of leaving the AOSP test keys in it. The keys live next to the
# source tree, outside it and outside every checkout, log and artifact:
# PE_RELEASE_KEYS, by default <runner work dir>/.pe-release-keys.
#
# The source tree lives next to the runner work directories so that it
# survives between jobs: the first sync downloads 100+ GB, later ones are
# incremental. The ServerHive job sandbox mounts / read-only, so host
# packages must be installed on the server beforehand (see the error text).
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

STAGE="${STAGE:-graph}"
RELEASE="${RELEASE:-cp2a}"
VARIANT="${VARIANT:-userdebug}"
DO_SYNC="${DO_SYNC:-true}"
# PE_RELEASE: the release of PixelExperience Reborn this build is, as 1.0, 1.1
# or 1.0.1 (the version input of the build). Empty: the release vendor/aosp
# sets by default (CUSTOM_RELEASE_VERSION in config/branding.mk).
PE_RELEASE="${PE_RELEASE:-}"
# KEEP_GOING=true: ninja goes on after a failed action (soong_ui -k), so one
# job shows every compile error and the finished work stays in out/ for the
# next job. Analysis errors (Soong, Kati) still stop the build at once.
KEEP_GOING="${KEEP_GOING:-true}"
# test: the AOSP test keys of the build (bacon makes the package as it is);
# release: the release keys of the server, see above.
PE_SIGNING="${PE_SIGNING:-test}"
MANIFEST_URL="https://github.com/PixelExperience-Reborn/manifest"
MANIFEST_BRANCH="${MANIFEST_BRANCH:?branch of this manifest repository}"
MANIFEST_FILE="aosp17_pe_mondrian_build.xml"
# The repo launcher 2.71, from its release tag (gitiles serves the file in
# base64). The storage.googleapis.com copy always holds the newest launcher,
# so a fixed hash against it breaks the first sync of a new tree whenever
# Google releases one.
REPO_LAUNCHER_URL="https://gerrit.googlesource.com/git-repo/+/refs/tags/v2.71/repo?format=TEXT"
REPO_LAUNCHER_SHA256="05f571deafd6ed6da0d20fa707dde29aa5624dbf35553d697a40dbdd4c8d178a"  # repo launcher 2.71
MIN_FREE_GB=500

: "${RUNNER_WORKSPACE:?run inside GitHub Actions}"
: "${RUNNER_TEMP:?run inside GitHub Actions}"
TREE="$(dirname "$RUNNER_WORKSPACE")/pe-aosp17-mondrian"
LOGS="$RUNNER_TEMP/aosp17-logs"
PE_RELEASE_KEYS="${PE_RELEASE_KEYS:-$(dirname "$RUNNER_WORKSPACE")/.pe-release-keys}"
mkdir -p "$TREE/.bin" "$LOGS"
summary() { echo "$*" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"; }

case "$STAGE" in graph|vendor|full|bacon|recovery|verify|keys) ;; *) echo "::error::unknown STAGE $STAGE"; exit 2;; esac
case "$VARIANT" in user|userdebug|eng) ;; *) echo "::error::unknown VARIANT $VARIANT"; exit 2;; esac
case "$PE_SIGNING" in test|release) ;; *) echo "::error::unknown PE_SIGNING $PE_SIGNING (test or release)"; exit 2;; esac
[[ "$RELEASE" =~ ^[a-z0-9_]+$ ]] || { echo "::error::invalid RELEASE $RELEASE"; exit 2; }
[[ -z "$PE_RELEASE" || "$PE_RELEASE" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] \
    || { echo "::error::invalid version '$PE_RELEASE': a release as 1.0, 1.1 or 1.0.1"; exit 2; }

# The release keys stay outside the source tree, the checkouts of the job and
# its logs: nothing of the build, repo sync or the log upload reaches them.
release_keys_location_ok() {
    local keys parent
    case "$PE_RELEASE_KEYS" in /*) ;; *) echo "::error::PE_RELEASE_KEYS must be an absolute path"; return 1;; esac
    keys="$(realpath -m "$PE_RELEASE_KEYS")"
    for parent in "$TREE" "$RUNNER_WORKSPACE" "$RUNNER_TEMP" "${GITHUB_WORKSPACE:-$RUNNER_WORKSPACE}"; do
        parent="$(realpath -m "$parent")"
        if [[ "$keys" == "$parent" || "$keys" == "$parent"/* ]]; then
            echo "::error::the release keys ($keys) must not be inside $parent"
            return 1
        fi
    done
}
if [[ "$STAGE" == keys ]]; then
    release_keys_location_ok
    command -v openssl >/dev/null 2>&1 || { echo "::error::openssl is missing on the build server"; exit 1; }
    status=0
    python3 -I "$SCRIPT_DIR/pe_release_keys.py" init --keys "$PE_RELEASE_KEYS" 2>&1 | tee "$LOGS/keys.log" || status=$?
    summary "### PixelExperience-Reborn — release keys of the build server"
    summary ""
    if ((status == 0)); then
        summary "- [PASS] key store \`$PE_RELEASE_KEYS\` (only fingerprints are shown; the keys never leave the server)"
        summary "- Back up this directory: a build signed with these keys can only be updated by a build signed with them."
        summary ""
        summary '```'
        grep -E "^  " "$LOGS/keys.log" >> "${GITHUB_STEP_SUMMARY:-/dev/null}" || true
        summary '```'
    else
        summary "- [FAIL] key store \`$PE_RELEASE_KEYS\`: $(grep -m1 '^error:' "$LOGS/keys.log" || true)"
    fi
    exit "$status"
fi
# A release build checks its keys before hours of sync and build.
if [[ "$STAGE" == bacon && "$PE_SIGNING" == release ]]; then
    release_keys_location_ok
    command -v openssl >/dev/null 2>&1 || { echo "::error::openssl is missing on the build server"; exit 1; }
    if ! python3 -I "$SCRIPT_DIR/pe_release_keys.py" check --keys "$PE_RELEASE_KEYS"; then
        echo "::error::no complete release key store at $PE_RELEASE_KEYS: create it once with the keys stage, or restore it from its backup"
        exit 1
    fi
fi

# Host prerequisites (AOSP "Establishing a build environment" package set).
missing=()
for tool in git git-lfs python3 curl zip unzip rsync flex bison gcc g++ make xsltproc xmllint fc-list; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if ((${#missing[@]})); then
    echo "::error::missing host tools on ServerHive: ${missing[*]}"
    echo "Install once on the server (outside the job sandbox):"
    echo "  sudo apt-get install -y git-core gnupg flex bison build-essential zip unzip curl zlib1g-dev \\"
    echo "    libc6-dev-i386 x11proto-core-dev libx11-dev lib32z1-dev libgl1-mesa-dev libxml2-utils xsltproc \\"
    echo "    fontconfig rsync python3 git-lfs"
    exit 1
fi
free_gb=$(df --output=avail -BG "$TREE" | tail -1 | tr -dc '0-9')
echo "free space for $TREE: ${free_gb} GB, CPUs: $(nproc), memory: $(free -g | awk '/^Mem:/{print $2}') GB"
if ((free_gb < MIN_FREE_GB)); then
    echo "::error::only ${free_gb} GB free next to the runner, at least ${MIN_FREE_GB} GB are required"
    exit 1
fi

# Pinned repo launcher.
if ! echo "$REPO_LAUNCHER_SHA256  $TREE/.bin/repo" | sha256sum -c --status 2>/dev/null; then
    curl -fsSL --retry 4 "$REPO_LAUNCHER_URL" | base64 -d > "$TREE/.bin/repo.new"
    echo "$REPO_LAUNCHER_SHA256  $TREE/.bin/repo.new" | sha256sum -c --quiet
    mv "$TREE/.bin/repo.new" "$TREE/.bin/repo"
    chmod +x "$TREE/.bin/repo"
fi
export PATH="$TREE/.bin:$PATH"
git config --global user.name >/dev/null || git config --global user.name "PE-Reborn CI"
git config --global user.email >/dev/null || git config --global user.email "ci@pe-reborn.invalid"
git config --global color.ui false

cd "$TREE"
if [[ "$STAGE" == "verify" ]]; then
    compgen -G "out/target/product/mondrian/obj/PACKAGING/target_files_intermediates/*/IMAGES/vbmeta.img" >/dev/null \
        || [[ -f out/target/product/mondrian/vbmeta.img ]] || { echo "::error::no images in out/ to verify"; exit 1; }
    python3 "$SCRIPT_DIR/inspect_mondrian_images.py" "$TREE" 2>&1 | tee "$LOGS/verify.log"
    exit 0
fi
jobs=$(( $(nproc) > 32 ? 32 : $(nproc) ))
if [[ "$DO_SYNC" == "true" ]]; then
    lfs=()
    command -v git-lfs >/dev/null 2>&1 && lfs=(--git-lfs)
    repo init -u "$MANIFEST_URL" -b "$MANIFEST_BRANCH" -m "$MANIFEST_FILE" \
        --depth=1 --no-clone-bundle "${lfs[@]}" 2>&1 | tee "$LOGS/repo-init.log"
    # build/soong of the manifest runs the server's ninja itself (NinjaBin()
    # reads CUSTOM_NINJA_BIN). The server's own patch of the same function in a
    # checkout is a local change of ui/build/config.go that would stop the
    # checkout of another build/soong commit: give that one file back to its
    # commit, which does the same; the check before lunch still holds.
    if git -C build/soong rev-parse --git-dir >/dev/null 2>&1 \
            && ! git -C build/soong diff --quiet -- ui/build/config.go; then
        echo "build/soong: the server's patch of ui/build/config.go is given back to its commit"
        git -C build/soong checkout -q -- ui/build/config.go
    fi
    # The tree belongs to CI only: discard local edits so every build matches the manifest.
    repo sync -c -j"$jobs" --no-tags --no-clone-bundle --optimized-fetch --retry-fetches=3 \
        --force-sync --force-remove-dirty 2>&1 | tee "$LOGS/repo-sync.log"
    # repo sync does not repair a project whose HEAD is already at its pinned
    # commit, even when files of it are missing (a checkout cut short by a
    # cancelled job): put back the tracked files of every project.
    repo forall -j"$jobs" -c "bash '$SCRIPT_DIR/restore_worktree.sh'" 2>&1 \
        | tee "$LOGS/worktree-check.log"
    echo "worktree check: $(grep -c '^restored: ' "$LOGS/worktree-check.log" || true) project(s) restored"
    # MindTheGapps keeps its APEX and APK files in Git LFS.
    git -C vendor/gapps lfs install --local >/dev/null
    git -C vendor/gapps lfs pull 2>&1 | tee "$LOGS/gapps-lfs.log"
fi
# Stock OS3.0.8.0 proprietary files: reproduced from the official OTA
# (the vendor, odm, system_ext, product and system partitions, for the
# Qualcomm IMS apps too) and hash-checked.
mkdir -p "$TREE/.cache"
python3 device/xiaomi/sm8450-common/tools/extract_proprietary.py \
    --work "$TREE/.cache" --cache "$TREE/.cache/ota-images" 2>&1 | tee "$LOGS/proprietary.log"
# MIUI Camera 5.3 (com.android.camera): reproduced from the official cupid
# OTA pinned in device/xiaomi/mondrian/miuicamera/ota-source.json (only the
# product image, hash-checked) into vendor/xiaomi/mondrian/miuicamera. The
# build patches it with the smali patches of the device tree and signs it with
# the platform key.
python3 device/xiaomi/sm8450-common/tools/extract_proprietary.py \
    --source device/xiaomi/mondrian/miuicamera/ota-source.json \
    --list device/xiaomi/mondrian/miuicamera/proprietary-files.txt=vendor/xiaomi/mondrian/miuicamera \
    --work "$TREE/.cache" --cache "$TREE/.cache/ota-images" 2>&1 | tee "$LOGS/miuicamera.log"
# Face engine com.miui.face of the stock OS3.0.8.0 (face unlock): reproduced
# from the official OTA of the stock extraction above (its cached product image,
# hash-checked) into vendor/xiaomi/mondrian/miuiface. The build adds the miui.*
# compat classes of the device tree and signs it with the platform key.
python3 device/xiaomi/sm8450-common/tools/extract_proprietary.py \
    --source device/xiaomi/sm8450-common/proprietary/ota-source.json \
    --list device/xiaomi/mondrian/miuiface/proprietary-files.txt=vendor/xiaomi/mondrian/miuiface \
    --work "$TREE/.cache" --cache "$TREE/.cache/ota-images" 2>&1 | tee "$LOGS/miuiface.log"
# Gboard of the GApps edition: reproduced from the official Pixel OTA pinned
# in vendor/aosp/gboard/gboard-source.json (only the APK's blocks are
# downloaded, about 40 MB), hash-checked and cached. Before lunch: the
# product configuration installs it only when the APK is there.
if [[ -f vendor/aosp/gboard/extract_gboard.py ]]; then
    python3 vendor/aosp/gboard/extract_gboard.py --cache "$TREE/.cache/gboard" 2>&1 \
        | tee "$LOGS/gboard.log"
fi
# Google apps of the GApps edition (Phone, Messages, Contacts, Calendar,
# Clock, Photos, Chrome and the Google WebView, in place of the AOSP apps):
# reproduced from the same official Pixel OTA, pinned in
# vendor/aosp/googleapps/google-apps-source.json (only the blocks of the
# apps are downloaded, about 400 MB), hash-checked and cached. Before lunch:
# the product configuration installs them only when they are all there.
if [[ -f vendor/aosp/googleapps/extract_google_apps.py ]]; then
    python3 vendor/aosp/googleapps/extract_google_apps.py --cache "$TREE/.cache/googleapps" 2>&1 \
        | tee "$LOGS/googleapps.log"
fi
if [[ -d vendor/gapps ]] && git -C vendor/gapps lfs ls-files | grep -q ' - '; then
    echo "::error::vendor/gapps still has Git LFS pointers instead of files; run git lfs pull there"
    exit 1
fi
repo manifest -r -o "$LOGS/resolved-manifest.xml"
summary '<img src="https://github.com/PixelExperience-Reborn.png" width="72" align="left" alt="PixelExperience-Reborn">'
summary ""
summary "### PixelExperience-Reborn — aosp_mondrian, Android 17 ($STAGE)"
summary '<br clear="left">'
summary ""
summary "- manifest: \`$MANIFEST_BRANCH\` / \`$MANIFEST_FILE\`, projects: $(grep -c '<project' "$LOGS/resolved-manifest.xml")"

# The build environment of ServerHive comes from the server itself:
# BASH_ENV=/etc/sra_env.sh, which every bash of the build sources, sets the
# server's remote execution (USE_RBE), its ninja (SOONG_NINJA) and the
# variables its supervisor requires (CUSTOM_NINJA_BIN and others); a build
# without them is terminated by the server. Keep it as it is, only show it.
for var in USE_RBE SOONG_NINJA CUSTOM_NINJA_BIN BASH_ENV; do
    echo "server environment: $var=${!var-<unset>}"
done
# The server runs every build through its own ninja (CUSTOM_NINJA_BIN, its
# build scheduler) and stops a build that goes around it. NinjaBin() of our
# build/soong (build_soong c34e360) returns CUSTOM_NINJA_BIN; the server used
# to patch that function in each checkout, which a new checkout lacked. A
# build/soong without it would run the prebuilt ninja and the server would
# stop the build half-way. Stop here instead.
if [[ -n "${CUSTOM_NINJA_BIN:-}" ]] && ! grep -q 'CUSTOM_NINJA_BIN' build/soong/ui/build/config.go; then
    echo "::error::the server sets CUSTOM_NINJA_BIN=$CUSTOM_NINJA_BIN, but build/soong/ui/build/config.go does not use it (build/soong of the manifest predates build_soong c34e360); the server would stop this build"
    exit 1
fi
# Builds of the organization's build server are the official ones.
export CUSTOM_BUILD_TYPE=OFFICIAL
# The build number, the part of the build fingerprint that tells one build from
# the next. Soong's default is eng.<user>, the same for every build of the
# server, so a build flashed over the previous one had the same fingerprint:
# Android did not take it as an update and kept the package manager's parsed
# manifests of the old system apps (/data/system/package_cache), whose resource
# IDs no longer match the new APKs (wrong labels, permissions and components of
# the old build). A UTC time stamp, once per build; the caller's BUILD_NUMBER
# is kept.
export BUILD_NUMBER="${BUILD_NUMBER:-$(date -u +%Y%m%d.%H%M%S)}"
# ro.build.user and ro.build.host of every partition's build.prop. Soong's
# defaults are the account and the host name of the build server, which do not
# belong in a released build.
export BUILD_USERNAME=reborn
export BUILD_HOSTNAME=pixelexperience
# The release of this build: Settings shows it, as v1.0, next to the build type
# on the Android version screen. Without one, the default of vendor/aosp.
if [[ -n "$PE_RELEASE" ]]; then
    export CUSTOM_RELEASE_VERSION="$PE_RELEASE"
else
    unset CUSTOM_RELEASE_VERSION
fi

set +u
# shellcheck disable=SC1091
source build/envsetup.sh > "$LOGS/envsetup.log" 2>&1
target="aosp_mondrian-$RELEASE-$VARIANT"
status=0
# lunch must run in this shell, not in a pipeline subshell: it exports
# TARGET_PRODUCT, TARGET_RELEASE and TARGET_BUILD_VARIANT for m.
lunch "$target" > "$LOGS/lunch.log" 2>&1 || status=$?
# lunch can return 0 and still leave the target unset; that is a failure too.
if ((status == 0)) && [[ "$TARGET_PRODUCT" != aosp_mondrian || "$TARGET_RELEASE" != "$RELEASE" ]]; then
    echo "lunch $target returned 0 but set TARGET_PRODUCT='$TARGET_PRODUCT' TARGET_RELEASE='$TARGET_RELEASE'"
    status=1
fi
# The product configuration is printed once, by the build itself; lunch's
# copy stays in lunch.log unless lunch fails.
if ((status != 0)); then
    echo "---- lunch.log"; cat "$LOGS/lunch.log"
    echo "---- envsetup.log (last 40 lines)"; tail -n 40 "$LOGS/envsetup.log"
    echo "---- out/ state"; ls -la out/ 2>&1 | head -40
    ls -la out/soong/release-config 2>&1 | head -20
else
    echo "lunch $target: TARGET_PRODUCT=$TARGET_PRODUCT TARGET_RELEASE=$TARGET_RELEASE TARGET_BUILD_VARIANT=$TARGET_BUILD_VARIANT"
fi
banner() { python3 vendor/aosp/tools/pe_banner.py "$@" || true; }
# GApps build (WITH_GMS := true, CUSTOM_GAPPS names the package) or Vanilla.
edition() { if [[ -n "$1" ]]; then echo "GApps ($1)"; else echo "Vanilla (no Google apps)"; fi; }
info=()
if ((status == 0)); then
    pe_version="$(get_build_var CUSTOM_VERSION)"
    info=("Device=$(get_build_var TARGET_DEVICE) (POCO F5 Pro / Redmi K60)"
          "Version=$pe_version"
          "Release=$(get_build_var CUSTOM_RELEASE_VERSION)"
          "Edition=$(edition "$(get_build_var CUSTOM_GAPPS)")"
          "Android=$(get_build_var PLATFORM_VERSION) (${TARGET_RELEASE:-$RELEASE})"
          "Android security patch=$(get_build_var PLATFORM_SECURITY_PATCH)"
          "Vendor security patch=$(get_build_var VENDOR_SECURITY_PATCH) (stock OS3.0.8.0 vendor)"
          "Maintainer=$(get_build_var CUSTOM_MAINTAINER)"
          "CPU 64-bit=$(get_build_var TARGET_ARCH_VARIANT) / $(get_build_var TARGET_CPU_VARIANT) (runtime $(get_build_var TARGET_CPU_VARIANT_RUNTIME))"
          "CPU 32-bit=$(get_build_var TARGET_2ND_ARCH_VARIANT) / $(get_build_var TARGET_2ND_CPU_VARIANT) (runtime $(get_build_var TARGET_2ND_CPU_VARIANT_RUNTIME))"
          "Build ID=$(get_build_var BUILD_ID)"
          "Build number=$BUILD_NUMBER"
          "Build type=$(get_build_var TARGET_BUILD_VARIANT)"
          "Stage=$STAGE")
    if [[ "$STAGE" == bacon ]]; then
        if [[ "$PE_SIGNING" == release ]]; then
            info+=("Signing=release keys of PixelExperience-Reborn")
        else
            info+=("Signing=AOSP test keys")
        fi
    fi
    # Leave out what the product does not define (pe_banner skips empty values).
    args=(); for item in "${info[@]}"; do if [[ -n "${item#*=}" ]]; then args+=(--info "$item"); fi; done
    banner --title "PixelExperience build started on ServerHive" "${args[@]}"
fi
start=$SECONDS
make_args=()
if [[ "$KEEP_GOING" == true ]]; then make_args=(-k); fi
if ((status == 0)); then
    case "$STAGE" in
        graph)  m nothing 2>&1 | tee "$LOGS/build.log" || status=$? ;;
        vendor) m "${make_args[@]}" vendorimage 2>&1 | tee "$LOGS/build.log" || status=$? ;;
        full)   m "${make_args[@]}" 2>&1 | tee "$LOGS/build.log" || status=$? ;;
        bacon)
            if [[ "$PE_SIGNING" == release ]]; then
                # The signed package is made from the target-files package
                # with the OTA tools (sign_release below), not by bacon,
                # whose OTA package would carry the test keys.
                m "${make_args[@]}" target-files-package otatools 2>&1 | tee "$LOGS/build.log" || status=$?
            else
                m "${make_args[@]}" bacon 2>&1 | tee "$LOGS/build.log" || status=$?
            fi ;;
        recovery) m "${make_args[@]}" recoveryimage 2>&1 | tee "$LOGS/build.log" || status=$? ;;
    esac
fi
# Release signing: sign the target-files package, make the OTA package from
# it with the release key, check both, then name it as bacon names its
# package (vendor/aosp/tools/a17_bacon_package.py), from the version the
# build wrote into the signed build.prop. Prints "PE package:" into build.log.
sign_release() {
    local product_out host_out tf work version ota item
    product_out="$(get_build_var PRODUCT_OUT)"
    host_out="$(realpath "$(get_build_var HOST_OUT)")"
    tf="$product_out/obj/PACKAGING/target_files_intermediates/$TARGET_PRODUCT-target_files.zip"
    if [[ ! -f "$tf" ]]; then
        echo "::error::the build made no target-files package ($tf)"
        return 1
    fi
    # signapk runs on the JDK of the tree (lunch puts it into PATH).
    if ! command -v java >/dev/null 2>&1; then
        PATH="$(ls -d "$TREE"/prebuilts/jdk/jdk*/linux-x86/bin | sort -V | tail -1):$PATH"
    fi
    work="$product_out/pe-release"
    echo "::group::Release signing"
    python3 -I "$SCRIPT_DIR/pe_release_sign.py" run --keys "$PE_RELEASE_KEYS" --target-files "$tf" \
        --host-out "$host_out" --tree "$TREE" --work "$work" --log "$LOGS/signing-tools.log" \
        2>&1 | tee "$LOGS/signing.log" || { echo "::endgroup::"; return 1; }
    echo "::endgroup::"
    version="$(sed -n 's/^PE version: //p' "$LOGS/signing.log" | tail -1)"
    ota="$(sed -n 's/^signed OTA: //p' "$LOGS/signing.log" | tail -1)"
    if [[ -z "$version" || ! -f "$ota" ]]; then
        echo "::error::release signing gave no signed OTA package"
        return 1
    fi
    local args=(--ota "$ota" --output "$product_out/$version.zip" --info "Version=$version")
    for item in "${info[@]}"; do
        case "$item" in Device=*|"Build type="*|Android=*|"Android security patch="*|"Vendor security patch="*|Edition=*|Maintainer=*|Signing=*)
            args+=(--info "$item") ;;
        esac
    done
    python3 vendor/aosp/tools/a17_bacon_package.py "${args[@]}" 2>&1 | tee -a "$LOGS/build.log" || return 1
    rm -f "$ota"
    if grep -q '^new APEX keys in the store: ' "$LOGS/signing.log"; then
        summary "- New APEX keys were added to the release key store: back it up again."
    fi
}
if ((status == 0)) && [[ "$STAGE" == bacon && "$PE_SIGNING" == release ]]; then
    sign_release || status=$?
    if ((status == 0)); then
        for i in "${!info[@]}"; do
            [[ "${info[$i]}" == Signing=* ]] && info[$i]="Signing=release keys of PixelExperience-Reborn (checked)"
        done
    fi
fi
elapsed=$((SECONDS - start))
# With keep-going a failed job may hold many failed actions: list each one
# with its first compiler errors (soong_ui keeps their output in out/error.log).
if ((status != 0)) && [[ -s out/error.log ]] && grep -q "^FAILED: " out/error.log; then
    echo "::group::Failed build actions: $(grep -c '^FAILED: ' out/error.log)"
    python3 "$SCRIPT_DIR/summarize_build_errors.py" out/error.log 2>&1 | tee "$LOGS/failed-actions.txt" | head -400 || true
    echo "::endgroup::"
fi
# Kati stops at the first duplicate install and names only its path. List
# every installed path with two rules, the module of each rule and, for a
# module built from source, which modules pull it in (in the job log).
if ((status != 0)) && grep -q "overriding commands for target" "$LOGS/build.log" 2>/dev/null; then
    echo "::group::Duplicate installs: both rules and why each module is installed"
    get_build_var PRODUCT_COPY_FILES > "$LOGS/product-copy-files.txt" 2>/dev/null || true
    python3 "$SCRIPT_DIR/diagnose_duplicate_installs.py" out "$TARGET_PRODUCT" \
        "$LOGS/product-copy-files.txt" "$(get_build_var PRODUCT_OUT)" 2>&1 \
        | tee "$LOGS/duplicate-installs.txt" | head -300 || true
    echo "::endgroup::"
fi
duration="$(printf '%02d:%02d:%02d' $((elapsed / 3600)) $(((elapsed % 3600) / 60)) $((elapsed % 60)))"
package=""
if ((status == 0)) && [[ "$STAGE" == bacon ]]; then
    # CUSTOM_VERSION carries the time of each make run, so the package is
    # named after the build, not after lunch: take the name the build printed.
    package="$(sed -n 's/^PE package: //p' "$LOGS/build.log" | tail -1 | tr -d '\r')"
    if [[ -n "$package" && -f "$package" ]]; then
        for i in "${!info[@]}"; do
            [[ "${info[$i]}" == Version=* ]] && info[$i]="Version=$(basename "$package" .zip)"
        done
        info+=("Package=$(basename "$package")" "Path=$(realpath "$package")"
               "Size=$(du -h "$package" | cut -f1)" "SHA-256=$(sha256sum "$package" | cut -d' ' -f1)")
    else
        echo "bacon finished but the PE package is missing (no 'PE package:' line or no file)"
        status=1
    fi
fi
info+=("Time=$duration")
args=(--status "$status"); for item in "${info[@]}"; do args+=(--info "$item"); done
banner --title "PixelExperience build finished" "${args[@]}"
set -u
for f in error.log soong.log verbose.log.gz build.trace.gz; do
    [[ -f "out/$f" ]] && cp "out/$f" "$LOGS/" || true
done
if ((${#info[@]})); then
    summary "| | |"
    summary "|---|---|"
    for item in "${info[@]}"; do if [[ -n "${item#*=}" ]]; then summary "| ${item%%=*} | \`${item#*=}\` |"; fi; done
    summary ""
fi
if ((status == 0)); then
    summary "- [PASS] \`lunch $target\` and the $STAGE stage in $duration"
else
    summary "- [FAIL] \`lunch $target\` / $STAGE stage, first errors:"
    summary '```'
    { grep -m40 -E "error:|FAILED:|Error|error " "$LOGS/build.log" "$LOGS/lunch.log" 2>/dev/null || true; } \
        | cut -c1-300 >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
    summary '```'
fi
exit "$status"
