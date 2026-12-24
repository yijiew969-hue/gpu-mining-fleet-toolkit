"""分区表解析测试: MBR(含EBR逻辑分区) / GPT / 无分区表整盘ext4"""
import struct
import unittest

from imgtool.diskimg import parse_partitions


def mbr_entry(status, typ, start_lba, sectors):
    # 16字节分区项: status(1) CHS-start(3) type(1) CHS-end(3) start-lba(4) sectors(4)
    return struct.pack("<B3sB3sII", status, b"\x00\x02\x00", typ, b"\x00\x02\x00", start_lba, sectors)


class TestMbr(unittest.TestCase):
    def _mbr(self, entries):
        # 分区表固定在偏移 446, 4*16=64 字节, 510 处是 55AA 签名
        return (b"\x00" * 446 + b"".join(entries).ljust(64, b"\x00") + b"\x55\xaa").ljust(512, b"\x00")

    def test_single_primary_ext4_partition(self):
        mbr = self._mbr([mbr_entry(0x80, 0x83, 2048, 204800)])
        parts = parse_partitions(mbr.__class__ and _img(mbr))
        self.assertEqual(len(parts), 1)
        p = parts[0]
        self.assertEqual(p.start_lba, 2048)
        self.assertEqual(p.sectors, 204800)
        self.assertEqual(p.kind, "primary")

    def test_two_primary_partitions(self):
        mbr = self._mbr([mbr_entry(0x80, 0x07, 2048, 409600), mbr_entry(0x00, 0x83, 411648, 2048000)])
        parts = parse_partitions(_img(mbr))
        self.assertEqual([(p.start_lba, p.sectors) for p in parts], [(2048, 409600), (411648, 2048000)])

    def test_empty_mbr_returns_no_partitions(self):
        mbr = self._mbr([])
        self.assertEqual(parse_partitions(_img(mbr)), [])


class TestGpt(unittest.TestCase):
    def _gpt(self, entries_raw, last_lba=1000):
        # protective MBR
        mbr = (b"\x00" * 446 + mbr_entry(0x00, 0xEE, 1, last_lba) + b"\x55\xaa").ljust(512, b"\x00")
        import zlib
        entries_lba = 2
        hdr = b"EFI PART"
        hdr += struct.pack("<I", 0x00010000)        # revision
        hdr += struct.pack("<I", 92)                # header size
        hdr += struct.pack("<I", 0)                 # crc (稍后算)
        hdr += struct.pack("<I", 0)                 # reserved
        hdr += struct.pack("<Q", 1)                 # current lba
        hdr += struct.pack("<Q", last_lba)          # backup lba
        hdr += struct.pack("<Q", 34)                # first usable
        hdr += struct.pack("<Q", last_lba - 33)     # last usable
        hdr += b"\x11" * 16                        # disk guid
        hdr += struct.pack("<Q", entries_lba)       # entries lba
        hdr += struct.pack("<I", 128)               # num entries
        hdr += struct.pack("<I", 128)               # entry size
        crc_off = 16
        crc = zlib.crc32(hdr[:crc_off] + b"\x00\x00\x00\x00" + hdr[crc_off + 4:]) & 0xFFFFFFFF
        hdr = hdr[:16] + struct.pack("<I", crc) + hdr[20:]
        hdr = hdr.ljust(512, b"\x00")
        entries = entries_raw.ljust(128 * 128, b"\x00")
        disk = mbr.ljust(512, b"\x00") + hdr + entries
        return disk

    def test_gpt_two_partitions(self):
        import uuid as uuidlib
        def gpt_entry(type_guid, first, last, name=""):
            raw = bytes(typelib) if False else type_guid.bytes_le
            name_b = name.encode("utf-16-le").ljust(72, b"\x00")
            return raw + (b"\x22" * 16) + struct.pack("<QQQ", first, last, 0) + name_b
        import uuid as uuidlib
        linux_guid = uuidlib.UUID("0FC63DAF-8483-4772-8E79-3D69D8477DE4")
        e1 = gpt_entry(linux_guid, 2048, 2048 + 409600 - 1, "rootfs")
        e2 = gpt_entry(linux_guid, 411648, 411648 + 100 - 1, "boot")
        disk = self._gpt(e1 + e2)
        parts = parse_partitions(disk)
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].start_lba, 2048)
        self.assertEqual(parts[0].sectors, 409600)
        self.assertEqual(parts[0].name, "rootfs")
        self.assertEqual(parts[1].start_lba, 411648)


class TestNoPartitionTable(unittest.TestCase):
    def test_raw_ext4_detected_via_superblock_magic(self):
        # 1024+56 = 0xEF53
        raw = bytearray(4096 * 16)
        raw[1024 + 56:1024 + 58] = b"\x53\xef"
        parts = parse_partitions(bytes(raw))
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].start_lba, 0)
        self.assertIsNone(parts[0].sectors)  # 未知大小=整文件

    def test_random_data_returns_empty(self):
        self.assertEqual(parse_partitions(b"\x00" * 4096), [])


def _img(data):
    """把字节包装成随机访问接口(实现约定: 传入 bytes 或 file-like 均可)"""
    import io
    return io.BytesIO(data)


if __name__ == "__main__":
    unittest.main()
