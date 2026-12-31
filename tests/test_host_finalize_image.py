"""Tests for hooks/host_finalizeImage.py on small made-up disks.

    python3 -m unittest discover -s tests

Needs qemu-img and qemu-nbd (qemu-utils), like the build itself."""

import os
import struct
import subprocess
import tempfile
import unittest
from unittest import mock

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "..", "hooks", "host_finalizeImage.py")
SECTORS = 8192              # 4 MB
FFS, SWAP = 1024, 7168      # first sectors of the two partitions
LABEL = 65 * 512            # the disklabel; its partitions start at 148
FSIZE, FRAG, FPG = 2048, 8, 512
CGS = 3                     # the last group is shorter
FRAGS = 2 * FPG + 199
CBLK = 48                   # behind the superblock at 64 KB
SB = FFS * 512 + 65536
CG1 = FFS * 512 + (FPG + CBLK) * FSIZE


class Disk:
    """A disk full of 0xAA with a label, one FFS2 file system and swap."""

    def __init__(self, label="mbr", clean=1, off_by=0):
        self.data = bytearray(b"\xaa" * (SECTORS * 512))
        self.size = len(self.data)
        self.order = ">" if label == "sun" else "<"
        self.free = set()       # free fragments of the file system
        getattr(self, "_label_" + label)()
        self._ffs(clean, off_by)

    def put(self, off, fmt, *values):
        struct.pack_into(self.order + fmt, self.data, off, *values)
        return self

    def read(self, off, n):
        return bytes(self.data[off:off + n])

    def _label_none(self):
        self.data[:1024] = bytes(1024)

    def _label_mbr(self):
        self.data[:1024] = bytes(1024)
        self.data[446 + 16 + 4] = 0xA6
        self.put(446 + 16 + 8, "II", 64, SECTORS - 64)
        self.data[LABEL:LABEL + 1024] = bytes(1024)
        self.put(LABEL, "I", 0x82564557)
        self.put(LABEL + 132, "I", 0x82564557)
        self.put(LABEL + 138, "H", 5)
        # c is the whole disk; e is not OpenBSD's and must stay
        for i, (start, size, fstype) in enumerate((
                (FFS, SWAP - FFS, 7), (SWAP, 512, 1), (0, SECTORS, 0), (0, 0, 0),
                (SWAP + 512, 512, 8))):
            self.put(LABEL + 148 + 16 * i, "IIHHB", size, start, 0, 0, fstype)

    def _label_sun(self):
        self.data[:512] = bytes(512)
        self.put(436, "HH", 4, 32)              # 128 sectors a cylinder
        self.put(444, "II", FFS // 128, SWAP - FFS)
        self.put(444 + 16, "II", 0, SECTORS)
        self.put(136, "II", SWAP // 128, 512)   # i, in the extension
        self.data[200], self.data[208] = 7, 1
        self.put(508, "H", 0xDABE)

    def _ffs(self, clean, off_by):
        base = FFS * 512
        for c in range(CGS):
            n = min(FPG, FRAGS - c * FPG)
            used = [f < CBLK + 16 or f % 7 == 0 for f in range(n)]
            cg = base + (c * FPG + CBLK) * FSIZE
            self.put(cg + 4, "I", 0x090255)
            self.put(cg + 20, "I", n)
            self.put(cg + 96, "I", 200)
            # bits behind the end of the group are no fragments
            bits = bytearray(n // 8) + b"\xff" * 5
            for f in range(n):
                bits[f // 8] &= ~(1 << f % 8)
                if not used[f]:
                    bits[f // 8] |= 1 << f % 8
                    self.free.add(c * FPG + f)
            self.data[cg + 200:cg + 200 + len(bits)] = bits
        self.put(SB + 12, "i", CBLK)
        self.put(SB + 44, "Iiii", CGS, FSIZE * FRAG, FSIZE, FRAG)
        self.put(SB + 188, "i", FPG)
        self.data[SB + 209] = clean
        free = len(self.free) + off_by
        self.put(SB + 1008, "8xq8xq", free // FRAG, free % FRAG)
        self.put(SB + 1372, "I", 0x19540119)

    def cleared(self, ffs=True):
        want = bytearray(self.data)
        want[SWAP * 512:(SWAP + 512) * 512] = bytes(512 * 512)
        for f in self.free if ffs else ():
            off = FFS * 512 + f * FSIZE
            want[off:off + FSIZE] = bytes(FSIZE)
        return bytes(want)


def hook_source():
    with open(HOOK) as f:
        return f.read()


class FinalizeImageTest(unittest.TestCase):
    """The whole hook, on a qcow2 image."""

    def run_hook(self, disk):
        """The disk after the hook, and what the hook logged."""
        with tempfile.TemporaryDirectory() as tmp:
            raw, qcow = os.path.join(tmp, "raw"), os.path.join(tmp, "openbsd.qcow2")
            with open(raw, "wb") as f:
                f.write(disk.data)
            subprocess.check_call(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", raw, qcow])
            logged = []
            exec(compile(hook_source(), HOOK, "exec"),
                 {"log": logged.append, "osname": "openbsd",
                  "wf": lambda name: os.path.join(tmp, name)})
            subprocess.check_call(["qemu-img", "check", "-q", qcow])
            subprocess.check_call(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", qcow, raw])
            with open(raw, "rb") as f:
                return f.read(), "\n".join(logged)

    def test_only_unused_space_is_cleared(self):
        for label in ("mbr", "sun"):
            with self.subTest(label=label):
                disk = Disk(label)
                data, logged = self.run_hook(disk)
                self.assertEqual(data, disk.cleared())
                self.assertNotEqual(data, bytes(disk.data))
                self.assertIn("a: cleared", logged)

    def test_dirty_file_system_is_left_alone(self):
        disk = Disk(clean=0)
        data, logged = self.run_hook(disk)
        self.assertEqual(data, disk.cleared(ffs=False))
        self.assertIn("a was not unmounted cleanly", logged)

    def test_damaged_qcow2_stops_the_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "openbsd.qcow2"), "wb") as f:
                f.write(b"not a qcow2 file" * 100)
            with self.assertRaisesRegex(RuntimeError, "qemu-nbd exited"):
                exec(compile(hook_source(), HOOK, "exec"),
                     {"log": print, "osname": "openbsd",
                      "wf": lambda name: os.path.join(tmp, name)})


class PartsTest(unittest.TestCase):
    """The parts of the hook, without qemu-nbd."""

    def setUp(self):
        self.hook = {"log": lambda text: None}
        source, call = hook_source().rsplit("\nclear_free_blocks(", 1)
        self.assertEqual(call, 'wf("%s.qcow2" % osname))\n')
        exec(compile(source, HOOK, "exec"), self.hook)

    def test_unknown_contents_are_not_touched(self):
        part_a, part_b, part_e = LABEL + 148, LABEL + 148 + 16, LABEL + 148 + 64
        for disk, message in (
                (Disk("none"), "no OpenBSD disklabel"),
                (Disk().put(LABEL, "I", 0), "no OpenBSD disklabel"),
                (Disk().put(LABEL + 132, "I", 0), "no OpenBSD disklabel"),
                (Disk().put(part_b + 4, "I", SWAP - 1), "overlaps or leaves"),
                (Disk().put(part_e, "I", 513), "overlaps or leaves"),
                (Disk().put(SB + 1372, "I", 0), "no FFS2 superblock"),
                (Disk(off_by=1), "do not add up"),
                (Disk().put(CG1 + 4, "I", 0), "bad cylinder group 1"),
                (Disk().put(CG1 + 20, "I", FPG + 1), "bad cylinder group 1"),
                (Disk().put(CG1 + 96, "I", FSIZE * FRAG - 32), "bad cylinder group 1"),
                # the file system is longer than its partition
                (Disk().put(part_a, "I", FRAGS * 4 - 1), "bad cylinder group 2")):
            with self.subTest(message=message):
                disk.zero, disk.close = mock.Mock(), mock.Mock(return_value=0)
                self.hook["NbdDisk"] = lambda path: disk
                with self.assertRaisesRegex(RuntimeError, message):
                    self.hook["clear_free_blocks"]("openbsd.qcow2")
                disk.zero.assert_not_called()
                disk.close.assert_called_once_with()

    def test_partitions_behind_2_tb(self):
        disk = Disk().put(LABEL + 148 + 16 + 8, "HH", 1, 2)
        disk.size = 1 << 43
        disk.put(LABEL + 148 + 4 * 16, "I", 0)      # no partition e
        parts = self.hook["openbsd_partitions"](disk)[1]
        self.assertEqual(parts[1], ("b", ((1 << 32) + SWAP) * 512, ((2 << 32) + 512) * 512, 1))

    def test_errors_of_the_server_stop_the_build(self):
        nbd = self.hook["NbdDisk"]
        disk = nbd.__new__(nbd)
        for reply in ((0x67446698, 5, 0), (0, 0, 0), (0x67446698, 0, 1)):
            for call in (lambda: disk.read(0, 512), lambda: disk.zero(0, 512), disk.flush):
                with self.subTest(reply=reply):
                    disk.sock = mock.Mock()
                    disk.sock.recv.return_value = struct.pack(">IIQ", *reply)
                    self.assertRaisesRegex(RuntimeError, "NBD command", call)
        disk.sock.recv.side_effect = [b"abc", b""]
        self.assertRaisesRegex(RuntimeError, "closed the connection", disk.flush)

    def test_exit_code_of_the_server_stops_the_build(self):
        nbd = self.hook["NbdDisk"]
        disk = Disk()
        disk.zero, disk.flush, disk.close = mock.Mock(), mock.Mock(), lambda: nbd.close(disk)
        disk.sock, disk.tmp, disk.server = mock.Mock(), mock.Mock(), mock.Mock()
        disk.server.wait.return_value = 9
        self.hook["NbdDisk"] = lambda path: disk
        with self.assertRaisesRegex(RuntimeError, "qemu-nbd exited with 9"):
            self.hook["clear_free_blocks"]("openbsd.qcow2")
        disk.flush.assert_called_once_with()
        disk.sock.close.assert_called_once_with()
        disk.tmp.cleanup.assert_called_once_with()

    def test_long_runs_are_split(self):
        nbd = self.hook["NbdDisk"]
        disk = nbd.__new__(nbd)
        disk._request = mock.Mock()
        disk.zero(512, (2 << 30) + 1024)
        self.assertEqual(disk._request.call_args_list, [
            mock.call(6, 512, 1 << 30), mock.call(6, 512 + (1 << 30), 1 << 30),
            mock.call(6, 512 + (2 << 30), 1024)])

    def start(self, greeting):
        """NbdDisk with a stand-in for qemu-nbd: a sleeping process, and what it says."""
        started, popen = [], subprocess.Popen
        sock = mock.Mock()
        sock.recv.side_effect = greeting
        if greeting is None:
            sock.connect.side_effect = ConnectionRefusedError
        with mock.patch("subprocess.Popen",
                        lambda args: started.append(popen(["sleep", "60"])) or started[0]), \
                mock.patch("socket.socket", lambda family: sock), mock.patch("time.sleep"):
            try:
                self.hook["NbdDisk"]("openbsd.qcow2")
            finally:
                if greeting is not None:
                    started[0].kill()
                self.assertEqual(started[0].wait(timeout=10), -9)

    def test_server_that_never_answers_is_ended(self):
        with self.assertRaisesRegex(RuntimeError, "did not open its socket"):
            self.start(None)

    def test_unexpected_server_stops_the_build(self):
        hello = struct.pack(">8s8sH", b"NBDMAGIC", b"IHAVEOPT", 3)
        for greeting, message in (
                ([hello[:16] + b"\0\1"], "unexpected NBD greeting"),
                ([b"X" + hello[1:]], "unexpected NBD greeting"),
                ([hello, struct.pack(">QH", 4096, 1)], "no WRITE_ZEROES")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(RuntimeError, message):
                    self.start(greeting)


if __name__ == "__main__":
    unittest.main()
