# Red Pitaya 双通道方波发生器与示波器

面向 **Red Pitaya STEMlab 125-14（原版）** 的 Windows 64 位桌面软件。该开发板采用 **Xilinx Zynq-7010 SoC FPGA**，板载 14 位、125 MS/s ADC 和 DAC。软件通过以太网连接板载 SCPI TCP 服务，适合台架上的方波激励、外部示波器对照和 OUT1 → IN1 回环测量。

软件使用 Red Pitaya 自带的信号发生与采集逻辑，部署时无需烧录 FPGA。兼容性取决于开发板的模拟前端和 SCPI 命令支持。开发中使用过 **STEMlab 125-14 v1.1**，板子连接、OUT1 控制和双 SCPI 连接已在该板上检查。新版回环同步与并行采集的波形尚未在实板上验证。其他 Red Pitaya 型号和通用 Zynq-7010 开发板的兼容性有待测试。

## 功能

| 功能 | 操作与用途 |
| --- | --- |
| OUT1 / OUT2 方波输出 | 两路可同时输出，分别设置频率、高低电平、直流偏置、占空比和时长。叠加后的电平须在 ±1 V 内。每路可独立手动停止或到时关闭。 |
| IN1 / IN2 示波器 | 两路共用时间轴和采样率，输入量程独立设置。IN1 为绿色，IN2 为蓝色，各路每帧 16,384 点并显示峰峰值。 |
| 采样率与时基 | 自动档按时基选择采样率，并在横轴缩小超出当前窗口时重采更长的一帧。手动档提供 14 个采样率预设，观察中可切换。 |
| 波形视图 | 可选择横轴、纵轴或双轴，使用滚轮缩放和左键拖动，实时刷新保留视图。 |
| OUT1 首脉冲同步采集 | 用 OUT1 启动时的内部触发信号采集 IN1 和 IN2，在 OUT1 输出结束后显示首个脉冲附近的一帧。横轴以触发点为零。 |
| 定时输出 | 当总周期数为 1 至 65,536 个完整周期时使用板上单次脉冲串计数。其他设置由电脑计时关闭，实际时长可能随网络延迟和系统调度略有偏差。 |

## 快速开始

1. 从 [Releases](https://github.com/dabawang/redpitaya-out1/releases/latest) 下载 `RedPitaya-OUT1.exe`，在 Windows 64 位系统双击运行。
2. 让电脑和板子网络互通，在 Red Pitaya 网页启动 SCPI TCP 服务。软件使用端口 `5000`。
3. 填写板子的 IP，点「检查连接」。在 OUT1 和 OUT2 标签页分别设置输出参数。只需要外部示波器时，将它接到对应输出口。
4. 要边输出边观察板上采集的数据，将信号接入 IN1、IN2，保持同步选项未勾选，点击「开始观察」和对应标签页的「开始输出」。各路量程须与板上的物理跳线一致。
5. 要查看输出开始时的波形，将 OUT1 用同轴线接入 IN1，勾选同步选项后点击「开始输出」。例如 50 kHz 方波可先用 `0.02 ms/格`，一屏约 10 个周期。

也可在装有 Tkinter 的 Python 3 环境中运行 `python redpitaya.py`。

## 参考与许可证

- [STEMlab 125-14 官方硬件规格](https://redpitaya.readthedocs.io/en/latest/developerGuide/hardware/ORIG_GEN/125-14/top.html)
- [Red Pitaya SCPI 官方文档](https://redpitaya.readthedocs.io/en/latest/appsFeatures/remoteControl/scpi.html)
- 项目源码使用 [MIT 许可证](LICENSE)。
