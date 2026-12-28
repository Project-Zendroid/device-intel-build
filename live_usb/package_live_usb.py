#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Package existing Live partition images with the capacity-adaptive flasher."""

import argparse
import json
import os
from pathlib import Path
import re
import struct
import tempfile
import uuid
import zipfile
import zlib

from flash_live_usb import MIN_BYTES, image_size, require, sha256

IMAGES = {"bootloader": "bootloader.img", "boot_a": "boot.img",
          "vendor_boot_a": "vendor_boot.img", "vbmeta_a": "vbmeta.img",
          "acpio_a": "acpio.img", "super": "super.img", "config": "config.img"}
SOURCE_ROOT = Path(__file__).resolve().parents[4]
LIVE_DIR = SOURCE_ROOT / "out/live16"
DEFAULT_PRODUCT = "zendroid_tablet"


def read_template(path):
    with open(path, "rb") as stream:
        stream.seek(512)
        header = bytearray(stream.read(512))
        require(header[:8] == b"EFI PART", "布局模板缺少 GPT")
        hs, crc = struct.unpack_from("<II", header, 12)
        require(92 <= hs <= 512, "GPT 头大小无效")
        struct.pack_into("<I", header, 16, 0)
        require(zlib.crc32(header[:hs]) == crc, "GPT 头校验失败")
        table_lba, count, entry_size, table_crc = struct.unpack_from("<QIII", header, 72)
        require(0 < count <= 128 and entry_size == 128, "不支持的 GPT 分区表")
        stream.seek(table_lba * 512)
        table = stream.read(count * entry_size)
        require(zlib.crc32(table) == table_crc, "GPT 分区表校验失败")
    parts = []
    for index in range(count):
        entry = table[index * 128:(index + 1) * 128]
        if not any(entry[:16]):
            continue
        start, end, attributes = struct.unpack_from("<QQQ", entry, 32)
        name = entry[56:128].decode("utf-16le").rstrip("\0")
        require(end >= start, "GPT 分区大小无效")
        parts.append({"name": name, "type_guid": str(uuid.UUID(bytes_le=entry[:16])),
                      "attributes": attributes,
                      "size_bytes": "remaining" if name == "userdata" else (end - start + 1) * 512})
    require({p["name"] for p in parts} >= set(IMAGES) | {"userdata", "metadata", "misc"},
            "模板缺少必要的 Android 分区")
    return parts


def write_package(source_dir, parts, product, temporary):
    for part in parts:
        filename = IMAGES.get(part["name"])
        if filename:
            path = source_dir / filename
            require(path.is_file(), "缺少镜像: " + str(path))
            require(0 < image_size(path) <= part["size_bytes"], "镜像超过分区大小: " + filename)
            part.update(image="images/" + filename, sha256=sha256(path))
    manifest = {"format": "zendroid-live-usb-v1", "product": product,
                "minimum_device_bytes": MIN_BYTES, "logical_sector_bytes": 512,
                "partitions": parts}
    # Check all layout invariants using the exact code distributed in the ZIP.
    from flash_live_usb import make_layout
    make_layout(manifest, MIN_BYTES)
    local = Path(__file__).resolve().parent
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        prefix = product + "-live-usb/"
        for name in ["flash_live_usb.py", "README.txt"]:
            archive.write(local / name, prefix + name)
        archive.writestr(prefix + "manifest.json", json.dumps(manifest, indent=2) + "\n")
        for filename in IMAGES.values():
            print("打包 " + filename, flush=True)
            archive.write(source_dir / filename, prefix + "images/" + filename)
        license_path = source_dir / "LICENSE"
        if license_path.exists():
            archive.write(license_path, prefix + "LICENSE")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    source_args = parser.add_mutually_exclusive_group()
    source_args.add_argument("--source", type=Path, help="原始 flashfiles ZIP 或分区镜像目录")
    source_args.add_argument("--source-dir", type=Path, help="兼容旧用法，传入分区镜像目录")
    parser.add_argument("--layout-image", type=Path, default=LIVE_DIR / "pvhk4-live-16G.img",
                        help="GPT 布局模板，默认 out/live16/pvhk4-live-16G.img")
    parser.add_argument("--output", type=Path, help="输出 ZIP，默认 out/live16/<product>-live-usb.zip")
    parser.add_argument("--product", help="产品名，默认从 flashfiles 名称推断或使用 zendroid_tablet")
    args = parser.parse_args()

    source = args.source or args.source_dir
    if args.product:
        product = args.product
    elif args.source_dir:
        product = "pvhk4"
    elif source and (match := re.fullmatch(r"(.+)-flashfiles-.+\.zip", source.name)):
        product = match[1]
    else:
        product = DEFAULT_PRODUCT
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", product):
        parser.error("产品名只能包含字母、数字、下划线、点和连字符，且须以字母、数字或下划线开头")

    if source is None:
        product_out = SOURCE_ROOT / "out/target/product" / product
        source = max(product_out.glob(f"{product}-flashfiles-*.zip"),
                     key=lambda path: (path.stat().st_mtime_ns, path.name), default=None)
        if source is None:
            parser.error(f"{product_out} 下没有 flashfiles ZIP，请先生成构建产物或指定 --source")
    if args.source_dir and not source.is_dir():
        parser.error(f"--source-dir 需要镜像目录：{source}")
    if not source.exists():
        parser.error(f"原始镜像路径不存在：{source}")

    output = args.output or LIVE_DIR / f"{product}-live-usb.zip"
    checksum_path = output.with_name(output.name + ".sha256")
    inputs = {source.resolve(), args.layout_image.resolve()}
    if source.is_dir():
        inputs.update((source / name).resolve() for name in (*IMAGES.values(), "LICENSE"))
    if any(path.resolve() in inputs for path in (output, checksum_path)):
        parser.error("输出 ZIP 和校验文件须与输入文件使用不同路径")
    return source, args.layout_image, output, checksum_path, product


def main():
    source, layout_image, output, checksum_path, product = parse_args()
    parts = read_template(layout_image)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".live-usb-", dir=output.parent) as temp:
        work = Path(temp)
        source_dir = source
        if not source.is_dir():
            source_dir = work / "images"
            with zipfile.ZipFile(source) as archive:
                names = set(archive.namelist())
                for filename in IMAGES.values():
                    require(filename in names, "原始 ZIP 缺少镜像: " + filename)
                    archive.extract(filename, source_dir)
                if "LICENSE" in names:
                    archive.extract("LICENSE", source_dir)

        package = work / "package.zip"
        write_package(source_dir, parts, product, package)
        checksum = sha256(package)
        checksum_file = work / "package.sha256"
        checksum_file.write_text(checksum + "  " + output.name + "\n")
        os.replace(package, output)
        os.replace(checksum_file, checksum_path)
    print(str(output), checksum, flush=True)


if __name__ == "__main__":
    main()
