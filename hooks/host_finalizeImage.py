# host_finalizeImage.py -- exec()'d into build.py after the guest has shut down
# and before the image is exported.
#
# Clears what deleted files (install sets, package downloads, relinked
# libraries and kernels) and swap left behind in the work disk. OpenBSD has no
# TRIM for this, and filling the free space with zeros inside the guest takes
# far too long on the emulated architectures: 8.0/aarch64 shipped 1009 MB of
# such data. Here the free block maps of the file systems say what is unused,
# on every architecture and in seconds.
#
# The disk is changed through qemu-nbd on a unix socket: no root, no raw copy.
#
# Layouts: OpenBSD sys/sys/disklabel.h, sys/dev/sun/disklabel.h and
# sys/ufs/ffs/fs.h. Protocol: NetworkBlockDevice/nbd doc/proto.md.

import os
import socket
import struct
import subprocess
import tempfile
import time


class NbdDisk:
    """The guest's view of a qcow2 file."""

    READ, FLUSH, WRITE_ZEROES = 0, 3, 6

    def __init__(self, path):
        self.tmp = tempfile.TemporaryDirectory()
        name = os.path.join(self.tmp.name, "nbd")
        self.server = subprocess.Popen(
            ["qemu-nbd", "-f", "qcow2", "--discard=unmap", "-k", name, path])
        self.sock = socket.socket(socket.AF_UNIX)
        for _ in range(300):
            if self.server.poll() is not None:
                raise RuntimeError("qemu-nbd exited with %d" % self.server.returncode)
            try:
                self.sock.connect(name)
                break
            except OSError:
                time.sleep(0.1)
        else:
            self.server.kill()
            raise RuntimeError("qemu-nbd did not open its socket")
        magic, opt, flags = struct.unpack(">8s8sH", self._recv(18))
        if (magic, opt) != (b"NBDMAGIC", b"IHAVEOPT") or flags & 3 != 3:
            raise RuntimeError("unexpected NBD greeting")
        # Flags: fixed newstyle, no zeroes. Option 1: the export named "".
        self.sock.sendall(struct.pack(">I8sII", 3, b"IHAVEOPT", 1, 0))
        self.size, flags = struct.unpack(">QH", self._recv(10))
        if not flags & 64:
            raise RuntimeError("qemu-nbd offers no WRITE_ZEROES")

    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            part = self.sock.recv(n - len(buf))
            if not part:
                raise RuntimeError("qemu-nbd closed the connection")
            buf += part
        return bytes(buf)

    def _request(self, cmd, off=0, n=0):
        self.sock.sendall(struct.pack(">IHHQQI", 0x25609513, 0, cmd, 0, off, n))
        reply = struct.unpack(">IIQ", self._recv(16))
        if reply != (0x67446698, 0, 0):     # magic, error, handle
            raise RuntimeError("NBD command %d at %d+%d failed: %s" % (cmd, off, n, reply))
        return self._recv(n) if cmd == self.READ else None

    def read(self, off, n):
        return self._request(self.READ, off, n)

    def zero(self, off, n):
        while n:
            step = min(n, 1 << 30)
            self._request(self.WRITE_ZEROES, off, step)
            off += step
            n -= step

    def flush(self):
        self._request(self.FLUSH)

    def close(self):
        """End qemu-nbd, which serves one client, and return its exit code."""
        self.sock.close()
        rc = self.server.wait(timeout=600)
        self.tmp.cleanup()
        return rc


def openbsd_partitions(disk):
    """(byte order, [(letter, byte offset, byte length, fstype)]) of the disklabel."""
    first = disk.read(0, 512)
    parts = []
    if first[508:510] == b"\xda\xbe":
        # sparc64: Sun label, partitions a-h, then the OpenBSD extension i-p
        tracks, sectors = struct.unpack_from(">HH", first, 436)
        for i in range(16):
            cyl, size = struct.unpack_from(">II", first, 444 + 8 * i if i < 8 else 72 + 8 * i)
            parts.append((i, cyl * tracks * sectors, size, first[200 + i]))
        order = ">"
    else:
        # The label is in the second sector of the OpenBSD MBR partition.
        label = bytes(1024)
        for i in range(4):
            if first[450 + 16 * i] == 0xA6:
                start, = struct.unpack_from("<I", first, 454 + 16 * i)
                label = disk.read((start + 1) * 512, 1024)
        if (struct.unpack_from("<I", label, 0)[0] != 0x82564557
                or struct.unpack_from("<I", label, 132)[0] != 0x82564557):
            raise RuntimeError("no OpenBSD disklabel found")
        for i in range(struct.unpack_from("<H", label, 138)[0]):
            size, off, offh, sizeh, fstype = struct.unpack_from("<IIHHB", label, 148 + 16 * i)
            parts.append((i, off + (offh << 32), size + (sizeh << 32), fstype))
        order = "<"
    # c is the whole disk
    parts = [(chr(97 + i), off * 512, size * 512, fstype)
             for i, off, size, fstype in parts if size and i != 2]
    end = 0
    for name, off, size, _ in sorted(parts, key=lambda part: part[1]):
        if off < end or off + size > disk.size:
            raise RuntimeError("partition %s overlaps or leaves the disk" % name)
        end = off + size
    return order, parts


def ffs2_free_runs(disk, order, base, size):
    """The free (offset, length) runs of the FFS2 file system in the partition
    at base, or None when it was not unmounted cleanly and its maps cannot be
    trusted."""
    sb = disk.read(base + 65536, 1536)
    if struct.unpack_from(order + "I", sb, 1372)[0] != 0x19540119:
        raise RuntimeError("no FFS2 superblock at %d" % base)
    if sb[209] != 1:
        return None
    cblkno, = struct.unpack_from(order + "i", sb, 12)
    ncg, bsize, fsize, frag = struct.unpack_from(order + "Iiii", sb, 44)
    fpg, = struct.unpack_from(order + "i", sb, 188)
    blocks, frags = struct.unpack_from(order + "8xq8xq", sb, 1008)
    runs = []
    for c in range(ncg):
        start = base + c * fpg * fsize
        cg = disk.read(start + cblkno * fsize, bsize)
        magic, = struct.unpack_from(order + "I", cg, 4)
        n, = struct.unpack_from(order + "I", cg, 20)
        off, = struct.unpack_from(order + "I", cg, 96)
        if (magic != 0x090255 or n > fpg or off + (n + 7) // 8 > bsize
                or start + n * fsize > base + size):
            raise RuntimeError("bad cylinder group %d at %d" % (c, base))
        # One character per fragment, "1" = free.
        bits = "".join(format(b, "08b")[::-1] for b in cg[off:off + (n + 7) // 8])[:n]
        i = bits.find("1")
        while i >= 0:
            j = bits.find("0", i)
            if j < 0:
                j = n
            runs.append((start + i * fsize, (j - i) * fsize))
            i = bits.find("1", j)
    if sum(n for _, n in runs) != (blocks * frag + frags) * fsize:
        raise RuntimeError("free blocks of the file system at %d do not add up" % base)
    return runs


def clear_free_blocks(path):
    disk = NbdDisk(path)
    try:
        order, parts = openbsd_partitions(disk)
        for name, base, size, fstype in parts:
            if fstype == 1:         # FS_SWAP
                runs = [(base, size)]
            elif fstype == 7:       # FS_BSDFFS
                runs = ffs2_free_runs(disk, order, base, size)
            else:
                continue
            if runs is None:
                log("finalizeImage: %s was not unmounted cleanly, left as it is" % name)
                continue
            for off, n in runs:
                disk.zero(off, n)
            log("finalizeImage: %s: cleared %d MB of unused space"
                % (name, sum(n for _, n in runs) >> 20))
        disk.flush()
    finally:
        rc = disk.close()
    if rc:
        raise RuntimeError("qemu-nbd exited with %d" % rc)


clear_free_blocks(wf("%s.qcow2" % osname))
