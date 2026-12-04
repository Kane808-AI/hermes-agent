"""Fail-closed Darwin filesystem metadata checks. Never opens a source database file."""

from contextlib import contextmanager, ExitStack
import ctypes as c
import errno
import os
from pathlib import Path
import stat
import struct

from hermes_platform.host.facts import os_family


class ArtifactUnavailable(ValueError):
    """Payload-free refusal."""


class _Statfs(c.Structure):
    _fields_ = [("bsize", c.c_uint32), ("iosize", c.c_int32), ("blocks", c.c_uint64),
                ("bfree", c.c_uint64), ("bavail", c.c_uint64), ("files", c.c_uint64),
                ("ffree", c.c_uint64), ("fsid", c.c_int32 * 2), ("owner", c.c_uint32),
                ("type", c.c_uint32), ("flags", c.c_uint32), ("subtype", c.c_uint32),
                ("fstypename", c.c_char * 16), ("mntonname", c.c_char * 1024),
                ("mntfromname", c.c_char * 1024), ("flags_ext", c.c_uint32), ("reserved", c.c_uint32 * 7)]


class _Attrs(c.Structure):
    _fields_ = [("count", c.c_uint16), ("reserved", c.c_uint16), ("common", c.c_uint32),
                ("volume", c.c_uint32), ("directory", c.c_uint32), ("file", c.c_uint32), ("fork", c.c_uint32)]


def _lib():
    if os_family() != "darwin":
        raise ArtifactUnavailable("Unsupported filesystem")
    return c.CDLL(None, use_errno=True)


def _no_acl(lib, value, *, descriptor):
    try:
        call = lib.acl_get_fd_np if descriptor else lib.acl_get_link_np
        call.argtypes = [c.c_int if descriptor else c.c_char_p, c.c_int]
        call.restype = c.c_void_p
        c.set_errno(0)
        acl = call(value, 0x100)  # ACL_TYPE_EXTENDED
        if not acl:
            # Darwin returns ENOENT for an absent extended-ACL property; the object is stat-checked.
            if c.get_errno() == errno.ENOENT:
                return
            raise ArtifactUnavailable("ACL unavailable")
        try:
            lib.acl_valid.argtypes = [c.c_void_p]
            lib.acl_valid.restype = c.c_int
            if lib.acl_valid(acl) != 0:
                raise ArtifactUnavailable("ACL unavailable")
            lib.acl_get_entry.argtypes = [c.c_void_p, c.c_int, c.POINTER(c.c_void_p)]
            lib.acl_get_entry.restype = c.c_int
            entry = c.c_void_p()
            c.set_errno(0)
            result = lib.acl_get_entry(acl, 0, c.byref(entry))  # Darwin ACL_FIRST_ENTRY
            if result == 0:
                raise ArtifactUnavailable("ACL rejected")
            # On a validated Darwin ACL, FIRST_ENTRY returns -1/EINVAL only when it is empty.
            if result != -1 or c.get_errno() != errno.EINVAL or entry.value is not None:
                raise ArtifactUnavailable("ACL unavailable")
        finally:
            lib.acl_free.argtypes = [c.c_void_p]
            lib.acl_free(acl)
    except AttributeError:
        raise ArtifactUnavailable("ACL unavailable") from None


def descriptor_path(fd):
    import fcntl
    return os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).split(b"\0", 1)[0])


def entry_name(path):
    lib, attrs, output = _lib(), _Attrs(5, 0, 1, 0, 0, 0, 0), c.create_string_buffer(4096)
    lib.getattrlist.argtypes = [c.c_char_p, c.POINTER(_Attrs), c.c_void_p, c.c_size_t, c.c_ulong]
    lib.getattrlist.restype = c.c_int
    if lib.getattrlist(os.fsencode(path), c.byref(attrs), output, len(output), 1) != 0:
        raise ArtifactUnavailable("Name unavailable")
    length, offset, count = struct.unpack_from("=IiI", output.raw)
    start = 4 + offset
    if not 12 <= start < start + count <= length <= 4096 or not output.raw[start:start + count].endswith(b"\0"):
        raise ArtifactUnavailable("Name unavailable")
    return os.fsdecode(output.raw[start:start + count - 1])


def _directory_key(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_uid


def check_private(fd, *, directory=False):
    info = os.fstat(fd)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
            or (not directory and info.st_nlink != 1)):
        raise ArtifactUnavailable("Permissions rejected")
    _no_acl(_lib(), fd, descriptor=True)
    return info


@contextmanager
def directory(path, *, private=False):
    path = Path(path)
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("/", flags)
        stack.callback(os.close, fd)
        chain = []
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, child)
            chain.append((fd, part, child, _directory_key(os.fstat(child))))
            fd = child
        lib, filesystem = _lib(), _Statfs()
        lib.fstatfs64.argtypes = [c.c_int, c.POINTER(_Statfs)]
        if (lib.fstatfs64(fd, c.byref(filesystem)) != 0 or not filesystem.flags & 0x1000
                or filesystem.fstypename not in (b"apfs", b"hfs") or descriptor_path(fd) != str(path)):
            raise ArtifactUnavailable("Namespace rejected")
        if private:
            check_private(fd, directory=True)
        yield fd
        for parent, name, child, key in chain:
            if (_directory_key(os.fstat(child)) != key
                    or _directory_key(os.stat(name, dir_fd=parent, follow_symlinks=False)) != key):
                raise ArtifactUnavailable("Namespace replaced")
        if private:
            check_private(fd, directory=True)


def source_identity(store, device, inode):
    store = Path(store)
    with directory(store.parent) as parent:
        info = os.stat(store.name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o022 or (info.st_dev, info.st_ino) != (device, inode)
                or entry_name(store) != store.name):
            raise ArtifactUnavailable("Source rejected")
        _no_acl(_lib(), os.fsencode(store), descriptor=False)
        after = os.stat(store.name, dir_fd=parent, follow_symlinks=False)
        if info != after:
            raise ArtifactUnavailable("Source replaced")


def read_file(parent, name, path, cap=4096):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        before = check_private(fd)
        if before.st_size > cap or descriptor_path(fd) != str(path):
            raise ArtifactUnavailable("File rejected")
        data = os.read(fd, cap + 1)
        if (len(data) != before.st_size or file_stamp(os.fstat(fd)) != file_stamp(before)
                or file_stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != file_stamp(before)):
            raise ArtifactUnavailable("File changed")
        return data, (before.st_dev, before.st_ino)
    finally:
        os.close(fd)


def file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)
