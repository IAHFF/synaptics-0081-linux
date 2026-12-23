# Synaptics `06cb:0081` (57K0 FM-3297-005) Linux 逆向分析与驱动实现报告

## 1. 硬件与固件画像（真机实测）

| 字段 | 实测值 |
| :--- | :--- |
| **主机** | Lenovo V330-14IKB (`81B0`)，Debian 13 (Trixie) |
| **USB ID** | `06cb:0081` (`bcdDevice = 1.64`) |
| **USB 端点** | `EP1 OUT (0x01)` Bulk 64B、`EP1 IN (0x81)` Bulk 64B、`EP2 IN (0x82)` Bulk 64B、`EP3 IN (0x83)` Int 8B、`EP4 IN (0x84)` Int 16B |
| **ROM 信息 (`0x01`)** | `timestamp=1415491824` (2014-11-09), `build=164`, `major=6`, `minor=7`, `product=0x30` (Metallica) |
| **传感器型号 (`0x75`)** | `major=0x0190, minor=0x0006` → `57K0 FM-3297-005` (`sensor_type = 0x0c6d`) |
| **SPI Flash (`0x3e`)** | Winbond `W25Q80B` (1 MB, JEDEC `00ef:0040`), 5 分区（`0x01` TLS 4KB、`0x02` FwExt 248KB、`0x05` 32KB、`0x06` 32KB、`0x04` DB） |
| **工作模式** | **Match-On-Host（主机侧采图+匹配）**：不使用 `.xpfwext`（`0x4302` 返回 `0x04b0`、`0x51` 返回 `0x0412`），直接通过 EP2 IN 输出 `112×112` 电容指纹图像 |

---

## 2. 关键逆向突破点

1. **为什么社区此前报 `04be`（错误签名包）**：
   - `python-validity` Issue #41 中多位开发者将 `06cb:0081` 映射到 `blobs_9a`（581B），导致 `init_hardcoded` 返回 `0x04be`。
   - 对照联想原厂 Windows 驱动 `huy103af07m6.exe`（`synaWudfBioUsb.dll`）与 USB 流量日志确认，`06cb:0081` 实际使用的是 **485 字节的 `blobs_90.init_hardcoded`** 与 **11,493 字节的 `blobs_90.reset_blob`**，在真机上均返回 `0x0000`。
2. **USB Data Toggle 失步与超时修复**：
   - 重复对已激活配置调用 `dev.set_configuration()` 会导致主机侧 Data Toggle 重置而芯片侧未重置，引起后续 `USBTimeoutError`。仅当 `get_active_configuration().bConfigurationValue != 1` 时再调用 `set_configuration()` 即可彻底消除超时。
3. **ROM `6.7.164` 无签名分区表与 TLS 1.2 配对**：
   - 原厂 Partition 1 中的 ECDH 块（`0x0006`）可直接通过 Synaptics Metallica 公钥 ECDSA 验签；私钥块（`0x0004`）前缀为 `0x04`（Windows TPM/DPAPI 格式）。
   - 执行 `factory_reset()`（`blobs_90.reset_blob` + `0x10` + `reboot`）后，ROM `6.7.164` 在 `0x4f` (`partition_flash`) 中**不接受尾部 256B 签名**（若附加签名会被误解析为 6 个损坏分区），必须传 `signature = b''`。
   - 配对完成后将 `tls.make_tls_flash()` 持久化至本地文件（`linux_tls_flash.bin`），并固定 `hwkey=('VirtualBox', '0')`（保证普通用户与 `root` 守护进程解密一致），即可跨重启稳定建立 TLS 1.2 加密会话。
4. **开启模拟前端（AFE）与 `112×112` 采图管线**：
   - 建立 TLS 1.2 会话后，必须写入硬件寄存器 `0x8000205c = 7`（确认 `0x80002080 == 0x3`）以开启传感器模拟前端。
   - 使用同族 `57K0` (`0x00b5`) 采集程序，配合 `0x30` 内联 Line Update（标志位 **`0x03000000`**，而非需要 `.xpfwext` 的 `0x07000000 + 0x43`）下发 `calibration_blob`（112B）与出厂校准值 `factory_bits[3][4:]`（112B）。
   - 发送 `cmd_02`（`bytes_per_line=0x78`, `req_lines=225`）后，从 EP2 IN (`0x82`) 可在 **~43ms/帧** 速度下读取 `27,000` 字节原始帧（每行 `8B` 头 + `112` 像素，共 `225` 行，奇偶交错平均得到 `112×112` 灰度图）。
   - 减去空载背景帧（`bg_frame.bin`）并做对比度归一化后，可获得高对比度（动态跨度 > 200）、纹路锐利的指纹图像。

---

## 3. 软件架构与使用方式

项目结构：

- `synaptics_0081/device.py`：TLS 1.2 会话管理、43ms 连续采图、背景减除、自动手指按压/抬起检测。
- `synaptics_0081/matcher.py`：CLAHE 纹路增强 + 2× 上采样 + SIFT 特征提取 + Lowe 比率检验 + 刚体约束 RANSAC 几何匹配，模板存储于 `templates/<user>/<finger>.npz`。
- `synaptics_0081/cli.py`：独立命令行工具（`calibrate` / `capture` / `enroll` / `verify` / `list` / `delete`）。
- `synaptics_0081/fprintd_service.py`：标准 `net.reactivated.Fprint` D-Bus 守护进程，无缝兼容 `fprintd-enroll`、`fprintd-verify`、`fprintd-list`、`fprintd-delete` 与 `libpam-fprintd`（`sudo` 与 Xfce 锁屏）。
- `install.sh`：一键安装依赖、部署服务并替换系统 `fprintd`。

### 安装与启用步骤

```bash
chmod +x ./install.sh
sudo ./install.sh

# 录入指纹（按提示按压 5 次）
fprintd-enroll

# 验证指纹
fprintd-verify

# 启用系统 PAM 指纹认证（勾选 Fingerprint authentication）
sudo pam-auth-update
```
