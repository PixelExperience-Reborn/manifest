#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The release keys of PixelExperience-Reborn on the build server.

The keys are created on the server itself, once, with openssl, and stay in
a directory there (mode 0700, files 0600). They never go into git, the
source tree, out/, the job logs or an artifact: this tool prints only the
SHA-256 fingerprints of the certificates and of the public keys.

Keys of the store (the AOSP layout of sign_target_files_apks):
  <name>.pk8 + <name>.x509.pem   APK keys: releasekey (in place of the AOSP
                                 testkey), platform, shared, media,
                                 networkstack, sdk_sandbox, bluetooth, nfc
  avb.pem                        AVB key of vbmeta and its chained partitions
  apex/<apex>.pk8 + .x509.pem    container key of each APEX built from source
  apex/<apex>.pem                payload key of that APEX
All of them are RSA 4096 (exponent 65537); the certificates are SHA-256,
self-signed, valid for 10000 days, as development/tools/make_key makes them,
without an e-mail address in the subject.

  init         create the store with every key; nothing if it is complete.
               A store with some keys missing is refused: it is damaged and
               is restored from its backup, never filled with new keys that
               the phones of the earlier builds do not know.
  check        the store has every key (the signing step runs this first).
  apex NAME..  create the missing keys of these APEXes (a new APEX gets its
               own keys; the keys of an APEX that has them are kept).
  fingerprints the fingerprints of every certificate and public key.
No command overwrites or removes a key.
"""
import argparse
import base64
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

STORE_VERSION = "pe-release-keys 1"
MARKER = "KEYSTORE"
# releasekey signs what AOSP signs with testkey (and devkey), and the OTA.
APK_KEYS = ("releasekey", "platform", "shared", "media", "networkstack",
            "sdk_sandbox", "bluetooth", "nfc")
AVB_KEY = "avb.pem"
APEX_DIR = "apex"
BITS = 4096
DAYS = 10000
ORGANIZATION = "PixelExperience-Reborn"
APEX_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class KeyStoreError(Exception):
    pass


def _openssl(*args, stdin=None):
    try:
        p = subprocess.run(["openssl", *args], input=stdin, capture_output=True)
    except FileNotFoundError:
        raise KeyStoreError("openssl is not installed on the build server (apt-get install openssl)")
    if p.returncode != 0:
        # openssl's stderr names files and errors, never key material.
        raise KeyStoreError(f"openssl {args[0]} failed: {p.stderr.decode(errors='replace').strip()[-500:]}")
    return p.stdout


def pem_to_der(text, label):
    m = re.search(rf"-----BEGIN {label}-----(.+?)-----END {label}-----", text, re.S)
    if not m:
        raise KeyStoreError(f"no PEM block {label}")
    return base64.b64decode("".join(m.group(1).split()))


def cert_der(path):
    return pem_to_der(Path(path).read_text(), "CERTIFICATE")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def cert_fingerprint(path):
    """SHA-256 of the DER certificate: the APK signer digest apksigner prints."""
    return sha256_hex(cert_der(path))


def cert_public_key_der(path):
    """SubjectPublicKeyInfo of a certificate (update-payload-key.pub.pem)."""
    return pem_to_der(_openssl("x509", "-in", str(path), "-noout", "-pubkey").decode(), "PUBLIC KEY")


def rsa_modulus(private_key_path):
    out = _openssl("rsa", "-in", str(private_key_path), "-noout", "-modulus").decode().strip()
    if not out.startswith("Modulus="):
        raise KeyStoreError(f"no RSA modulus in {Path(private_key_path).name}")
    return int(out[len("Modulus="):], 16)


def avb_public_key(modulus, bits=None):
    """The public key in the AVB format of avbtool extract_public_key.

    AvbRSAPublicKeyHeader (key_num_bits, n0inv) followed by the modulus and
    rr = (2^key_num_bits)^2 mod n, all big endian: the bytes of an APEX's
    apex_pubkey and of the key whose SHA-1 avbtool info_image shows.
    """
    bits = bits or modulus.bit_length()
    if bits % 8:
        raise KeyStoreError("RSA key size is not a whole number of bytes")
    b = 2 ** 32
    n0inv = b - pow(modulus % b, -1, b)
    rr = pow(2 ** bits, 2, modulus)
    size = bits // 8
    return struct.pack("!II", bits, n0inv) + modulus.to_bytes(size, "big") + rr.to_bytes(size, "big")


def avb_public_key_of(private_key_path):
    return avb_public_key(rsa_modulus(private_key_path))


def _apk_key_files(store, name):
    return Path(store) / f"{name}.pk8", Path(store) / f"{name}.x509.pem"


def _apex_key_files(store, apex):
    d = Path(store) / APEX_DIR
    return d / f"{apex}.pk8", d / f"{apex}.x509.pem", d / f"{apex}.pem"


# X.520 upper bounds (RFC 5280): openssl refuses a longer OU or CN.
DN_MAX = 64


def _dn_name(text):
    """text, or a shortened form of it with a hash, of at most DN_MAX characters."""
    if len(text) <= DN_MAX:
        return text
    return text[:DN_MAX - 9] + "~" + hashlib.sha256(text.encode()).hexdigest()[:8]


def _distinguished_name(name):
    """(OU, CN) of a key's certificate: the key's name, with the organization in
    the CN while it fits (the APK keys and most APEX keys); an APEX with a long
    name gets its name alone, shortened with a hash past 64 characters."""
    cn = f"{ORGANIZATION} {name}"
    return _dn_name(name), cn if len(cn) <= DN_MAX else _dn_name(name)


def _subject(name):
    ou, cn = _distinguished_name(name)
    return f"/O={ORGANIZATION}/OU={ou}/CN={cn}"


def _new_rsa_key(tmp, bits):
    key = Path(tmp) / "key.pem"
    _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", f"rsa_keygen_bits:{bits}",
             "-pkeyopt", "rsa_keygen_pubexp:65537", "-out", str(key))
    return key


def _config(tmp, name):
    # A config of our own, so the certificate does not depend on the
    # server's openssl.cnf; the extensions of make_key's certificates.
    cfg = Path(tmp) / "req.cnf"
    ou, cn = _distinguished_name(name)
    cfg.write_text(
        "[req]\nprompt = no\ndistinguished_name = dn\nx509_extensions = ext\n"
        f"[dn]\nO = {ORGANIZATION}\nOU = {ou}\nCN = {cn}\n"
        "[ext]\nbasicConstraints = critical,CA:TRUE\nsubjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always\n")
    return cfg


def _make_apk_pair(tmp, name, bits):
    key = _new_rsa_key(tmp, bits)
    pk8 = Path(tmp) / f"{name}.pk8"
    pem = Path(tmp) / f"{name}.x509.pem"
    _openssl("req", "-new", "-x509", "-sha256", "-days", str(DAYS), "-key", str(key),
             "-config", str(_config(tmp, name)), "-out", str(pem))
    _openssl("pkcs8", "-topk8", "-inform", "PEM", "-outform", "DER", "-nocrypt",
             "-in", str(key), "-out", str(pk8))
    key.unlink()
    return pk8, pem


def _make_rsa_pem(tmp, name, bits):
    key = _new_rsa_key(tmp, bits)
    out = Path(tmp) / name
    # The traditional (PKCS#1) form of the AOSP test keys
    # (external/avb/test/data/testkey_rsa4096.pem, the APEX .pem keys).
    _openssl("pkey", "-in", str(key), "-traditional", "-out", str(out))
    key.unlink()
    return out


def _publish(src, dest):
    """Move a new key file into the store; never replaces a file there."""
    try:
        os.link(src, dest)   # fails with FileExistsError if dest exists
    except FileExistsError:
        raise KeyStoreError(f"{dest.name} appeared in the store meanwhile; nothing was overwritten")
    except OSError:
        # A file system without hard links: create the file exclusively.
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out, open(src, "rb") as data:
            shutil.copyfileobj(data, out)
            out.flush()
            os.fsync(out.fileno())
    os.unlink(src)
    os.chmod(dest, 0o600)


def _prepare_store(store):
    store = Path(store)
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    if store.is_symlink() or not store.is_dir():
        raise KeyStoreError(f"{store} is not a directory")
    os.chmod(store, 0o700)
    (store / APEX_DIR).mkdir(mode=0o700, exist_ok=True)
    os.chmod(store / APEX_DIR, 0o700)
    return store


def base_key_files(store):
    files = []
    for name in APK_KEYS:
        files += list(_apk_key_files(store, name))
    files.append(Path(store) / AVB_KEY)
    return files


def missing_base_keys(store):
    return [f for f in base_key_files(store) if not f.is_file()]


def check_store(store):
    """Raise KeyStoreError unless the store holds every base key."""
    store = Path(store)
    if not store.is_dir():
        raise KeyStoreError(f"no release key store at {store}: create it once with the keys stage")
    missing = missing_base_keys(store)
    if missing:
        raise KeyStoreError("the release key store is incomplete, missing: "
                            + ", ".join(sorted(f.name for f in missing))
                            + " (restore the store from its backup)")
    mode = store.stat().st_mode & 0o777
    if mode & 0o077:
        raise KeyStoreError(f"the release key store {store} is readable by other users (mode {mode:o}); chmod 700 it")
    for f in base_key_files(store):
        if f.stat().st_mode & 0o077:
            raise KeyStoreError(f"{f.name} in the release key store is readable by other users; chmod 600 it")
    return store


def init_store(store, bits=BITS):
    """Create every base key of a new store. Returns the names created."""
    store = Path(store)
    existing = [f for f in base_key_files(store) if f.exists()]
    if existing:
        missing = missing_base_keys(store)
        if missing:
            raise KeyStoreError("refusing to fill an incomplete release key store, missing: "
                                + ", ".join(sorted(f.name for f in missing))
                                + "; restore the store from its backup")
        check_store(store)
        return []
    old_umask = os.umask(0o077)
    try:
        store = _prepare_store(store)
        created = []
        with tempfile.TemporaryDirectory(prefix=".new-", dir=store) as tmp:
            made = []
            for name in APK_KEYS:
                made += zip(_make_apk_pair(tmp, name, bits), _apk_key_files(store, name))
            made.append((_make_rsa_pem(tmp, AVB_KEY, bits), store / AVB_KEY))
            for src, dest in made:
                _publish(src, dest)
                created.append(dest.name)
        marker = store / MARKER
        if not marker.exists():
            marker.write_text(STORE_VERSION + "\n")
            os.chmod(marker, 0o600)
        return created
    finally:
        os.umask(old_umask)


def ensure_apex_keys(store, apexes, bits=BITS, payload_bits=None):
    """Create the keys of each APEX that has none. Returns the APEXes created.

    payload_bits: APEX -> RSA size its payload key must have (the size of the
    key the build signed it with, which fixes the AVB algorithm of its
    payload); `bits` for the others and for every container key. A payload
    key of the store with another size is refused, never replaced.
    """
    store = check_store(store)
    payload_bits = payload_bits or {}
    created = []
    old_umask = os.umask(0o077)
    try:
        _prepare_store(store)
        for apex in sorted(set(apexes)):
            if not APEX_NAME.match(apex):
                raise KeyStoreError(f"invalid APEX name {apex!r}")
            want = payload_bits.get(apex, bits)
            if want not in (2048, 4096, 8192):
                raise KeyStoreError(f"APEX {apex}: unsupported payload key size {want}")
            files = _apex_key_files(store, apex)
            present = [f.exists() for f in files]
            if all(present):
                have = rsa_modulus(files[2]).bit_length()
                if have != want:
                    raise KeyStoreError(f"APEX {apex}: the payload key of the store has {have} bits, its "
                                        f"payload is signed for {want}-bit keys (SHA256_RSA{want})")
                continue
            if any(present):
                raise KeyStoreError(f"the keys of APEX {apex} are incomplete in the store; restore them from the backup")
            with tempfile.TemporaryDirectory(prefix=".new-", dir=store) as tmp:
                pk8, pem = _make_apk_pair(tmp, apex, bits)
                payload = _make_rsa_pem(tmp, f"{apex}.pem", want)
                for src, dest in zip((pk8, pem, payload), files):
                    _publish(src, dest)
            created.append(apex)
        return created
    finally:
        os.umask(old_umask)


def apex_key_paths(store, apex):
    """(container key without extension, payload key) for sign_target_files_apks."""
    pk8, _, payload = _apex_key_files(store, apex)
    return str(pk8)[:-len(".pk8")], str(payload)


def fingerprints(store):
    store = Path(store)
    rows = []
    for name in APK_KEYS:
        _, pem = _apk_key_files(store, name)
        if pem.is_file():
            rows.append((name, "certificate SHA-256", cert_fingerprint(pem)))
    if (store / AVB_KEY).is_file():
        pub = avb_public_key_of(store / AVB_KEY)
        rows.append(("avb", "public key SHA-1 (avbtool)", hashlib.sha1(pub).hexdigest()))
        rows.append(("avb", "public key SHA-256", sha256_hex(pub)))
    apex_dir = store / APEX_DIR
    if apex_dir.is_dir():
        for pem in sorted(apex_dir.glob("*.x509.pem")):
            rows.append((f"apex {pem.name[:-len('.x509.pem')]}", "certificate SHA-256", cert_fingerprint(pem)))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("init", "check", "apex", "fingerprints"))
    parser.add_argument("--keys", required=True, type=Path, help="the key store directory")
    parser.add_argument("names", nargs="*", help="APEX names (apex command)")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            created = init_store(args.keys)
            if created:
                print(f"release key store created at {args.keys}: {len(created)} files")
                print("BACK UP THIS DIRECTORY NOW: builds signed with these keys can only be updated with them")
            else:
                print(f"release key store at {args.keys} is complete; nothing was created")
        elif args.command == "check":
            check_store(args.keys)
            print(f"release key store at {args.keys}: complete")
        elif args.command == "apex":
            for apex in ensure_apex_keys(args.keys, args.names):
                print(f"new APEX keys: {apex}")
        if args.command in ("init", "fingerprints"):
            for who, what, value in fingerprints(args.keys):
                print(f"  {who:<14} {what:<28} {value}")
    except KeyStoreError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
