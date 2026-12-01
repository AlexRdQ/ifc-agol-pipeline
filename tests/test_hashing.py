import hashlib

from utils.hashing import combine_hashes, file_md5, hash_strings


def test_file_md5_matches_hashlib(tmp_path):
    payload = b"hello ifc" * 1000
    path = tmp_path / "sample.ifc"
    path.write_bytes(payload)
    assert file_md5(path) == hashlib.md5(payload).hexdigest()


def test_combine_hashes_is_order_sensitive_and_deterministic():
    assert combine_hashes("a", "b") == combine_hashes("a", "b")
    assert combine_hashes("a", "b") != combine_hashes("b", "a")
    assert combine_hashes() == hash_strings([]) == hashlib.md5(b"").hexdigest()
