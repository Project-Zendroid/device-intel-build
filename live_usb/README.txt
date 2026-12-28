Zendroid Live USB 刷写包（Linux / Python 3）

此包包含各分区镜像、manifest.json 和 flash_live_usb.py。
系统分区使用固定大小，userdata 按本次刷写目标的实际容量分配剩余空间。
每次刷写均清空目标盘原有分区和数据；这不是保留现有数据的扩容工具。

容量门槛：8 GiB = 8,589,934,592 字节。
小于该容量时，脚本在任何写盘操作之前退出。标称 8 GB 的 U 盘通常不满足此门槛。
仅支持 Linux 主机、USB 整盘设备、512 字节逻辑扇区。无需 fastboot 或额外 Python 包。

使用方法：

1. 解压 ZIP，进入含 flash_live_usb.py 的目录。
2. 用 lsblk -o NAME,SIZE,MODEL,TRAN,MOUNTPOINTS 确认目标设备。
   卸载目标盘上的全部分区；脚本会拒绝已挂载、用作交换分区或被映射器占用的设备。
3. 可先预览，以下 /dev/sdX 必须替换为实际整盘路径：

   python3 flash_live_usb.py --device /dev/sdX --dry-run

4. 实际刷写：

   sudo python3 flash_live_usb.py --device /dev/sdX

   检查显示的型号、容量和布局，再输入完整设备路径确认清盘。
   脚本会验证包内 SHA-256、写入分区镜像并读回校验，最后生成并校验主、备 GPT。
   不要直接 dd 某个分区镜像到整盘；也不要在脚本完成前拔出 U 盘。

5. 完成后拔插 U 盘，再从 UEFI 的 USB 启动项启动。
   userdata 和 metadata 在首次启动时初始化；第一次开机耗时会较长。

仅生成一个指定容量的磁盘镜像文件（不需要 root；目标文件必须尚不存在）：

   python3 flash_live_usb.py --image live-8GiB.img --size 8GiB
   python3 flash_live_usb.py --image live-128GiB.img --size 128GiB

这里的镜像文件采用稀疏文件存储，但逻辑大小等于指定容量。
若直接 dd 该文件，它的分区大小仍由生成时的 --size 决定。
实际 U 盘容量自适应请使用 --device；无需事先生成整盘镜像。

布局说明：

- 保留 Android A/B 分区名称、固定系统分区大小及顺序。
- userdata 使用扣除固定分区和 GPT/对齐保留区后的剩余空间。
- 每次生成新的磁盘 UUID 和分区 PARTUUID，避免和内置 Android 磁盘冲突。
- 备份 GPT 位于目标盘实际末尾。
- metadata、userdata 不携带预先格式化的数据或加密密钥。
- 用于打包的 bootloader 应包含 USB Live 的 boot_part_uuid 修复。
- --yes 可跳过交互确认，仍执行容量、USB 整盘、占用状态和校验检查。

可重复打包（在源码根目录执行）。默认选择 out/target/product/zendroid_tablet 下
最新的 zendroid_tablet-flashfiles-*.zip，并输出到 out/live16/zendroid_tablet-live-usb.zip：

python3 device/intel/build/live_usb/package_live_usb.py

也可指定原始 flashfiles ZIP 或含各分区镜像的目录，以及输出路径：

python3 device/intel/build/live_usb/package_live_usb.py \
  --source /path/to/zendroid_tablet-flashfiles-userdebug.zip \
  --output /path/to/zendroid_tablet-live-usb.zip

默认布局模板为 out/live16/pvhk4-live-16G.img，可用 --layout-image 更换。
当输入是目录或 ZIP 未采用标准 flashfiles 命名时，可用 --product 明确指定产品名。
布局模板整盘镜像不会放入 ZIP，也不会限制实际 U 盘的容量。
