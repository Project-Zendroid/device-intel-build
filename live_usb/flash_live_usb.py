#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Flash a capacity-adaptive Zendroid Live USB package on Linux."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
import time
import uuid
import zlib

MIB = 1024 ** 2
GIB = 1024 ** 3
MIN_BYTES = 8 * GIB
SECTOR = 512
ALIGN = MIB // SECTOR
TABLE_BYTES = 128 * 128
SPARSE_MAGIC = 0xED26FF3A
RAW, FILL, SKIP, CRC = 0xCAC1, 0xCAC2, 0xCAC3, 0xCAC4
BUFFER = 8 * MIB


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for data in iter(lambda: stream.read(BUFFER), b""):
            digest.update(data)
    return digest.hexdigest()


def read_exact(stream, size):
    data = stream.read(size)
    require(len(data) == size, "镜像意外结束")
    return data


def sparse_chunks(stream):
    """Validate sparse structure while yielding bounded payload descriptions."""
    header = read_exact(stream, 28)
    magic, major, minor, hs, cs, bs, blocks, chunks, checksum = struct.unpack(
        "<I4H4I", header)
    require(magic == SPARSE_MAGIC and major == 1, "不支持的 sparse 镜像版本")
    require(hs >= 28 and cs >= 12 and bs > 0 and bs % 4 == 0,
            "无效的 sparse 镜像头")
    read_exact(stream, hs - 28)
    total = 0
    for _ in range(chunks):
        kind, reserved, count, size = struct.unpack("<2H2I", read_exact(stream, 12))
        require(size >= cs, "无效的 sparse 块长度")
        read_exact(stream, cs - 12)
        length = count * bs
        payload = size - cs
        require(kind in (RAW, FILL, SKIP, CRC), "未知的 sparse 块类型")
        expected = {RAW: length, FILL: 4, SKIP: 0, CRC: 4}[kind]
        require(payload == expected and (kind != CRC or count == 0),
                "sparse 块的大小不匹配")
        total += count
        require(total <= blocks, "sparse 块超出镜像大小")
        yield kind, length, payload
    require(total == blocks and stream.read(1) == b"", "sparse 镜像总大小不匹配")


def image_size(path):
    with open(path, "rb") as stream:
        if stream.read(4) != struct.pack("<I", SPARSE_MAGIC):
            return path.stat().st_size
        stream.seek(0)
        expanded = 0
        for kind, length, payload in sparse_chunks(stream):
            # Reading rather than seeking detects truncated payloads before writing a disk.
            remaining = payload
            while remaining:
                data = read_exact(stream, min(remaining, BUFFER))
                remaining -= len(data)
            expanded += length
        return expanded


def load_package(directory):
    directory = Path(directory).resolve()
    manifest = json.loads((directory / "manifest.json").read_text())
    require(manifest.get("format") == "zendroid-live-usb-v1", "不支持的刷写包格式")
    partitions = manifest["partitions"]
    require(0 < len(partitions) <= 128, "分区数量无效")
    names = [p["name"] for p in partitions]
    require(len(names) == len(set(names)) and names.count("userdata") == 1,
            "分区名称重复或缺少 userdata")
    for part in partitions:
        name = part["name"]
        require(name and len(name.encode("utf-16le")) <= 72, "分区名称过长")
        uuid.UUID(part["type_guid"])
        if name == "userdata":
            require(part["size_bytes"] == "remaining" and "image" not in part,
                    "userdata 必须使用磁盘剩余空间")
        else:
            size = part["size_bytes"]
            require(type(size) is int and size > 0 and size % MIB == 0,
                    "固定分区大小必须按 MiB 对齐")
        if "image" in part:
            relative = Path(part["image"])
            require(not relative.is_absolute() and ".." not in relative.parts,
                    "镜像路径超出刷写包目录")
            path = (directory / relative).resolve()
            require(directory in path.parents and path.is_file(), "缺少分区镜像")
            require(sha256(path) == part["sha256"], "镜像校验失败: " + name)
            expanded = image_size(path)
            require(0 < expanded <= part["size_bytes"], "镜像超出分区: " + name)
    return directory, manifest


def make_layout(manifest, size):
    require(size >= MIN_BYTES, "拒绝刷写：设备容量小于 8 GiB（8589934592 字节）")
    require(size % SECTOR == 0, "设备容量不是 512 字节的整数倍")
    sectors = size // SECTOR
    last = sectors - 34
    parts = manifest["partitions"]
    fixed = sum(p["size_bytes"] // SECTOR for p in parts if p["name"] != "userdata")
    data_sectors = ((last + 1 - ALIGN - fixed) // ALIGN) * ALIGN
    require(data_sectors > 0, "固定分区无法放入目标磁盘")
    result = []
    start = ALIGN
    for part in parts:
        length = data_sectors if part["name"] == "userdata" else part["size_bytes"] // SECTOR
        result.append(dict(part, start=start, sectors=length, uuid=str(uuid.uuid4())))
        start += length
    require(start <= last + 1, "分区布局超出目标磁盘")
    return result


def gpt_bytes(layout, size):
    sectors = size // SECTOR
    table = bytearray(TABLE_BYTES)
    for i, part in enumerate(layout):
        struct.pack_into("<16s16sQQQ72s", table, i * 128,
                         uuid.UUID(part["type_guid"]).bytes_le,
                         uuid.UUID(part["uuid"]).bytes_le,
                         part["start"], part["start"] + part["sectors"] - 1,
                         part.get("attributes", 0), part["name"].encode("utf-16le"))
    disk_uuid = uuid.uuid4().bytes_le

    def header(current, backup, entries):
        data = bytearray(SECTOR)
        struct.pack_into("<8sIIIIQQQQ16sQIII", data, 0, b"EFI PART", 0x10000,
                         92, 0, 0, current, backup, 34, sectors - 34,
                         disk_uuid, entries, 128, 128, zlib.crc32(table))
        struct.pack_into("<I", data, 16, zlib.crc32(data[:92]))
        return bytes(data)

    mbr = bytearray(SECTOR)
    struct.pack_into("<B3sB3sII", mbr, 446, 0, b"\x00\x02\x00", 0xEE,
                     b"\xff\xff\xff", 1, min(sectors - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"
    return [(size - 33 * SECTOR, bytes(table)),
            (size - SECTOR, header(sectors - 1, 1, sectors - 33)),
            (2 * SECTOR, bytes(table)), (SECTOR, header(1, sectors - 1, 2)),
            (0, bytes(mbr))]


def block_info(path):
    path = Path(path).resolve(strict=True)
    require(stat.S_ISBLK(path.stat().st_mode), "目标必须是整块 USB 磁盘")
    node = Path("/sys/class/block") / path.name
    require(node.exists() and not (node / "partition").exists(), "请指定整盘，而不是分区")
    ancestors = [node.resolve(), *node.resolve().parents]
    require(any((p / "subsystem").resolve() == Path("/sys/bus/usb") for p in ancestors),
            "只允许刷写 USB 磁盘")
    require(int((node / "queue/logical_block_size").read_text()) == SECTOR,
            "此刷写包仅支持 512 字节逻辑扇区")
    require((node / "ro").read_text().strip() == "0", "目标磁盘处于只读状态")
    size = int((node / "size").read_text()) * SECTOR
    children = [node, *(p for p in node.resolve().iterdir() if (p / "partition").exists())]
    numbers = {p.joinpath("dev").read_text().strip() for p in children}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        require(line.split()[2] not in numbers, "目标磁盘存在已挂载的分区，请先卸载")
    require(not any(list((p / "holders").iterdir()) for p in children),
            "目标磁盘被设备映射器或其他块设备占用")
    for line in Path("/proc/swaps").read_text().splitlines()[1:]:
        swap = Path(line.split()[0])
        if swap.exists() and stat.S_ISBLK(swap.stat().st_mode):
            dev = swap.stat().st_rdev
            require(f"{os.major(dev)}:{os.minor(dev)}" not in numbers, "目标磁盘正在用作交换分区")
    model_path = node / "device/model"
    model = model_path.read_text().strip() if model_path.exists() else path.name
    status = path.stat()
    return path, size, (status.st_rdev, status.st_ino), model


def write_all(stream, data):
    view = memoryview(data)
    while view:
        written = stream.write(view)
        if not written:
            raise OSError("磁盘写入未完成")
        view = view[written:]


def zero_region(stream, offset, size, sparse_file=False):
    if sparse_file:
        return
    stream.seek(offset)
    zeros = bytes(BUFFER)
    while size:
        count = min(size, len(zeros))
        write_all(stream, zeros[:count])
        size -= count


def flash_image(stream, path, offset, sparse_file, limit):
    stream.seek(offset)
    digest = hashlib.sha256()
    written = 0
    last_report = time.monotonic()

    def emit(data, hole=False):
        nonlocal written, last_report
        require(written + len(data) <= limit, "镜像写入越过分区边界")
        if hole and sparse_file:
            stream.seek(len(data), 1)
        else:
            write_all(stream, data)
        digest.update(data)
        written += len(data)
        if time.monotonic() - last_report >= 5:
            print(f"  已写入 {written / MIB:.0f} MiB", flush=True)
            last_report = time.monotonic()

    with open(path, "rb") as source:
        sparse = source.read(4) == struct.pack("<I", SPARSE_MAGIC)
        source.seek(0)
        if not sparse:
            for data in iter(lambda: source.read(BUFFER), b""):
                emit(data)
        else:
            for kind, length, payload in sparse_chunks(source):
                if kind == CRC:
                    read_exact(source, payload)
                    continue
                pattern = read_exact(source, 4) if kind == FILL else bytes(4)
                fill = pattern * (BUFFER // 4) if kind != RAW else None
                while length:
                    count = min(length, BUFFER)
                    data = read_exact(source, count) if kind == RAW else fill[:count]
                    emit(data, kind == SKIP or (kind == FILL and pattern == bytes(4)))
                    length -= count
    return written, digest.hexdigest()


def hash_region(stream, offset, size):
    stream.seek(offset)
    digest = hashlib.sha256()
    while size:
        data = read_exact(stream, min(size, BUFFER))
        digest.update(data)
        size -= len(data)
    return digest.hexdigest()


def flash(stream, directory, layout, size, sparse_file=False):
    # Invalidate previous tables and clear filesystem signatures before committing a new GPT.
    zero_region(stream, 0, MIB, sparse_file)
    zero_region(stream, size - MIB, MIB, sparse_file)
    for part in layout:
        offset, length = part["start"] * SECTOR, part["sectors"] * SECTOR
        if "image" not in part:
            if part["name"] == "userdata":
                zero_region(stream, offset, min(MIB, length), sparse_file)
                zero_region(stream, offset + length - min(MIB, length), min(MIB, length), sparse_file)
            else:
                zero_region(stream, offset, length, sparse_file)
            continue
        print("写入并校验 " + part["name"], flush=True)
        count, expected = flash_image(stream, directory / part["image"], offset, sparse_file, length)
        require(count <= length, "镜像写入越界")
        stream.flush()
        require(hash_region(stream, offset, count) == expected, "分区读回校验失败: " + part["name"])
        zero_region(stream, offset + count, length - count, sparse_file)
    regions = gpt_bytes(layout, size)
    # Backup table/header precede the primary table/header and protective MBR.
    for index, (offset, data) in enumerate(regions):
        stream.seek(offset)
        write_all(stream, data)
        if index == 1:
            stream.flush()
            os.fsync(stream.fileno())
    stream.flush()
    os.fsync(stream.fileno())
    for offset, expected in regions:
        stream.seek(offset)
        require(read_exact(stream, len(expected)) == expected, "GPT 读回校验失败")


def parse_size(value):
    for suffix, scale in [("GiB", GIB), ("MiB", MIB), ("B", 1)]:
        if value.endswith(suffix):
            return int(value[:-len(suffix)]) * scale
    return int(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--device", type=Path, help="将被清空的整块 USB 磁盘，例如 /dev/sdb")
    target.add_argument("--image", type=Path, help="生成指定容量的新稀疏磁盘文件；不覆盖已有文件")
    parser.add_argument("--size", type=parse_size, help="仅 --image 使用，例如 8GiB 或 128GiB")
    parser.add_argument("--package", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--dry-run", action="store_true", help="只校验文件并显示布局，不写入")
    parser.add_argument("--yes", action="store_true", help="跳过清盘确认")
    args = parser.parse_args(argv)
    if args.device:
        require(args.size is None, "--device 会自动读取容量，不接受 --size")
        path, size, identity, model = block_info(args.device)
    else:
        require(args.size is not None, "--image 必须指定 --size")
        path, size, identity, model = args.image.resolve(), args.size, None, "磁盘镜像文件"
    # This check intentionally precedes reading payloads, confirmation, and opening for writing.
    require(size >= MIN_BYTES, "拒绝刷写：设备容量小于 8 GiB（8589934592 字节）")
    directory, manifest = load_package(args.package)
    layout = make_layout(manifest, size)
    print(f"目标: {path}  型号: {model}  容量: {size / GIB:.3f} GiB ({size} 字节)")
    for part in layout:
        print(f"  {part['name']:16} {part['sectors'] * SECTOR / MIB:10.2f} MiB")
    if args.dry_run:
        print("检查完成，未写入任何数据。")
        return 0
    if args.device:
        require(os.geteuid() == 0, "实际刷写需要 sudo/root 权限")
        if not args.yes:
            require(input(f"将清空 {path} 的全部分区。请输入完整设备路径确认: ") == str(path), "已取消")
        checked_path, checked_size, checked_identity, _ = block_info(path)
        require((checked_path, checked_size, checked_identity) == (path, size, identity),
                "目标设备在确认后发生变化")
        fd = os.open(path, os.O_RDWR | os.O_EXCL | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+b", buffering=0) as stream:
            status = os.fstat(stream.fileno())
            require((status.st_rdev, status.st_ino) == identity, "设备标识发生变化")
            actual_size = struct.unpack("Q", fcntl.ioctl(stream, 0x80081272, bytes(8)))[0]
            sector_size = struct.unpack("I", fcntl.ioctl(stream, 0x1268, bytes(4)))[0]
            require(actual_size == size and sector_size == SECTOR, "设备容量或扇区大小发生变化")
            flash(stream, directory, layout, size)
            try:
                fcntl.ioctl(stream, 0x125F)  # BLKRRPART
            except OSError:
                print("分区已写入，请重新插拔 U 盘以刷新系统分区信息。")
    else:
        with open(path, "x+b") as stream:
            stream.truncate(size)
            flash(stream, directory, layout, size, sparse_file=True)
    print("完成：分区镜像和 GPT 已读回校验，userdata 将在首次启动时格式化。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, EOFError) as error:
        print("错误: " + str(error), file=sys.stderr)
        sys.exit(1)
