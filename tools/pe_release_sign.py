#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Release signing of a PixelExperience-Reborn build, on the build server.

AOSP's own release flow ("Sign builds for release"): the target-files
package of the build is signed with the keys of the release key store
(tools/pe_release_keys.py) by sign_target_files_apks, the OTA package is made
from the signed target-files by ota_from_target_files with the release key,
and the result is checked before it becomes the PixelExperience package.

What gets the release keys (sign_target_files_apks):
  - every APK signed with an AOSP key (testkey/devkey -> releasekey,
    platform, shared, media, networkstack, sdk_sandbox, bluetooth, nfc ->
    their own keys) and every APK signed with another public test
    certificate of the source tree (resources APKs of the mainline modules)
    -> releasekey. PRESIGNED APKs (Google apps, prebuilt apps signed by their
    vendor) keep their own signature;
  - every APEX built from source: its own container and payload keys
    (created in the store when an APEX has none yet);
  - vbmeta and each partition chained to it (recovery, vbmeta_system): the
    AVB key of the store, SHA256_RSA4096. The structure of vbmeta, its
    rollback indexes and its flags stay those of the build;
  - the OTA keys of recovery and update_engine (-o), and the build tags
    (release-keys in place of test-keys).
The signing stops when a key is missing, when an APK or APEX would keep a
public test key, when a partition of vbmeta has no key option, when the
build carries the userdebug sepolicy of GSIs or a debuggable boot ramdisk,
or when vbmeta disables verification.

The check of the result (verify) reads the signed files themselves: the
signer certificate of every APK and APEX container, the payload key of every
APEX, the AVB keys and flags of vbmeta and its chained partitions (in-tree
avbtool), the OTA certificates of recovery and update_engine, the build tags
of every build.prop, and the signature of the OTA package and its payload
(in-tree check_ota_package_signature).
"""
import argparse
import hashlib
import io
import os
import re
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pe_release_keys as keys  # noqa: E402

DEFAULT_DEV_CERTIFICATE = "build/make/target/product/security/testkey"
SPECIAL_CERTS = ("PRESIGNED", "EXTERNAL", "")
CERT_SUFFIX = ".x509.pem"
AVB_ALGORITHM = "SHA256_RSA4096"
# Partitions sign_target_files_apks has an --avb_<partition>_key option for.
AVB_SIGNABLE = ("vbmeta", "boot", "init_boot", "recovery", "system", "system_other",
                "vendor", "dtbo", "vbmeta_system", "vbmeta_vendor")
DEBUG_SEPOLICY = ("SYSTEM_EXT/etc/selinux/userdebug_plat_sepolicy.cil",
                  "SYSTEM/system_ext/etc/selinux/userdebug_plat_sepolicy.cil")
FORCE_DEBUGGABLE = ("BOOT/RAMDISK/force_debuggable", "BOOT/RAMDISK/first_stage_ramdisk/force_debuggable")
APK_SIG_BLOCK_MAGIC = b"APK Sig Block 42"
APK_SIGNATURE_SCHEME_V3 = 0xf05368c0
APK_SIGNATURE_SCHEME_V2 = 0x7109871a
PROP_FILES = ("build.prop", "/default.prop", "/prop.default")
# The CTS shim APEX (build/make/target/product/updatable_apex.mk) is a
# prebuilt of system/apex that AOSP signs with its test keys on purpose: the
# CTS staged-install tests update it with shim versions signed with the same
# keys, and apexd (apexd/apex_shim.cpp) accepts an update of it only when the
# SHA-512 of the update is listed in etc/hash.txt of the preinstalled shim.
# It keeps that signature, as sign_target_files_apks keeps every PRESIGNED
# APEX, but only when it is the unmodified AOSP prebuilt of the tree.
CTS_SHIM_APEX = "com.android.apex.cts.shim.apex"
CTS_SHIM_PREBUILTS = "system/apex/shim/prebuilts/*/com.android.apex.cts.shim.v1.apex"


class SignError(Exception):
    pass


# What a damaged or unexpected archive raises while its signature is read.
READ_ERRORS = (SignError, subprocess.CalledProcessError, zipfile.BadZipFile, struct.error, ValueError, KeyError)


def parse_attributes(line):
    return dict(re.findall(r'(\w+)="([^"]*)"', line))


def parse_info(text):
    info = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    return info


def read_text(zf, name, default=None):
    try:
        return zf.read(name).decode()
    except KeyError:
        if default is None:
            raise SignError(f"the target-files package has no {name}")
        return default


def apex_file_key(name):
    """The META/apexkeys.txt name of an APEX file, as GetApexFilename of
    sign_target_files_apks: a compressed APEX (.capex) is listed as .apex."""
    name = os.path.basename(name)
    return name[:-len(".capex")] + ".apex" if name.endswith(".capex") else name


def apex_base(name):
    for ext in (".capex", ".apex"):
        if name.endswith(ext):
            return name[:-len(ext)]
    raise SignError(f"unexpected APEX name {name!r} in META/apexkeys.txt")


class Plan:
    """The key of everything sign_target_files_apks signs, from the build's META files."""

    def __init__(self):
        self.key_map = {}            # certificate (no extension) -> store key (no extension)
        self.extra_apks = {}         # APEX file name -> container key (no extension)
        self.extra_payload = {}      # APEX file name -> payload key (.pem)
        self.avb = []                # (partition, key, algorithm)
        self.apk_expect = {}         # APK file name -> store key, or None (keeps its signature)
        self.apex_expect = {}        # APEX file name -> (container key, payload key or None), or None
        self.apexes = set()          # APEX names that need keys in the store
        self.source_test_certs = set()  # public test certificates of the source tree that get releasekey
        self.payload_test_keys = set()  # public payload keys of the source tree (avbpubkey files)
        self.ota_keys = []
        self.not_in_image = []       # "<APK> (<certificate>)": listed in META/apkcerts.txt, not in the build
        self.cts_shim = None         # (path in the target-files, SHA-256) of the AOSP CTS shim APEX
        self.payload_bits = {}       # APEX name (no extension) -> RSA size of its payload key in the build

    def sign_args(self, store):
        args = ["-o", "-d", str(store)]
        for src, dest in sorted(self.key_map.items()):
            args += ["-k", f"{src}={dest}"]
        for name, key in sorted(self.extra_apks.items()):
            args += ["-e", f"{name}={key}"]
        for name, key in sorted(self.extra_payload.items()):
            args += ["--extra_apex_payload_key", f"{name}={key}"]
        for part, key, algorithm in self.avb:
            args += [f"--avb_{part}_key", str(key), f"--avb_{part}_algorithm", algorithm]
        return args


def payload_key_bits(zf, name, names):
    """RSA size of the payload key of APEX `name` in the target-files, or None."""
    for entry in sorted(names):
        if (entry.endswith((".apex", ".capex")) and "/apex/" in "/" + entry
                and apex_file_key(entry) == apex_file_key(name)):
            pub = apex_public_key(zf.read(entry))
            if pub and len(pub) >= 4:
                return struct.unpack("!I", pub[:4])[0]
    return None


def make_plan(zf, store):
    store = Path(store)
    names = set(zf.namelist())
    misc = parse_info(read_text(zf, "META/misc_info.txt"))
    plan = Plan()
    errors = []

    if misc.get("avb_enable") != "true":
        errors.append("AVB is not enabled (avb_enable in META/misc_info.txt)")
    if misc.get("ab_update") != "true":
        errors.append("the build is not an A/B build (ab_update in META/misc_info.txt)")
    for k, v in misc.items():
        if k.startswith("avb_"):
            for flags in re.findall(r"(?<!\S)--flags(?:\s+|=)(\d+)", v):
                if int(flags) & 3:   # 1: hashtree disabled, 2: verification disabled
                    errors.append(f"{k} disables verification ({v})")
    for name in DEBUG_SEPOLICY:
        if name in names:
            errors.append(f"{name}: the userdebug sepolicy of GSIs is not signed for release")
    for name in FORCE_DEBUGGABLE:
        if name in names:
            errors.append(f"{name}: a debuggable boot ramdisk is not signed for release")
    for k in ("extra_ota_keys", "extra_recovery_keys"):
        if misc.get(k):
            errors.append(f"{k} is set ({misc[k]}): only the release key may verify OTA packages")

    devkey = misc.get("default_system_dev_certificate", DEFAULT_DEV_CERTIFICATE)
    devdir = os.path.dirname(devkey)
    # META/apkcerts.txt lists every app module of the source tree, also the
    # ones the product does not install: the CTS carrier API tests, signed with
    # cts_uicc_2021 (the key of the CTS test SIM), are such apps. Like
    # sign_target_files_apks, which checks only the APKs of the package, an
    # app that is not in the package needs no release key; one that is in it
    # and has no key is refused, and the check of the signed build refuses an
    # APK still signed with any public test certificate of the tree.
    in_image = {os.path.basename(n) for n in names if n.endswith(".apk")}

    def store_key_for(cert_noext, signed=None):
        if os.path.dirname(cert_noext) == devdir:
            base = os.path.basename(cert_noext)
            name = "releasekey" if base in ("testkey", "devkey") else base
            if name not in keys.APK_KEYS:
                if signed and signed != "OTA key" and signed not in in_image:
                    plan.not_in_image.append(f"{signed} ({base})")
                    return None
                what = f"{signed}: " if signed else ""
                errors.append(f"{what}no release key for the AOSP certificate {base} (not in the key store layout)")
                return None
        else:
            # Any other certificate of the source tree is a published test key.
            plan.source_test_certs.add(cert_noext)
            name = "releasekey"
        return str(store / name)

    for line in read_text(zf, "META/apkcerts.txt").splitlines():
        a = parse_attributes(line)
        if "name" not in a:
            continue
        cert = a.get("certificate", "")
        if cert in SPECIAL_CERTS:
            plan.apk_expect[a["name"]] = None
            continue
        if not cert.endswith(CERT_SUFFIX):
            errors.append(f"{a['name']}: unexpected certificate {cert!r} in META/apkcerts.txt")
            continue
        src = cert[:-len(CERT_SUFFIX)]
        dest = store_key_for(src, a["name"])
        if dest:
            plan.key_map[src] = dest
            plan.apk_expect[a["name"]] = dest

    for k in read_text(zf, "META/otakeys.txt", default="").split():
        if not k.endswith(CERT_SUFFIX):
            errors.append(f"unexpected OTA key {k!r} in META/otakeys.txt")
            continue
        src = k[:-len(CERT_SUFFIX)]
        if os.path.dirname(src) != devdir:
            errors.append(f"OTA key {k} is not an AOSP key of {devdir}")
            continue
        dest = store_key_for(src, "OTA key")
        if dest:
            plan.key_map[src] = dest
            plan.ota_keys.append(dest)
    if not plan.ota_keys:
        plan.ota_keys.append(str(store / "releasekey"))
    if set(plan.ota_keys) != {str(store / "releasekey")}:
        errors.append("the OTA keys of the build map to " + ", ".join(sorted(set(plan.ota_keys)))
                      + "; only releasekey may verify OTA packages")

    for line in read_text(zf, "META/apexkeys.txt", default="").splitlines():
        a = parse_attributes(line)
        if "name" not in a:
            continue
        name = a["name"]
        if a.get("container_certificate") == "PRESIGNED":
            plan.apex_expect[apex_file_key(name)] = None
            continue
        base = apex_base(name)
        plan.apexes.add(base)
        container, payload = keys.apex_key_paths(store, base)
        plan.extra_apks[name] = container
        expect_payload = None
        if a.get("private_key") != "PRESIGNED":
            plan.extra_payload[name] = payload
            expect_payload = payload
            # apex_utils signs a payload with the algorithm of its footer
            # (SHA256_RSA<bits> of the key it was built with), and avbtool
            # refuses a key of another size: the release payload key has the
            # size of the build's one.
            bits = payload_key_bits(zf, name, names)
            if bits:
                plan.payload_bits[base] = bits
            if a.get("public_key"):
                plan.payload_test_keys.add(a["public_key"])
        cert = a.get("container_certificate", "")
        if cert.endswith(CERT_SUFFIX):
            plan.source_test_certs.add(cert[:-len(CERT_SUFFIX)])
        plan.apex_expect[apex_file_key(name)] = (container, expect_payload)

    avb_key = store / keys.AVB_KEY
    for k in sorted(misc):
        m = re.fullmatch(r"avb_(\w+)_key_path", k)
        if not m or not misc[k]:
            continue
        part = m.group(1)
        if part not in AVB_SIGNABLE:
            errors.append(f"{k}: sign_target_files_apks cannot give the chained partition {part} a release key")
            continue
        plan.avb.append((part, str(avb_key), AVB_ALGORITHM))
    if not any(part == "vbmeta" for part, _, _ in plan.avb):
        errors.append("no avb_vbmeta_key_path in META/misc_info.txt: vbmeta would keep its key")

    if errors:
        raise SignError("the build cannot be signed for release:\n  " + "\n  ".join(errors))
    return plan


# ---- reading signatures ---------------------------------------------------

def _central_directory_offset(data):
    eocd = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if eocd < 0:
        raise SignError("not a zip archive")
    offset = struct.unpack_from("<I", data, eocd + 16)[0]
    if offset == 0xFFFFFFFF and data[eocd - 20:eocd - 16] == b"PK\x06\x07":
        z64 = struct.unpack_from("<Q", data, eocd - 12)[0]
        if data[z64:z64 + 4] == b"PK\x06\x06":
            offset = struct.unpack_from("<Q", data, z64 + 48)[0]
    return offset


def apk_signing_block(data):
    """The ID-value pairs of the APK Signing Block, or {} without one."""
    cd = _central_directory_offset(data)
    if cd < 32 or data[cd - 16:cd] != APK_SIG_BLOCK_MAGIC:
        return {}
    size = struct.unpack_from("<Q", data, cd - 24)[0]
    start = cd - size - 8
    if start < 0 or struct.unpack_from("<Q", data, start)[0] != size:
        raise SignError("malformed APK Signing Block")
    pairs, pos, end = {}, start + 8, cd - 24
    while pos + 12 <= end:
        length = struct.unpack_from("<Q", data, pos)[0]
        pair_id = struct.unpack_from("<I", data, pos + 8)[0]
        pairs[pair_id] = data[pos + 12:pos + 8 + length]
        pos += 8 + length
    return pairs


def _length_prefixed(buf, pos):
    n = struct.unpack_from("<I", buf, pos)[0]
    if pos + 4 + n > len(buf):
        raise SignError("truncated APK signature")
    return buf[pos + 4:pos + 4 + n], pos + 4 + n


def first_signer_certificate(scheme_block):
    """The first certificate of the first signer of a v2/v3 block (DER)."""
    signers, _ = _length_prefixed(scheme_block, 0)
    signer, _ = _length_prefixed(signers, 0)
    signed_data, _ = _length_prefixed(signer, 0)
    _, pos = _length_prefixed(signed_data, 0)   # digests
    certificates, _ = _length_prefixed(signed_data, pos)
    cert, _ = _length_prefixed(certificates, 0)
    return cert


def signer_certificate(data):
    """DER certificate that signs an APK or APEX (v3, v2, else the v1 JAR signature)."""
    pairs = apk_signing_block(data)
    for scheme in (APK_SIGNATURE_SCHEME_V3, APK_SIGNATURE_SCHEME_V2):
        if scheme in pairs:
            return first_signer_certificate(pairs[scheme])
    with zipfile.ZipFile(io.BytesIO(data)) as apk:
        sig = [n for n in apk.namelist() if re.fullmatch(r"META-INF/[^/]+\.(RSA|DSA|EC)", n)]
        if not sig:
            raise SignError("not signed")
        pem = subprocess.run(["openssl", "pkcs7", "-inform", "DER", "-print_certs"],
                             input=apk.read(sig[0]), capture_output=True, check=True).stdout.decode()
    return keys.pem_to_der(pem, "CERTIFICATE")


def apex_pubkey(data):
    """The apex_pubkey entry of an APEX (or a compressed APEX's copy of it), or None."""
    with zipfile.ZipFile(io.BytesIO(data)) as apex:
        return apex.read("apex_pubkey") if "apex_pubkey" in apex.namelist() else None


def apex_layers(name, data, errors):
    """The APEX, and for a compressed one also the APEX inside it, both signed by
    apex_utils.SignCompressedApex with the container key: (what, bytes, outer)."""
    if not name.endswith(".capex"):
        return [(name, data, False)]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as capex:
            inner = capex.read("original_apex")
    except (KeyError, zipfile.BadZipFile) as e:
        errors.append(f"{name}: no original_apex in the compressed APEX ({e})")
        return [(name, data, True)]
    return [(name, data, True), (f"{name}!original_apex", inner, False)]


def apex_public_key(data):
    """The payload public key of an APEX, or of the APEX inside a compressed one."""
    with zipfile.ZipFile(io.BytesIO(data)) as apex:
        names = apex.namelist()
        if "apex_pubkey" in names:
            return apex.read("apex_pubkey")
        if "original_apex" in names:
            return apex_public_key(apex.read("original_apex"))
    return None


def _avbtool_header(output):
    """Public key SHA-1, algorithm and flags of each vbmeta in avbtool info_image output."""
    header = output.split("Descriptors:", 1)[0]
    found = dict(re.findall(r"^(Public key \(sha1\)|Algorithm|Flags):\s*(\S+)", header, re.M))
    chained = re.findall(r"Chain Partition descriptor:.*?Partition Name:\s*(\S+).*?Public key \(sha1\):\s*(\S+)",
                         output, re.S)
    return found, chained


# ---- the check of the signed build ------------------------------------------

def public_test_certificates(plan, tree):
    """SHA-256 -> path of every public test certificate the build knows of."""
    forbidden = {}
    for pem in sorted((Path(tree) / os.path.dirname(DEFAULT_DEV_CERTIFICATE)).glob("*" + CERT_SUFFIX)):
        forbidden[keys.cert_fingerprint(pem)] = str(pem.relative_to(tree))
    for cert in sorted(plan.source_test_certs):
        p = Path(tree) / (cert + CERT_SUFFIX)
        if p.is_file():
            forbidden[keys.cert_fingerprint(p)] = cert + CERT_SUFFIX
    return forbidden


def check_presigned(zf, plan, tree):
    """PRESIGNED APKs and APEXes keep their signature: none may be a public test key.

    A prebuilt signed with the AOSP test platform key and declared PRESIGNED
    would keep that published key, and lose the platform signature it needs
    once the platform key is the release one.
    """
    forbidden = public_test_certificates(plan, tree)
    shim_prebuilts = {keys.sha256_hex(p.read_bytes()) for p in sorted(Path(tree).glob(CTS_SHIM_PREBUILTS))}
    errors, count = [], 0
    for name in zf.namelist():
        base = os.path.basename(name)
        if name.endswith(".apk") and plan.apk_expect.get(base, "") is None:
            pass
        elif name.endswith((".apex", ".capex")) and plan.apex_expect.get(apex_file_key(base), "") is None:
            pass
        else:
            continue
        count += 1
        data = zf.read(name)
        try:
            sha = keys.sha256_hex(signer_certificate(data))
        except READ_ERRORS as e:
            errors.append(f"{name}: PRESIGNED but its signature cannot be read ({e})")
            continue
        if sha in forbidden and base == CTS_SHIM_APEX:
            digest = keys.sha256_hex(data)
            if digest in shim_prebuilts:
                plan.cts_shim = (name, digest)
            else:
                errors.append(f"{name}: signed with the public test certificate {forbidden[sha]} but not "
                              f"the CTS shim APEX of AOSP ({CTS_SHIM_PREBUILTS} of the tree)")
        elif sha in forbidden:
            errors.append(f"{name}: PRESIGNED with the public test certificate {forbidden[sha]}; "
                          "declare its real certificate (platform, ...) so that it is signed for release")
    return errors, count


def verify(signed_tf, ota, store, plan, host_out, tree):
    store = Path(store)
    errors, report = [], {}
    release_cert = store / "releasekey.x509.pem"
    release_sha = keys.cert_fingerprint(release_cert)
    release_spki = keys.cert_public_key_der(release_cert)
    avb_sha1 = hashlib.sha1(keys.avb_public_key_of(store / keys.AVB_KEY)).hexdigest()
    cert_sha = {}

    def fingerprint_of(key_noext):
        if key_noext not in cert_sha:
            cert_sha[key_noext] = keys.cert_fingerprint(key_noext + CERT_SUFFIX)
        return cert_sha[key_noext]

    forbidden = public_test_certificates(plan, tree)
    forbidden_payload = set()
    for pub in sorted(plan.payload_test_keys):
        p = Path(tree) / pub
        if p.is_file():
            forbidden_payload.add(p.read_bytes())

    signed_by = {}
    with zipfile.ZipFile(signed_tf) as zf:
        names = zf.namelist()
        for name in names:
            base = os.path.basename(name)
            if name.endswith(".apk"):
                expect = plan.apk_expect.get(base, "missing")
                if expect is None:
                    signed_by["kept (PRESIGNED)"] = signed_by.get("kept (PRESIGNED)", 0) + 1
                    continue
                try:
                    actual = keys.sha256_hex(signer_certificate(zf.read(name)))
                except READ_ERRORS as e:
                    errors.append(f"{name}: cannot read its signature ({e})")
                    continue
                if actual in forbidden:
                    errors.append(f"{name}: still signed with the public test certificate {forbidden[actual]}")
                elif expect == "missing":
                    errors.append(f"{name}: not in META/apkcerts.txt")
                elif actual != fingerprint_of(expect):
                    errors.append(f"{name}: signed with {actual[:16]}…, expected the release key {Path(expect).name}")
                else:
                    signed_by[Path(expect).name] = signed_by.get(Path(expect).name, 0) + 1
            elif name.endswith((".apex", ".capex")):
                expect = plan.apex_expect.get(apex_file_key(base), "missing")
                if expect is None and plan.cts_shim and name == plan.cts_shim[0]:
                    if keys.sha256_hex(zf.read(name)) != plan.cts_shim[1]:
                        errors.append(f"{name}: no longer the CTS shim APEX of AOSP")
                    signed_by["APEX kept (AOSP CTS shim)"] = signed_by.get("APEX kept (AOSP CTS shim)", 0) + 1
                    continue
                if expect is None:
                    signed_by["APEX kept (PRESIGNED)"] = signed_by.get("APEX kept (PRESIGNED)", 0) + 1
                    continue
                if expect == "missing":
                    errors.append(f"{name}: not in META/apexkeys.txt")
                    continue
                container, payload = expect
                for what, data, outer in apex_layers(name, zf.read(name), errors):
                    try:
                        actual = keys.sha256_hex(signer_certificate(data))
                    except READ_ERRORS as e:
                        errors.append(f"{what}: cannot read its container signature ({e})")
                        continue
                    if actual != fingerprint_of(container):
                        errors.append(f"{what}: container not signed with its release key")
                    if not payload:
                        continue
                    pub = apex_pubkey(data)
                    if pub is None:
                        if not outer:   # a compressed APEX may carry no copy of the key
                            errors.append(f"{what}: no apex_pubkey")
                    elif pub in forbidden_payload:
                        errors.append(f"{what}: payload still signed with its public test key")
                    elif pub != keys.avb_public_key_of(payload):
                        errors.append(f"{what}: payload key is not its release key")
                signed_by["APEX (own keys)"] = signed_by.get("APEX (own keys)", 0) + 1

        otacerts = [n for n in names if n.endswith("/otacerts.zip")]
        if not otacerts:
            errors.append("no otacerts.zip in the signed build")
        for name in otacerts:
            with zipfile.ZipFile(io.BytesIO(zf.read(name))) as certs:
                shas = sorted(keys.sha256_hex(keys.pem_to_der(certs.read(n).decode(), "CERTIFICATE"))
                              for n in certs.namelist())
            if shas != [release_sha]:
                errors.append(f"{name}: OTA certificates are not exactly the release key")
        if "SYSTEM/etc/security/otacerts.zip" not in names:
            errors.append("no SYSTEM/etc/security/otacerts.zip (the keys of update_engine and of recovery)")
        # update_engine verifies payloads with otacerts.zip; sign_target_files_apks
        # no longer writes update-payload-key.pub.pem (b/116660991). A stale one
        # left in the build must not hold another key.
        payload_keys = [n for n in names if n.endswith("update_engine/update-payload-key.pub.pem")]
        for name in payload_keys:
            if keys.pem_to_der(zf.read(name).decode(), "PUBLIC KEY") != release_spki:
                errors.append(f"{name}: update_engine key is not the release key")

        props = 0
        for name in names:
            if not name.endswith(PROP_FILES) or name.startswith("IMAGES/"):
                continue
            props += 1
            for k, v in parse_info(zf.read(name).decode(errors="replace")).items():
                bad = False
                if k.startswith("ro.") and k.endswith(".build.tags"):
                    bad = v != "release-keys"
                elif k.endswith((".build.fingerprint", ".build.thumbprint")) and k.startswith("ro."):
                    bad = not v.endswith("/release-keys")
                elif k == "ro.build.description":
                    bad = not v.endswith(" release-keys")
                if bad or "test-keys" in v or "dev-keys" in v:
                    errors.append(f"{name}: {k}={v}")
        report["property files"] = props

        version = parse_info(read_text(zf, "SYSTEM/build.prop")).get("org.pixelexperience.version.display", "")

        avbtool = Path(host_out) / "bin" / "avbtool"
        with tempfile.TemporaryDirectory(prefix="pe-avb-") as tmp:
            for part, _, algorithm in plan.avb:
                image = f"IMAGES/{part}.img"
                if image not in names:
                    errors.append(f"{image} is missing from the signed build")
                    continue
                path = zf.extract(image, tmp)
                p = subprocess.run([str(avbtool), "info_image", "--image", path], capture_output=True, text=True)
                os.unlink(path)
                if p.returncode != 0:
                    errors.append(f"avbtool info_image {image}: {p.stderr.strip()[-300:]}")
                    continue
                header, chained = _avbtool_header(p.stdout)
                if header.get("Public key (sha1)") != avb_sha1:
                    errors.append(f"{image}: not signed with the release AVB key")
                if header.get("Algorithm") != algorithm:
                    errors.append(f"{image}: algorithm {header.get('Algorithm')}, expected {algorithm}")
                if header.get("Flags") != "0":
                    errors.append(f"{image}: vbmeta flags {header.get('Flags')} (verification must stay on)")
                for partition, sha1 in chained:
                    if sha1 != avb_sha1:
                        errors.append(f"{image}: chained partition {partition} has another key")
        report["AVB images"] = len(plan.avb)

    with zipfile.ZipFile(ota) as z:
        try:
            otacert = keys.pem_to_der(z.read("META-INF/com/android/otacert").decode(), "CERTIFICATE")
            if keys.sha256_hex(otacert) != release_sha:
                errors.append("the OTA package names another certificate than the release key")
        except KeyError:
            errors.append("the OTA package has no META-INF/com/android/otacert")
        for required in ("payload.bin", "payload_properties.txt"):
            if required not in z.namelist():
                errors.append(f"the OTA package has no {required}")
    env = dict(os.environ, PATH=str(Path(host_out) / "bin") + os.pathsep + os.environ.get("PATH", ""))
    p = subprocess.run([str(Path(host_out) / "bin" / "check_ota_package_signature"), str(release_cert), str(ota)],
                       capture_output=True, text=True, env=env)
    if p.returncode != 0:
        errors.append("check_ota_package_signature: " + (p.stdout + p.stderr).strip()[-600:])
    report["signed"] = signed_by
    return errors, report, version


# ---- the whole flow ----------------------------------------------------------

def _run_logged(cmd, log, env):
    with open(log, "a") as out:
        out.write("$ " + " ".join(cmd) + "\n")
        out.flush()
        p = subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT, env=env)
    if p.returncode != 0:
        tail = Path(log).read_text(errors="replace").splitlines()[-60:]
        raise SignError(f"{Path(cmd[0]).name} failed (exit {p.returncode}); last lines of the log:\n"
                        + "\n".join(tail))


def run(args):
    store = keys.check_store(args.keys)
    tf = Path(args.target_files)
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    for old in work.glob("*.zip"):
        old.unlink()
    signed = work / (tf.stem + "-signed.zip")
    ota = work / (tf.stem.replace("-target_files", "") + "-ota-signed.zip")
    host_out = Path(args.host_out).resolve()
    bindir = host_out / "bin"
    env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""))

    with zipfile.ZipFile(tf) as zf:
        plan = make_plan(zf, store)
        errors, presigned = check_presigned(zf, plan, args.tree)
    if errors:
        raise SignError("the build cannot be signed for release:\n  " + "\n  ".join(errors))
    print(f"PRESIGNED APKs and APEXes (they keep their own signature): {presigned}, none with a test key"
          + (", but the CTS shim APEX of AOSP" if plan.cts_shim else ""))
    if plan.cts_shim:
        print(f"{plan.cts_shim[0]}: the AOSP prebuilt, test-signed by AOSP on purpose; apexd accepts only "
              "the updates of it listed in its etc/hash.txt")
    if plan.not_in_image:
        print("apps of the source tree that are not in the build (no release key needed): "
              + ", ".join(sorted(plan.not_in_image)))
    created = keys.ensure_apex_keys(store, plan.apexes, payload_bits=plan.payload_bits)
    for apex in created:
        print(f"new APEX keys in the store: {apex}")
    print(f"release keys: {len(plan.key_map)} certificate mappings, {len(plan.extra_apks)} APEXes, "
          f"AVB: {', '.join(p for p, _, _ in plan.avb)}; "
          f"{len(plan.source_test_certs)} other test certificates of the source tree -> releasekey")
    print("signing the target-files package (sign_target_files_apks)…", flush=True)
    _run_logged([str(bindir / "sign_target_files_apks"), "-v", "-p", str(host_out),
                 *plan.sign_args(store), str(tf), str(signed)], args.log, env)
    print("making the OTA package from the signed target-files (ota_from_target_files)…", flush=True)
    _run_logged([str(bindir / "ota_from_target_files"), "-v", "-p", str(host_out),
                 "-k", str(store / "releasekey"), str(signed), str(ota)], args.log, env)
    print("checking the signed build…", flush=True)
    errors, report, version = verify(signed, ota, store, plan, host_out, args.tree)
    for who, count in sorted(report["signed"].items()):
        print(f"  {who:<24} {count}")
    print(f"  build.prop files checked {report['property files']}, AVB images checked {report['AVB images']}")
    if errors:
        ota.unlink(missing_ok=True)
        raise SignError("the signed build failed its check:\n  " + "\n  ".join(errors))
    if not version:
        raise SignError("no org.pixelexperience.version.display in SYSTEM/build.prop")
    print("release signature: verified")
    print(f"signed target-files: {signed}")
    print(f"signed OTA: {ota}")
    print(f"PE version: {version}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="sign, make the OTA package and check it")
    r.add_argument("--keys", required=True, type=Path)
    r.add_argument("--target-files", required=True, type=Path)
    r.add_argument("--host-out", required=True, type=Path)
    r.add_argument("--tree", required=True, type=Path)
    r.add_argument("--work", required=True, type=Path)
    r.add_argument("--log", required=True, type=Path)
    p = sub.add_parser("plan", help="show the arguments of sign_target_files_apks (no signing)")
    p.add_argument("--keys", required=True, type=Path)
    p.add_argument("--target-files", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            run(args)
        else:
            with zipfile.ZipFile(args.target_files) as zf:
                print("\n".join(make_plan(zf, args.keys).sign_args(args.keys)))
    except (SignError, keys.KeyStoreError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
