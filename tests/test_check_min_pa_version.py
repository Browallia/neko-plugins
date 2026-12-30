import importlib
import tarfile
from types import SimpleNamespace

import pytest
from conftest import REPO


@pytest.fixture
def extract_archive(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    return importlib.import_module("check_min_pa_version")._extract_archive


@pytest.mark.parametrize("legacy", [False, True])
def test_extract_host_archive(extract_archive, tmp_path, monkeypatch, legacy):
    source = tmp_path / "host.tar"
    with tarfile.open(source, "w") as tar:
        tar.addfile(tarfile.TarInfo("backend/version.py"))
    with tarfile.open(source) as tar:
        if legacy and hasattr(tarfile, "data_filter"):
            extract = tar.extractall
            monkeypatch.setattr(tar, "extractall", lambda path: extract(path, filter="data"))
        extract_archive(tar, tmp_path)
    assert (tmp_path / "backend/version.py").is_file()


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("/outside", tarfile.REGTYPE),
        (r"C:\outside", tarfile.REGTYPE),
        ("backend/../outside", tarfile.REGTYPE),
        (r"backend\..\outside", tarfile.REGTYPE),
        ("backend/link", tarfile.SYMTYPE),
        ("backend/link", tarfile.LNKTYPE),
        ("backend/device", tarfile.CHRTYPE),
        ("backend/pipe", tarfile.FIFOTYPE),
    ],
)
def test_legacy_tar_rejects_unsafe_members_before_extracting(
    extract_archive, tmp_path, name, kind
):
    unsafe = tarfile.TarInfo(name)
    unsafe.type = kind
    tar = SimpleNamespace(
        getmembers=lambda: [tarfile.TarInfo("backend/version.py"), unsafe],
        extractall=lambda path: pytest.fail("Archive must be validated before extraction"),
    )
    with pytest.raises(ValueError, match="Unsafe"):
        extract_archive(tar, tmp_path)
