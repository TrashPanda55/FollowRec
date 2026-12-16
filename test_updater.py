"""Tests for updater.py: version compare, release parsing, download checks, safe unzip."""
import hashlib
import zipfile

import pytest

import updater


def test_parse_and_compare_versions():
    assert updater.parse_version("v1.2.0") == (1, 2, 0)
    assert updater.parse_version("1.10") == (1, 10)
    assert updater.is_newer("v1.10.0", "1.9.9")
    assert updater.is_newer("v1.2.1", "1.2")
    assert not updater.is_newer("v1.2", "1.2.0")
    assert not updater.is_newer("v1.1.0", "1.2.0")
    for bad in ("", "latest", "v1.2.0-beta", "1..2"):
        with pytest.raises(ValueError):
            updater.parse_version(bad)


def release(**kw):
    data = {"tag_name": "v9.0.0", "html_url": "https://github.com/x/releases/tag/v9.0.0", "body": "notes",
            "assets": [{"name": "FollowRec-v9.0.0-win64.zip", "size": 10,
                        "browser_download_url": "https://github.com/x/FollowRec-v9.0.0-win64.zip",
                        "digest": "sha256:" + "ab" * 32}]}
    data.update(kw)
    return data


def test_release_info():
    info = updater.release_info(release())
    assert info["version"] == "9.0.0" and info["sha256"] == "ab" * 32 and info["size"] == 10
    assert updater.release_info(release(assets=[{**release()["assets"][0], "digest": None}]))["sha256"] == ""
    for bad in (release(assets=[]), release(prerelease=True), release(draft=True)):
        with pytest.raises(updater.UpdateError):
            updater.release_info(bad)
    with pytest.raises(ValueError):
        updater.release_info(release(tag_name="nightly"))


class FakeResponse:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, n=-1):
        chunk = self.data[self.pos:self.pos + (n if n > 0 else len(self.data))]
        self.pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_checks_size_and_hash(tmp_path, monkeypatch):
    payload = b"x" * 3000
    monkeypatch.setattr(updater, "_get", lambda url, timeout=15: FakeResponse(payload))
    good = {"url": "https://example/FollowRec-v9.0.0-win64.zip", "name": "FollowRec-v9.0.0-win64.zip",
            "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    out = updater.download(good, tmp_path)
    assert out.read_bytes() == payload
    for bad in ({**good, "sha256": "0" * 64}, {**good, "size": 10}, {**good, "sha256": ""},
                {**good, "url": "http://example/x.zip"}):
        with pytest.raises(updater.UpdateError):
            updater.download(bad, tmp_path / "bad")
        assert not list((tmp_path / "bad").glob("*")) if (tmp_path / "bad").exists() else True


def make_zip(path, names):
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(n, b"data")
    return path


def test_extract_accepts_release_layout(tmp_path):
    z = make_zip(tmp_path / "ok.zip", ["FollowRec/FollowRec.exe", "FollowRec/_internal/a.dll"])
    out = updater.extract(z, tmp_path / "stage")
    assert (out / "FollowRec.exe").is_file() and (out / "_internal" / "a.dll").is_file()


@pytest.mark.parametrize("names", [
    ["FollowRec/FollowRec.exe", "FollowRec/../evil.txt"],
    ["FollowRec/FollowRec.exe", "other/x.txt"],
    ["FollowRec/readme.txt"],
])
def test_extract_rejects_bad_zips(tmp_path, names):
    z = make_zip(tmp_path / "bad.zip", names)
    with pytest.raises(updater.UpdateError):
        updater.extract(z, tmp_path / "stage")
    assert not (tmp_path / "evil.txt").exists()


def test_web_fallback_parsing():
    h = "ab" * 32
    assert updater.parse_sha256_file(f"{h}  FollowRec-v1.2.0-win64.zip\n") == h
    assert updater.parse_sha256_file(h.upper()) == h
    assert updater.parse_sha256_file("") == "" and updater.parse_sha256_file("<html>") == ""
    assert updater.tag_from_url("https://github.com/a/b/releases/tag/v1.2.0") == "v1.2.0"
    assert updater.tag_from_url("https://github.com/a/b/releases") == ""
    assert updater.tag_from_url("https://github.com/a/b/releases/tag/v1.2.0-rc1") == ""
