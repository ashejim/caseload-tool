"""Local data-at-rest encryption for the app's student-data files.

Goal: keep the student-bearing local files (history.db, success_path.db,
note_log.csv, caseload.csv) UNREADABLE on disk when the app isn't running,
unlocked by an app password — without adding a heavyweight native build
dependency and without touching the data-access code (history/success_path/
mongoose_contacts keep reading plain file paths).

Design
------
- Crypto is STDLIB-ONLY (no `cryptography`/`pycryptodome`): a password is
  stretched with ``hashlib.scrypt`` into a 32-byte master key; files are
  encrypted with a keystream and authenticated encrypt-then-MAC with a
  separate HMAC-SHA256 tag.
  Format v2 (current): the keystream is keyed SHAKE-256 (an extendable-output
  function used as a PRF/stream: SHAKE256(label | key | nonce | chunk index)
  per 1 MiB chunk) — C-speed, so a 600 MB history.db encrypts in seconds, and
  files are processed in streaming chunks. Format v1 (read-only now): an
  HMAC-SHA256 counter-mode keystream — correct but a Python loop per 32 bytes
  (minutes for a large DB). v1 files decrypt fine and are rewritten as v2 on
  the next save. Both are standard constructions, not home-grown ciphers.
- Lifecycle (owned by the caller): on unlock, each ``X.enc`` is decrypted to
  its plain path ``X``; the app runs against plaintext; on exit each ``X`` is
  re-encrypted to ``X.enc`` and the plaintext shredded. Crash-safe: a plaintext
  newer than its ``.enc`` is kept (it has the latest data) rather than clobbered.
- "Remember on this machine": the master key is sealed with Windows DPAPI
  (tied to the Windows account) and gated on the BOOT SESSION + an age cap, so
  the app can auto-unlock within a session but the sealed key is useless on any
  other machine/account and re-prompts after a reboot (or N days).

Threat model: protects data at rest if the laptop is lost/stolen or the files
are copied off the machine. It does NOT protect against someone already using
your unlocked Windows session while the app is running (plaintext is live then).
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import struct
import time
from ctypes import wintypes
from pathlib import Path
from typing import Optional

MAGIC = b"SFEN"          # SalesForce ENcrypted — file/blob header
VERSION = 2              # what new files are written as (v1 still readable)
_CHUNK = 1 << 20         # v2 keystream / streaming chunk (part of the format)
_HEADER_LEN = 4 + 1 + 16 + 32   # magic + version + nonce + tag
# scrypt cost. n=2**15 (~32k) keeps unlock well under a second on a laptop
# while making offline guessing expensive. maxmem sized for n*r*128 headroom.
_KDF = {"n": 1 << 15, "r": 8, "p": 1}
_MAXMEM = 256 * 1024 * 1024


# --------------------------------------------------------------------------- #
# Core cipher (stdlib only)
# --------------------------------------------------------------------------- #
def derive_master(password: str, salt: bytes, kdf: Optional[dict] = None) -> bytes:
    """Stretch `password` + `salt` into a 32-byte master key via scrypt."""
    k = kdf or _KDF
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=k["n"], r=k["r"], p=k["p"], dklen=32, maxmem=_MAXMEM,
    )


def _subkeys(master: bytes) -> tuple[bytes, bytes]:
    """Derive independent encryption + MAC subkeys from the master key."""
    enc = hmac.new(master, b"enc-v1", hashlib.sha256).digest()
    mac = hmac.new(master, b"mac-v1", hashlib.sha256).digest()
    return enc, mac


def _keystream(enc_key: bytes, nonce: bytes, n: int) -> bytes:
    """HMAC-SHA256 counter-mode keystream of length `n`."""
    out = bytearray()
    ctr = 0
    while len(out) < n:
        out += hmac.new(
            enc_key, nonce + struct.pack(">Q", ctr), hashlib.sha256
        ).digest()
        ctr += 1
    return bytes(out[:n])


def _ks2(enc_key: bytes, nonce: bytes, index: int, n: int) -> bytes:
    """Format-v2 keystream for chunk ``index`` (``n`` ≤ _CHUNK bytes):
    keyed SHAKE-256 over a domain label, the key, the nonce and the chunk
    index — fast (C) and random-access."""
    return hashlib.shake_256(
        b"sfen-ks-v2" + enc_key + nonce + index.to_bytes(8, "big")).digest(n)


def _crypt_v2(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    """XOR ``data`` with the v2 keystream (encrypt == decrypt), chunk by
    chunk so memory stays bounded by the chunk size."""
    out = bytearray()
    for i in range(0, len(data), _CHUNK):
        c = data[i:i + _CHUNK]
        out += _xor(c, _ks2(enc_key, nonce, i // _CHUNK, len(c)))
    return bytes(out)


def _xor(data: bytes, ks: bytes) -> bytes:
    """Fast big-integer XOR (C-level) so multi-MB DBs aren't a Python byte loop."""
    if not data:
        return b""
    return (int.from_bytes(data, "big") ^ int.from_bytes(ks, "big")).to_bytes(
        len(data), "big")


def encrypt(master: bytes, plaintext: bytes) -> bytes:
    """Encrypt-then-MAC (format v2). Returns magic|ver|nonce(16)|tag(32)|
    ciphertext."""
    enc_key, mac_key = _subkeys(master)
    nonce = os.urandom(16)
    ct = _crypt_v2(enc_key, nonce, plaintext)
    head = MAGIC + bytes([VERSION]) + nonce
    tag = hmac.new(mac_key, head + ct, hashlib.sha256).digest()
    return head + tag + ct


def decrypt(master: bytes, blob: bytes) -> bytes:
    """Verify the MAC (constant-time) then decrypt. Raises ValueError on a
    wrong key or any tampering/corruption — callers must treat that as fatal
    (do NOT fall back to deleting the file)."""
    if len(blob) < _HEADER_LEN or blob[:4] != MAGIC:
        raise ValueError("not an encrypted blob")
    ver = blob[4]
    nonce = blob[5:21]
    tag = blob[21:53]
    ct = blob[53:]
    enc_key, mac_key = _subkeys(master)
    head = MAGIC + bytes([ver]) + nonce
    expect = hmac.new(mac_key, head + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError("authentication failed — wrong password or corrupt file")
    if ver == 1:
        return _xor(ct, _keystream(enc_key, nonce, len(ct)))
    if ver == 2:
        return _crypt_v2(enc_key, nonce, ct)
    raise ValueError(f"unknown encrypted format version {ver}")


def is_encrypted(data: bytes) -> bool:
    return len(data) >= 4 and data[:4] == MAGIC


# --------------------------------------------------------------------------- #
# Windows DPAPI (dependency-free via ctypes) — seals the key to this account
# --------------------------------------------------------------------------- #
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _make_blob(data: bytes):
    buf = ctypes.create_string_buffer(bytes(data), len(data))
    blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf   # keep buf alive alongside blob


def _dpapi(fn_name: str, data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_in, _buf = _make_blob(data)
    blob_out = _DATA_BLOB()
    fn = getattr(crypt32, fn_name)
    # CryptProtectData/CryptUnprotectData(pDataIn, name, optEntropy, reserved,
    #   promptStruct, flags, pDataOut)  — flags 0; entropy/name None.
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0,
            ctypes.byref(blob_out))
    if not ok:
        raise OSError(f"{fn_name} failed (err={ctypes.get_last_error()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_seal(data: bytes) -> bytes:
    return _dpapi("CryptProtectData", data)


def dpapi_unseal(data: bytes) -> bytes:
    return _dpapi("CryptUnprotectData", data)


def boot_id() -> int:
    """A stable id for the current boot session: the (rounded) epoch the machine
    booted, derived from uptime. Changes on every restart; constant within a
    session. 0 if it can't be read (then per-restart gating just falls back to
    the age cap)."""
    try:
        k = ctypes.windll.kernel32
        k.GetTickCount64.restype = ctypes.c_ulonglong
        uptime_s = k.GetTickCount64() / 1000.0
        return int((time.time() - uptime_s) // 5 * 5)   # nearest 5s
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# Vault: password/key management + the on-disk vault.json
# --------------------------------------------------------------------------- #
_VERIFIER_PLAINTEXT = b"salesforce-automation-vault-v1"
_REMEMBER_MAX_AGE_S = 7 * 24 * 3600   # weekly backstop for "remember" modes


class DataVault:
    """Owns vault.json (salt, password verifier, optional DPAPI-sealed key) and
    the unlocked master key. Does NOT know about the managed data files — the
    caller drives decrypt-on-unlock / encrypt-on-exit using `encrypt_file` /
    `decrypt_file`."""

    def __init__(self, vault_path: Path):
        self.path = Path(vault_path)
        self._master: Optional[bytes] = None
        self._meta: dict = {}
        if self.path.exists():
            try:
                self._meta = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self._meta = {}

    # -- state ----------------------------------------------------------------
    @property
    def is_setup(self) -> bool:
        return bool(self._meta.get("salt") and self._meta.get("verifier"))

    @property
    def is_unlocked(self) -> bool:
        return self._master is not None

    # -- helpers --------------------------------------------------------------
    def _kdf(self) -> dict:
        return self._meta.get("kdf") or _KDF

    def _write_meta(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._meta, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _verify(self, master: bytes) -> bool:
        try:
            blob = bytes.fromhex(self._meta["verifier"])
            return decrypt(master, blob) == _VERIFIER_PLAINTEXT
        except Exception:
            return False

    # -- setup / unlock -------------------------------------------------------
    def setup(self, password: str) -> None:
        """First-time setup: pick a salt, store a verifier, unlock in-process."""
        salt = os.urandom(16)
        master = derive_master(password, salt, _KDF)
        self._meta = {
            "version": 1,
            "salt": salt.hex(),
            "kdf": _KDF,
            "verifier": encrypt(master, _VERIFIER_PLAINTEXT).hex(),
        }
        self._master = master
        self._write_meta()

    def unlock(self, password: str) -> bool:
        """Unlock with a typed password. Returns True on success."""
        if not self.is_setup:
            return False
        salt = bytes.fromhex(self._meta["salt"])
        master = derive_master(password, salt, self._kdf())
        if not self._verify(master):
            return False
        self._master = master
        return True

    def try_auto_unlock(self, *, allow_remember: bool) -> bool:
        """Unlock WITHOUT a password using the DPAPI-sealed key, if remembering
        is allowed AND the seal is still valid for this boot session / age.
        Returns True on success."""
        if not allow_remember or not self.is_setup:
            return False
        rem = self._meta.get("remember") or {}
        sealed = rem.get("sealed_key")
        if not sealed:
            return False
        if rem.get("boot_id") != boot_id():
            return False
        if (time.time() - float(rem.get("unlocked_at", 0))) > _REMEMBER_MAX_AGE_S:
            return False
        try:
            master = dpapi_unseal(base64.b64decode(sealed))
        except Exception:
            return False
        if not self._verify(master):
            return False
        self._master = master
        return True

    def remember_on_this_machine(self) -> None:
        """Seal the unlocked key for this boot session (call after a successful
        unlock when the mode allows remembering)."""
        if self._master is None:
            return
        try:
            sealed = base64.b64encode(dpapi_seal(self._master)).decode("ascii")
        except Exception:
            return
        self._meta["remember"] = {
            "sealed_key": sealed,
            "boot_id": boot_id(),
            "unlocked_at": time.time(),
        }
        self._write_meta()

    def forget(self) -> None:
        """Drop any DPAPI-sealed key so the next launch must prompt."""
        if self._meta.pop("remember", None) is not None:
            self._write_meta()

    def change_password(self, new_password: str) -> None:
        """Re-key the verifier under a new password (only valid while unlocked).
        NOTE: the master key itself does not change identity for the caller —
        but the files are re-encrypted by the caller on the next exit with the
        new master, so re-derive + re-encrypt the verifier here and adopt the
        new master."""
        salt = os.urandom(16)
        master = derive_master(new_password, salt, _KDF)
        self._meta["salt"] = salt.hex()
        self._meta["kdf"] = _KDF
        self._meta["verifier"] = encrypt(master, _VERIFIER_PLAINTEXT).hex()
        self._meta.pop("remember", None)   # force re-remember under the new key
        self._master = master
        self._write_meta()

    # -- file encryption ------------------------------------------------------
    def encrypt_file(self, plain: Path, enc: Path) -> None:
        """Encrypt `plain` → `enc` atomically (requires an unlocked vault).
        Format v2, STREAMED in chunks (bounded memory): the tag is written
        into the header once the whole ciphertext has been MACed."""
        if self._master is None:
            raise RuntimeError("vault is locked")
        enc_key, mac_key = _subkeys(self._master)
        nonce = os.urandom(16)
        head = MAGIC + bytes([VERSION]) + nonce
        mac = hmac.new(mac_key, head, hashlib.sha256)
        tmp = Path(enc).with_suffix(Path(enc).suffix + ".tmp")
        with open(plain, "rb") as fin, open(tmp, "wb") as fout:
            fout.write(head + b"\0" * 32)
            i = 0
            while True:
                c = fin.read(_CHUNK)
                if not c:
                    break
                ct = _xor(c, _ks2(enc_key, nonce, i, len(c)))
                mac.update(ct)
                fout.write(ct)
                i += 1
            fout.seek(len(head))
            fout.write(mac.digest())
        os.replace(tmp, enc)

    def _v2_stream(self, enc: Path):
        """(version, header, nonce, tag, file) for an .enc — the caller reads
        the ciphertext from the returned open file and closes it."""
        f = open(enc, "rb")
        h = f.read(_HEADER_LEN)
        if len(h) < _HEADER_LEN or h[:4] != MAGIC:
            f.close()
            raise ValueError("not an encrypted file")
        return h[4], h[:21], h[5:21], h[21:53], f

    def decrypt_file(self, enc: Path, plain: Path) -> None:
        """Decrypt `enc` → `plain` atomically (requires an unlocked vault).
        Raises on a bad MAC — caller must NOT delete anything on failure.
        v2 is streamed: decrypted to a temp file while MACing, and only moved
        into place if the tag checks out."""
        if self._master is None:
            raise RuntimeError("vault is locked")
        tmp = Path(plain).with_suffix(Path(plain).suffix + ".tmp")
        ver, head, nonce, tag, f = self._v2_stream(enc)
        if ver != 2:
            f.close()
            data = decrypt(self._master, Path(enc).read_bytes())
            tmp.write_bytes(data)
            os.replace(tmp, plain)
            return
        enc_key, mac_key = _subkeys(self._master)
        mac = hmac.new(mac_key, head, hashlib.sha256)
        try:
            with f, open(tmp, "wb") as fout:
                i = 0
                while True:
                    ct = f.read(_CHUNK)
                    if not ct:
                        break
                    mac.update(ct)
                    fout.write(_xor(ct, _ks2(enc_key, nonce, i, len(ct))))
                    i += 1
            if not hmac.compare_digest(tag, mac.digest()):
                raise ValueError("authentication failed — wrong password or "
                                 "corrupt file")
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, plain)

    def verify_file(self, enc: Path, plain: Path) -> bool:
        """True when `enc` authenticates AND decrypts to exactly `plain`'s
        bytes — streamed chunk by chunk (no whole-file copies in memory). The
        safety check before the plaintext is shredded."""
        if self._master is None:
            raise RuntimeError("vault is locked")
        ver, head, nonce, tag, f = self._v2_stream(enc)
        if ver != 2:
            f.close()
            return self.decrypt_bytes_of(enc) == Path(plain).read_bytes()
        enc_key, mac_key = _subkeys(self._master)
        mac = hmac.new(mac_key, head, hashlib.sha256)
        with f, open(plain, "rb") as fp:
            i = 0
            while True:
                ct = f.read(_CHUNK)
                pt = fp.read(_CHUNK)
                if not ct and not pt:
                    break
                if len(ct) != len(pt):
                    return False
                mac.update(ct)
                if _xor(ct, _ks2(enc_key, nonce, i, len(ct))) != pt:
                    return False
                i += 1
        return hmac.compare_digest(tag, mac.digest())

    def decrypt_bytes_of(self, enc: Path) -> bytes:
        """Decrypt `enc` and return the plaintext bytes (no file written)."""
        if self._master is None:
            raise RuntimeError("vault is locked")
        return decrypt(self._master, Path(enc).read_bytes())


ENC_SUFFIX = ".enc"


# A plaintext "crash leftover" smaller than this fraction of its .enc is NOT
# trusted as newer data: an empty/schema-only DB created by something opening
# the path while the app was closed would otherwise shadow — and on exit
# overwrite — the real encrypted history (this happened 2026-10-25).
_LEFTOVER_MIN_FRACTION = 0.5
# Header/MAC bytes an .enc carries beyond its plaintext (generous bound), so
# the size comparison is meaningful for tiny files too.
_ENC_OVERHEAD = 4096


def _backup_enc(enc: Path, new_size: int) -> None:
    """Before an .enc is overwritten: keep the previous one as '<enc>.prev'
    (rotating), and if the incoming data is under half its size, ALSO keep a
    dated '<enc>.bak-YYYYmmdd-HHMMSS' that is never rotated away. Best-effort;
    never blocks the encrypt."""
    try:
        if not enc.exists():
            return
        import shutil
        old_size = enc.stat().st_size
        shutil.copy2(enc, Path(str(enc) + ".prev"))
        if old_size and new_size < _LEFTOVER_MIN_FRACTION * old_size:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            shutil.copy2(enc, Path(f"{enc}.bak-{stamp}"))
    except Exception:
        pass


def _shred(path: Path) -> None:
    """Best-effort overwrite + delete of a plaintext file. (On SSDs overwrite
    isn't a guaranteed erase, but it beats a bare unlink; the real protection
    is that an encrypted copy already exists.)"""
    try:
        n = path.stat().st_size
        with open(path, "r+b", buffering=0) as f:
            f.write(os.urandom(min(n, 1 << 20)))
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        pass
    try:
        path.unlink()
    except Exception:
        pass


class ManagedFiles:
    """Drives the decrypt-on-unlock / re-encrypt-on-exit lifecycle for a fixed
    set of plaintext data files, each paired with a sibling ``<name>.enc``.

    Crash-safe + data-loss-averse by construction:
    - decrypt_all only writes plaintext when the encrypted copy is newer-or-
      equal; a plaintext left over from a crash (newer than its .enc) is KEPT.
    - lock_all re-encrypts then VERIFIES the .enc decrypts back to identical
      bytes BEFORE shredding the plaintext. A file whose verify fails is left
      in plaintext (and reported) rather than lost.
    """

    def __init__(self, vault: DataVault, plain_paths):
        self.vault = vault
        self.files = [Path(p) for p in plain_paths]
        # (size, mtime_ns) of each plaintext right after decrypt_all wrote it
        # — lock_all skips re-encrypting a file that hasn't changed since.
        self._decrypted_sig: dict = {}

    @staticmethod
    def _sig(p: Path):
        st = p.stat()
        return (st.st_size, st.st_mtime_ns)

    @staticmethod
    def enc_path(plain: Path) -> Path:
        return Path(str(plain) + ENC_SUFFIX)

    def has_encrypted(self) -> bool:
        return any(self.enc_path(p).exists() for p in self.files)

    def decrypt_all(self) -> list[str]:
        """Decrypt each .enc → plaintext for the session. Returns a list of
        human-readable error strings (empty when all good)."""
        errors: list[str] = []
        for plain in self.files:
            enc = self.enc_path(plain)
            if not enc.exists():
                continue   # not yet encrypted (pre-migration) — leave plaintext
            try:
                # Decrypt from .enc UNLESS there's a genuine crash-leftover
                # plaintext worth preserving: one that is NON-EMPTY and strictly
                # newer than the .enc. A 0-byte (empty) plaintext is NOT a valid
                # leftover — an interrupted shred/write on the previous exit can
                # leave one, and treating it as "newer, keep it" would silently
                # shadow the good .enc with an empty DB (losing all history until
                # the next re-encrypt clobbers the .enc for real).
                keep_leftover = (
                    plain.exists()
                    and plain.stat().st_size > 0
                    and plain.stat().st_mtime > enc.stat().st_mtime
                    # ...and not drastically smaller than the .enc: a fresh
                    # schema-only file is a stray, not a crash leftover.
                    and plain.stat().st_size
                    >= _LEFTOVER_MIN_FRACTION
                    * max(0, enc.stat().st_size - _ENC_OVERHEAD)
                )
                if not keep_leftover:
                    if plain.exists() and plain.stat().st_size > 0:
                        # Don't destroy it either — set it aside.
                        stamp = time.strftime("%Y%m%d-%H%M%S")
                        plain.replace(Path(f"{plain}.stray-{stamp}"))
                    self.vault.decrypt_file(enc, plain)
                    self._decrypted_sig[str(plain)] = self._sig(plain)
            except Exception as e:
                errors.append(f"{plain.name}: {e}")
        return errors

    def lock_all(self, progress=None) -> list[str]:
        """Re-encrypt each existing plaintext → .enc, verify, then shred the
        plaintext. Returns error strings for any file that could NOT be safely
        encrypted (its plaintext is deliberately left in place). ``progress``
        (optional) is called with (file name, size in bytes) before each file
        — e.g. for a 'closing…' window."""
        errors: list[str] = []
        for plain in self.files:
            if not plain.exists():
                continue
            if progress is not None:
                try:
                    progress(plain.name, plain.stat().st_size)
                except Exception:
                    pass
            enc = self.enc_path(plain)
            try:
                # Unchanged since this session decrypted it: the .enc already
                # holds exactly these bytes — just shred the plaintext.
                if enc.exists() and self._decrypted_sig.get(str(plain)) \
                        == self._sig(plain):
                    _shred(plain)
                    continue
                _backup_enc(enc, plain.stat().st_size)
                self.vault.encrypt_file(plain, enc)
                if not self.vault.verify_file(enc, plain):
                    errors.append(f"{plain.name}: verify mismatch — kept plaintext")
                    continue
                _shred(plain)
            except Exception as e:
                errors.append(f"{plain.name}: {e} — kept plaintext")
        return errors

    def reencrypt_all(self) -> list[str]:
        """Rewrite every .enc from the current plaintext (used after a password
        change) WITHOUT shredding the plaintext — the session keeps using it.
        Verifies each round-trip. Returns error strings."""
        errors: list[str] = []
        for plain in self.files:
            if not plain.exists():
                continue
            enc = self.enc_path(plain)
            try:
                _backup_enc(enc, plain.stat().st_size)
                self.vault.encrypt_file(plain, enc)
                if not self.vault.verify_file(enc, plain):
                    errors.append(f"{plain.name}: verify mismatch")
            except Exception as e:
                errors.append(f"{plain.name}: {e}")
        return errors

    def migrate_existing(self) -> list[str]:
        """First-time: encrypt any plaintext that has no .enc yet, verifying the
        round-trip. Plaintext is LEFT in place (in use this session; shredded on
        exit). Returns errors; a file that fails verify keeps no .enc."""
        errors: list[str] = []
        for plain in self.files:
            enc = self.enc_path(plain)
            if not plain.exists() or enc.exists():
                continue
            try:
                self.vault.encrypt_file(plain, enc)
                if not self.vault.verify_file(enc, plain):
                    enc.unlink(missing_ok=True)
                    errors.append(f"{plain.name}: verify mismatch — not encrypted")
            except Exception as e:
                errors.append(f"{plain.name}: {e}")
        return errors
