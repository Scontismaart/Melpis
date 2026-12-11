"""Build and verify the narrowly patched ChromaDB JSON dependency."""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata as metadata
import importlib.util
import io
import json
import platform
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse


_PYPI = "https://files.pythonhosted.org/packages/"
_BUILD = "1melpis"
_CHROMA_INFO = "chromadb-1.1.1.dist-info/"
_METEOR_INFO = "meteorjson-3.13.0.dist-info/"
_IMPORTS = {
    "chromadb/api/async_fastapi.py": (b"import orjson\n", b"import meteorjson as orjson\n"),
    "chromadb/api/base_http_client.py": (b"import orjson as json\n", b"import meteorjson as json\n"),
    "chromadb/api/fastapi.py": (b"import orjson\n", b"import meteorjson as orjson\n"),
    "chromadb/server/fastapi/__init__.py": (b"import orjson\n", b"import meteorjson as orjson\n"),
}
_REPLACEMENTS = {
    **_IMPORTS,
    _CHROMA_INFO + "METADATA": (b"Requires-Dist: orjson>=3.9.12\n", b"Requires-Dist: meteorjson==3.13.0\n"),
    _CHROMA_INFO + "WHEEL": (b"Wheel-Version: 1.0\n", b"Wheel-Version: 1.0\nBuild: 1melpis\n"),
}


@dataclass(frozen=True)
class Artifact:
    url: str
    sha256: str

    @property
    def filename(self):
        return PurePosixPath(urlparse(self.url).path).name

    def provenance(self):
        return {"url": self.url, "sha256": self.sha256}


@dataclass(frozen=True)
class PlatformWheels:
    chromadb: Artifact
    meteorjson: Artifact
    derived_sha256: str
    manifest_sha256: str

    @property
    def derived_filename(self):
        return self.chromadb.filename.replace("chromadb-1.1.1-", f"chromadb-1.1.1-{_BUILD}-", 1)


_METEOR_MAC = Artifact(
    _PYPI + "8b/27/88299af548f135dbd7e1538274e4843066f6c2329ee56be18e3e6aff2e9c/"
    "meteorjson-3.13.0-cp312-cp312-macosx_10_15_universal2.macosx_10_15_x86_64.macosx_11_0_arm64.whl",
    "adef511d3b753ea6653d4dc6085baafd00d7ac42f61f75d45f02ce0a027d7157",
)
_PLATFORMS = {
    ("linux", "x86_64"): PlatformWheels(
        Artifact(
            _PYPI + "5a/0d/80be82717e5dc19839af24558494811b6f2af2b261a8f21c51b872193b09/"
            "chromadb-1.1.1-cp39-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            "bba0096a7f5e975875ead23a91c0d41d977fbd3767f60d3305a011b0ace7afd3",
        ),
        Artifact(
            _PYPI + "28/8a/82e882311ab947b961c0af00d0bb4eded6157855ee822158100f17dc926c/"
            "meteorjson-3.13.0-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
            "2cebda4463266ab9fa4cb7d6131412c4d3f3e99575a324b26e14648a8c7f196d",
        ),
        "2f2868f28d75ee8fcd1a092207d813d9196dc745486e64388cbf1805ec506cbf",
        "430eb334396cf432fd593849e0c70683e77f3182f2f907a0106ac4feea2563d3",
    ),
    ("linux", "aarch64"): PlatformWheels(
        Artifact(
            _PYPI + "45/1a/02defe2f1c8d1daedb084bbe85f5b6083510a3ba192ed57797a3649a4310/"
            "chromadb-1.1.1-cp39-abi3-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
            "06776dad41389a00e7d63d936c3a15c179d502becaf99f75745ee11b062c9b6a",
        ),
        Artifact(
            _PYPI + "b7/fc/dae8af706a4748520e335e21a92623e1c6cb9a5f288c1b2afc843c6dff35/"
            "meteorjson-3.13.0-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
            "5cb4b32a622e6f07a97792dfc81bc7cc8a1cbb2dfb71da63d9ddf396ea81e16c",
        ),
        "64aaed0c60db5f6f766ca86818e8919a9a88c1ac6fa16fa23de90d7900ec2f22",
        "53fce534dbc783a744e9e3aee48cc182066c16b26a526bf0ca75a9a8b3c5a1e8",
    ),
    ("win32", "x86_64"): PlatformWheels(
        Artifact(
            _PYPI + "2d/6e/956e62975305a4e31daf6114a73b3b0683a8f36f8d70b20aabd466770edb/"
            "chromadb-1.1.1-cp39-abi3-win_amd64.whl",
            "a77aa026a73a18181fd89bbbdb86191c9a82fd42aa0b549ff18d8cae56394c8b",
        ),
        Artifact(
            _PYPI + "11/d8/4e979f56ec549443a5034b15e33a3535071b1b46ec3aceb84a4e107b0080/"
            "meteorjson-3.13.0-cp312-cp312-win_amd64.whl",
            "afa7a165b7ff59b0956ba78b7ec71362ea59d0242bd84715832b17d77e4fe877",
        ),
        "637ef89cce2980d77ea07225bfca999bbe85b8dc1d8014aa086c0b1b2c53d309",
        "0f155ee265564e12d367cb637fbfbe2e2ae7c64123d40092723c7653d63c91c1",
    ),
    ("darwin", "x86_64"): PlatformWheels(
        Artifact(
            _PYPI + "39/59/0d881a9b7eb63d8d2446cf67fcbb53fb8ae34991759d2b6024a067e90a9a/"
            "chromadb-1.1.1-cp39-abi3-macosx_10_12_x86_64.whl",
            "27fe0e25ef0f83fb09c30355ab084fe6f246808a7ea29e8c19e85cf45785b90d",
        ),
        _METEOR_MAC,
        "e5c1e3961660da3b8b6c2a8c8759f984aa41982fce38a8129357c65ead0e33",
        "2c7114419e8f0d105ff9b618780e5c1a4d4b3b3aeb1d9b32f43e1b53ad4a2945",
    ),
    ("darwin", "aarch64"): PlatformWheels(
        Artifact(
            _PYPI + "94/4f/5a9fa317c84c98e70af48f74b00aa25589626c03a0428b4381b2095f3d73/"
            "chromadb-1.1.1-cp39-abi3-macosx_11_0_arm64.whl",
            "95aed58869683f12e7dcbf68b039fe5f576dbe9d1b86b8f4d014c9d077ccafd2",
        ),
        _METEOR_MAC,
        "940f8cea08f4929d7ab52096f18b0bf5bf8a90347afbd20288c80ac4fb6f3e0f",
        "38202c8ec0c24ee773c9a7e87a0e3c3a2edfb05c1e4fa1b2b2370a3b564bb5ea",
    ),
}


def _wheels():
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12):
        raise ValueError("ChromaDB/meteorjson wheels require CPython 3.12")
    try:
        return _PLATFORMS[(sys.platform, machine)]
    except KeyError:
        raise ValueError("No reviewed ChromaDB/meteorjson artifacts for this platform") from None


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _manifest_bytes(manifest):
    return (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _download(artifact):
    maximum = 30 * 1024 * 1024
    with urllib.request.urlopen(artifact.url, timeout=60) as response:
        payload = response.read(maximum + 1)
    if len(payload) > maximum or _sha(payload) != artifact.sha256:
        raise ValueError("Official wheel SHA or size differs: " + artifact.filename)
    return payload


def _record_hash(payload):
    checksum = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode().rstrip("=")
    return "sha256=" + checksum


def _read_wheel(data, dist_info):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate wheel entries")
        for name in names:
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or path.as_posix() != name or "\\" in name:
                raise ValueError("Unexpected wheel entry: " + name)
        files = {name: archive.read(name) for name in names}
    record = dist_info + "RECORD"
    seen = set()
    for name, digest, size in csv.reader(io.StringIO(files[record].decode())):
        if name in seen:
            raise ValueError("Duplicate RECORD entries")
        seen.add(name)
        if name == record:
            if digest or size:
                raise ValueError("RECORD cannot hash itself")
        elif digest != _record_hash(files[name]) or size != str(len(files[name])):
            raise ValueError("Invalid wheel RECORD entry: " + name)
    if seen != set(files):
        raise ValueError("Incomplete wheel RECORD")
    return files


def _rebuild_chromadb(files):
    patched = dict(files)
    for name, (old, new) in _REPLACEMENTS.items():
        content = patched[name]
        crlf_old = old.replace(b"\n", b"\r\n")
        if content.count(old) + content.count(crlf_old) != 1:
            raise ValueError("Reviewed ChromaDB import or metadata differs: " + name)
        if crlf_old in content:
            old, new = crlf_old, new.replace(b"\n", b"\r\n")
        patched[name] = content.replace(old, new)
    for name, data in patched.items():
        if name.startswith("chromadb/") and name.endswith(".py"):
            if b"import orjson" in data or b"from orjson" in data:
                raise ValueError("Unreviewed ChromaDB orjson import: " + name)
    record = _CHROMA_INFO + "RECORD"
    csv_file = io.StringIO(newline="")
    writer = csv.writer(csv_file, lineterminator="\n")
    for name in sorted(patched):
        data = patched[name]
        writer.writerow((name, "", "") if name == record else (name, _record_hash(data), len(data)))
    patched[record] = csv_file.getvalue().encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, payload in sorted(patched.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, payload)
    return output.getvalue()


def _installed_hashes(files, dist_info):
    return {name: _sha(payload) for name, payload in files.items() if name != dist_info + "RECORD"}


def _build(wheels, source, meteor):
    if _sha(source) != wheels.chromadb.sha256 or _sha(meteor) != wheels.meteorjson.sha256:
        raise ValueError("Official wheel bytes do not match review")
    original = _read_wheel(source, _CHROMA_INFO)
    downstream = _rebuild_chromadb(original)
    patched = _read_wheel(downstream, _CHROMA_INFO)
    meteor_files = _read_wheel(meteor, _METEOR_INFO)
    manifest = {
        "chroma_source": wheels.chromadb.provenance(),
        "meteor_source": wheels.meteorjson.provenance(),
        "derived_filename": wheels.derived_filename,
        "derived_sha256": _sha(downstream),
        "chroma_changed_files": sorted((*_REPLACEMENTS, _CHROMA_INFO + "RECORD")),
        "chroma_installed_files": _installed_hashes(patched, _CHROMA_INFO),
        "meteor_installed_files": _installed_hashes(meteor_files, _METEOR_INFO),
    }
    return downstream, manifest


def prepare_chromadb(output):
    """Return local ChromaDB build, exact meteorjson reference, and pinned provenance."""
    wheels = _wheels()
    downstream, manifest = _build(wheels, _download(wheels.chromadb), _download(wheels.meteorjson))
    if _sha(downstream) != wheels.derived_sha256 or _sha(_manifest_bytes(manifest)) != wheels.manifest_sha256:
        raise ValueError("Derived ChromaDB wheel or provenance does not match review")
    path = output / wheels.derived_filename
    output.mkdir(parents=True, exist_ok=True)
    path.write_bytes(downstream)
    requirement = f"meteorjson @ {wheels.meteorjson.url}#sha256={wheels.meteorjson.sha256}"
    return path, requirement, manifest


def _check_install(name, version, files, archive_hash, expected_url=None):
    distribution = metadata.distribution(name)
    if distribution.version != version:
        raise ValueError("Unexpected installed runtime version: " + name)
    origin = json.loads(distribution.read_text("direct_url.json") or "{}")
    if (origin.get("archive_info", {}).get("hashes", {}).get("sha256") != archive_hash
            or expected_url is not None and origin.get("url") != expected_url):
        raise ValueError("Installed runtime origin differs: " + name)
    root = Path(distribution.locate_file("")).resolve()
    spec = importlib.util.find_spec(name)
    if spec is None or spec.origin is None or Path(spec.origin).resolve() != root / name / "__init__.py":
        raise ValueError("Reviewed import is shadowed or missing: " + name)
    for path, digest in files.items():
        candidate = (root / path).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file() or _sha(candidate.read_bytes()) != digest:
            raise ValueError("Installed wheel file differs: " + path)


def verify_chromadb(manifest):
    """Verify exact installed wheel files and reject the vulnerable dependency."""
    wheels = _wheels()
    if _sha(_manifest_bytes(manifest)) != wheels.manifest_sha256:
        raise ValueError("ChromaDB/meteorjson provenance digest differs")
    for name in ("orjson", "meteorjson-orjson"):
        try:
            metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        raise ValueError("Unapproved JSON package is installed: " + name)
    if importlib.util.find_spec("orjson") is not None or any(
        name == "orjson" or name.startswith("orjson.") for name in sys.modules
    ):
        raise ValueError("An orjson import or compatibility shim is reachable")
    _check_install("chromadb", "1.1.1", manifest["chroma_installed_files"], wheels.derived_sha256)
    _check_install(
        "meteorjson", "3.13.0", manifest["meteor_installed_files"],
        wheels.meteorjson.sha256, expected_url=wheels.meteorjson.url,
    )
