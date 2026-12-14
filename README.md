# 串口传输终端（Serial Transfer Terminal）

一个 Windows 下的串口终端 + 文件传输工具，界面和操作方式参考 SecureCRT 的 **Transfer** 菜单，专门针对 **CH340 USB 串口** 做了开箱即用的设计。

核心特性：**两端都运行本软件时，点击“启动 Zmodem 上传”即可直接传输，接收端自动应答，不需要在对端敲 `rz` 命令。**

![主界面](docs/screenshot.png)

![Transfer 菜单](docs/transfer_menu.png)

---

## 1. 功能一览

| 菜单 | 功能 | 说明 |
|---|---|---|
| 发送/接收 ASCII | 文本发送与捕获 | 支持 CRLF/LF 转换、行/字符延迟 |
| 发送二进制 | 原样发送 | 适合已经用其他方式约定好格式的裸数据 |
| 发送/接收 Xmodem | 128/1K 块，CRC16 | 经典、兼容性最好；不携带文件名 |
| 发送/接收 Ymodem | 批量、1K 块、CRC16 | 携带文件名/大小，支持多文件 |
| 发送/接收 Kermit | 基础 Kermit 子集 | 单窗口、6-bit 校验；大文件建议 ZMODEM |
| Zmodem 上传列表 | 多文件队列 | 勾选/添加/删除/排序，配置远端启动命令 |
| **快速发送面板** | **常驻的上传列表** | **终端右侧随时点“开始上传”，与上传列表共用数据** |
| **启动 Zmodem 上传** | **一键自动上传** | **接收端自动识别，不需要命令行** |
| 接收 Zmodem（等待） | 手动进入接收 | 自动接收关闭时使用 |
| 启动 TFTP 服务器 | RFC 1350 TFTP | 给路由器/交换机等设备传文件 |

其它：

- 串口参数：COM 口、波特率（300～15,000,000 bps，可直接输入）、数据位、校验位、停止位、RTS/CTS、XON/XOFF、DTR/RTS。
- 把文件拖进窗口即可弹出协议选择框（ZMODEM / YMODEM / XMODEM / Kermit / 二进制 / 文本），选完再发，也可取消。
- 窗口右侧的**快速发送面板**常驻显示上传列表：添加/拖入文件、勾选后一键上传，不用每次走菜单；`窗口 → 显示快速发送面板`（Ctrl+Shift+L）可开关。
- 接收目录统一在 `选项 → 接收` 设置，所有接收协议共用；接收中可临时“更改…”。
- 终端：UTF-8/GBK/GB18030、本地回显、ANSI 过滤、字号、复制粘贴、方向键/Ctrl 组合键。
- 实时 RX/TX 统计、传输速度/进度/剩余时间、取消按钮；完成后显示**用时**和**平均速率**。
- 设置持久化到 `%APPDATA%\SerialTransfer\SerialTransfer.ini`。
- 支持通过 `tools/serial_check.py` 在两只真实串口之间做自检。

> 高波特率能否真正达到取决于串口芯片、驱动和线材。常见 CH340 最高约 2 Mbps；15 Mbps 需要明确支持该速率的串口芯片和驱动，否则打开串口时 Windows 会报参数错误。

---

## 2. 快速开始

### 2.1 环境

- Windows 10/11 x64，或带桌面体验（Desktop Experience）的 Windows Server 2019/2022
- Python 3.10+（本项目在 **Python 3.14.6** 上开发和测试）
- 两只 CH340 USB 转串口（或任意一对串口）
- CH340 驱动（Windows 10/11 通常自动安装；设备管理器能看到 `USB-SERIAL CH340 (COMx)` 即可）

> 本软件是 Qt 图形程序，**Server Core（无桌面）无法运行**；需要桌面版 Windows 或带 GUI 的 Server。

本项目目录内已经带了一份 `libs/`（PyQt6 6.12 + Qt 6.12，**面向 Python 3.14**），因此只要机器上是 Python 3.14，直接运行即可，不用联网安装。

> 如果服务器上的 Python 不是 3.14（例如 3.11/3.12），`run.py` 会忽略自带的 `libs/`，请先运行 `安装依赖.bat`，让 pip 安装与当前 Python 匹配的 PyQt6。

### 2.2 启动

双击 `启动.bat`，或在本目录执行：

```bat
python run.py
```

如果 `libs/` 不存在（例如拷贝时没带上），先安装依赖：

```bat
安装依赖.bat
```

或者手动：

```bat
python -m pip install -r requirements.txt
```

### 2.3 连接 CH340

1. 两只 CH340 分别插到 Windows 服务器和本地电脑。
2. 按 **交叉** 方式接线：
   - A 的 TX → B 的 RX
   - A 的 RX → B 的 TX
   - A 的 GND → B 的 GND
   - **不要**把两台机器各自供电的 VCC 直接连在一起（除非你明确知道电平与供电方案）。
3. 两端各打开本软件，选择对应的 `COMx`，波特率都设为 `115200`，8 数据位、无校验、1 停止位、无流控制。
4. 点击“连接”。终端出现 `[已连接 COMx ...]`。

> CH340 是 USB 转 TTL 串口，通常是 3.3V/5V TTL 电平；如果对端是 RS-232 设备，需要 MAX3232 之类的电平转换，不能直接接。

### 2.4 先做一次自检（推荐）

如果两只 CH340 都插在同一台电脑上，可以先用命令行验证接线和驱动：

```bat
python tools\serial_check.py --tx COM5 --rx COM6 --size 64
```

脚本会生成 64 KB 随机数据，通过 ZMODEM 从 COM5 发到 COM6，并校验 SHA-256。看到“SHA-256 校验：通过”就说明串口链路正常。

把 `--tx/--rx` 换成实际端口即可；`--baud` 可改波特率。

---

## 3. ZMODEM 自动上传（本项目的重点）

### 3.1 两端都运行本软件（推荐）

**接收端（Windows 服务器）：**

1. 打开软件，选择串口，点击“连接”。
2. 打开 `工具 → 选项 → ZMODEM`，确认 **“自动接收 ZMODEM”** 已勾选（默认开启）。
3. 在 `工具 → 选项 → 接收` 里设置 **默认接收目录**（所有接收协议共用）。保持终端打开即可，不用输入任何命令。

**发送端（本地）：**

1. 连接另一个 CH340 串口。
2. 打开 `传输 → Zmodem 上传列表…`，添加文件、勾选要发送的项并排序（未勾选的文件不发送）。
   列表顺序、移出与勾选状态在点“确定”或“开始上传”后保存，下次打开与上次一致；
   后来新加入的文件默认勾选，点“取消”则本次改动全部作废。
3. 点击“开始上传”（或关闭列表后点击 `传输 → 启动 Zmodem 上传`，它只发勾选的文件）。

接收端会自动弹出接收进度，文件落到接收目录。发送端不需要等待用户敲 `rz`，接收端也不需要。

**原理（对标准 ZMODEM 的增强）：**

- 发送端点击上传后立即发送标准 `ZRQINIT` 帧（十六进制头，带 CRC16）。
- 接收端在终端空闲时用滚动缓冲检测 `ZRQINIT` / `ZFILE` 帧，并校验帧头 CRC，避免把普通串口输出误判为传输。
- 检测到后，接收端自动回 `ZRINIT`，启动 `ZmodemReceiver`，之后完全走标准 ZMODEM 流程（ZFILE、ZDATA、ZEOF、ZFIN）。
- 因此**没有**新增私有协议；对端如果换成标准 `rz`，仍然可以工作（见 3.2）。

### 3.2 对端是 Linux shell / 标准 rz

如果服务器端不是本软件，而是 Linux 的 shell（例如通过串口控制台），可以在“Zmodem 上传列表”的 **“远端启动命令”** 里填写：

```text
rz -y
```

发送端会先自动把 `rz -y` + 回车发到对端 shell，再开始 ZMODEM 握手。仍然不需要人工敲命令。若对端是 BusyBox，通常命令是 `rz`（是否支持 `-y` 取决于版本，可只写 `rz`）。

### 3.3 自动接收关闭时

`工具 → 选项` 里取消“自动接收 ZMODEM”后，接收端不会自动响应。此时：

1. 接收端点击 `传输 → 接收 Zmodem（等待）…`。
2. 发送端再点击“启动 Zmodem 上传”。

---

## 4. 菜单说明

### 传输菜单

```text
发送 ASCII…            接收 ASCII…
────────────────────────────
发送二进制…
────────────────────────────
发送 Kermit…           接收 Kermit…
────────────────────────────
发送 Xmodem…           接收 Xmodem…
────────────────────────────
发送 Ymodem…           接收 Ymodem…
────────────────────────────
接收 Zmodem（等待）…
Zmodem 上传列表…
启动 Zmodem 上传
────────────────────────────
启动 TFTP 服务器…
```

### 角色约定

- **发送**：本机是数据源，等待对端进入接收状态。
- **接收**：本机先进入接收状态，等待对端发送。
- XMODEM/YMODEM 需要**先点接收端，再点发送端**；ZMODEM 自动模式由发送端发起即可。

### 文件名与覆盖

- ZMODEM/YMODEM 会携带文件名；接收目录中已有同名文件时，默认自动改名为 `name (1).ext`。
- **所有接收协议**（ZMODEM / YMODEM / XMODEM / Kermit / ASCII / TFTP）默认保存到
  `工具 → 选项 → 接收 → 默认接收目录`，接收前不再弹目录选择框。
- 接收过程中可以在进度窗口点“更改…”临时换目录，之后到达的文件写入新目录；
  “打开文件夹”可直接定位到刚收到的文件。
- XMODEM / ASCII 不携带文件名，仍会弹出“另存为”对话框，起始目录就是默认接收目录。
- 可在 `工具 → 选项 → 接收` 中勾选“同名文件直接覆盖”。
- 文件名会做安全处理（去掉路径、非法字符），防止目录穿越。

### 拖放传输

把一个或多个文件拖到主窗口里，会弹出“拖放传输：选择协议”窗口：

```text
ZMODEM 上传（推荐）   YMODEM 上传   XMODEM 上传
Kermit 上传           二进制直发    文本发送
```

- 选好协议点“开始传输”，点“取消”不会发送任何数据。
- 只能拖入文件，不支持直接拖文件夹；多文件时 XMODEM / 文本 / 二进制会置灰。
- 选 ZMODEM 时可顺便填写“远端命令”（如 `rz -y`），对端是本软件时留空。
- 上次选择的协议会被记住。

---

## 5. TFTP 服务器

`工具 → 启动 TFTP 服务器…`：

- 选择根目录（默认是接收目录）。
- UDP 端口默认 `69`，也可改成 `6969` 等。
- 勾选“允许设备上传”后，设备可以写入根目录；不勾选则只读。
- 设备侧示例（以 Cisco/H3C 风格命令为例）：

```text
tftp 192.168.1.100 get firmware.bin
tftp 192.168.1.100 put config.txt
```

注意：

- 需要设备与 Windows 服务器网络互通。
- Windows 防火墙要放行所选 UDP 端口（入站）。
- 只实现 RFC 1350 的 512 字节块与 octet 模式，不协商 `blksize` 等选项；兼容性优先。
- 服务器做了根目录限制，`../` 等路径会被拒绝。

---

## 6. 协议实现说明

| 协议 | 实现程度 | 备注 |
|---|---|---|
| ZMODEM | 标准帧、CRC16、批量、断点偏移、ZRPOS/ZACK/ZEOF/ZFIN、自动接收 | 默认 4 KB 帧，转义后超限会自动缩短；发送端支持自动远端命令；建议优先使用 |
| XMODEM | 128 或 1K 块，CRC16/校验和，重试 | 不携带文件名/大小；接收文件末尾可能有 `0x1A` 填充 |
| YMODEM | 批量、1K 块、CRC16、文件名/大小 | 接收时按头部长度截断填充字节 |
| Kermit | 基础子集：S/F/D/Z/B 包、6-bit 校验、QCTL 转义、逐包 ACK | 未实现滑动窗口/长包/压缩；**实验性**，建议用 ZMODEM |
| ASCII | 文本发送/捕获、换行转换、节奏控制 | 接收时点“停止”结束 |
| 二进制 | 原样发送 | 无协议开销 |
| TFTP | RFC 1350，512 字节块，读写 | 无选项协商 |

ZMODEM 接收端会对 `ZSINIT` 作 ACK 后忽略其内容；发送端不发送可选的 `ZSINIT`，也不宣告 32-bit FCS，固定使用兼容性最好的 CRC16。与 lrzsz 的 `sz/rz` 帧格式保持一致（十六进制头、二进制数据子包、ZCRCW 等），但本项目主要验证的是本软件两端互通。

**关于速度**

- 8N1 每字节占 10 bit，`921600` 的理论上限约 `90 KB/s`，实际会受芯片、驱动和线材影响。
- 串口读取已改为“驱动里有多少字节就读多少”，不再固定等满 4 KB，避免每个小包多出约 20ms 延迟。
- ZMODEM 默认使用 4 KB 帧，整帧一次写入；控制字符转义后超过驱动缓冲时会自动缩短，兼顾速度和稳定性。
- ZMODEM 会连续发送最多 8 帧再统一收取 ACK，把 USB/驱动的往返延迟藏在发送过程中，而不是每 4 KB 停一次。
- 默认使用 8-bit 直传，不转义所有控制字符；固件中的 `0x00` 不会翻倍。只有启用 XON/XOFF 流控时才要求转义控制字符。
- 大文件优先用 **ZMODEM**。Kermit 每包只有约 90 字节且逐包确认，速度明显低于 ZMODEM，仅用于兼容对端。

---

## 7. 常见问题

**打不开串口 / 拒绝访问**

- 串口被 SecureCRT、串口助手、另一个本软件实例占用。关闭占用程序再试。
- USB 线松动或 CH340 驱动异常，拔插后在设备管理器确认 `COMx`。

**收不到数据 / 乱码**

- TX/RX 是否交叉、GND 是否共地。
- 两端波特率、数据位、校验位、停止位是否一致。
- 终端编码：Linux 常见 UTF-8，老设备/Windows 可能是 GBK；在 `工具 → 选项 → 终端编码` 切换。
- 流控制：默认“无”；如果对端要求 RTS/CTS，在串口设置里打开。

**ZMODEM 等待接收方超时**

- 接收端是否已连接并启用“自动接收 ZMODEM”。
- 对端若是 shell，是否在“远端启动命令”里填了 `rz -y`。
- 先用 `tools/serial_check.py` 验证链路。
- 降低波特率（如 57600）排除线材/干扰问题。

**传输到一半失败**

- 串口线太长、干扰大、没有共地；降低波特率。
- 对端存储慢导致超时：ZMODEM 帧大小可在选项里改成 256/512。
- 勾选“同名文件直接覆盖”避免磁盘权限/改名问题（一般不需要）。

**中文文件名**

- ZMODEM/YMODEM 的文件名按 UTF-8 发送；对端是 lrzsz 时可能按本地字符集处理，建议使用英文/数字文件名。

**窗口一闪而过**

- 用 `启动.bat` 启动可以看到错误信息；或在命令行执行 `python run.py`。

---

## 8. 开发与测试

### 运行测试

```bat
python -m unittest discover -s tests -v
```

覆盖：

- CRC、ZMODEM 帧/自动检测/200 KB 批量
- XMODEM 128/1K、YMODEM 批量
- Kermit 包与批量
- TFTP 读/写/路径穿越
- 离屏 UI 冒烟测试（菜单、终端按键、对话框）

### 真实串口测试

```bat
python tools\serial_check.py --tx COM34 --rx COM33 --size 200 --protocol zmodem
python tools\serial_check.py --tx COM34 --rx COM33 --size 64 --protocol ymodem
python tools\serial_check.py --tx COM34 --rx COM33 --size 64 --protocol xmodem
```

本项目在 Windows 上用 ELTIMA 虚拟串口对（COM33↔COM34）做过真实串口时序验证：

- ZMODEM 200 KB 批量文件传输，SHA-256 一致；
- 两个 GUI 实例分别占用 COM33/COM34，点击“启动 Zmodem 上传”，接收端自动接收，SHA-256 一致；
- XMODEM/YMODEM/Kermit/TFTP 均有内存回环测试。

### 代码结构

```text
run.py                      启动入口（自动加入 libs/）
serialtransfer/
  app.py                    QApplication 初始化
  core/
    common.py               CRC、超时读写、进度
    pipe.py                 内存管道（测试）
    serial_transport.py     pyserial 线程化传输层
    protocols/
      xmodem.py             XMODEM
      ymodem.py             YMODEM
      zmodem.py             ZMODEM + 自动检测
      kermit.py             Kermit 基础子集
      ascii.py              ASCII/二进制/原始接收
      tftp.py               TFTP 服务器
  ui/
    main_window.py          主窗口、菜单、会话
    terminal.py             终端控件、ANSI、按键
    dialogs.py              设置/进度/上传列表/TFTP/选项
    workers.py              QThread 传输线程
    theme.py                QSS 主题
tools/
  serial_check.py           两只串口硬件自检
  make_icon.py              生成图标
tests/                      单元/界面测试
docs/                       截图
libs/                       便携 PyQt6（可删，删后需 pip 安装）
```

### 打包 EXE（可选）

安装 PyInstaller 后双击 `build_exe.bat`，输出 `dist\SerialTransfer\SerialTransfer.exe`。

> **不要运行 `build\SerialTransfer\SerialTransfer.exe`**：那是 PyInstaller 的中间文件，缺少 `_internal`，会报 `Failed to load Python DLL`。  
> 运行时必须保留整个 `dist\SerialTransfer` 目录（包括 `_internal`），不能只拷贝单个 exe。

已打包好的免安装 EXE 版本：`dist\SerialTransfer-1.0.0-win64-exe.zip`，解压后直接双击 `SerialTransfer.exe`，不需要安装 Python。

如果不打包，直接把整个目录（含 `libs/`）拷到服务器，用 `启动.bat` 运行即可。

---

## 9. 安全与限制

- TFTP 服务器默认允许写入根目录；在不可信网络中请取消“允许设备上传”，并限制防火墙来源 IP。
- ZMODEM/YMODEM 只写入配置的接收目录，文件名会去掉路径；但仍建议不要把接收目录设为系统目录。
- Kermit 为实验性基础实现，不保证与所有历史 Kermit 实现互通。
- XMODEM 没有文件名和大小，接收端无法区分文件末尾的 `0x1A` 填充；需要精确文件大小时请用 YMODEM/ZMODEM。
- 软件没有自动重连；USB 串口拔出后需要重新连接。

---

## 10. 版本

- 1.0.0
- 开发环境：Windows 10/11 x64，Python 3.14.6，PyQt6 6.12.1 / Qt 6.12，pyserial 3.5

---

## 11. 第三方组件与许可

- **PyQt6 / Qt 6**：PyQt6 采用 GPL v3 与商业双许可，Qt 6 采用 LGPL/GPL 等许可。若将本软件对外分发（尤其是闭源商业分发），请遵守相应开源许可，或购买 PyQt 商业许可。仅在自己控制的服务器/电脑内部使用，也建议确认公司合规要求。
- **pyserial**：BSD 许可。
- 本项目自带的 `libs/` 只是上述依赖的未修改副本，许可见各 `*.dist-info` 目录。

> 本 README 不构成法律意见；正式分发前请咨询合规/法务。

