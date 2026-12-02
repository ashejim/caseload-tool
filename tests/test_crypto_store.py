"""Tests for src.crypto_store — the cipher round-trip and, critically, the
ManagedFiles.decrypt_all lifecycle rule that decides whether to decrypt the
.enc or keep an existing plaintext.

Regression: a leftover 0-byte plaintext (from an interrupted shred on the
previous exit) must NOT be treated as a "newer crash leftover to keep" — doing
so silently shadowed the encrypted history with an empty DB (and the next clean
exit then re-encrypted the empty DB over the good .enc). decrypt_all must fall
through and decrypt the .enc in that case.
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import crypto_store  # noqa: E402


def _vault(dirp):
    v = crypto_store.DataVault(Path(dirp) / "vault.json")
    v.setup("correct horse battery staple")   # sets up + unlocks in-process
    return v


def _mtime(path, t):
    os.utime(path, (t, t))


def test_cipher_roundtrip_and_bad_key():
    master = crypto_store.derive_master("pw", b"0123456789abcdef")
    blob = crypto_store.encrypt(master, b"hello world")
    assert crypto_store.is_encrypted(blob)
    assert crypto_store.decrypt(master, blob) == b"hello world"
    other = crypto_store.derive_master("pw2", b"0123456789abcdef")
    try:
        crypto_store.decrypt(other, blob)
        assert False, "wrong key should raise"
    except ValueError:
        pass


def test_decrypt_all_when_no_plaintext():
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain = Path(d) / "history.db"
        plain.write_bytes(b"REAL-DATA")
        mf = crypto_store.ManagedFiles(v, [plain])
        mf.lock_all()                       # encrypt + shred plaintext
        assert not plain.exists()
        errs = mf.decrypt_all()
        assert errs == []
        assert plain.read_bytes() == b"REAL-DATA"


def test_decrypt_all_keeps_nonempty_newer_leftover():
    # A genuine crash leftover (non-empty, newer than .enc) is preserved.
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain = Path(d) / "history.db"
        enc = crypto_store.ManagedFiles.enc_path(plain)
        plain.write_bytes(b"OLD")
        v.encrypt_file(plain, enc)
        _mtime(enc, 1000)
        plain.write_bytes(b"NEWER-REAL-DATA")   # session wrote more after enc
        _mtime(plain, 2000)                      # strictly newer
        mf = crypto_store.ManagedFiles(v, [plain])
        assert mf.decrypt_all() == []
        assert plain.read_bytes() == b"NEWER-REAL-DATA"   # kept, not clobbered


def test_decrypt_all_overwrites_older_plaintext():
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain = Path(d) / "history.db"
        enc = crypto_store.ManagedFiles.enc_path(plain)
        plain.write_bytes(b"FRESH-IN-ENC")
        v.encrypt_file(plain, enc)
        _mtime(enc, 2000)
        plain.write_bytes(b"STALE")
        _mtime(plain, 1000)                      # older than enc
        mf = crypto_store.ManagedFiles(v, [plain])
        assert mf.decrypt_all() == []
        assert plain.read_bytes() == b"FRESH-IN-ENC"


def test_decrypt_all_ignores_zero_byte_newer_leftover():
    # THE REGRESSION: a 0-byte plaintext newer than the .enc must NOT be kept;
    # decrypt_all must restore from the .enc instead of leaving an empty DB.
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain = Path(d) / "history.db"
        enc = crypto_store.ManagedFiles.enc_path(plain)
        plain.write_bytes(b"THE-REAL-HISTORY")
        v.encrypt_file(plain, enc)
        _mtime(enc, 1000)
        plain.write_bytes(b"")                    # 0-byte leftover (bad shred)
        _mtime(plain, 5000)                       # newer mtime than .enc
        assert plain.stat().st_size == 0
        mf = crypto_store.ManagedFiles(v, [plain])
        assert mf.decrypt_all() == []
        assert plain.read_bytes() == b"THE-REAL-HISTORY"   # restored, not empty


def test_decrypt_all_sets_aside_small_stray_plaintext():
    # 2026-10-25 data loss: something opened history.db while the app was
    # closed, creating a schema-only file NEWER than a large .enc. It must not
    # be taken as a crash leftover; decrypt the real data and keep the stray.
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain = Path(d) / "history.db"
        enc = crypto_store.ManagedFiles.enc_path(plain)
        big = b"REAL-HISTORY" * 10000
        plain.write_bytes(big)
        v.encrypt_file(plain, enc)
        _mtime(enc, 1000)
        plain.write_bytes(b"SQLite format 3\x00" + b"\x00" * 8000)  # empty schema
        _mtime(plain, 2000)
        mf = crypto_store.ManagedFiles(v, [plain])
        assert mf.decrypt_all() == []
        assert plain.read_bytes() == big
        strays = list(Path(d).glob("history.db.stray-*"))
        assert len(strays) == 1 and strays[0].stat().st_size == 8016


def test_lock_all_keeps_previous_enc_and_dated_backup_on_shrink():
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain = Path(d) / "history.db"
        enc = crypto_store.ManagedFiles.enc_path(plain)
        plain.write_bytes(b"BIG" * 20000)
        v.encrypt_file(plain, enc)
        plain.write_bytes(b"tiny")               # drastically smaller
        mf = crypto_store.ManagedFiles(v, [plain])
        assert mf.lock_all() == []
        prev = Path(str(enc) + ".prev")
        assert prev.exists()
        assert v.decrypt_bytes_of(prev) == b"BIG" * 20000
        baks = list(Path(d).glob("history.db.enc.bak-*"))
        assert len(baks) == 1 and v.decrypt_bytes_of(baks[0]) == b"BIG" * 20000
        assert v.decrypt_bytes_of(enc) == b"tiny"


def _v1_blob(master, plaintext):
    """A format-v1 blob exactly as the previous version wrote it (HMAC-SHA256
    counter keystream) — v2 code must still read these."""
    import hashlib
    import hmac
    enc_key, mac_key = crypto_store._subkeys(master)
    nonce = os.urandom(16)
    ct = crypto_store._xor(plaintext, crypto_store._keystream(enc_key, nonce,
                                                              len(plaintext)))
    head = crypto_store.MAGIC + bytes([1]) + nonce
    return head + hmac.new(mac_key, head + ct, hashlib.sha256).digest() + ct


def test_v1_files_still_decrypt_and_are_rewritten_as_v2():
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain, enc = Path(d) / "history.db", Path(d) / "history.db.enc"
        data = os.urandom(300_000)
        enc.write_bytes(_v1_blob(v._master, data))
        assert crypto_store.decrypt(v._master, enc.read_bytes()) == data
        mf = crypto_store.ManagedFiles(v, [plain])
        assert mf.decrypt_all() == [] and plain.read_bytes() == data
        plain.write_bytes(data + b"more")           # changed this session
        assert mf.lock_all() == [] and not plain.exists()
        assert enc.read_bytes()[4] == 2              # now format v2
        assert v.decrypt_bytes_of(enc) == data + b"more"


def test_v2_streams_multi_chunk_files_and_detects_tampering():
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        plain, enc = Path(d) / "big.db", Path(d) / "big.db.enc"
        data = os.urandom(crypto_store._CHUNK * 2 + 12345)   # 3 chunks
        plain.write_bytes(data)
        v.encrypt_file(plain, enc)
        assert v.verify_file(enc, plain)
        out = Path(d) / "out.db"
        v.decrypt_file(enc, out)
        assert out.read_bytes() == data
        assert crypto_store.decrypt(v._master, enc.read_bytes()) == data
        # in-memory and streamed encryptions agree on the format
        blob = crypto_store.encrypt(v._master, data)
        assert crypto_store.decrypt(v._master, blob) == data
        # Flip one ciphertext byte: verify fails, decrypt refuses + leaves
        # no temp / output behind.
        b = bytearray(enc.read_bytes())
        b[-5] ^= 1
        enc.write_bytes(bytes(b))
        assert not v.verify_file(enc, plain)
        out.unlink()
        try:
            v.decrypt_file(enc, out)
            assert False, "tampered file should not decrypt"
        except ValueError:
            pass
        assert not out.exists() and not Path(str(out) + ".tmp").exists()
        # A different plaintext of the same length doesn't verify either.
        v.encrypt_file(plain, enc)
        other = Path(d) / "other.db"
        other.write_bytes(os.urandom(len(data)))
        assert not v.verify_file(enc, other)


def test_lock_all_skips_reencrypting_unchanged_files():
    with tempfile.TemporaryDirectory() as d:
        v = _vault(d)
        a, b = Path(d) / "a.db", Path(d) / "b.db"
        a.write_bytes(b"A" * 5000)
        b.write_bytes(b"B" * 5000)
        mf = crypto_store.ManagedFiles(v, [a, b])
        assert mf.lock_all() == []
        assert mf.decrypt_all() == []
        enc_a_before = Path(str(a) + ".enc").read_bytes()
        b.write_bytes(b"B" * 6000)                  # only b changes
        assert mf.lock_all() == []
        assert not a.exists() and not b.exists()
        assert Path(str(a) + ".enc").read_bytes() == enc_a_before   # untouched
        assert v.decrypt_bytes_of(Path(str(b) + ".enc")) == b"B" * 6000


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  ok  {t.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
