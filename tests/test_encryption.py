"""AES-256-GCM and envelope-encryption tests.

Reconciles the Phase 29M.2.3.3 encryption suite against the current
implementation. Adds the mandated properties that were not covered before:
large-file streaming, AAD alteration, truncated/tampered envelopes and the
plaintext-DEK-never-on-disk property. All material is synthetic.
"""

from __future__ import annotations

import base64
import json
import os

import pytest

from scripts.backup_restore import (
    ENVELOPE_MAGIC,
    InvalidTag,
    _load_encryption_key,
    build_parser,
    create_encrypted_archive,
    decrypt_backup_envelope,
    decrypt_bytes,
    encrypt_backup_envelope,
    encrypt_bytes,
    extract_encrypted_archive,
)


def _raw_key() -> bytes:
    return os.urandom(32)


def _rewrite_envelope(blob: bytes, mutate) -> bytes:
    """Rebuild an envelope after mutating its parsed header in place."""
    header_len = int.from_bytes(blob[len(ENVELOPE_MAGIC) : len(ENVELOPE_MAGIC) + 4], "big")
    start = len(ENVELOPE_MAGIC) + 4
    header = json.loads(blob[start : start + header_len].decode("utf-8"))
    ciphertext = blob[start + header_len :]
    mutate(header)
    new_header = json.dumps(header, sort_keys=True).encode("utf-8")
    return (
        ENVELOPE_MAGIC
        + len(new_header).to_bytes(4, "big")
        + new_header
        + ciphertext
    )


class TestAes256GcmRoundTrip:
    def test_encrypt_decrypt_round_trip(self):
        key = _raw_key()
        plaintext = b"Hello, OpsPilot backup world!"
        assert decrypt_bytes(encrypt_bytes(plaintext, key), key) == plaintext

    def test_empty_payload_round_trip(self):
        key = _raw_key()
        assert decrypt_bytes(encrypt_bytes(b"", key), key) == b""


class TestRejection:
    def test_wrong_key_rejection(self):
        encrypted = encrypt_bytes(b"Secret data", _raw_key())
        with pytest.raises(InvalidTag):
            decrypt_bytes(encrypted, _raw_key())

    def test_modified_ciphertext_rejection(self):
        key = _raw_key()
        encrypted = bytearray(encrypt_bytes(b"Data to be protected", key))
        encrypted[12] ^= 0xFF
        with pytest.raises(InvalidTag):
            decrypt_bytes(bytes(encrypted), key)

    def test_modified_auth_tag_rejection(self):
        key = _raw_key()
        encrypted = bytearray(encrypt_bytes(b"Auth tag test data", key))
        encrypted[-1] ^= 0xFF
        with pytest.raises(InvalidTag):
            decrypt_bytes(bytes(encrypted), key)

    def test_modified_nonce_rejection(self):
        key = _raw_key()
        encrypted = bytearray(encrypt_bytes(b"Nonce tampering test", key))
        encrypted[0] ^= 0xFF
        with pytest.raises(InvalidTag):
            decrypt_bytes(bytes(encrypted), key)

    def test_truncated_blob_rejection(self):
        key = _raw_key()
        encrypted = encrypt_bytes(b"truncate me", key)
        with pytest.raises(InvalidTag):
            decrypt_bytes(encrypted[:16], key)


class TestKeyLoading:
    def test_no_key_configured_returns_none(self, monkeypatch):
        monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", raising=False)
        assert _load_encryption_key() is None

    def test_secure_key_file_accepted(self, tmp_path):
        key = _raw_key()
        key_file = tmp_path / "secure.key"
        key_file.write_bytes(base64.b64encode(key) + b"\n")
        os.chmod(key_file, 0o600)
        assert _load_encryption_key(key_file=key_file) == key

    def test_insecure_key_file_rejected(self, tmp_path):
        key_file = tmp_path / "insecure.key"
        key_file.write_text(base64.b64encode(_raw_key()).decode(), encoding="utf-8")
        os.chmod(key_file, 0o644)
        assert _load_encryption_key(key_file=key_file) is None

    @pytest.mark.parametrize("length", [16, 48])
    def test_invalid_key_length_rejected(self, monkeypatch, length):
        monkeypatch.setenv(
            "OPSPILOT_BACKUP_ENCRYPTION_KEY",
            base64.b64encode(os.urandom(length)).decode(),
        )
        with pytest.raises(ValueError, match="must be exactly 32 bytes"):
            _load_encryption_key()

    def test_invalid_base64_rejected(self, monkeypatch):
        monkeypatch.setenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", "not base64!!")
        with pytest.raises(ValueError):
            _load_encryption_key()


class TestNoPlaintextLeakage:
    def test_key_material_not_in_ciphertext_or_cli(self):
        key = _raw_key()
        encrypted = encrypt_bytes(b"test data", key)
        key_b64 = base64.b64encode(key).decode()
        assert key_b64 not in str(encrypted)
        assert key_b64 not in encrypted.hex()

        parser = build_parser()
        subparsers = next(
            action for action in parser._actions if getattr(action, "choices", None)
        )
        backup_parser = subparsers.choices["backup"]
        options = {
            option
            for action in backup_parser._actions
            for option in getattr(action, "option_strings", [])
        }
        assert "--encryption-key-file" in options
        assert "--encryption-key" not in options


class TestEncryptedArchive:
    def test_archive_round_trip_preserves_content(self, tmp_path):
        source = tmp_path / "backup"
        source.mkdir()
        (source / "app.sqlite").write_bytes(b"sqlite-bytes")
        (source / "nested").mkdir()
        (source / "nested" / "extra.txt").write_text("extra", encoding="utf-8")

        key = _raw_key()
        archive = tmp_path / "backup.tar.gz.enc"
        create_encrypted_archive(source, archive, key)

        out = tmp_path / "extracted"
        extract_encrypted_archive(archive, out, key)
        assert (out / "backup" / "app.sqlite").read_bytes() == b"sqlite-bytes"
        assert (out / "backup" / "nested" / "extra.txt").read_text(encoding="utf-8") == "extra"

    def test_wrong_key_rejected(self, tmp_path):
        source = tmp_path / "backup"
        source.mkdir()
        (source / "app.sqlite").write_bytes(b"sqlite-bytes")
        archive = tmp_path / "backup.tar.gz.enc"
        create_encrypted_archive(source, archive, _raw_key())

        with pytest.raises(InvalidTag):
            extract_encrypted_archive(archive, tmp_path / "out", _raw_key())

    def test_truncated_archive_rejected(self, tmp_path):
        source = tmp_path / "backup"
        source.mkdir()
        (source / "app.sqlite").write_bytes(b"x" * 4096)
        archive = tmp_path / "backup.tar.gz.enc"
        key = _raw_key()
        create_encrypted_archive(source, archive, key)

        data = archive.read_bytes()
        archive.write_bytes(data[: len(data) // 2])
        with pytest.raises(InvalidTag):
            extract_encrypted_archive(archive, tmp_path / "out", key)


class TestEnvelopeStreaming:
    def test_large_file_streams_and_round_trips(self, tmp_path):
        plaintext = os.urandom(3 * 1024 * 1024 + 17)
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(plaintext)
        envelope = tmp_path / "archive.env"
        restored = tmp_path / "restored.tar.gz"
        dek = _raw_key()

        receipt = encrypt_backup_envelope(
            source,
            envelope,
            dek,
            backup_id="gen-large",
            chunk_size=64 * 1024,
        )
        assert receipt["status"] == "ENCRYPTION_COMPLETE"
        assert receipt["ciphertext_size"] == len(plaintext)

        result = decrypt_backup_envelope(
            envelope, restored, dek, chunk_size=32 * 1024
        )
        assert result["status"] == "DECRYPTION_COMPLETE"
        assert restored.read_bytes() == plaintext

    def test_wrong_dek_rejected(self, tmp_path):
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(b"synthetic archive")
        envelope = tmp_path / "archive.env"
        encrypt_backup_envelope(source, envelope, _raw_key(), backup_id="gen-1")

        with pytest.raises(InvalidTag):
            decrypt_backup_envelope(envelope, tmp_path / "out", _raw_key())

    def test_altered_aad_rejected(self, tmp_path):
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(b"synthetic archive")
        envelope = tmp_path / "archive.env"
        dek = _raw_key()
        encrypt_backup_envelope(source, envelope, dek, backup_id="gen-0001")

        def _change_backup_id(header):
            # Same length, so the envelope layout stays intact.
            header["backup_id"] = "gen-0002"

        altered = _rewrite_envelope(envelope.read_bytes(), _change_backup_id)
        envelope.write_bytes(altered)
        with pytest.raises(InvalidTag):
            decrypt_backup_envelope(envelope, tmp_path / "out", dek)

    def test_tampered_tag_rejected(self, tmp_path):
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(b"synthetic archive")
        envelope = tmp_path / "archive.env"
        dek = _raw_key()
        encrypt_backup_envelope(source, envelope, dek, backup_id="gen-1")

        def _flip_tag(header):
            tag = bytearray(base64.b64decode(header["tag"]))
            tag[-1] ^= 0xFF
            header["tag"] = base64.b64encode(bytes(tag)).decode("ascii")

        envelope.write_bytes(_rewrite_envelope(envelope.read_bytes(), _flip_tag))
        with pytest.raises(InvalidTag):
            decrypt_backup_envelope(envelope, tmp_path / "out", dek)

    def test_truncated_ciphertext_rejected(self, tmp_path):
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(os.urandom(1024))
        envelope = tmp_path / "archive.env"
        dek = _raw_key()
        encrypt_backup_envelope(source, envelope, dek, backup_id="gen-1")

        data = envelope.read_bytes()
        envelope.write_bytes(data[:-8])
        with pytest.raises(ValueError, match="truncated ciphertext"):
            decrypt_backup_envelope(envelope, tmp_path / "out", dek)

    def test_trailing_data_rejected(self, tmp_path):
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(b"synthetic archive")
        envelope = tmp_path / "archive.env"
        dek = _raw_key()
        encrypt_backup_envelope(source, envelope, dek, backup_id="gen-1")

        envelope.write_bytes(envelope.read_bytes() + b"junk")
        with pytest.raises(ValueError, match="trailing data"):
            decrypt_backup_envelope(envelope, tmp_path / "out", dek)

    def test_plaintext_dek_never_written_or_logged(self, tmp_path, capsys):
        source = tmp_path / "archive.tar.gz"
        source.write_bytes(b"synthetic archive")
        envelope = tmp_path / "archive.env"
        dek = _raw_key()

        receipt = encrypt_backup_envelope(
            source,
            envelope,
            dek,
            backup_id="gen-dek",
            wrapped_dek="d3JhcHBlZC1kZWs=",
        )
        decrypt_backup_envelope(envelope, tmp_path / "restored", dek)

        for path in tmp_path.rglob("*"):
            if not path.is_file() or path == source:
                continue
            payload = path.read_bytes()
            assert dek not in payload, f"plaintext DEK found in {path}"
            assert dek.hex().encode() not in payload, f"DEK hex found in {path}"
        assert dek.hex() not in json.dumps(receipt)
        captured = capsys.readouterr()
        assert dek.hex() not in captured.out + captured.err


def test_envelope_magic_is_stable():
    assert ENVELOPE_MAGIC == b"OPSPILOT-ENV"
