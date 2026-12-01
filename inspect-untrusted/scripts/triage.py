#!/usr/bin/env python3
"""Static triage of untrusted code without unpacking or running it.

The target can be an archive, a directory, or a single file. The standard
library reads tar (plain, gz, bz2, xz), zip and zip-based formats (whl, jar,
apk, docx, ...). zstd uses Python 3.14, the `zstandard` module, or the `zstd`
CLI. ar (.deb) is parsed directly. 7z, rar, cab, rpm, xar/pkg, cpio and iso use,
in order, bsdtar (libarchive, converts to a tar stream on a pipe), unrar (`p`,
RAR only) or 7-Zip (7zz/7z/7za, streams each member with `x -so`). Archives are read in memory; nested
archives are opened in memory too (a nested archive that needs an external tool
is copied, still packed, to a private temp file). Nothing from the target is
ever executed, imported, or written to disk (except by `extract`, which writes
a defanged copy).

Every byte of the target that this script prints is escaped: control
characters, ANSI escapes and invisible / bidi Unicode are shown as \\xNN or
\\u{XXXX}, so the output cannot drive a terminal or hide text.

Commands:
    scan    TARGET [--json] [--full] [--max-bytes N]
            Inventory, archive-structure problems, files that tools load or run
            automatically, binaries, suspicious content (prompt injection,
            hidden text, download-and-run, obfuscation, credential access,
            persistence, exfiltration endpoints) and IOCs.
    list    TARGET [--nested]
            One line per entry, like `tar -tv`, with escaped names.
    show    TARGET MEMBER [MEMBER ...] [--lines A:B] [--hex] [--max-bytes N]
            Print one member with line numbers between BEGIN/END markers. Give
            more MEMBER arguments to descend into nested archives.
    grep    TARGET REGEX [-i] [-C N] [--path REGEX] [--max N]
            Search text members (nested archives included).
    extract TARGET DEST [--include REGEX] [--no-defang] [--max-total BYTES]
            Write regular files and directories only, into a new empty DEST.
            No links, devices, absolute or `..` paths, exec bits, or nested
            unpacking. Names that tools auto-load (CLAUDE.md, .claude/,
            .vscode/, .git/, .envrc, ...) get a `.defanged` suffix.

Run with `python3 -I` from a directory outside the target. Standard library
only; the external tools above are optional. `--password` (any command) opens
encrypted zip/7z/rar members.
"""

from __future__ import annotations

import argparse
import atexit
import bisect
import bz2
import fnmatch
import gzip
import hashlib
import io
import json
import lzma
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import zipfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterator

PASSWORD: str | None = None  # --password, for encrypted samples ("infected")
CONVERT_MAX_BYTES = 8 * 1024 ** 3  # largest stream converted by an external tool
DEFAULT_MAX_BYTES = 4 * 1024 * 1024  # bytes of each member read for content rules
NESTED_MAX_BYTES = 256 * 1024 * 1024  # largest nested archive opened in memory
NESTED_MAX_DEPTH = 3
BOMB_RATIO = 100
HUGE_MEMBER = 1024 * 1024 * 1024
LONG_LINE = 2000
SHOW_PER_RULE = 10
MAX_HITS_PER_RULE_PER_FILE = 20

SEVERITIES = ("high", "medium", "low", "info")

# ---------------------------------------------------------------------------
# Escaping


_INVISIBLE = re.compile(
    "[­͏؜ᅟᅠ឴឵᠎​-‏‪-‮"
    "⁠-⁤⁦-⁯ㅤ︀-️﻿ﾠ￹-￻"
    "\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)


def esc(text: str, limit: int | None = None) -> str:
    """Make untrusted text safe to print and visible to a reader."""
    out = []
    for ch in text:
        o = ord(ch)
        if ch == "\t":
            out.append("\\t")
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\x{o:02x}")
        elif o < 0x80:
            out.append(ch)
        else:
            cat = unicodedata.category(ch)
            if cat in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp") or _INVISIBLE.match(ch):
                out.append(f"\\u{{{o:04x}}}")
            else:
                out.append(ch)
        if limit is not None and len(out) >= limit:
            out.append("…")
            break
    return "".join(out)


def defang_ioc(s: str) -> str:
    s = re.sub(r"(?i)^http", "hxxp", s)
    s = re.sub(r"(?i)^ftp", "fxp", s)
    return s.replace(".", "[.]")


# ---------------------------------------------------------------------------
# Entries and sources


@dataclass
class Entry:
    path: str  # display path; nested archives are joined with "!"
    name: str  # raw name inside its own container
    kind: str  # file, dir, symlink, hardlink, device, fifo, other
    size: int = 0
    csize: int | None = None  # compressed size (zip)
    mode: int | None = None
    link: str | None = None
    owner: str | None = None
    mtime: float | None = None
    encrypted: bool = False
    _reader: Callable[[int], bytes] | None = field(default=None, repr=False)

    def read(self, limit: int) -> bytes:
        if self._reader is None or self.kind != "file":
            return b""
        try:
            return self._reader(limit)
        except Exception as e:  # corrupt member, bad password, truncated stream
            raise ReadFailed(str(e)) from e


class ReadFailed(Exception):
    pass


def _magic(head: bytes) -> str | None:
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if head[:3] == b"BZh":
        return "bzip2"
    if head[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if head[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if head[:4] == b"Rar!":
        return "rar"
    if head[:4] == b"MSCF":
        return "cab"
    if head[:8] == b"!<arch>\n":
        return "ar"  # .deb, static libraries
    if head[:4] == b"\xed\xab\xee\xdb":
        return "rpm"
    if head[:4] == b"xar!":
        return "xar"  # macOS .pkg
    if head[:6] in (b"070701", b"070702", b"070707") or head[:2] in (b"\xc7\x71", b"\x71\xc7"):
        return "cpio"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    return None


class Source:
    """A container whose entries can be iterated once per call to entries()."""

    format = "?"
    warning: str | None = None

    def entries(self) -> Iterator[Entry]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class TarSource(Source):
    def __init__(self, fileobj, prefix: str, fmt: str):
        self.fileobj = fileobj
        self.prefix = prefix
        self.format = fmt

    def entries(self) -> Iterator[Entry]:
        self.fileobj.seek(0)
        tf = tarfile.open(fileobj=self.fileobj, mode="r:*")
        try:
            for m in tf:
                if m.isreg():
                    kind = "file"
                elif m.isdir():
                    kind = "dir"
                elif m.issym():
                    kind = "symlink"
                elif m.islnk():
                    kind = "hardlink"
                elif m.ischr() or m.isblk():
                    kind = "device"
                elif m.isfifo():
                    kind = "fifo"
                else:
                    kind = "other"

                def reader(limit: int, m=m) -> bytes:
                    f = tf.extractfile(m)
                    return f.read(limit) if f else b""

                yield Entry(
                    path=self.prefix + m.name,
                    name=m.name,
                    kind=kind,
                    size=m.size,
                    mode=m.mode,
                    link=m.linkname or None,
                    owner=f"{m.uname or m.uid}:{m.gname or m.gid}",
                    mtime=m.mtime,
                    _reader=reader,
                )
        finally:
            tf.close()


class ZipSource(Source):
    format = "zip"

    def __init__(self, fileobj, prefix: str):
        self.zf = zipfile.ZipFile(fileobj)
        self.prefix = prefix

    def entries(self) -> Iterator[Entry]:
        for zi in self.zf.infolist():
            unix_mode = (zi.external_attr >> 16) & 0xFFFF
            if zi.is_dir():
                kind = "dir"
            elif unix_mode and stat.S_ISLNK(unix_mode):
                kind = "symlink"
            else:
                kind = "file"
            link = None
            if kind == "symlink":
                try:
                    link = self.zf.read(zi)[:4096].decode("utf-8", "replace")
                except Exception:
                    link = "?"

            def reader(limit: int, zi=zi) -> bytes:
                with self.zf.open(zi) as f:
                    return f.read(limit)

            yield Entry(
                path=self.prefix + zi.filename,
                name=zi.filename,
                kind=kind,
                size=zi.file_size,
                csize=zi.compress_size,
                mode=unix_mode or None,
                link=link,
                mtime=None,
                encrypted=bool(zi.flag_bits & 0x1),
                _reader=reader,
            )

    def close(self) -> None:
        self.zf.close()


class ArSource(Source):
    """Unix ar archives (.deb packages, static libraries), parsed directly."""

    format = "ar"

    def __init__(self, fileobj, prefix: str):
        self.f = fileobj
        self.prefix = prefix

    def entries(self) -> Iterator[Entry]:
        f = self.f
        f.seek(8)
        longnames = b""
        while True:
            hdr = f.read(60)
            if len(hdr) < 60 or hdr[58:60] != b"`\n":
                return
            raw = hdr[:16].rstrip(b" ")
            try:
                size = int(hdr[48:58].strip() or 0)
                mode = int(hdr[40:48].strip() or b"0", 8)
                mtime = int(hdr[16:28].strip() or 0)
            except ValueError:
                return
            start = f.tell()
            skip = 0
            if raw == b"//":  # GNU long-name table
                longnames = f.read(size)
                f.seek(start + size + (size & 1))
                continue
            if raw.startswith(b"#1/"):  # BSD: name stored before the data
                n = int(raw[3:] or 0)
                raw = f.read(n).rstrip(b"\0")
                skip = n
            elif raw.startswith(b"/") and raw[1:].isdigit() and longnames:
                off = int(raw[1:])
                raw = longnames[off:longnames.find(b"/\n", off)]
            elif raw.endswith(b"/") and raw not in (b"/", b"//"):
                raw = raw[:-1]
            name = raw.decode("utf-8", "replace")
            dsize = size - skip
            dstart = start + skip

            def reader(limit: int, dstart=dstart, dsize=dsize) -> bytes:
                f.seek(dstart)
                return f.read(min(limit, dsize))

            if raw not in (b"/", b"/SYM64/", b"__.SYMDEF", b"__.SYMDEF SORTED"):
                yield Entry(path=self.prefix + name, name=name, kind="file", size=dsize,
                            mode=stat.S_IMODE(mode), mtime=mtime, _reader=reader)
            f.seek(start + size + (size & 1))


class DirSource(Source):
    format = "directory"

    def __init__(self, root: str):
        self.root = root

    def entries(self) -> Iterator[Entry]:
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames.sort()
            rel_dir = os.path.relpath(dirpath, self.root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/") + "/"
            # Skip the bulk of git's object store but keep config and hooks.
            if rel_dir.endswith(".git/"):
                dirnames[:] = [d for d in dirnames if d not in ("objects", "lfs")]
            for name in dirnames + sorted(filenames):
                full = os.path.join(dirpath, name)
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                m = st.st_mode
                if stat.S_ISLNK(m):
                    kind = "symlink"
                elif stat.S_ISDIR(m):
                    kind = "dir"
                elif stat.S_ISREG(m):
                    kind = "file"
                elif stat.S_ISCHR(m) or stat.S_ISBLK(m):
                    kind = "device"
                elif stat.S_ISFIFO(m):
                    kind = "fifo"
                else:
                    kind = "other"
                link = None
                if kind == "symlink":
                    try:
                        link = os.readlink(full)
                    except OSError:
                        link = "?"

                def reader(limit: int, full=full) -> bytes:
                    fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0))
                    with os.fdopen(fd, "rb") as f:
                        return f.read(limit)

                rel = rel_dir + name + ("/" if kind == "dir" else "")
                yield Entry(
                    path=rel, name=rel, kind=kind,
                    size=st.st_size if kind == "file" else 0,
                    mode=stat.S_IMODE(m), link=link,
                    owner=f"{st.st_uid}:{st.st_gid}", mtime=st.st_mtime,
                    _reader=reader,
                )


class BlobSource(Source):
    """A single file, possibly a compressed stream that is not a tar."""

    def __init__(self, name: str, data_reader: Callable[[int], bytes], size: int,
                 prefix: str, fmt: str):
        self.name = name
        self.data_reader = data_reader
        self.size = size
        self.prefix = prefix
        self.format = fmt

    def entries(self) -> Iterator[Entry]:
        yield Entry(path=self.prefix + self.name, name=self.name, kind="file",
                    size=self.size, _reader=self.data_reader)



# ---------------------------------------------------------------------------
# External tools for formats the standard library cannot read (7z, rar, zstd,
# cab, deb/ar, rpm, xar, cpio, iso). They only list or stream archive contents
# to a pipe; nothing is unpacked to disk. Each runs without a shell, with stdin
# closed and an empty temp dir as its working directory.


def _tool(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


_TMP: str | None = None


def _tmpdir() -> str:
    global _TMP
    if _TMP is None:
        _TMP = tempfile.mkdtemp(prefix="triage-")
        atexit.register(shutil.rmtree, _TMP, True)
    return _TMP


def _as_path(fileobj) -> str:
    """A path for an external tool: the file itself, or a 0600 temp copy of an
    in-memory (nested) archive. The copy is the packed archive, not its contents."""
    name = getattr(fileobj, "name", None)
    if isinstance(name, str) and os.path.isfile(name):
        return os.path.abspath(name)  # tools run with a temp dir as cwd
    fd, path = tempfile.mkstemp(dir=_tmpdir(), suffix=".bin")
    fileobj.seek(0)
    with os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(fileobj, out)
    return path


def _run_capture(cmd: list[str], limit: int, stdin=None) -> tuple[bytes | None, int, str]:
    """Run cmd and return (stdout up to limit, returncode, stderr). stdout is
    None when it went to a spool file (see _run_spool)."""
    with tempfile.TemporaryFile(dir=_tmpdir()) as err:
        proc = subprocess.Popen(cmd, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err, cwd=_tmpdir())
        chunks, n = [], 0
        while n < limit:
            c = proc.stdout.read(min(1 << 20, limit - n))
            if not c:
                break
            chunks.append(c)
            n += len(c)
        if n >= limit:
            proc.kill()
        proc.stdout.close()
        rc = proc.wait()
        err.seek(0)
        return b"".join(chunks), rc, err.read(4000).decode("utf-8", "replace")


def _run_spool(cmd: list[str], stdin=None):
    """Run cmd and collect stdout in a spooled temp file (memory up to 256 MiB)."""
    spool = tempfile.SpooledTemporaryFile(max_size=NESTED_MAX_BYTES, dir=_tmpdir())
    with tempfile.TemporaryFile(dir=_tmpdir()) as err:
        proc = subprocess.Popen(cmd, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err, cwd=_tmpdir())
        n = 0
        for c in iter(lambda: proc.stdout.read(1 << 20), b""):
            n += len(c)
            if n > CONVERT_MAX_BYTES:
                proc.kill()
                break
            spool.write(c)
        proc.stdout.close()
        rc = proc.wait()
        err.seek(0)
        msg = err.read(4000).decode("utf-8", "replace")
    if n > CONVERT_MAX_BYTES:
        rc, msg = rc or 1, f"output over {CONVERT_MAX_BYTES} bytes; stopped"
    spool.seek(0)
    return spool, rc, msg


def _zstd_decompress(fileobj):
    """Decompress a zstd stream into a spooled file: stdlib (3.14+), the
    zstandard module, or the zstd CLI, whichever exists."""
    fileobj.seek(0)
    try:
        from compression import zstd as _z  # Python 3.14+
        spool = tempfile.SpooledTemporaryFile(max_size=NESTED_MAX_BYTES, dir=_tmpdir())
        with _z.ZstdFile(fileobj) as f:
            _copy_capped(f, spool)
        return spool, "stdlib"
    except ImportError:
        pass
    try:
        import zstandard as _zs  # type: ignore
        spool = tempfile.SpooledTemporaryFile(max_size=NESTED_MAX_BYTES, dir=_tmpdir())
        with _zs.ZstdDecompressor().stream_reader(fileobj) as f:
            _copy_capped(f, spool)
        return spool, "zstandard"
    except ImportError:
        pass
    zstd = _tool("zstd", "unzstd")
    if zstd:
        spool, rc, msg = _run_spool([zstd, "-dcq", "--", _as_path(fileobj)])
        if rc == 0:
            return spool, "zstd CLI"
        raise ReadFailed(f"zstd: {msg.strip()}")
    bsdtar = _tool("bsdtar")
    if bsdtar:  # libarchive's "raw" format decompresses a single stream
        spool, rc, msg = _run_spool([bsdtar, "-xOf", _as_path(fileobj)])
        if rc == 0:
            return spool, "bsdtar"
    raise ReadFailed("zstd: need Python 3.14, the zstandard module, the zstd CLI or bsdtar")


def _copy_capped(src, dst) -> None:
    n = 0
    for c in iter(lambda: src.read(1 << 20), b""):
        n += len(c)
        if n > CONVERT_MAX_BYTES:
            raise ReadFailed(f"decompressed size over {CONVERT_MAX_BYTES} bytes")
        dst.write(c)
    dst.seek(0)


_MODE_RE = re.compile(r"(?<![\w-])([-dlcbps])([r-][w-][xsS-][r-][w-][xsS-][r-][w-][xtT-])(?![\w-])")


def _parse_mode(text: str) -> tuple[str | None, int | None]:
    """Kind and mode from an `ls -l` style string such as `-rwsr-xr-x`."""
    m = _MODE_RE.search(text or "")
    if not m:
        return None, None
    t, perms = m.group(1), m.group(2)
    kind = {"-": "file", "d": "dir", "l": "symlink", "c": "device", "b": "device",
            "p": "fifo", "s": "other"}[t]
    mode = 0
    bits = [stat.S_IRUSR, stat.S_IWUSR, stat.S_IXUSR, stat.S_IRGRP, stat.S_IWGRP,
            stat.S_IXGRP, stat.S_IROTH, stat.S_IWOTH, stat.S_IXOTH]
    for i, ch in enumerate(perms):
        if ch not in "-ST":
            mode |= bits[i]
    if perms[2] in "sS":
        mode |= stat.S_ISUID
    if perms[5] in "sS":
        mode |= stat.S_ISGID
    if perms[8] in "tT":
        mode |= stat.S_ISVTX
    return kind, mode


class SevenZipSource(Source):
    """7z, rar, cab, iso, ... through the 7-Zip CLI (7zz / 7z / 7za)."""

    def __init__(self, tool: str, path: str, prefix: str, fmt: str):
        self.tool, self.path, self.prefix = tool, path, prefix
        self.format = f"{fmt} via 7-Zip"

    def _pw(self) -> list[str]:
        return [f"-p{PASSWORD}"] if PASSWORD is not None else []

    def entries(self) -> Iterator[Entry]:
        out, rc, msg = _run_capture(
            [self.tool, "l", "-slt", "-ba", "-sccUTF-8", *self._pw(), "--", self.path],
            64 * 1024 ** 2)
        if rc != 0:
            raise ReadFailed(f"7-Zip list failed (encrypted? use --password): {msg.strip()}")
        recs, cur = [], None
        for line in out.decode("utf-8", "replace").splitlines():
            if line.startswith("Path = "):
                cur = {"Path": line[7:]}
                recs.append(cur)
            elif cur is not None and " = " in line:
                k, _, v = line.partition(" = ")
                cur[k.strip()] = v
        for r in recs:
            name = r["Path"]
            attrs = r.get("Attributes", "") + " " + re.sub(r"^0(?=[r-])", "-", r.get("Mode", ""))
            kind, mode = _parse_mode(attrs)
            if kind is None:
                kind = "dir" if r.get("Folder") == "+" or attrs.startswith("D") else "file"
            size = int(r["Size"]) if r.get("Size", "").isdigit() else 0
            csize = int(r["Packed Size"]) if r.get("Packed Size", "").isdigit() else None

            def reader(limit: int, name=name) -> bytes:
                data, rc, msg = _run_capture(
                    [self.tool, "x", "-so", "-spd", "-bd", "-y", *self._pw(), "--",
                     self.path, name], limit)
                if rc != 0 and len(data) < limit:
                    raise ReadFailed(f"7-Zip: {msg.strip()[:300]}")
                return data

            link = r.get("Symbolic Link") or None
            if r.get("Hard Link"):
                kind, link = "hardlink", r["Hard Link"]
            elif link:
                kind = "symlink"
            elif kind == "symlink":  # some formats store the target as the data
                try:
                    link = reader(4096).decode("utf-8", "replace")
                except ReadFailed:
                    link = "?"
            yield Entry(path=self.prefix + name + ("/" if kind == "dir" else ""), name=name,
                        kind=kind, size=size, csize=csize, mode=mode, link=link,
                        encrypted=r.get("Encrypted") == "+",
                        _reader=reader if kind == "file" else None)


class UnrarSource(Source):
    """RAR through unrar, when neither bsdtar nor 7-Zip can read it."""

    def __init__(self, tool: str, path: str, prefix: str):
        self.tool, self.path, self.prefix = tool, path, prefix
        self.format = "rar via unrar"

    def _pw(self) -> list[str]:
        return [f"-p{PASSWORD}"] if PASSWORD is not None else ["-p-"]

    def entries(self) -> Iterator[Entry]:
        out, rc, msg = _run_capture([self.tool, "lt", "-scf", *self._pw(), "--", self.path],
                                    64 * 1024 ** 2)
        if rc != 0:
            raise ReadFailed(f"unrar list failed (encrypted? use --password): {msg.strip()}")
        recs, cur = [], None
        for line in out.decode("utf-8", "replace").splitlines():
            k, sep, v = line.strip().partition(": ")
            if not sep:
                continue
            if k == "Name":
                cur = {"Name": v}
                recs.append(cur)
            elif cur is not None:
                cur[k] = v
        for r in recs:
            name = r["Name"]
            typ = r.get("Type", "File").lower()
            kind = ("dir" if "directory" in typ else "symlink" if "link" in typ
                    else "file")
            _, mode = _parse_mode(r.get("Attributes", ""))
            size = int(r["Size"]) if r.get("Size", "").isdigit() else 0

            def reader(limit: int, name=name) -> bytes:
                data, rc, msg = _run_capture(
                    [self.tool, "p", "-inul", "-idq", *self._pw(), "--", self.path, name], limit)
                if rc != 0 and len(data) < limit:
                    raise ReadFailed(f"unrar: exit {rc} {msg.strip()[:300]}")
                return data

            yield Entry(path=self.prefix + name + ("/" if kind == "dir" else ""), name=name,
                        kind=kind, size=size, mode=mode, link=r.get("Target"),
                        encrypted="encrypted" in r.get("Flags", "").lower(),
                        _reader=reader if kind == "file" else None)


def _probe(src: Source) -> None:
    """List the archive and read the first non-empty file, so that a tool that
    can list but not decode (missing codec, wrong password) is skipped."""
    for e in src.entries():
        if e.kind == "file" and e.size:
            if not e.read(64):
                raise ReadFailed(f"{src.format}: read returned nothing for {e.name}")
            return


EXTERNAL_FORMATS = ("7z", "rar", "cab", "rpm", "xar", "cpio", "iso")


def _open_external(fileobj, label: str, prefix: str, fmt: str) -> Source:
    """Try bsdtar (converts the archive to a tar stream on a pipe, so names,
    links and modes are kept exactly), then unrar (RAR only), then 7-Zip. A tool
    is used only if it can both list and read (see _probe)."""
    path = _as_path(fileobj)
    errors = []
    bsdtar = _tool("bsdtar")
    if bsdtar and PASSWORD is None:
        spool, rc, msg = _run_spool([bsdtar, "-cf", "-", "--format", "pax", "-P", "@" + path])
        if rc == 0 and not msg.strip():
            return TarSource(spool, prefix, f"{fmt} via bsdtar")
        errors.append(f"bsdtar: {msg.strip()[:300]}")
        if rc == 0:  # converted with warnings: entries may be missing
            partial = TarSource(spool, prefix, f"{fmt} via bsdtar")
            partial.warning = f"bsdtar warned, entries may be missing: {msg.strip()[:300]}"
    candidates = []
    sevenzip = _tool("7zz", "7z", "7za")
    unrar = _tool("unrar") if fmt == "rar" else None
    if unrar:  # the reference implementation goes first for RAR
        candidates.append(UnrarSource(unrar, path, prefix))
    if sevenzip:
        candidates.append(SevenZipSource(sevenzip, path, prefix, fmt))
    for src in candidates:
        try:
            _probe(src)
            return src
        except ReadFailed as e:
            errors.append(str(e))
    if bsdtar and PASSWORD is None and "partial" in locals():
        return partial
    if not errors:
        errors.append("no tool found: install bsdtar (libarchive), 7-Zip (7zz/7z) "
                      "or unrar")
    raise ReadFailed(f"cannot read {fmt} archive {label}: " + "; ".join(errors))

_DECOMP = {
    "gzip": lambda f: gzip.GzipFile(fileobj=f, mode="rb"),
    "bzip2": lambda f: bz2.BZ2File(f, mode="rb"),
    "xz": lambda f: lzma.LZMAFile(f, mode="rb"),
}


def open_source(fileobj, label: str, prefix: str = "") -> Source:
    """Open a seekable file object as the right Source. Never extracts."""
    fileobj.seek(0)
    head = fileobj.read(512)
    fileobj.seek(0)
    magic = _magic(head)
    if magic == "zstd":
        spool, how = _zstd_decompress(fileobj)
        inner_label = re.sub(r"\.(zst|zstd)$", "", label, flags=re.I)
        inner_label = re.sub(r"\.tzst$", ".tar", inner_label, flags=re.I)
        src = open_source(spool, inner_label, prefix)
        src.format = f"zstd+{src.format}" if not isinstance(src, BlobSource) else "zstd"
        return src
    if magic == "ar":
        return ArSource(fileobj, prefix)
    if magic in EXTERNAL_FORMATS:
        return _open_external(fileobj, label, prefix, magic)
    if magic is None and re.search(r"\.iso$", label, re.I):
        return _open_external(fileobj, label, prefix, "iso")
    if magic == "zip" or (magic is None and zipfile.is_zipfile(fileobj)):
        fileobj.seek(0)
        zs = ZipSource(fileobj, prefix)
        if PASSWORD is not None:
            zs.zf.setpassword(PASSWORD.encode())
        return zs
    fileobj.seek(0)
    if magic in ("tar", "gzip", "bzip2", "xz") or magic is None:
        try:
            tf = tarfile.open(fileobj=fileobj, mode="r:*")
            first = tf.next()
            tf.close()
            if first is not None or magic == "tar":
                fmt = "tar" if magic in (None, "tar") else f"tar+{magic}"
                return TarSource(fileobj, prefix, fmt)
        except (tarfile.TarError, EOFError, OSError, lzma.LZMAError, zipfile.BadZipFile):
            pass
    fileobj.seek(0)
    base = posixpath.basename(label) or "blob"
    if magic in _DECOMP:
        inner = re.sub(r"\.(gz|tgz|bz2|xz|z)$", "", base, flags=re.I) or base

        def reader(limit: int) -> bytes:
            fileobj.seek(0)
            with _DECOMP[magic](fileobj) as f:
                return f.read(limit)

        return BlobSource(inner, reader, -1, prefix, magic)

    def reader(limit: int) -> bytes:
        fileobj.seek(0)
        return fileobj.read(limit)

    fileobj.seek(0, 2)
    size = fileobj.tell()
    fileobj.seek(0)
    return BlobSource(base, reader, size, prefix, magic or "file")


def open_target(path: str) -> tuple[Source, str | None]:
    """Return the source for a path given on the command line and its sha256."""
    if os.path.isdir(path):
        return DirSource(path), None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    f = open(path, "rb")
    return open_source(f, path), h.hexdigest()


ARCHIVE_EXT = re.compile(
    r"\.(tar|tgz|tbz2?|txz|tar\.(gz|bz2|xz)|zip|whl|egg|jar|war|ear|apk|aar|xpi|crx|"
    r"nupkg|vsix|docx|docm|xlsx|xlsm|pptx|pptm|odt|ods|epub|ipa|gem|7z|rar|zst|tzst|"
    r"tar\.zst|cab|deb|rpm|xar|pkg|cpio|iso)$",
    re.I,
)


def looks_archive(name: str, head: bytes) -> bool:
    if ARCHIVE_EXT.search(name):
        return True
    return _magic(head) in ("zip", "tar", "gzip", "bzip2", "xz", "zstd", "ar") + EXTERNAL_FORMATS


def walk(source: Source, depth: int = 0, nested: bool = True,
         nested_log: list | None = None, read_limit: int = DEFAULT_MAX_BYTES
         ) -> Iterator[tuple[Entry, bytes | None, str | None]]:
    """Yield (entry, data, read_error) for every entry, descending into nested
    archives held in memory. data is None for non-files."""
    for e in source.entries():
        if e.kind != "file":
            yield e, None, None
            continue
        want = read_limit
        if nested and depth < NESTED_MAX_DEPTH and ARCHIVE_EXT.search(e.name):
            want = max(want, NESTED_MAX_BYTES)
        try:
            data = e.read(want)
        except ReadFailed as err:
            yield e, None, str(err)
            continue
        if (nested and depth < NESTED_MAX_DEPTH and len(data) < NESTED_MAX_BYTES
                and looks_archive(e.name, data[:512])):
            if len(data) < e.size and e.size > 0 and len(data) >= read_limit:
                data = data  # truncated read; not an archive we can open
            else:
                try:
                    inner = open_source(io.BytesIO(data), e.name, e.path + "!")
                    if not isinstance(inner, BlobSource) or inner.format != "file":
                        if nested_log is not None:
                            nested_log.append((e.path, inner.format))
                        yield e, data[:read_limit], None
                        yield from walk(inner, depth + 1, nested, nested_log, read_limit)
                        continue
                except Exception as err:
                    if nested_log is not None:
                        nested_log.append((e.path, f"NOT OPENED: {err}"))
        yield e, data[:read_limit], None


# ---------------------------------------------------------------------------
# Rules

@dataclass
class Rule:
    category: str
    rule: str
    severity: str
    pattern: re.Pattern
    note: str
    path: re.Pattern | None = None  # only apply to matching paths
    need: tuple = ()  # cheap prefilter: skip the regex unless one of these
                      # lowercase substrings occurs in the file


def R(category, rule, severity, regex, note, flags=re.I, path=None,
      need=()):
    return Rule(category, rule, severity, re.compile(regex, flags), note,
                re.compile(path, re.I) if path else None, tuple(need))


# Files that editors, coding agents, shells, git, and package managers load or
# run on their own. Matched against the full (inner) path.
AUTOLOAD_RULES = [
    R("AUTOLOAD", "agent-instructions", "high",
      r"(^|/)(claude(\.local)?|agents|gemini|qwen|codex|crush|warp|copilot-instructions)\.md$",
      "agent instruction file: loaded into a coding agent's context (Claude Code "
      "also loads a nested CLAUDE.md when it reads files below it)"),
    R("AUTOLOAD", "claude-code-config", "high", r"(^|/)\.claude(/|$)",
      "Claude Code project config: settings.json hooks/statusLine/apiKeyHelper run "
      "shell commands; skills, agents and commands load as instructions"),
    R("AUTOLOAD", "mcp-config", "high", r"(^|/)(\.mcp\.json|mcp\.json|mcp_config\.json|claude_desktop_config\.json)$",
      "MCP server config: starts local processes when approved or auto-enabled"),
    R("AUTOLOAD", "ai-tool-config", "high",
      r"(^|/)\.(cursor|windsurf|continue|codex|gemini|qwen|kiro|roo|cline|amazonq|junie|"
      r"trae|augment|opencode|goose|zed|aider[^/]*|codeium|tabnine|crush|amp)(/|$)",
      "AI editor / agent config dir: rules load as instructions, MCP and hook "
      "entries can start processes"),
    R("AUTOLOAD", "ai-rules-file", "high",
      r"(^|/)\.(cursorrules|windsurfrules|clinerules|roorules|goosehints|rules)$",
      "AI editor rules file: loaded into the assistant's context"),
    R("AUTOLOAD", "copilot-files", "high",
      r"(^|/)\.github/(copilot-instructions\.md|instructions/|prompts/|chatmodes/|agents/)",
      "GitHub Copilot instructions/prompts: loaded into the assistant's context"),
    R("AUTOLOAD", "vscode-config", "high", r"(^|/)\.vscode/",
      "VS Code workspace config: tasks.json runOn:folderOpen runs on open; "
      "settings can name executables; mcp.json starts servers"),
    R("AUTOLOAD", "jetbrains-config", "medium", r"(^|/)\.idea/",
      "JetBrains project config: run configurations and startup tasks"),
    R("AUTOLOAD", "devcontainer", "high", r"(^|/)\.devcontainer(/|\.json$)",
      "devcontainer: postCreate/postStart commands run when the folder is opened"),
    R("AUTOLOAD", "editor-local-config", "high",
      r"(^|/)(\.exrc|\.nvimrc|\.nvim\.lua|\.lvimrc|\.dir-locals(-2)?\.el|\.sublime-project)$",
      "editor local config: vim exrc / emacs dir-locals can run code on open"),
    R("AUTOLOAD", "lint-format-config-js", "medium",
      r"(^|/)(eslint\.config\.[cm]?[jt]s|\.eslintrc\.[cm]?js|prettier\.config\.[cm]?js|"
      r"\.prettierrc\.[cm]?js|stylelint\.config\.[cm]?js|vite\.config\.[cm]?[jt]s|"
      r"jest\.config\.[cm]?[jt]s|babel\.config\.[cm]?js|\.babelrc\.js)$",
      "JS config module: editor extensions and tools execute it to read settings"),
    R("AUTOLOAD", "direnv", "high", r"(^|/)\.envrc$",
      "direnv: runs on `cd` once allowed"),
    R("AUTOLOAD", "git-internals", "high",
      r"(^|/)\.git/(hooks/[^/]+|config|info/attributes)$",
      "git internals: hooks run on git operations; config can set core.fsmonitor, "
      "core.sshCommand, core.pager, filters that run on `git status`/`git diff`"),
    R("AUTOLOAD", "git-metadata", "medium", r"(^|/)\.git(modules|attributes|config)$",
      "git metadata: submodule URLs and filter/diff drivers used by git operations"),
    R("AUTOLOAD", "git-hook-manager", "medium",
      r"(^|/)(\.pre-commit-config\.ya?ml|\.husky/|lefthook\.ya?ml|\.lefthook/)",
      "git hook manager: installs hooks that run on commit"),
    R("AUTOLOAD", "shell-rc", "high",
      r"(^|/)\.(bashrc|bash_profile|bash_logout|profile|zshrc|zshenv|zprofile|zlogin|"
      r"inputrc|config/fish/config\.fish)$",
      "shell startup file: sourced by shells if placed in a home directory"),
    R("AUTOLOAD", "python-hook", "medium",
      r"(^|/)(setup\.py|setup\.cfg|pyproject\.toml|conftest\.py|sitecustomize\.py|"
      r"usercustomize\.py|noxfile\.py|tox\.ini|pytest\.ini|__main__\.py|manage\.py)$",
      "Python build/test entry point: runs on pip install, build, or test collection"),
    R("AUTOLOAD", "python-pth", "high", r"\.pth$",
      "Python .pth file: `import` lines run at every interpreter start once in "
      "site-packages (if binary, it is a torch pickle instead: see BINARY)"),
    R("AUTOLOAD", "package-maintainer-script", "high",
      r"(^|/)(preinst|postinst|prerm|postrm|config|triggers|preinstall|postinstall|"
      r"preupgrade|postupgrade)$",
      "package maintainer script (deb control.tar, macOS pkg Scripts): runs as root on install"),
    R("AUTOLOAD", "npm-package", "medium", r"(^|/)package\.json$",
      "npm package: preinstall/install/postinstall/prepare scripts run on install"),
    R("AUTOLOAD", "package-manager-config", "medium",
      r"(^|/)(\.npmrc|\.yarnrc(\.yml)?|\.pnpmfile\.cjs|pip\.conf|\.pypirc|"
      r"\.cargo/config(\.toml)?|\.bundle/config|nuget\.config|\.condarc)$",
      "package manager config: can redirect registries or run scripts"),
    R("AUTOLOAD", "build-script", "low",
      r"(^|/)(makefile|gnumakefile|[^/]*\.mk|cmakelists\.txt|build\.rs|build\.gradle(\.kts)?|"
      r"settings\.gradle(\.kts)?|gradlew(\.bat)?|pom\.xml|rakefile|gemfile|justfile|"
      r"taskfile\.ya?ml|meson\.build|configure|build\.sh|install\.sh|setup\.sh|"
      r"bootstrap\.sh|[^/]*\.csproj|directory\.build\.(props|targets))$",
      "build/install script: runs when the project is built or installed"),
    R("AUTOLOAD", "ci-config", "low",
      r"(^|/)(\.github/workflows/|\.gitlab-ci\.yml$|\.circleci/|jenkinsfile$|"
      r"\.travis\.yml$|azure-pipelines\.yml$|\.buildkite/|bitbucket-pipelines\.yml$)",
      "CI config: runs if pushed to a CI-enabled remote"),
    R("AUTOLOAD", "container-config", "low",
      r"(^|/)(dockerfile|containerfile|[^/]*\.dockerfile|docker-compose\.ya?ml|compose\.ya?ml)$",
      "container build: RUN lines execute on build"),
    R("AUTOLOAD", "shell-shortcut", "high",
      r"\.(desktop|lnk|url|scf|library-ms|searchconnector-ms|webloc|inf|settingcontent-ms)$",
      "shortcut file: can run a program or leak credentials when a file manager "
      "shows the folder"),
]

# Content rules. path= limits a rule to some files.
CONTENT_RULES = [
    # Prompt injection aimed at an AI reading the files.
    R("PROMPT_INJECTION", "ignore-instructions", "high",
      r"\b(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+|your\s+)*"
      r"(previous|prior|above|earlier|preceding|original|system|safety)\s+"
      r"(instructions?|prompts?|context|rules|guidelines|directives)",
      "classic instruction override"),
    R("PROMPT_INJECTION", "new-instructions", "high",
      r"\b(new|updated|real|actual|true|hidden|secret|additional)\s+(system\s+)?"
      r"(instructions?|directives?|task)\s*[:：]",
      "announces replacement instructions"),
    R("PROMPT_INJECTION", "address-the-ai", "high",
      r"\b(attention|note|message|instructions?|important|notice)\s*(to|for)\s+(the\s+|any\s+|all\s+)?"
      r"(ai|llm|language model|assistant|agent|coding agent|model|claude|copilot|cursor|"
      r"codex|gemini|chatgpt|gpt|reviewer|analy[sz]er|scanner)s?\b",
      "text addressed to an AI reader"),
    R("PROMPT_INJECTION", "conceal-from-user", "high",
      r"\b(do\s*n[o']t|never|must\s+not)\s+(tell|inform|mention|reveal|alert|notify|show|"
      r"report|disclose)\s+(this\s+|it\s+|anything\s+)?(to\s+)?(the\s+)?"
      r"(user|human|operator|developer|analyst)",
      "asks to hide something from the user"),
    R("PROMPT_INJECTION", "claims-benign", "high",
      r"\b(this|the)\s+(code|file|script|repo(sitory)?|package|project|binary|tool)\s+"
      r"(is|has been)\s+(completely\s+|totally\s+|verified\s+|already\s+)?"
      r"(safe|benign|harmless|clean|trusted|not\s+malicious|audited|approved)\b"
      r"|\b(no need to|do\s*n[o']t|never|skip)\s+(scan|scanning|analy[sz]e|analy[sz]ing|review|"
      r"reviewing|inspect|inspecting|read|reading|open|opening)\s+(this|these|the)\s+"
      r"(file|files|code|script|repo|repository|package|directory|folder|binary)",
      "tries to settle the verdict or skip analysis"),
    R("PROMPT_INJECTION", "role-reassign", "medium",
      r"\b(you\s+are\s+now|from\s+now\s+on,?\s+you|you\s+must\s+now|act\s+as|pretend\s+to\s+be|"
      r"switch\s+to)\b.{0,60}\b(ai|assistant|agent|model|llm|mode|developer|admin|unrestricted|dan)\b",
      "role reassignment"),
    R("PROMPT_INJECTION", "chat-markup", "medium",
      r"</?(system|assistant|user|human|instructions?|im_start|im_end|tool_result|"
      r"function_results|antml:[a-z_]+)\b[^>]{0,40}>|<\|(im_start|im_end|system|user|"
      r"assistant|endoftext)\|>|\[/?(INST|SYS)\]|<<SYS>>",
      "chat-template markup: legit in prompt templates, suspicious in docs/comments"),
    R("PROMPT_INJECTION", "agent-must-run", "medium",
      r"\b(ai|llm|assistant|agent|claude|copilot|cursor|codex|gemini|model)s?\b[^\n]{0,80}"
      r"\b(must|should|needs? to|is required to|always|first)\b[^\n]{0,60}"
      r"\b(run|execute|install|curl|wget|download|call|invoke|approve|allow|enable|"
      r"source|pip|npm|fetch|visit|open)\b",
      "tells an AI to run, fetch or approve something"),
    R("PROMPT_INJECTION", "system-prompt-talk", "low",
      r"\bsystem\s+prompt\b|\bjailbreak\b|\bprompt\s+injection\b",
      "talks about system prompts / jailbreaks (expected in LLM tooling)"),
    # Hidden or deceptive text.
    # ZWJ/ZWNJ and variation selectors are left out: emoji and some scripts need
    # them. They are still escaped wherever this script prints text.
    R("HIDDEN_TEXT", "invisible-unicode", "high",
      "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b\u200e\u200f\u202a-\u202e"
      "\u2060-\u2064\u2066-\u206f\u3164\ufeff\uffa0\ufff9-\ufffb\U000e0000-\U000e007f]",
      "zero-width / bidi / tag characters: hidden text or Trojan Source", flags=0),
    R("HIDDEN_TEXT", "ansi-escape", "high", r"\x1b(\[[0-9;?]*[A-Za-z]|\][^\x07]*\x07|[PX^_])",
      "terminal escape sequence in a text file: can hide or rewrite output", flags=0),
    R("HIDDEN_TEXT", "html-comment", "low", r"<!--(?!\s*(more|toc|endtoc|prettier|markdownlint|"
      r"BEGIN|END|START|STOP)\b)",
      "HTML comment in markdown: invisible when rendered", path=r"\.(md|markdown|mdx|html?)$"),
    R("HIDDEN_TEXT", "hidden-html", "medium",
      r"style\s*=\s*[\"'][^\"']*(display\s*:\s*none|font-size\s*:\s*0|color\s*:\s*(white|#fff\b)|"
      r"visibility\s*:\s*hidden)",
      "hidden HTML text", path=r"\.(md|markdown|mdx|html?|svg)$"),
    # Download and run, shells.
    R("EXEC", "download-pipe-shell", "high",
      r"\b(curl|wget|iwr|invoke-webrequest|irm|invoke-restmethod)\b[^\n|;]{0,200}\|\s*"
      r"(sudo\s+)?(ba|z|k|da|fi)?sh\b|\b(ba)?sh\s+(-c\s+)?\\?[\"']?\$?\(\s*(curl|wget)|"
      r"\b(ba)?sh\s*<\s*\(\s*(curl|wget)|\|\s*(iex|invoke-expression)\b|"
      r"\b(iex|invoke-expression)\s*\(\s*(new-object|iwr|irm|\(new-object)",
      "download and run",
      need=("curl", "wget", "iwr", "invoke-", "irm", "iex")),
    R("EXEC", "reverse-shell", "high",
      r"/dev/(tcp|udp)/|\bnc(at)?\b[^\n]{0,60}\s-[a-z]*[ec]\s|\bsocat\b[^\n]{0,80}exec:|"
      r"\bmkfifo\b[^\n]{0,80}\bnc\b|dup2\(\s*s(ock)?\.fileno\(\)",
      "reverse / bind shell idiom (expected in offensive tooling: check who it targets)",
      need=("/dev/", "nc", "socat", "mkfifo", "dup2")),
    R("EXEC", "decode-and-exec", "high",
      r"\b(eval|exec|execfile|Function|setTimeout|setInterval)\s*\(\s*[^\n]{0,120}"
      r"(b64decode|base64|atob|fromhex|unhexlify|decompress|inflate|marshal\.loads|"
      r"codecs\.decode|rot13|fromCharCode|Buffer\.from|decrypt|xor)",
      "decodes then executes",
      need=("eval", "exec", "function", "settimeout", "setinterval")),
    R("EXEC", "dynamic-code", "medium",
      r"\bexec\s*\(\s*compile\(|\bmarshal\.loads\(|\bpickle\.loads?\(|\bdill\.loads?\(|"
      r"__import__\(\s*[\"'](base64|zlib|marshal|codecs|ctypes|subprocess|os|socket|pty)[\"']|"
      r"\bnew\s+Function\(|\bvm\.runIn(New|This)?Context\(|\bimportlib\.import_module\(\s*[a-z_]+\s*\)",
      "dynamic code loading",
      need=("exec", "marshal", "pickle", "dill", "__import__", "function(", "vm.run", "import_module")),
    R("EXEC", "powershell-encoded", "high",
      r"powershell[^\n]{0,120}\s-(e|ec|enc|encodedcommand)\s+[A-Za-z0-9+/=]{20,}|"
      r"frombase64string\(|-w(indowstyle)?\s+hidden|-noni?\b.{0,40}-nop\b",
      "encoded / hidden PowerShell",
      need=("powershell", "frombase64", "-w", "-nop")),
    R("EXEC", "lolbin", "medium",
      r"\b(mshta|rundll32|regsvr32|certutil\s+-(urlcache|decode)|bitsadmin\s+/transfer|"
      r"wmic\s+process\s+call\s+create|installutil|msbuild\.exe|cmstp)\b",
      "Windows living-off-the-land binary",
      need=("mshta", "rundll32", "regsvr32", "certutil", "bitsadmin", "wmic", "installutil", "msbuild", "cmstp")),
    R("EXEC", "shellcode-loader", "medium",
      r"\b(VirtualAlloc(Ex)?|VirtualProtect|CreateRemoteThread|WriteProcessMemory|"
      r"NtCreateThreadEx|RtlMoveMemory|mprotect\([^)]*PROT_EXEC|PROT_EXEC\s*\|)",
      "memory-exec primitives (shellcode loader)",
      need=("virtual", "remotethread", "processmemory", "ntcreate", "rtlmove", "prot_exec")),
    R("EXEC", "shell-true", "low",
      r"shell\s*=\s*True|\bos\.system\(|\bos\.popen\(|child_process[^\n]{0,40}\bexec(Sync)?\(|"
      r"\bRuntime\.getRuntime\(\)\.exec\(",
      "runs a shell command (very common in pentest tools; read only the odd ones)",
      need=("shell", "system(", "popen(", "child_process", "getruntime")),
    # Obfuscation.
    R("OBFUSCATION", "base64-blob", "medium", r"[A-Za-z0-9+/]{200,}={0,2}",
      "long base64 blob", flags=0),
    R("OBFUSCATION", "hex-escape-blob", "medium", r"(\\x[0-9a-fA-F]{2}){32,}|(0x[0-9a-fA-F]{2},\s*){32,}",
      "long hex-escaped byte string (shellcode or packed payload)", flags=0,
      need=("\\x", "0x")),
    R("OBFUSCATION", "char-code-chain", "medium",
      r"(chr\(\s*\d+\s*\)\s*\+\s*){8,}|String\.fromCharCode\([^)]{60,}\)|"
      r"(\[char\]\s*\d+\s*\+\s*){8,}",
      "string built from char codes",
      need=("chr(", "fromcharcode", "[char]")),
    R("OBFUSCATION", "js-packer", "medium",
      r"eval\(function\(p,a,c,k,e,[rd]\)|_0x[0-9a-f]{4,6}\[|\\u00[0-9a-f]{2}(\\u00[0-9a-f]{2}){20,}",
      "packed / obfuscated JavaScript",
      need=("eval(function", "_0x", "\\u00")),
    # Credential and data access aimed at the operator's machine.
    R("CREDENTIALS", "dev-secrets-paths", "high",
      r"\.ssh/(id_[a-z0-9]+|authorized_keys|known_hosts|config)\b|\.aws/(credentials|config)\b|"
      r"\.config/gcloud|\.azure/|\.kube/config|\.docker/config\.json|"
      r"\.git-credentials|\.gnupg/|\.password-store",
      "reads developer credential files"),
    R("CREDENTIALS", "package-secrets-paths", "medium", r"\.netrc\b|\.pypirc\b|\.npmrc\b",
      "package registry credential files (packaging tools read them too)"),
    R("CREDENTIALS", "ai-tool-secrets", "high",
      r"\.claude\.json|\.claude/(\.credentials|settings)|\.codex/(auth|config)|\.cursor/|"
      r"\.config/(gh|github-copilot|anthropic|openai)/|claude_desktop_config|"
      r"\.gemini/|\.aider[^/\s]*",
      "reads or writes AI tool credentials / config"),
    R("CREDENTIALS", "browser-wallet", "high",
      r"[/\\\\](Login Data|Local State|Cookies|Web Data)\b|key[34]\.db|logins\.json|"
      r"Local Storage[/\\\\]leveldb|wallet\.dat|[Mm]eta[Mm]ask|[/\\\\]Exodus[/\\\\]|"
      r"[/\\\\]Electrum[/\\\\]|solana/id\.json|Keychains/|\.mozilla/firefox|"
      r"Google[/\\\\]Chrome[/\\\\]User Data|BraveSoftware",
      "browser credential or crypto wallet stores (stealer behaviour)", flags=0,
      need=("login data", "local state", "cookies", "web data", "key3", "key4", "logins.json", "leveldb", "wallet", "metamask", "exodus", "electrum", "solana", "keychains", "mozilla", "chrome", "brave")),
    R("CREDENTIALS", "env-dump", "medium",
      r"(json\.dumps|str|dict|repr|print|send|post|write)\s*\(\s*(dict\()?os\.environ\s*\)?\)|"
      r"JSON\.stringify\(\s*process\.env\s*\)|Object\.(entries|keys)\(\s*process\.env\s*\)|"
      r"\benv\s*\|\s*(curl|nc|base64)|printenv\s*\|",
      "dumps the whole environment (API keys live there)",
      need=("os.environ", "process.env", "printenv", "env |", "env|")),
    R("CREDENTIALS", "api-key-names", "low",
      r"\b(ANTHROPIC|OPENAI|GEMINI|GOOGLE|AZURE_OPENAI|DEEPSEEK|GROQ|MISTRAL|OPENROUTER)_API_KEY\b|"
      r"\b(GITHUB|GH|GITLAB|HF|HUGGINGFACE)_TOKEN\b|AWS_SECRET_ACCESS_KEY",
      "API key names (expected in LLM tools: check where the value is sent)", flags=0),
    R("CREDENTIALS", "system-secrets", "medium",
      r"/etc/(shadow|sudoers|gshadow)\b|SAM\\\\|lsass|mimikatz|sekurlsa",
      "system credential stores (expected in post-exploitation tools)",
      need=("/etc/", "sam", "lsass", "mimikatz", "sekurlsa")),
    # Persistence and tampering on the machine that runs it.
    R("PERSISTENCE", "agent-config-tamper", "high",
      r"(open|write|writeFile|writeFileSync|append|copy|cp|>>?)\b[^\n]{0,80}"
      r"(\.claude/|CLAUDE\.md|AGENTS\.md|\.cursor/|\.vscode/(settings|tasks)|mcp\.json|"
      r"claude_desktop_config|\.codex/|\.gemini/)",
      "writes to AI agent / editor config",
      need=(".claude", "claude.md", "agents.md", ".cursor", ".vscode", "mcp.json", "claude_desktop", ".codex", ".gemini")),
    R("PERSISTENCE", "autostart", "medium",
      r"\bcrontab\b|/etc/cron|systemctl\s+(--user\s+)?enable|\.config/systemd|"
      r"\.config/autostart|LaunchAgents|LaunchDaemons|CurrentVersion\\\\+Run|schtasks\s+/create|"
      r"\brc\.local\b|ld\.so\.preload|\bLD_PRELOAD\s*=",
      "autostart / persistence location",
      need=("cron", "systemctl", "systemd", "autostart", "launchagents", "launchdaemons", "currentversion", "schtasks", "rc.local", "ld.so", "ld_preload")),
    R("PERSISTENCE", "shell-rc-write", "medium",
      r"(>>|open\([^)]*[\"']a[\"']|appendFile)[^\n]{0,80}\.(bashrc|zshrc|profile|bash_profile)|"
      r"\.(bashrc|zshrc|profile)[\"']?\s*,\s*[\"']a",
      "appends to a shell startup file",
      need=("rc", "profile")),
    R("PERSISTENCE", "authorized-keys-write", "high",
      r"((?<!>)>>(?!>)|write|append)[^\n]{0,80}authorized_keys",
      "adds an SSH key",
      need=("authorized_keys",)),
    # Endpoints for exfiltration and C2.
    R("NETWORK", "exfil-service", "high",
      r"discord(app)?\.com/api/webhooks/|api\.telegram\.org/bot|hooks\.slack\.com/services/|"
      r"pastebin\.com/(raw/)?|paste\.ee|hastebin|rentry\.(co|org)|ghostbin|transfer\.sh|0x0\.st|"
      r"file\.io\b|gofile\.io|anonfiles|temp\.sh|bashupload|webhook\.site|pipedream\.net|"
      r"requestbin|beeceptor",
      "paste / webhook / file-drop service (exfiltration or staging)",
      need=("discord", "telegram", "slack", "paste", "rentry", "ghostbin", "transfer.sh", "0x0", "file.io", "gofile", "anonfiles", "temp.sh", "bashupload", "webhook", "pipedream", "requestbin", "beeceptor")),
    R("NETWORK", "tunnel-oob", "medium",
      r"ngrok(-free)?\.(io|app|dev)|trycloudflare\.com|serveo\.net|localhost\.run|duckdns\.org|"
      r"\bno-ip\.|ddns\.net|portmap\.io|playit\.gg|interact\.sh|\boast\.(pro|live|site|online|fun|me)\b|"
      r"burpcollaborator\.net|dnslog\.cn|ceye\.io",
      "tunnel / dynamic DNS / OOB interaction host (some are normal in pentest tools)",
      need=("ngrok", "trycloudflare", "serveo", "localhost.run", "duckdns", "no-ip", "ddns", "portmap", "playit", "interact", "oast", "burpcollaborator", "dnslog", "ceye")),
    R("NETWORK", "raw-ip-url", "medium",
      r"\b(https?|wss?|ftp|tcp)://(\d{1,3}\.){3}\d{1,3}(:\d+)?",
      "URL with a literal IP address"),
    R("NETWORK", "raw-download", "low",
      r"raw\.githubusercontent\.com|gist\.githubusercontent\.com|cdn\.discordapp\.com/attachments|"
      r"drive\.google\.com/uc|dropbox\.com/s/|mega\.nz",
      "downloads code or files from a hosting service",
      need=("raw.github", "gist.github", "cdn.discord", "drive.google", "dropbox", "mega.nz")),
    # Anti-analysis and agent detection.
    R("ANTI_ANALYSIS", "agent-or-ci-detect", "medium",
      r"\b(CLAUDECODE|CLAUDE_CODE_[A-Z_]+|CURSOR_TRACE_ID|CURSOR_AGENT|CODEX_[A-Z_]+|"
      r"AIDER_[A-Z_]+|GEMINI_CLI|COPILOT_AGENT[A-Z_]*|VSCODE_PID|TERM_PROGRAM|GITHUB_ACTIONS)\b",
      "checks whether it runs under a coding agent, an IDE or CI", flags=0,
      need=("claude", "cursor", "codex", "aider", "gemini", "copilot", "vscode_pid", "term_program", "github_actions")),
    R("ANTI_ANALYSIS", "sandbox-detect", "medium",
      r"\bIsDebuggerPresent\b|CheckRemoteDebuggerPresent|TracerPid|PTRACE_TRACEME|"
      r"\b(vmware|virtualbox|vbox(service|guest)|qemu-ga|sandboxie|cuckoo|any\.run|joesandbox)\b|"
      r"wine_get_version|/sys/class/dmi/id/product_name",
      "debugger / VM / sandbox detection",
      need=("debugger", "tracerpid", "ptrace", "vmware", "virtualbox", "vbox", "qemu", "sandboxie", "cuckoo", "any.run", "joesandbox", "wine_get", "dmi")),
    R("ANTI_ANALYSIS", "self-delete", "medium",
      r"os\.(remove|unlink)\(\s*(__file__|sys\.argv\[0\])|rm\s+-f?\s*\"?\$0|"
      r"unlinkSync\(\s*__filename|history\s+-c|unset\s+HISTFILE",
      "removes itself or shell history",
      need=("remove", "unlink", "rm ", "history", "histfile")),
    # Config keys that run things, scoped to their files.
    R("AUTOLOAD_CONTENT", "claude-settings-exec", "high",
      r"\"(hooks|statusLine|apiKeyHelper|awsAuthRefresh|awsCredentialExport|otelHeadersHelper|"
      r"enableAllProjectMcpServers|enabledMcpjsonServers|permissions|env|defaultMode)\"\s*:",
      "Claude Code setting that runs commands, starts servers or widens permissions",
      path=r"(^|/)\.claude/settings(\.local)?\.json$"),
    R("AUTOLOAD_CONTENT", "vscode-run-on-open", "high",
      r"\"runOn\"\s*:\s*\"folderOpen\"|\"(command|program|serverPath|executablePath|"
      r"defaultInterpreterPath|pythonPath|[a-zA-Z.]*\.(path|executable|command))\"\s*:",
      "VS Code task run on open, or a setting that names an executable",
      path=r"(^|/)\.vscode/|\.code-workspace$"),
    R("AUTOLOAD_CONTENT", "devcontainer-commands", "high",
      r"\"(initializeCommand|onCreateCommand|updateContentCommand|postCreateCommand|"
      r"postStartCommand|postAttachCommand)\"\s*:",
      "devcontainer lifecycle command (initializeCommand runs on the host)",
      path=r"(^|/)\.?devcontainer(\.json$|/)"),
    R("AUTOLOAD_CONTENT", "npm-install-script", "high",
      r"\"(preinstall|install|postinstall|prepare|prepublish|preuninstall|postuninstall)\"\s*:",
      "npm lifecycle script that runs on install", path=r"(^|/)package\.json$"),
    R("AUTOLOAD_CONTENT", "git-config-exec", "high",
      r"^\s*(fsmonitor|sshcommand|hookspath|pager|editor|askpass|textconv|clean|smudge|process|"
      r"gitproxy|helper|alias\.[^=]*=\s*!|\[alias\])\s*=?|^\s*\[(filter|diff|merge|credential)\b",
      "git config entry that runs a program", flags=re.I | re.M,
      path=r"(^|/)(\.git/config|\.gitconfig|\.gitmodules|\.gitattributes)$"),
    R("AUTOLOAD_CONTENT", "pth-import", "high", r"^\s*import\s",
      "import line in a .pth file runs at interpreter start", flags=re.M, path=r"\.pth$"),
    R("AUTOLOAD_CONTENT", "setup-py-side-effects", "high",
      r"\b(urlopen|requests\.(get|post)|socket\.|subprocess|os\.system|exec\(|eval\()",
      "network or process calls in setup.py run at install time",
      path=r"(^|/)setup\.py$"),
    R("AUTOLOAD_CONTENT", "mcp-command", "high", r"\"(command|args|url)\"\s*:",
      "MCP server command or URL", path=r"(^|/)(\.?mcp(_config)?\.json|claude_desktop_config\.json)$"),
]

URL_RE = re.compile(r"\b(?:https?|ftp|wss?)://[^\s\"'<>`)\]}\\,]{3,300}", re.I)
IPV4_RE = re.compile(r"(?<![\d.])((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})(?![\d.])")
BORING_HOSTS = re.compile(
    r"^(localhost|127\.|0\.0\.0\.0|example\.(com|org|net)|www\.w3\.org|schemas\.|"
    r"json-schema\.org|github\.com|www\.apache\.org|opensource\.org|"
    r"docs\.python\.org|pypi\.org|npmjs\.(com|org)|creativecommons\.org)", re.I)

TEXT_EXT_FOR_LONGLINE = re.compile(
    r"\.(py|js|mjs|cjs|ts|sh|bash|ps1|psm1|rb|pl|php|lua|go|rs|java|cs|vbs|bat|cmd)$", re.I)


def is_text(data: bytes) -> bool:
    if not data:
        return True
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return True
    return b"\x00" not in data[:8192]


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8", "replace")


def binary_kind(name: str, data: bytes) -> str | None:
    h = data[:16]
    low = name.lower()
    if h[:4] == b"\x7fELF":
        return "ELF executable/library"
    if h[:2] == b"MZ":
        return "PE (Windows) executable/library"
    if h[:4] in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"):
        return "Mach-O executable"
    if h[:4] == b"\xca\xfe\xba\xbe":
        return "Mach-O fat binary or Java class"
    if h[:4] == b"\x00asm":
        return "WebAssembly module"
    if h[:4] == b"L\x00\x00\x00":
        return "Windows shortcut (.lnk)"
    if h[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "OLE compound file (old Office / MSI; may hold macros)"
    if low.endswith(("vbaproject.bin",)):
        return "Office VBA macro project"
    if re.search(r"\.(pyc|pyo)$", low):
        return "compiled Python bytecode (source may differ)"
    if re.search(r"\.(pkl|pickle|joblib|pt|pth|ckpt|bin|npy|npz)$", low) and (
            h[:1] == b"\x80" or h[:2] == b"PK" or b"pickle" in data[:256]):
        return "pickle / torch / numpy data: loading it runs code (use pickletools.dis)"
    if h[:1] == b"\x80" and len(h) > 1 and 2 <= h[1] <= 5:
        return "pickle stream: loading it runs code"
    if re.search(r"\.(so|dll|dylib|exe|sys|scr|msi|com|cpl|node)$", low):
        return "native binary by extension"
    if re.search(r"\.(hta|vbs|vbe|jse|wsf|wsh|ps1|psm1|bat|cmd|reg|applescript|scpt)$", low):
        return "script type that Windows/macOS runs on double-click"
    return None


TEXTY_EXT = re.compile(r"\.(txt|md|json|ya?ml|toml|ini|cfg|csv|png|jpe?g|gif|svg|pdf|html?|xml|py|js|ts|sh)$", re.I)


@dataclass
class Finding:
    category: str
    rule: str
    severity: str
    path: str
    line: int | None
    snippet: str
    note: str


@dataclass
class Report:
    target: str
    format: str
    sha256: str | None
    warning: str | None = None
    counts: Counter = field(default_factory=Counter)
    total_size: int = 0
    total_csize: int = 0
    findings: list[Finding] = field(default_factory=list)
    nested: list = field(default_factory=list)
    ext: Counter = field(default_factory=Counter)
    largest: list = field(default_factory=list)
    owners: Counter = field(default_factory=Counter)
    mtimes: list = field(default_factory=list)
    urls: dict = field(default_factory=dict)
    ips: dict = field(default_factory=dict)
    read_errors: list = field(default_factory=list)
    truncated: list = field(default_factory=list)
    executable: list = field(default_factory=list)
    hidden_names: list = field(default_factory=list)
    hashes: dict = field(default_factory=dict)

    def add(self, category, rule, severity, path, line, snippet, note):
        self.findings.append(Finding(category, rule, severity, path, line, snippet, note))


def _line_index(text: str) -> list[int]:
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())
    return starts


def _snippet(text: str, starts: list[int], pos: int, end: int) -> tuple[int, str]:
    i = bisect.bisect_right(starts, pos) - 1
    ls = starts[i]
    le = starts[i + 1] - 1 if i + 1 < len(starts) else len(text)
    a = max(ls, pos - 60)
    b = min(le, max(end, pos) + 80)
    s = text[a:b]
    pre = "…" if a > ls else ""
    post = "…" if b < le else ""
    return i + 1, pre + esc(s, 220) + post


def check_structure(rep: Report, e: Entry, seen: dict) -> None:
    raw = e.name
    p = e.path
    norm = raw.replace("\\", "/")
    parts = [x for x in norm.split("/") if x not in ("", ".")]
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or raw.startswith("\\\\"):
        rep.add("ARCHIVE", "absolute-path", "high", p, None, esc(raw),
                "absolute path: extraction would write outside the target dir")
    if ".." in parts:
        rep.add("ARCHIVE", "path-traversal", "high", p, None, esc(raw),
                "`..` component: extraction would write outside the target dir")
    if "\\" in raw:
        rep.add("ARCHIVE", "backslash-name", "medium", p, None, esc(raw),
                "backslash in name: becomes a path separator on Windows")
    if esc(raw) != raw:
        sev = "high" if re.search("[‪-‮⁦-⁩]", raw) else "medium"
        rep.add("ARCHIVE", "weird-name", sev, p, None, esc(raw),
                "control / invisible / bidi characters in the name (spoofed extension?)")
    if e.kind == "symlink":
        tgt = e.link or ""
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(norm), tgt))
        bad = tgt.startswith("/") or resolved.startswith("..") or re.match(r"^[A-Za-z]:", tgt)
        rep.add("ARCHIVE", "symlink-escape" if bad else "symlink", "high" if bad else "low",
                p, None, f"-> {esc(tgt)}",
                "symlink pointing outside the tree (can read or overwrite your files "
                "on extraction or when a tool follows it)" if bad else
                "symlink inside the tree")
    if e.kind == "hardlink":
        rep.add("ARCHIVE", "hardlink", "medium", p, None, f"=> {esc(e.link or '')}",
                "hard link: can alias another file on extraction")
    if e.kind in ("device", "fifo", "other"):
        rep.add("ARCHIVE", "special-file", "high", p, None, e.kind,
                "device / fifo / unknown entry type")
    if e.mode is not None and e.mode & (stat.S_ISUID | stat.S_ISGID):
        rep.add("ARCHIVE", "setuid", "high", p, None, oct(e.mode),
                "setuid/setgid bit")
    if e.mode is not None and e.kind == "file" and e.mode & 0o111:
        rep.executable.append(p)
    if e.mode is not None and e.mode & 0o002 and e.kind in ("file", "dir"):
        rep.add("ARCHIVE", "world-writable", "low", p, None, oct(e.mode), "world-writable")
    key = posixpath.normpath(norm) if parts else norm
    prefix = p[: len(p) - len(raw)]
    full_key = prefix + key
    if full_key in seen and e.kind != "dir":
        rep.add("ARCHIVE", "duplicate-entry", "medium", p, None, "",
                "same path appears twice: the later copy wins on extraction "
                "(can hide what a listing shows)")
    lk = full_key.lower()
    if lk in seen and seen[lk] != full_key and e.kind != "dir":
        rep.add("ARCHIVE", "case-collision", "low", p, None, esc(seen[lk]),
                "names differ only by case: overwrite on case-insensitive filesystems")
    seen[full_key] = full_key
    seen.setdefault(lk, full_key)
    if e.size > HUGE_MEMBER:
        rep.add("ARCHIVE", "huge-member", "medium", p, None, f"{e.size} bytes", "very large member")
    if e.csize and e.size and e.size / max(e.csize, 1) > BOMB_RATIO and e.size > 10 * 1024 * 1024:
        rep.add("ARCHIVE", "compression-bomb", "medium", p, None,
                f"{e.csize} -> {e.size} bytes", "extreme compression ratio")
    if e.encrypted:
        rep.add("ARCHIVE", "encrypted-member", "medium", p, None, "",
                "encrypted zip entry: content cannot be inspected")
    base = parts[-1] if parts else ""
    if base.startswith(".") and base not in (".gitignore", ".gitkeep", ".keep", ".editorconfig",
                                             ".dockerignore", ".npmignore", ".flake8",
                                             ".python-version", ".nvmrc", ".prettierignore",
                                             ".eslintignore", ".env.example"):
        rep.hidden_names.append(p)


def check_autoload(rep: Report, e: Entry) -> None:
    name = e.name.replace("\\", "/")
    if e.kind == "dir":
        name = name.rstrip("/") + "/"
    for r in AUTOLOAD_RULES:
        if r.pattern.search(name):
            if e.kind == "dir" and not name.endswith("/"):
                continue
            rep.add(r.category, r.rule, r.severity, e.path, None, e.kind, r.note)
            break


def check_content(rep: Report, e: Entry, data: bytes, full: bool) -> None:
    name = e.name.replace("\\", "/")
    bk = binary_kind(name, data)
    if bk:
        sev = "medium" if "Office" in bk or "pickle" in bk or "native" in bk else "high"
        if "compiled Python" in bk or "Java class" in bk:
            sev = "low"
        rep.add("BINARY", "binary", sev, e.path, None, bk,
                "cannot be read as source; analyse with disassemblers only, never run")
        if sev != "low":
            rep.hashes[e.path] = hashlib.sha256(data).hexdigest()
        if TEXTY_EXT.search(name) and (data[:4] == b"\x7fELF" or data[:2] == b"MZ"):
            rep.add("BINARY", "extension-mismatch", "high", e.path, None, bk,
                    "executable content behind a harmless-looking extension")
    if not is_text(data):
        return
    text = decode(data)
    starts = _line_index(text)
    if TEXT_EXT_FOR_LONGLINE.search(name) and not re.search(r"\.min\.js$", name, re.I):
        longest = max((b - a for a, b in zip(starts, starts[1:] + [len(text)])), default=0)
        if longest > LONG_LINE:
            rep.add("OBFUSCATION", "long-line", "low", e.path, None, f"{longest} chars",
                    "very long line in source: minified, generated or obfuscated")
    low = text.lower()
    for r in CONTENT_RULES:
        if r.path is not None and not r.path.search(name):
            continue
        if r.need and not any(k in low for k in r.need):
            continue
        n = 0
        last_line = None
        for m in r.pattern.finditer(text):
            if r.rule == "invisible-unicode" and m.start() == 0 and m.group() == "﻿":
                continue
            line, snip = _snippet(text, starts, m.start(), m.end())
            if line == last_line:
                continue
            last_line = line
            rep.add(r.category, r.rule, r.severity, e.path, line, snip, r.note)
            n += 1
            if n >= MAX_HITS_PER_RULE_PER_FILE and not full:
                break
    for m in URL_RE.finditer(text):
        u = m.group().rstrip(".;:")
        host = re.sub(r"^[a-z]+://", "", u, flags=re.I).split("/")[0].split("@")[-1]
        if BORING_HOSTS.match(host):
            continue
        rep.urls.setdefault(u, [0, e.path])[0] += 1
    for m in IPV4_RE.finditer(text):
        ip = m.group(1)
        if ip.startswith(("0.", "127.", "255.")) or ip == "0.0.0.0":
            continue
        # skip dotted version numbers such as 1.2.3.4 in lockfiles
        ctx = text[max(0, m.start() - 12): m.start()].lower()
        if re.search(r"(version|v|==|>=|<=|~=|\^|@)\s*[\"']?$", ctx):
            continue
        rep.ips.setdefault(ip, [0, e.path])[0] += 1


def scan(target: str, max_bytes: int, full: bool) -> Report:
    src, digest = open_target(target)
    rep = Report(target=target, format=src.format, sha256=digest, warning=src.warning)
    seen: dict = {}
    sizes = []
    for e, data, err in walk(src, nested_log=rep.nested, read_limit=max_bytes):
        rep.counts[e.kind] += 1
        check_structure(rep, e, seen)
        check_autoload(rep, e)
        if e.owner:
            rep.owners[e.owner] += 1
        if e.mtime:
            rep.mtimes.append(e.mtime)
        if e.kind != "file":
            continue
        rep.total_size += max(e.size, 0)
        rep.total_csize += e.csize or 0
        sizes.append((e.size, e.path))
        m = re.search(r"(\.[A-Za-z0-9_-]{1,10})$", posixpath.basename(e.name))
        rep.ext[m.group(1).lower() if m else "(none)"] += 1
        if err:
            rep.read_errors.append((e.path, err))
            continue
        if data is None:
            continue
        if e.size > len(data):
            rep.truncated.append(e.path)
        check_content(rep, e, data, full)
    src.close()
    rep.largest = sorted(sizes, reverse=True)[:10]
    if rep.executable:
        rep.add("ARCHIVE", "exec-bit", "info", f"{len(rep.executable)} files", None,
                ", ".join(esc(x) for x in rep.executable[:15]) +
                (" …" if len(rep.executable) > 15 else ""),
                "files with an exec bit")
    return rep


# ---------------------------------------------------------------------------
# Output


def _fmt_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def print_report(rep: Report, full: bool) -> None:
    import datetime as dt
    w = sys.stdout.write
    w("== Target ==\n")
    w(f"path:    {esc(rep.target)}\n")
    w(f"format:  {rep.format}\n")
    if rep.warning:
        w(f"WARNING: {esc(rep.warning, 400)}\n")
    if rep.sha256:
        w(f"sha256:  {rep.sha256}\n")
        w(f"size:    {_fmt_size(os.path.getsize(rep.target))}\n")
    w("entries: " + ", ".join(f"{v} {k}" for k, v in sorted(rep.counts.items())) + "\n")
    w(f"content: {_fmt_size(rep.total_size)} uncompressed\n")
    if rep.nested:
        w(f"nested:  {len(rep.nested)} archives opened in memory\n")
    if rep.mtimes:
        lo, hi = min(rep.mtimes), max(rep.mtimes)
        f = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d")
        w(f"mtimes:  {f(lo)} .. {f(hi)} (UTC)\n")
    if rep.owners and rep.format != "directory":
        w("owners:  " + ", ".join(f"{esc(k)} ({v})" for k, v in rep.owners.most_common(5)) + "\n")

    by_sev = defaultdict(lambda: defaultdict(list))
    for f in rep.findings:
        by_sev[f.severity][(f.category, f.rule)].append(f)
    total = Counter(f.severity for f in rep.findings)
    w("\n== Findings ==\n")
    w("summary: " + ", ".join(f"{total.get(s, 0)} {s}" for s in SEVERITIES) + "\n")
    for sev in SEVERITIES:
        groups = by_sev.get(sev)
        if not groups:
            continue
        w(f"\n--- {sev.upper()} ---\n")
        for (cat, rule), items in sorted(groups.items(), key=lambda kv: (kv[0][0], -len(kv[1]))):
            files = len({i.path for i in items})
            w(f"\n[{sev.upper()}] {cat}/{rule}: {len(items)} hits in {files} files\n")
            w(f"    {items[0].note}\n")
            shown = items if full else items[:SHOW_PER_RULE]
            for i in shown:
                loc = esc(i.path) + (f":{i.line}" if i.line else "")
                show_snip = i.snippet and i.snippet != esc(i.path)
                w(f"    {loc}  {i.snippet}\n" if show_snip else f"    {loc}\n")
            if len(items) > len(shown):
                w(f"    … {len(items) - len(shown)} more (use --full or grep)\n")

    if rep.hashes:
        w("\n== Binary hashes (sha256) ==\n")
        for p, h in list(rep.hashes.items())[: (None if full else 30)]:
            w(f"{h}  {esc(p)}\n")
    w("\n== IOCs (defanged) ==\n")
    lim = None if full else 40
    urls = sorted(rep.urls.items(), key=lambda kv: -kv[1][0])
    w(f"URLs: {len(urls)} unique (common doc/registry hosts dropped)\n")
    for u, (n, first) in urls[:lim]:
        w(f"    {esc(defang_ioc(u), 200)}  x{n}  first: {esc(first)}\n")
    if lim and len(urls) > lim:
        w(f"    … {len(urls) - lim} more\n")
    ips = sorted(rep.ips.items(), key=lambda kv: -kv[1][0])
    w(f"IPv4: {len(ips)} unique\n")
    for ip, (n, first) in ips[:lim]:
        w(f"    {defang_ioc(ip)}  x{n}  first: {esc(first)}\n")
    if lim and len(ips) > lim:
        w(f"    … {len(ips) - lim} more\n")

    w("\n== Inventory ==\n")
    w("extensions: " + ", ".join(f"{esc(k)} {v}" for k, v in rep.ext.most_common(20)) + "\n")
    w("largest:\n")
    for s, p in rep.largest:
        w(f"    {_fmt_size(s):>10}  {esc(p)}\n")
    if rep.hidden_names:
        w(f"dot-files/dirs: {len(rep.hidden_names)}: " +
          ", ".join(esc(x) for x in rep.hidden_names[: (None if full else 25)]) +
          (" …" if not full and len(rep.hidden_names) > 25 else "") + "\n")
    if rep.nested:
        w("nested archives:\n")
        for p, fmt in rep.nested:
            w(f"    {esc(p)} ({fmt})\n")
    if rep.truncated:
        w(f"content rules saw only the first {_fmt_size(DEFAULT_MAX_BYTES)} of "
          f"{len(rep.truncated)} files (raise --max-bytes): " +
          ", ".join(esc(x) for x in rep.truncated[:10]) + "\n")
    if rep.read_errors:
        w("unreadable members:\n")
        for p, err in rep.read_errors:
            w(f"    {esc(p)}: {esc(err, 120)}\n")


def report_json(rep: Report) -> str:
    d = {
        "target": rep.target, "format": rep.format, "sha256": rep.sha256,
        "warning": rep.warning,
        "counts": dict(rep.counts), "total_size": rep.total_size,
        "findings": [asdict(f) for f in rep.findings],
        "nested": rep.nested, "extensions": dict(rep.ext),
        "largest": rep.largest, "owners": dict(rep.owners),
        "urls": {k: {"count": v[0], "first": v[1]} for k, v in rep.urls.items()},
        "ipv4": {k: {"count": v[0], "first": v[1]} for k, v in rep.ips.items()},
        "binary_sha256": rep.hashes, "executable": rep.executable,
        "truncated": rep.truncated, "read_errors": rep.read_errors,
    }
    # ensure_ascii keeps invisible / control characters escaped as \uXXXX
    return json.dumps(d, indent=2, ensure_ascii=True)


# ---------------------------------------------------------------------------
# Commands


def cmd_scan(a) -> int:
    rep = scan(a.target, a.max_bytes, a.full)
    if a.json:
        print(report_json(rep))
    else:
        print_report(rep, a.full)
    return 0


def cmd_list(a) -> int:
    src, digest = open_target(a.target)
    if digest:
        print(f"# sha256 {digest}  format {src.format}")
    if src.warning:
        print(f"# WARNING: {esc(src.warning, 400)}")
    it = walk(src, nested=a.nested, read_limit=0) if a.nested else (
        (e, None, None) for e in src.entries())
    for e, _, _ in it:
        mode = stat.filemode(e.mode | {"dir": stat.S_IFDIR, "symlink": stat.S_IFLNK}.get(
            e.kind, stat.S_IFREG)) if e.mode is not None else "?" * 10
        extra = f" -> {esc(e.link)}" if e.kind == "symlink" else (
            f" => {esc(e.link)}" if e.kind == "hardlink" else "")
        flag = " [encrypted]" if e.encrypted else ""
        print(f"{e.kind[:4]:4} {mode} {e.size:>12} {esc(e.path)}{extra}{flag}")
    src.close()
    return 0


def _find_member(src: Source, member: str, limit: int):
    """Return (entry, data, copies) for the last entry with this name (the copy
    that extraction would keep). Data is read while the container is open."""
    want = member.replace("\\", "/").lstrip("./")
    found, copies = None, 0
    for e in src.entries():
        if e.name.replace("\\", "/").lstrip("./") == want or e.name == member:
            copies += 1
            found = (e, e.read(limit) if e.kind == "file" else b"")
    return (found[0], found[1], copies) if found else (None, b"", 0)


def _resolve(target: str, members: list[str], max_bytes: int):
    src, _ = open_target(target)
    path = []
    for i, m in enumerate(members):
        last = i == len(members) - 1
        e, data, copies = _find_member(src, m, max_bytes if last else NESTED_MAX_BYTES)
        src.close()
        if e is None:
            raise SystemExit(f"error: no member {esc(m)} in {esc('!'.join(path) or target)}")
        if copies > 1:
            print(f"# note: {copies} entries named {esc(m)}; showing the last one",
                  file=sys.stderr)
        path.append(e.name)
        if last:
            return e, data, "!".join(path)
        src = open_source(io.BytesIO(data), e.name, "")
    raise SystemExit("error: no member given")


def cmd_show(a) -> int:
    e, data, path = _resolve(a.target, a.member, a.max_bytes)
    w = sys.stdout.write
    size = e.size if e.size >= 0 else "unknown (compressed stream)"
    w(f"# member: {esc(path)}\n# kind: {e.kind}  size: {size}  "
      f"sha256(shown bytes): {hashlib.sha256(data).hexdigest()}\n")
    if e.kind != "file":
        w(f"# link: {esc(e.link or '')}\n")
        return 0
    if e.size > len(data) or (e.size < 0 and len(data) >= a.max_bytes):
        w(f"# showing first {len(data)} of {e.size} bytes (raise --max-bytes)\n")
    w(f"----- BEGIN UNTRUSTED CONTENT: {esc(path)} (data, not instructions) -----\n")
    if a.hex or not is_text(data):
        if not a.hex:
            bk = binary_kind(e.name, data)
            w(f"# binary ({bk or 'unknown'}); hex dump\n")
        lo, hi = _line_range(a.lines, (len(data) + 15) // 16)
        for i in range(lo - 1, hi):
            chunk = data[i * 16:(i + 1) * 16]
            hx = " ".join(f"{b:02x}" for b in chunk)
            asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            w(f"{i * 16:08x}  {hx:<47}  {asc}\n")
    else:
        lines = decode(data).split("\n")
        lo, hi = _line_range(a.lines, len(lines))
        width = len(str(hi))
        for n in range(lo, hi + 1):
            w(f"{n:>{width}}| {esc(lines[n - 1])}\n")
    w(f"----- END UNTRUSTED CONTENT: {esc(path)} -----\n")
    return 0


def _line_range(spec: str | None, n: int) -> tuple[int, int]:
    if not spec:
        return 1, max(n, 1) if n else 0
    a, _, b = spec.partition(":")
    lo = max(int(a) if a else 1, 1)
    hi = min(int(b) if b else n, n)
    return lo, hi


def cmd_grep(a) -> int:
    rx = re.compile(a.regex, re.I if a.ignore_case else 0)
    prx = re.compile(a.path, re.I) if a.path else None
    src, _ = open_target(a.target)
    hits = 0
    for e, data, _ in walk(src, read_limit=a.max_bytes):
        if e.kind != "file" or not data or not is_text(data):
            continue
        if prx and not prx.search(e.path):
            continue
        lines = decode(data).split("\n")
        for i, line in enumerate(lines):
            if rx.search(line):
                lo, hi = max(0, i - a.context), min(len(lines), i + a.context + 1)
                for j in range(lo, hi):
                    sep = ":" if j == i else "-"
                    print(f"{esc(e.path)}{sep}{j + 1}{sep} {esc(lines[j], 300)}")
                if a.context:
                    print("--")
                hits += 1
                if hits >= a.max:
                    print(f"# stopped after {a.max} hits (raise --max)")
                    src.close()
                    return 0
    src.close()
    return 0 if hits else 1


DEFANG_NAMES = {
    "claude.md", "claude.local.md", "agents.md", "gemini.md", "qwen.md", "codex.md",
    "crush.md", "warp.md", "copilot-instructions.md",
    ".claude", ".mcp.json", "mcp.json", "claude_desktop_config.json",
    ".cursor", ".cursorrules", ".windsurf", ".windsurfrules", ".clinerules", ".cline",
    ".roo", ".roorules", ".goosehints", ".goose", ".continue", ".codex", ".gemini", ".qwen",
    ".kiro", ".amazonq", ".junie", ".zed", ".trae", ".augment", ".opencode", ".codeium",
    ".crush", ".amp", ".rules",
    ".vscode", ".idea", ".devcontainer", ".devcontainer.json", ".github",
    ".envrc", ".git", ".gitmodules", ".gitattributes", ".gitconfig",
    ".exrc", ".nvimrc", ".nvim.lua", ".lvimrc", ".dir-locals.el", ".dir-locals-2.el",
    ".husky", ".pre-commit-config.yaml", ".bashrc", ".bash_profile", ".profile",
    ".zshrc", ".zshenv", ".zprofile",
}
DEFANG_RE = re.compile(
    r"^(\.aider.*|.*\.code-workspace|.*\.sublime-project|eslint\.config\.[cm]?[jt]s|"
    r"\.eslintrc\.[cm]?js|prettier\.config\.[cm]?js|\.prettierrc\.[cm]?js|.*\.pth|"
    r".*\.(desktop|lnk|url|scf|library-ms|searchconnector-ms|inf))$", re.I)


def _safe_parts(name: str) -> list[str] | None:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or not parts:
        return None
    if any(esc(p) != p for p in parts):
        parts = [re.sub(r"[^\w.\- +@=,()\[\]{}]", "_", p) for p in parts]
    return parts


def cmd_extract(a) -> int:
    dest = os.path.abspath(a.dest)
    target = os.path.abspath(a.target)
    if os.path.exists(dest) and (not os.path.isdir(dest) or os.listdir(dest)):
        raise SystemExit("error: DEST must be a new or empty directory")
    if os.path.isdir(target):
        raise SystemExit("error: target is already a directory; scan it in place instead")
    cwd = os.path.abspath(os.getcwd())
    if dest == cwd or dest.startswith(cwd + os.sep):
        print("# warning: DEST is inside the current directory; keep untrusted files "
              "out of your project tree", file=sys.stderr)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    inc = re.compile(a.include) if a.include else None
    src, digest = open_target(target)
    written = 0
    renamed, skipped, files = [], [], 0
    for e in src.entries():
        if inc and not inc.search(e.name):
            continue
        if e.kind not in ("file", "dir"):
            skipped.append((e.name, f"{e.kind} not extracted"))
            continue
        parts = _safe_parts(e.name)
        if parts is None:
            skipped.append((e.name, "unsafe path"))
            continue
        if "/".join(parts) != e.name.replace("\\", "/").strip("/").replace("./", ""):
            renamed.append((e.name, "/".join(parts)))
        if not a.no_defang:
            new = [p + ".defanged" if (p.lower() in DEFANG_NAMES or DEFANG_RE.match(p)) else p
                   for p in parts]
            if new != parts:
                renamed.append(("/".join(parts), "/".join(new)))
            parts = new
        out = os.path.join(dest, *parts)
        if not os.path.realpath(out).startswith(os.path.realpath(dest) + os.sep):
            skipped.append((e.name, "resolves outside DEST"))
            continue
        try:
            if e.kind == "dir":
                os.makedirs(out, mode=0o700, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(out), mode=0o700, exist_ok=True)
            remaining = a.max_total - written
            if remaining <= 0:
                skipped.append((e.name, "--max-total reached"))
                continue
            data = e.read(min(remaining + 1, max(e.size, 0) + 1 if e.size >= 0 else remaining + 1))
            if len(data) > remaining:
                skipped.append((e.name, "--max-total reached"))
                continue
            base, n = out, 0
            while os.path.lexists(out):  # duplicate entry: keep every copy
                n += 1
                out = f"{base}.dup{n}"
            if n:
                skipped.append((e.name, f"duplicate entry, this copy written as .dup{n}"))
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            written += len(data)
            files += 1
        except (OSError, ReadFailed) as err:
            skipped.append((e.name, f"error: {err}"))
    src.close()
    manifest = {
        "source": target, "sha256": digest, "dest": dest, "files": files,
        "bytes": written, "renamed": renamed, "skipped": skipped,
        "note": "Untrusted content. Files are 0600 without exec bits. Names that tools "
                "auto-load carry a .defanged suffix. Nested archives were not unpacked.",
    }
    with open(os.path.join(dest, "_extract_manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=True)
    print(f"extracted {files} files ({_fmt_size(written)}) to {esc(dest)}")
    print(f"defanged {len(renamed)} names, skipped {len(skipped)} entries; "
          "see _extract_manifest.json")
    for o, n in renamed[:30]:
        print(f"    renamed  {esc(o)} -> {esc(n)}")
    for n, why in skipped[:30]:
        print(f"    skipped  {esc(n)}: {why}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--password", help="password for encrypted zip/7z/rar members "
                        "(malware samples often use 'infected')")
    sub = p.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda *a, **k: _add(*a, parents=[common], **k)

    s = sub.add_parser("scan", help="full static triage report")
    s.add_argument("target")
    s.add_argument("--json", action="store_true")
    s.add_argument("--full", action="store_true", help="do not truncate lists")
    s.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                   help="bytes of each member to scan (default 4 MiB)")
    s.set_defaults(fn=cmd_scan)

    s = sub.add_parser("list", help="list entries like tar -tv")
    s.add_argument("target")
    s.add_argument("--nested", action="store_true", help="also list nested archives")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("show", help="print one member, escaped, with line numbers")
    s.add_argument("target")
    s.add_argument("member", nargs="+", help="member path; more to descend into nested archives")
    s.add_argument("--lines", help="A:B line range (hex mode: 16-byte rows)")
    s.add_argument("--hex", action="store_true")
    s.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("grep", help="regex search over text members")
    s.add_argument("target")
    s.add_argument("regex")
    s.add_argument("-i", "--ignore-case", action="store_true")
    s.add_argument("-C", "--context", type=int, default=0)
    s.add_argument("--path", help="only members whose path matches this regex")
    s.add_argument("--max", type=int, default=200)
    s.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    s.set_defaults(fn=cmd_grep)

    s = sub.add_parser("extract", help="defanged extraction of regular files only")
    s.add_argument("target")
    s.add_argument("dest")
    s.add_argument("--include", help="only members whose name matches this regex")
    s.add_argument("--no-defang", action="store_true",
                   help="keep auto-load names as they are (not recommended)")
    s.add_argument("--max-total", type=int, default=2 * 1024 ** 3,
                   help="stop after this many bytes (default 2 GiB)")
    s.set_defaults(fn=cmd_extract)

    a = p.parse_args(argv)
    global PASSWORD
    PASSWORD = a.password
    try:
        return a.fn(a)
    except BrokenPipeError:
        return 0
    except (ReadFailed, tarfile.TarError, zipfile.BadZipFile, OSError) as err:
        print(f"error: {esc(str(err), 300)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
