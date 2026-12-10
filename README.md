# Red Pitaya OUT1 方波发生器与 IN1 示波器

Windows 64 位桌面软件，通过 SCPI TCP 控制 Red Pitaya。到 [Releases](../../releases/latest) 下载 `RedPitaya-OUT1.exe`，双击运行。

1. 让电脑和 Red Pitaya 网络互通，在板子的网页上启动 SCPI TCP 服务。
2. 在软件里填写板子的 IP，点击「检查连接」。
3. 设置频率、高低电平、偏置、占空比和输出时长，点击「开始输出」。
4. 右侧点击「开始观察」可查看 IN1 波形，量程应与 IN1 物理跳线一致。观察期间可同时控制 OUT1。
5. 要查看首个输出脉冲，接好 OUT1 → IN1，勾选「输出时同步采集」后开始输出，波形在输出结束后显示。

也可在装有 Tkinter 的 Python 3 环境中运行 `python redpitaya.py`。
