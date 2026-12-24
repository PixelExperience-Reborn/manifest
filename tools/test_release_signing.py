#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Release keys of the build server and the release signing of a build."""
import io
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import pe_release_keys as keys  # noqa: E402
import pe_release_sign as sign  # noqa: E402

SCRIPT = TOOLS / "aosp17_mondrian_build.sh"
HAVE_OPENSSL = shutil.which("openssl") is not None
SEC = "build/make/target/product/security"


def openssl(*args, data=None):
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True).stdout


@unittest.skipUnless(HAVE_OPENSSL, "openssl is not installed")
class KeyStoreTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Path(cls.tmp.name) / "keys"
        # 2048-bit keys keep the test fast; the store itself always uses BITS.
        cls.created = keys.init_store(cls.store, bits=2048)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_release_keys_are_rsa_4096(self):
        self.assertEqual(keys.BITS, 4096)
        self.assertEqual(keys.init_store.__defaults__, (4096,))
        self.assertEqual(keys.ensure_apex_keys.__defaults__, (4096, None))

    def test_every_key_of_the_aosp_layout_is_created(self):
        names = {f.name for f in self.store.iterdir()}
        for name in keys.APK_KEYS:
            self.assertIn(f"{name}.pk8", names)
            self.assertIn(f"{name}.x509.pem", names)
        self.assertIn("avb.pem", names)
        self.assertEqual(len(self.created), 2 * len(keys.APK_KEYS) + 1)
        self.assertNotIn("testkey.pk8", names)

    def test_store_is_private(self):
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
        for f in self.store.iterdir():
            if f.is_file():
                self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f.name)

    def test_certificates_are_those_of_make_key_without_personal_data(self):
        for name in keys.APK_KEYS:
            pem = self.store / f"{name}.x509.pem"
            text = openssl("x509", "-in", str(pem), "-noout", "-text", "-nameopt", "RFC2253").decode()
            self.assertIn(f"CN=PixelExperience-Reborn {name},OU={name},O=PixelExperience-Reborn", text)
            self.assertNotIn("emailAddress", text)
            self.assertIn("sha256WithRSAEncryption", text)
            self.assertIn("Exponent: 65537", text)
            # The private key belongs to the certificate.
            self.assertEqual(openssl("rsa", "-inform", "DER", "-in", str(self.store / f"{name}.pk8"),
                                     "-noout", "-modulus"),
                             openssl("x509", "-in", str(pem), "-noout", "-modulus"))
        self.assertTrue((self.store / "avb.pem").read_text().startswith("-----BEGIN RSA PRIVATE KEY-----"))

    def test_init_again_changes_nothing(self):
        before = {f.name: f.read_bytes() for f in self.store.iterdir() if f.is_file()}
        self.assertEqual(keys.init_store(self.store, bits=2048), [])
        after = {f.name: f.read_bytes() for f in self.store.iterdir() if f.is_file()}
        self.assertEqual(before, after)

    def test_incomplete_store_is_refused_and_not_filled(self):
        with tempfile.TemporaryDirectory() as tmp:
            damaged = Path(tmp) / "keys"
            shutil.copytree(self.store, damaged)
            (damaged / "platform.pk8").unlink()
            with self.assertRaisesRegex(keys.KeyStoreError, "platform.pk8"):
                keys.init_store(damaged, bits=2048)
            self.assertFalse((damaged / "platform.pk8").exists())
            with self.assertRaisesRegex(keys.KeyStoreError, "incomplete"):
                keys.check_store(damaged)

    def test_store_readable_by_others_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            open_store = Path(tmp) / "keys"
            shutil.copytree(self.store, open_store)
            os.chmod(open_store, 0o755)
            with self.assertRaisesRegex(keys.KeyStoreError, "readable by other users"):
                keys.check_store(open_store)

    def test_apex_keys_are_created_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "keys"
            shutil.copytree(self.store, store)
            self.assertEqual(keys.ensure_apex_keys(store, ["com.android.example"], bits=2048),
                             ["com.android.example"])
            files = [store / "apex" / f"com.android.example{ext}" for ext in (".pk8", ".x509.pem", ".pem")]
            data = [f.read_bytes() for f in files]
            self.assertEqual(keys.ensure_apex_keys(store, ["com.android.example"], bits=2048), [])
            self.assertEqual([f.read_bytes() for f in files], data)
            container, payload = keys.apex_key_paths(store, "com.android.example")
            self.assertEqual(container, str(files[0])[:-len(".pk8")])
            self.assertEqual(payload, str(files[2]))
            files[2].unlink()
            with self.assertRaisesRegex(keys.KeyStoreError, "incomplete"):
                keys.ensure_apex_keys(store, ["com.android.example"], bits=2048)
            with self.assertRaisesRegex(keys.KeyStoreError, "invalid APEX name"):
                keys.ensure_apex_keys(store, ["../x"], bits=2048)

    def test_apex_keys_of_long_names_fit_the_certificate_limits(self):
        # openssl refuses an OU or a CN over 64 characters (RFC 5280 upper bounds).
        medium = "com.android.hardware.biometrics.face.virtual"            # 44: name alone in the CN
        long = "com.qualcomm.qti.example." + "x" * 60                      # 85: shortened with a hash
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "keys"
            shutil.copytree(self.store, store)
            self.assertEqual(keys.ensure_apex_keys(store, [medium, long], bits=2048), sorted([medium, long]))
            for name in (medium, long):
                pem = store / "apex" / f"{name}.x509.pem"
                subject = openssl("x509", "-in", str(pem), "-noout", "-subject", "-nameopt", "RFC2253").decode()
                fields = dict(part.split("=", 1) for part in subject.strip().split("=", 1)[1].split(","))
                self.assertEqual(fields["O"], "PixelExperience-Reborn")
                self.assertLessEqual(len(fields["CN"]), 64)
                self.assertLessEqual(len(fields["OU"]), 64)
            self.assertEqual(keys._distinguished_name(medium), (medium, medium))
            ou, cn = keys._distinguished_name(long)
            self.assertEqual((len(ou), ou, cn), (64, cn, cn))
            self.assertTrue(ou.startswith(long[:55] + "~"))
            self.assertEqual(keys._distinguished_name("platform"),
                             ("platform", "PixelExperience-Reborn platform"))

    def test_apex_payload_key_has_the_size_of_the_build_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "keys"
            shutil.copytree(self.store, store)
            self.assertEqual(keys.ensure_apex_keys(store, ["com.android.small"], bits=4096,
                                                   payload_bits={"com.android.small": 2048}),
                             ["com.android.small"])
            self.assertEqual(keys.rsa_modulus(store / "apex" / "com.android.small.pem").bit_length(), 2048)
            cert = openssl("x509", "-in", str(store / "apex" / "com.android.small.x509.pem"), "-noout", "-text")
            self.assertIn(b"(4096 bit)", cert)   # the container key keeps the size of the store
            # Present with the right size: nothing to do; with another size: refused, never replaced.
            self.assertEqual(keys.ensure_apex_keys(store, ["com.android.small"],
                                                   payload_bits={"com.android.small": 2048}), [])
            before = (store / "apex" / "com.android.small.pem").read_bytes()
            with self.assertRaisesRegex(keys.KeyStoreError, "has 2048 bits.*SHA256_RSA4096"):
                keys.ensure_apex_keys(store, ["com.android.small"], payload_bits={"com.android.small": 4096})
            self.assertEqual((store / "apex" / "com.android.small.pem").read_bytes(), before)
            with self.assertRaisesRegex(keys.KeyStoreError, "unsupported payload key size"):
                keys.ensure_apex_keys(store, ["com.android.odd"], payload_bits={"com.android.odd": 1024})

    def test_avb_public_key_is_in_the_avbtool_format(self):
        n = keys.rsa_modulus(self.store / "avb.pem")
        blob = keys.avb_public_key(n)
        bits, n0inv = struct.unpack("!II", blob[:8])
        self.assertEqual(bits, 2048)
        self.assertEqual(len(blob), 8 + 2 * bits // 8)
        self.assertEqual(int.from_bytes(blob[8:8 + bits // 8], "big"), n)
        self.assertEqual((n0inv * n) % 2 ** 32, 2 ** 32 - 1)
        self.assertEqual(int.from_bytes(blob[8 + bits // 8:], "big"), pow(2, 2 * bits, n))

    def test_cli_prints_fingerprints_only(self):
        p = subprocess.run([sys.executable, "-I", str(TOOLS / "pe_release_keys.py"), "fingerprints",
                            "--keys", str(self.store)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("PRIVATE", p.stdout)
        self.assertEqual(p.stdout.count("certificate SHA-256"), len(keys.APK_KEYS))
        self.assertIn("public key SHA-1 (avbtool)", p.stdout)
        self.assertNotIn("--bits", (TOOLS / "pe_release_keys.py").read_text())


def tf_zip(apkcerts, apexkeys="", misc=None, otakeys=f"{SEC}/testkey.x509.pem\n", extra=(), files={}):
    misc = misc if misc is not None else {
        "avb_enable": "true", "ab_update": "true",
        "default_system_dev_certificate": f"{SEC}/testkey",
        "avb_vbmeta_key_path": "external/avb/test/data/testkey_rsa4096.pem",
        "avb_vbmeta_algorithm": "SHA256_RSA4096",
        "avb_recovery_key_path": "external/avb/test/data/testkey_rsa2048.pem",
        "avb_recovery_algorithm": "SHA256_RSA2048",
        "avb_vbmeta_system_key_path": "external/avb/test/data/testkey_rsa2048.pem",
        "avb_vbmeta_system": "product system system_ext",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("META/misc_info.txt", "".join(f"{k}={v}\n" for k, v in misc.items()))
        z.writestr("META/apkcerts.txt", apkcerts)
        z.writestr("META/apexkeys.txt", apexkeys)
        z.writestr("META/otakeys.txt", otakeys)
        for name in extra:
            z.writestr(name, "")
        for name, data in files.items():
            z.writestr(name, data)
    buf.seek(0)
    return zipfile.ZipFile(buf)


def apk(name, cert):
    if cert in ("PRESIGNED", ""):
        return f'name="{name}" certificate="{cert}" private_key=""\n'
    return f'name="{name}" certificate="{cert}.x509.pem" private_key="{cert}.pk8"\n'


APKCERTS = (apk("Settings.apk", f"{SEC}/platform") + apk("Gallery2.apk", f"{SEC}/testkey")
            + apk("Bluetooth.apk", f"{SEC}/bluetooth") + apk("NetworkStack.apk", f"{SEC}/networkstack")
            + apk("ServiceWifiResources.apk", "packages/modules/Wifi/resources-certs/com.android.wifi.resources")
            + apk("Chrome.apk", "PRESIGNED"))
APEXKEYS = (
    'name="com.android.adbd.apex" public_key="packages/modules/adb/apex/com.android.adbd.avbpubkey" '
    'private_key="packages/modules/adb/apex/com.android.adbd.pem" '
    'container_certificate="packages/modules/adb/apex/com.android.adbd.certificate.override.x509.pem" '
    'container_private_key="packages/modules/adb/apex/com.android.adbd.certificate.override.pk8" partition="system"\n'
    'name="com.android.tzdata.capex" public_key="system/timezone/apex/com.android.tzdata.avbpubkey" '
    'private_key="system/timezone/apex/com.android.tzdata.pem" '
    'container_certificate="system/timezone/apex/com.android.tzdata.certificate.override.x509.pem" '
    'container_private_key="system/timezone/apex/com.android.tzdata.certificate.override.pk8" partition="system"\n'
    'name="com.google.android.example.apex" public_key="PRESIGNED" private_key="PRESIGNED" '
    'container_certificate="PRESIGNED" container_private_key="PRESIGNED" partition="product"\n')


class PlanTest(unittest.TestCase):
    store = Path("/srv/keys")

    def plan(self, **kw):
        kw.setdefault("apkcerts", APKCERTS)
        kw.setdefault("apexkeys", APEXKEYS)
        return sign.make_plan(tf_zip(**kw), self.store)

    def test_aosp_keys_get_their_release_keys(self):
        plan = self.plan()
        self.assertEqual(plan.key_map[f"{SEC}/platform"], "/srv/keys/platform")
        self.assertEqual(plan.key_map[f"{SEC}/testkey"], "/srv/keys/releasekey")
        self.assertEqual(plan.key_map[f"{SEC}/bluetooth"], "/srv/keys/bluetooth")
        self.assertEqual(plan.key_map[f"{SEC}/networkstack"], "/srv/keys/networkstack")
        self.assertEqual(plan.apk_expect["Settings.apk"], "/srv/keys/platform")

    def test_other_test_certificates_of_the_tree_get_releasekey(self):
        plan = self.plan()
        cert = "packages/modules/Wifi/resources-certs/com.android.wifi.resources"
        self.assertEqual(plan.key_map[cert], "/srv/keys/releasekey")
        self.assertIn(cert, plan.source_test_certs)

    def test_presigned_apps_keep_their_signature(self):
        plan = self.plan()
        self.assertIsNone(plan.apk_expect["Chrome.apk"])
        self.assertNotIn("PRESIGNED", plan.key_map)
        self.assertIsNone(plan.apex_expect["com.google.android.example.apex"])
        self.assertNotIn("com.google.android.example.apex", plan.extra_apks)

    def test_each_apex_gets_its_own_keys(self):
        plan = self.plan()
        self.assertEqual(plan.apexes, {"com.android.adbd", "com.android.tzdata"})
        self.assertEqual(plan.extra_apks["com.android.adbd.apex"], "/srv/keys/apex/com.android.adbd")
        self.assertEqual(plan.extra_payload["com.android.adbd.apex"], "/srv/keys/apex/com.android.adbd.pem")
        self.assertEqual(plan.extra_payload["com.android.tzdata.capex"], "/srv/keys/apex/com.android.tzdata.pem")
        self.assertIn("packages/modules/adb/apex/com.android.adbd.avbpubkey", plan.payload_test_keys)

    def test_vbmeta_and_its_chained_partitions_get_the_avb_key(self):
        plan = self.plan()
        self.assertEqual(sorted(p for p, _, _ in plan.avb), ["recovery", "vbmeta", "vbmeta_system"])
        for _, key, algorithm in plan.avb:
            self.assertEqual((key, algorithm), ("/srv/keys/avb.pem", "SHA256_RSA4096"))

    def test_payload_key_size_is_read_from_the_build(self):
        apex = io.BytesIO()
        with zipfile.ZipFile(apex, "w") as z:
            z.writestr("apex_pubkey", keys.avb_public_key((1 << 2047) | 1))   # a 2048-bit modulus
        plan = self.plan(files={"SYSTEM/apex/com.android.adbd.apex": apex.getvalue()})
        self.assertEqual(plan.payload_bits, {"com.android.adbd": 2048})
        self.assertEqual(self.plan().payload_bits, {})   # not in the package: the size of the store
        capex = io.BytesIO()
        with zipfile.ZipFile(capex, "w") as z:          # compressed: the key is in original_apex
            z.writestr("original_apex", apex.getvalue())
        plan = self.plan(files={"SYSTEM/apex/com.android.adbd.capex": capex.getvalue()})
        self.assertEqual(plan.payload_bits, {"com.android.adbd": 2048})
        self.assertEqual(plan.apex_expect["com.android.adbd.apex"][0], plan.extra_apks["com.android.adbd.apex"])

    def test_arguments_of_sign_target_files_apks(self):
        args = self.plan().sign_args(self.store)
        self.assertEqual(args[:3], ["-o", "-d", "/srv/keys"])
        self.assertIn(f"{SEC}/platform=/srv/keys/platform", args)
        self.assertIn("com.android.adbd.apex=/srv/keys/apex/com.android.adbd", args)
        self.assertIn("--avb_vbmeta_system_key", args)
        self.assertNotIn("--avb_apex_extra_args", args)
        # Every destination is a key of the store.
        for i, a in enumerate(args):
            if args[i - 1] in ("-k", "-e", "--extra_apex_payload_key"):
                self.assertTrue(a.split("=", 1)[1].startswith("/srv/keys/"), a)

    def assert_refused(self, pattern, **kw):
        with self.assertRaisesRegex(sign.SignError, pattern):
            self.plan(**kw)

    def test_refused_builds(self):
        base = dict(tf_zip(APKCERTS).read("META/misc_info.txt").decode().strip().split("\n") and
                    [line.split("=", 1) for line in
                     tf_zip(APKCERTS).read("META/misc_info.txt").decode().splitlines()])
        self.assert_refused("AVB is not enabled", misc={**base, "avb_enable": "false"})
        self.assert_refused("not an A/B build", misc={**base, "ab_update": "false"})
        self.assert_refused("chained partition odm",
                            misc={**base, "avb_odm_key_path": "external/avb/test/data/testkey_rsa2048.pem"})
        self.assert_refused("disables verification",
                            misc={**base, "avb_vbmeta_args": "--flags 2 --padding_size 4096"})
        self.assert_refused("only the release key", misc={**base, "extra_recovery_keys": "vendor/x/key"})
        self.assert_refused("userdebug sepolicy",
                            extra=["SYSTEM_EXT/etc/selinux/userdebug_plat_sepolicy.cil"])
        self.assert_refused("debuggable boot ramdisk", extra=["BOOT/RAMDISK/force_debuggable"])
        self.assert_refused(r"Uicc\.apk: no release key for the AOSP certificate cts_uicc_2021",
                            apkcerts=APKCERTS + apk("Uicc.apk", f"{SEC}/cts_uicc_2021"),
                            extra=["SYSTEM/app/Uicc/Uicc.apk"])
        self.assert_refused("OTA key", otakeys="vendor/x/ota.x509.pem\n")
        no_vbmeta = {k: v for k, v in base.items() if not k.startswith("avb_vbmeta_key")}
        self.assert_refused("vbmeta would keep its key", misc=no_vbmeta)

    def test_app_outside_the_build_needs_no_release_key(self):
        # The CTS carrier API tests are in META/apkcerts.txt of every build but
        # never in the product: no key for the CTS test SIM's certificate.
        plan = self.plan(apkcerts=APKCERTS + apk("CtsCarrierApiTestCases.apk", f"{SEC}/cts_uicc_2021"))
        self.assertEqual(plan.not_in_image, ["CtsCarrierApiTestCases.apk (cts_uicc_2021)"])
        self.assertNotIn(f"{SEC}/cts_uicc_2021", plan.key_map)
        self.assertNotIn("CtsCarrierApiTestCases.apk", plan.apk_expect)

    def test_hashtree_flags_zero_are_accepted(self):
        misc = dict(line.split("=", 1) for line in tf_zip(APKCERTS).read("META/misc_info.txt").decode().splitlines())
        misc["avb_vbmeta_args"] = "--flags 0 --padding_size 4096"
        self.assertTrue(self.plan(misc=misc).avb)


def lp(data):
    return struct.pack("<I", len(data)) + data


def scheme_block(cert):
    signed_data = lp(b"") + lp(lp(cert)) + lp(b"")
    signer = lp(signed_data) + lp(b"") + lp(b"")
    return lp(lp(signer))


def signed_apk(blocks):
    """A zip with an APK Signing Block holding the given scheme blocks."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("AndroidManifest.xml", b"\0" * 64)
    return signed_apk_from(buf.getvalue(), blocks)


def signed_apk_from(data, blocks):
    eocd = data.rfind(b"PK\x05\x06")
    cd_offset = struct.unpack_from("<I", data, eocd + 16)[0]
    pairs = b"".join(struct.pack("<QI", len(v) + 4, k) + v for k, v in blocks.items())
    size = len(pairs) + 8 + 16
    block = struct.pack("<Q", size) + pairs + struct.pack("<Q", size) + sign.APK_SIG_BLOCK_MAGIC
    out = bytearray(data[:cd_offset] + block + data[cd_offset:])
    new_eocd = eocd + len(block)
    struct.pack_into("<I", out, new_eocd + 16, cd_offset + len(block))
    return bytes(out)


class SignatureTest(unittest.TestCase):
    def test_v2_signer_certificate(self):
        data = signed_apk({sign.APK_SIGNATURE_SCHEME_V2: scheme_block(b"cert-v2")})
        self.assertEqual(sign.signer_certificate(data), b"cert-v2")

    def test_v3_comes_before_v2(self):
        data = signed_apk({sign.APK_SIGNATURE_SCHEME_V2: scheme_block(b"cert-v2"),
                           sign.APK_SIGNATURE_SCHEME_V3: scheme_block(b"cert-v3")})
        self.assertEqual(sign.signer_certificate(data), b"cert-v3")

    def test_unsigned_archive_is_reported(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("AndroidManifest.xml", b"x")
        with self.assertRaisesRegex(sign.SignError, "not signed"):
            sign.signer_certificate(buf.getvalue())

    def test_avbtool_info_is_read(self):
        out = """Minimum libavb version:   1.0
Header Block:             256 bytes
Public key (sha1):        aaaa
Algorithm:                SHA256_RSA4096
Rollback Index:           0
Flags:                    0
Descriptors:
    Chain Partition descriptor:
      Partition Name:          recovery
      Rollback Index Location: 1
      Public key (sha1):       aaaa
      Flags:                   1
    Chain Partition descriptor:
      Partition Name:          vbmeta_system
      Rollback Index Location: 2
      Public key (sha1):       bbbb
"""
        header, chained = sign._avbtool_header(out)
        self.assertEqual(header, {"Public key (sha1)": "aaaa", "Algorithm": "SHA256_RSA4096", "Flags": "0"})
        self.assertEqual(chained, [("recovery", "aaaa"), ("vbmeta_system", "bbbb")])


@unittest.skipUnless(HAVE_OPENSSL, "openssl is not installed")
class VerifyTest(unittest.TestCase):
    """The check of a signed build, on a build made of what the signing writes."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.store = root / "keys"
        keys.init_store(cls.store, bits=2048)
        keys.ensure_apex_keys(cls.store, ["com.android.adbd", "com.android.other"], bits=2048)
        cls.tree = root / "tree"
        sec = cls.tree / SEC
        sec.mkdir(parents=True)
        # A public test certificate of the tree (any certificate not in the store).
        test_store = root / "aosp"
        keys.init_store(test_store, bits=2048)
        shutil.copy(test_store / "platform.x509.pem", sec / "platform.x509.pem")
        shutil.copy(test_store / "releasekey.x509.pem", sec / "testkey.x509.pem")
        cls.test_platform = keys.cert_der(sec / "platform.x509.pem")
        cls.host = root / "host"
        (cls.host / "bin").mkdir(parents=True)
        sha1 = __import__("hashlib").sha1(keys.avb_public_key_of(cls.store / "avb.pem")).hexdigest()
        cls.write_tool("avbtool", f"""Public key (sha1):        {sha1}
Algorithm:                SHA256_RSA4096
Flags:                    0
Descriptors:
    Chain Partition descriptor:
      Partition Name:          recovery
      Public key (sha1):       {sha1}
""")
        cls.write_tool("check_ota_package_signature", "Package signature VERIFIED")

    @classmethod
    def write_tool(cls, name, output):
        tool = cls.host / "bin" / name
        tool.write_text("#!/bin/sh\ncat <<'EOF'\n" + output + "\nEOF\n")
        tool.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def plan(self):
        apkcerts = apk("Settings.apk", f"{SEC}/platform") + apk("Chrome.apk", "PRESIGNED")
        apexkeys = APEXKEYS.splitlines()[0] + "\n"
        return sign.make_plan(tf_zip(apkcerts, apexkeys), self.store)

    def build(self, root, settings_cert=None, tags="release-keys", otacert="releasekey",
              compressed=False, inner_payload="com.android.adbd", update_engine_key=None):
        store = self.store
        cert = lambda name: keys.cert_der(store / f"{name}.x509.pem")
        tf, ota = Path(root) / "signed.zip", Path(root) / "ota.zip"
        release_pem = (store / f"{otacert}.x509.pem").read_text()
        container = {sign.APK_SIGNATURE_SCHEME_V3: scheme_block(keys.cert_der(store / "apex" / "com.android.adbd.x509.pem"))}
        apex = io.BytesIO()
        with zipfile.ZipFile(apex, "w") as z:
            z.writestr("apex_pubkey", keys.avb_public_key_of(store / "apex" / f"{inner_payload}.pem"))
        apex_data = signed_apk_from(apex.getvalue(), container)
        apex_name = "SYSTEM/apex/com.android.adbd.apex"
        if compressed:   # apex_compression_tool output, signed again with the container key
            capex = io.BytesIO()
            with zipfile.ZipFile(capex, "w") as z:
                z.writestr("original_apex", apex_data)
            apex_data = signed_apk_from(capex.getvalue(), container)
            apex_name = "SYSTEM/apex/com.android.adbd.capex"
        certs = io.BytesIO()
        with zipfile.ZipFile(certs, "w") as z:
            z.writestr("releasekey.x509.pem", release_pem)
        with zipfile.ZipFile(tf, "w") as z:
            z.writestr("SYSTEM/priv-app/Settings/Settings.apk",
                       signed_apk({sign.APK_SIGNATURE_SCHEME_V3: scheme_block(settings_cert or cert("platform"))}))
            z.writestr("PRODUCT/app/Chrome/Chrome.apk",
                       signed_apk({sign.APK_SIGNATURE_SCHEME_V2: scheme_block(b"google")}))
            z.writestr(apex_name, apex_data)
            z.writestr("SYSTEM/etc/security/otacerts.zip", certs.getvalue())
            if update_engine_key:   # no longer written by sign_target_files_apks (b/116660991)
                spki = keys.cert_public_key_der(store / f"{update_engine_key}.x509.pem")
                z.writestr("SYSTEM/etc/update_engine/update-payload-key.pub.pem",
                           "-----BEGIN PUBLIC KEY-----\n" + __import__("base64").encodebytes(spki).decode()
                           + "-----END PUBLIC KEY-----\n")
            z.writestr("SYSTEM/build.prop",
                       f"ro.build.tags={tags}\nro.system.build.fingerprint=PE/mondrian/mondrian:17/CP2A/1:userdebug/{tags}\n"
                       "org.pixelexperience.version.display=PixelExperience-Reborn-v1.0_mondrian-17.0-x\n")
            z.writestr("VENDOR/build.prop", "ro.vendor.build.tags=release-keys\n")
            for part in ("vbmeta", "recovery", "vbmeta_system"):
                z.writestr(f"IMAGES/{part}.img", b"AVB0")
        with zipfile.ZipFile(ota, "w") as z:
            z.writestr("META-INF/com/android/otacert", release_pem)
            z.writestr("payload.bin", b"CrAU")
            z.writestr("payload_properties.txt", "FILE_HASH=x\n")
        return tf, ota

    def verify(self, **kw):
        with tempfile.TemporaryDirectory() as root:
            tf, ota = self.build(root, **kw)
            return sign.verify(tf, ota, self.store, self.plan(), self.host, self.tree)

    def test_compressed_apex_is_checked_with_its_apex_inside(self):
        # apexkeys.txt lists com.android.adbd.apex; the build holds com.android.adbd.capex.
        errors, report, _ = self.verify(compressed=True)
        self.assertEqual(errors, [])
        self.assertEqual(report["signed"]["APEX (own keys)"], 1)
        errors, _, _ = self.verify(compressed=True, inner_payload="com.android.other")
        self.assertEqual(errors, ["SYSTEM/apex/com.android.adbd.capex!original_apex: payload key is not its release key"])

    def test_update_engine_key_file_is_optional_but_must_be_the_release_key(self):
        self.assertEqual(self.verify(update_engine_key="releasekey")[0], [])
        errors = self.verify(update_engine_key="platform")[0]
        self.assertEqual(errors, ["SYSTEM/etc/update_engine/update-payload-key.pub.pem: update_engine key is not the release key"])

    def test_correctly_signed_build_passes(self):
        errors, report, version = self.verify()
        self.assertEqual(errors, [])
        self.assertEqual(version, "PixelExperience-Reborn-v1.0_mondrian-17.0-x")
        self.assertEqual(report["signed"], {"platform": 1, "kept (PRESIGNED)": 1, "APEX (own keys)": 1})

    def test_app_left_with_the_test_platform_key_fails(self):
        errors, _, _ = self.verify(settings_cert=self.test_platform)
        self.assertTrue(any("public test certificate" in e and "Settings.apk" in e for e in errors), errors)

    def test_app_with_another_release_key_fails(self):
        errors, _, _ = self.verify(settings_cert=keys.cert_der(self.store / "media.x509.pem"))
        self.assertTrue(any("expected the release key platform" in e for e in errors), errors)

    def test_test_keys_tags_fail(self):
        errors, _, _ = self.verify(tags="test-keys")
        self.assertTrue(any("ro.build.tags=test-keys" in e for e in errors), errors)

    def test_ota_certificate_of_another_key_fails(self):
        errors, _, _ = self.verify(otacert="platform")
        self.assertTrue(any("otacerts.zip" in e for e in errors), errors)
        self.assertTrue(any("OTA package names another certificate" in e for e in errors), errors)

    SHIM = "SYSTEM/apex/com.android.apex.cts.shim.apex"

    def shim(self, payload=b"shim v1"):
        apex = io.BytesIO()
        with zipfile.ZipFile(apex, "w") as z:
            z.writestr("apex_payload.img", payload)
        return signed_apk_from(apex.getvalue(),
                               {sign.APK_SIGNATURE_SCHEME_V3: scheme_block(keys.cert_der(self.tree / SEC / "testkey.x509.pem"))})

    def shim_plan(self, tree_shim):
        prebuilt = self.tree / "system/apex/shim/prebuilts/arm/com.android.apex.cts.shim.v1.apex"
        prebuilt.parent.mkdir(parents=True, exist_ok=True)
        prebuilt.write_bytes(tree_shim)
        self.addCleanup(prebuilt.unlink)
        apkcerts = apk("Settings.apk", f"{SEC}/platform") + apk("Chrome.apk", "PRESIGNED")
        apexkeys = APEXKEYS.splitlines()[0] + "\n" + (
            'name="com.android.apex.cts.shim.apex" public_key="PRESIGNED" private_key="PRESIGNED" '
            'container_certificate="PRESIGNED" container_private_key="PRESIGNED" partition="system"\n')
        return sign.make_plan(tf_zip(apkcerts, apexkeys), self.store)

    def check_shim(self, plan, shim):
        with tempfile.TemporaryDirectory() as root:
            tf = Path(root) / "tf.zip"
            with zipfile.ZipFile(tf, "w") as z:
                z.writestr(self.SHIM, shim)
            with zipfile.ZipFile(tf) as z:
                return sign.check_presigned(z, plan, self.tree)

    def test_aosp_cts_shim_apex_keeps_its_test_signature(self):
        plan = self.shim_plan(self.shim())
        errors, count = self.check_shim(plan, self.shim())
        self.assertEqual((errors, count), ([], 1))
        self.assertEqual(plan.cts_shim, (self.SHIM, keys.sha256_hex(self.shim())))
        with tempfile.TemporaryDirectory() as root:
            tf, ota = self.build(root)
            with zipfile.ZipFile(tf, "a") as z:
                z.writestr(self.SHIM, self.shim())
            errors, report, _ = sign.verify(tf, ota, self.store, plan, self.host, self.tree)
        self.assertEqual(errors, [])
        self.assertEqual(report["signed"]["APEX kept (AOSP CTS shim)"], 1)

    def test_changed_cts_shim_apex_is_refused(self):
        plan = self.shim_plan(self.shim())
        errors, _ = self.check_shim(plan, self.shim(payload=b"not the AOSP shim"))
        self.assertTrue(errors and "not the CTS shim APEX of AOSP" in errors[0], errors)
        self.assertIsNone(plan.cts_shim)

    def test_cts_shim_apex_changed_by_the_signing_fails(self):
        plan = self.shim_plan(self.shim())
        self.assertEqual(self.check_shim(plan, self.shim())[0], [])
        with tempfile.TemporaryDirectory() as root:
            tf, ota = self.build(root)
            with zipfile.ZipFile(tf, "a") as z:
                z.writestr(self.SHIM, self.shim(payload=b"other"))
            errors, _, _ = sign.verify(tf, ota, self.store, plan, self.host, self.tree)
        self.assertTrue(any("no longer the CTS shim APEX of AOSP" in e for e in errors), errors)

    def test_presigned_app_with_a_test_key_is_found_before_signing(self):
        with tempfile.TemporaryDirectory() as root:
            tf = Path(root) / "tf.zip"
            with zipfile.ZipFile(tf, "w") as z:
                z.writestr("PRODUCT/app/Chrome/Chrome.apk",
                           signed_apk({sign.APK_SIGNATURE_SCHEME_V2: scheme_block(self.test_platform)}))
            with zipfile.ZipFile(tf) as z:
                errors, count = sign.check_presigned(z, self.plan(), self.tree)
        self.assertEqual(count, 1)
        self.assertTrue(errors and "PRESIGNED with the public test certificate" in errors[0], errors)


class BuildScriptReleaseTest(unittest.TestCase):
    def test_release_signing_is_opt_in_and_checked_before_the_sync(self):
        script = SCRIPT.read_text()
        self.assertIn('PE_SIGNING="${PE_SIGNING:-test}"', script)
        self.assertIn('PE_RELEASE_KEYS="${PE_RELEASE_KEYS:-$(dirname "$RUNNER_WORKSPACE")/.pe-release-keys}"',
                      script)
        self.assertLess(script.index('pe_release_keys.py" check --keys'), script.index("repo init -u"))
        self.assertIn('m "${make_args[@]}" target-files-package otatools 2>&1', script)
        self.assertIn('python3 -I "$SCRIPT_DIR/pe_release_sign.py" run', script)
        self.assertIn("python3 vendor/aosp/tools/a17_bacon_package.py", script)
        # Without PE_SIGNING=release the package is bacon's, as before.
        self.assertRegex(script, r'm "\$\{make_args\[@\]\}" bacon 2>&1')

    def run_keys_stage(self, tmp, extra=None):
        work = Path(tmp) / "_work"
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "STAGE": "keys", "MANIFEST_BRANCH": "test",
               "RUNNER_WORKSPACE": str(work / "repo"), "RUNNER_TEMP": str(work / "_temp"),
               "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary.md"), **(extra or {})}
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True), work

    @unittest.skipUnless(HAVE_OPENSSL, "openssl is not installed")
    def test_keys_stage_creates_the_store_next_to_the_tree_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            p, work = self.run_keys_stage(tmp)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            store = work / ".pe-release-keys"
            keys.check_store(store)
            self.assertIn("BACK UP THIS DIRECTORY", p.stdout)
            summary = (Path(tmp) / "summary.md").read_text()
            self.assertIn("[PASS] key store", summary)
            self.assertNotIn("PRIVATE", summary + p.stdout)
            platform = (store / "platform.pk8").read_bytes()
            p, _ = self.run_keys_stage(tmp)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("nothing was created", p.stdout)
            self.assertEqual((store / "platform.pk8").read_bytes(), platform)

    def test_keys_inside_the_tree_or_the_logs_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for inside in ("pe-aosp17-mondrian/keys", "_temp/keys"):
                p, work = self.run_keys_stage(tmp, {"PE_RELEASE_KEYS": str(Path(tmp) / "_work" / inside)})
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("must not be inside", p.stdout)
                self.assertFalse((work / inside).exists())


if __name__ == "__main__":
    unittest.main()
