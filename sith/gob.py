# SPDX-License-Identifier: GPL-3.0-or-later
"""Read one exact Jedi Knight or MotS archive member without extracting it."""
import hashlib
import struct


def read_member(path, member, *, max_entries=None, max_bytes=None, hash_archive=False):
    wanted = member.replace("\\", "/").casefold()
    if ":" in wanted or any(p in ("", ".", "..") for p in wanted.split("/")):
        raise ValueError(f"Expected a relative resource path: {member}")
    entry = struct.Struct("<II128s")
    with path.open("rb") as gob:
        size = gob.seek(0, 2)
        gob.seek(0)
        header = gob.read(12)
        if len(header) != 12 or header[:8] != b"GOB \x14\x00\x00\x00":
            raise ValueError("Expected a JK/MotS version 20 GOB archive")
        directory, = struct.unpack_from("<I", header, 8)
        if not 12 <= directory <= size - 4:
            raise ValueError("Invalid GOB directory offset")
        gob.seek(directory)
        count, = struct.unpack("<I", gob.read(4))
        directory_end = directory + 4 + count * entry.size
        if max_entries is not None and count > max_entries:
            raise ValueError("GOB directory exceeds the configured entry limit")
        if directory_end > size:
            raise ValueError("Truncated GOB directory")
        selected = None
        for _ in range(count):
            offset, length, name = entry.unpack(gob.read(entry.size))
            name = name.partition(b"\0")[0].decode("latin1").replace("\\", "/")
            if name.casefold() == wanted:
                if selected is not None:
                    raise ValueError(f"Ambiguous GOB member: {member}")
                if (offset < 12 or offset + length > size or
                        (offset < directory_end and offset + length > directory)):
                    raise ValueError(f"Invalid byte range for GOB member: {member}")
                selected = offset, length, name
        if selected is None:
            raise ValueError(f"Missing exact GOB member: {member}")
        offset, length, name = selected
        if max_bytes is not None and length > max_bytes:
            raise ValueError("GOB member exceeds the configured byte limit")
        gob.seek(offset)
        data = gob.read(length)
        if len(data) != length:
            raise ValueError("GOB member was truncated during read")
        archive = {"path": str(path)}
        if hash_archive:
            gob.seek(0)
            archive_hash = hashlib.sha256()
            for chunk in iter(lambda: gob.read(1024 * 1024), b""):
                archive_hash.update(chunk)
            archive["sha256"] = archive_hash.hexdigest()
    return data, {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "archive": archive}
