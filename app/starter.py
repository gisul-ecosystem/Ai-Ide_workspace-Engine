"""Builds the files a workspace starts with: the task's starter zip plus TASK.md with the brief."""
import io
import tarfile
import time
import zipfile
from pathlib import PurePosixPath
from typing import List, Optional

MAX_STARTER_BYTES = 50 * 1024 * 1024
MAX_STARTER_FILES = 5000
PROJECT_DIR = "project"


def _entries(data: bytes, strip_top: bool = True) -> List[tuple]:
    """(relative path, bytes, mode) for each file in a zip, without a single shared top folder unless
    strip_top is False."""
    if len(data) > MAX_STARTER_BYTES:
        raise ValueError("Starter zip is over 50 MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ValueError("Starter must be a .zip file") from e
    infos = [i for i in z.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
    if not infos:
        raise ValueError("Starter zip has no files")
    if len(infos) > MAX_STARTER_FILES:
        raise ValueError(f"Starter zip has more than {MAX_STARTER_FILES} files")
    if sum(i.file_size for i in infos) > 4 * MAX_STARTER_BYTES:
        raise ValueError("Starter zip unpacks to more than 200 MB")
    paths = []
    for i in infos:
        p = PurePosixPath(i.filename.replace("\\", "/"))
        if p.is_absolute() or ".." in p.parts or (p.parts and p.parts[0].endswith(":")):
            raise ValueError(f"Unsafe path in zip: {i.filename}")
        paths.append(p)
    tops = {p.parts[0] for p in paths}
    strip = strip_top and len(tops) == 1 and all(len(p.parts) > 1 for p in paths)
    out = []
    for i, p in zip(infos, paths):
        rel = PurePosixPath(*p.parts[1:]) if strip else p
        if ".git" in rel.parts:
            continue
        mode = (i.external_attr >> 16) & 0o777 or 0o644
        out.append((str(rel), z.read(i), mode | 0o600))
    return out


def check_zip(data: bytes) -> int:
    """Raises ValueError for a zip the engine won't use. Returns the number of files."""
    return len(_entries(data))


def build_tar(title: str, brief: str, starter_zip: Optional[bytes]) -> Optional[bytes]:
    """Tar of project/ (starter files plus TASK.md) owned by the workspace user, or None for the
    image's default starter."""
    files: List[tuple] = _entries(starter_zip) if starter_zip else []
    if brief.strip():
        files = [f for f in files if f[0] != "TASK.md"]
        heading = f"# {title}\n\n" if title else ""
        files.append(("TASK.md", f"{heading}{brief.strip()}\n".encode(), 0o644))
    if not files:
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        dirs = set()
        for rel, _, _ in files:
            parts = PurePosixPath(rel).parts[:-1]
            for n in range(len(parts) + 1):
                dirs.add(PurePosixPath(PROJECT_DIR, *parts[:n]))
        for d in sorted(dirs, key=lambda x: len(x.parts)):
            ti = tarfile.TarInfo(str(d))
            ti.type, ti.mode, ti.uid, ti.gid = tarfile.DIRTYPE, 0o755, 1000, 1000
            tar.addfile(ti)
        for rel, data, mode in files:
            ti = tarfile.TarInfo(f"{PROJECT_DIR}/{rel}")
            ti.size, ti.mode, ti.uid, ti.gid, ti.mtime = len(data), mode, 1000, 1000, int(time.time())
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def files_tar(zip_bytes: bytes) -> bytes:
    """Tar of a zip's files at their own relative paths, owned by the workspace user. Used to drop
    hidden tests into a project at evaluation time. Paths are kept exactly as in the zip."""
    files = _entries(zip_bytes, strip_top=False)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        dirs = set()
        for rel, _, _ in files:
            parts = PurePosixPath(rel).parts[:-1]
            for n in range(1, len(parts) + 1):
                dirs.add(PurePosixPath(*parts[:n]))
        for d in sorted(dirs, key=lambda x: len(x.parts)):
            ti = tarfile.TarInfo(str(d))
            ti.type, ti.mode, ti.uid, ti.gid = tarfile.DIRTYPE, 0o755, 1000, 1000
            tar.addfile(ti)
        for rel, data, mode in files:
            ti = tarfile.TarInfo(rel)
            ti.size, ti.mode, ti.uid, ti.gid, ti.mtime = len(data), mode, 1000, 1000, int(time.time())
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()
