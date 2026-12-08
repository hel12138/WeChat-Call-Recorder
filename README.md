[README.txt](https://github.com/user-attachments/files/36013706/README.txt)
# 微信电脑版通话自动录音工具 (WeChat Call Recorder)
(有时候连着耳机接听微信电话也来不及开录屏软件录音了，我直接vibecoding一件开箱直录)
一款轻量级、低功耗的 Windows 桌面端微信通话自动录音工具。基于系统底层 WASAPI 环回采集技术，无需修改或注入微信进程，安全无封号风险。

## 核心特性
- **全自动监听触发**：静默待命，检测到微信语音/视频通话窗口自动开始录制，挂断后自动弹出保存路径选择框。
- **双路独立混音**：同步捕获对方扬声器输出与本机麦克风输入，内置 `lameenc` 实时编码输出 192kbps 立体声 MP3（默认按中文日期时间命名，如 `微信通话_12月7日17点14分.mp3`）。
- **实时音频波形悬浮窗**：仿 Apple 灵动岛深色卡片设计，60FPS 物理缓动双路胶囊音柱，实时显示「对方」与「本机音频」的采样跳动状态。
- **开箱即用 & 极低占用**：启动自动关闭 Windows 通信自动降音策略，单文件约 14MB，录制全程 CPU 占用低于 2%。

## 普通用户使用方式
1. 前往本页面右侧的 **[Releases](../../releases)** 区域，下载最新的 `微信通话录音.exe`。
2. 双击运行，屏幕右下角会出现深色悬浮窗（显示“待命 · 等待微信通话...”）。
3. 正常拨打或接听电脑版微信语音/视频电话，悬浮窗会自动切换为红色呼吸灯并跳动双路波形。
4. 挂断电话后，在弹出的保存窗口中选择存放位置即可（右键悬浮窗或点击右上角 `×` 可随时退出）。

## 开发者从源码运行与打包
1. 在 Windows 10/11 (64位) 环境下安装依赖库：
   ```bash
   pip install -r requirements.txt

2. 直接运行源码：
   ```bash
    python pack_out.py

3. 使用 PyInstaller 打包为带图标的单文件可执行程序：
   ```bash
   pyinstaller --clean --onefile --noconsole --icon="wechat_black.ico" --exclude-module numpy --exclude-module scipy --exclude-module matplotlib --exclude-module PIL --name "微信通话录音" pack_out.py
   
免责声明
本工具仅用于个人学习交流与合法通话备忘记录，请勿用于任何违反法律法规或侵犯他人隐私的用途。
