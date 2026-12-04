# 卫星仿真工作台 · 简版

将 Windows x64 运行包完整解压。在 Windows 10 或 Windows 11 双击 `SatAgentWorkbenchLite.exe`，程序会打开默认浏览器。解压目录中的 `runtime` 和 `source` 应与可执行文件放在一起。运行环境随包提供。

启动终端会显示本机访问地址。默认优先使用 8000，占用时会选择可用端口。仿真数据保存在当前用户的 `%LOCALAPPDATA%\SatAgentWorkbench`。运行结束后可在「实时归档」查看当前服务可用的封存记录。

## 用手机访问

电脑和手机连接同一个可信 Wi-Fi。双击「启动局域网模式.cmd」，输入电脑 Wi-Fi 网卡的 IPv4 地址。可在电脑运行 `ipconfig` 查看「无线局域网适配器 WLAN」一栏。也可在 PowerShell 运行 `.\SatAgentWorkbenchLite.exe --lan 192.168.1.20`，把示例地址换成电脑的 Wi-Fi 地址。

在手机浏览器打开启动窗口中的 Wi-Fi 地址，在页面输入窗口显示的本次口令。每次启动会生成新口令。传输使用 HTTP，请在可信的私人网络使用。若 Windows 防火墙询问是否允许访问，只勾选专用网络。关闭启动窗口即结束本次局域网访问。

直接运行可执行文件默认只监听本机。命令行还支持 `--port`、`--data-dir` 和 `--no-browser`。

源码包包含简版前端、所需仿真后端和打包脚本。要重新制作运行包，在仓库中按项目安装文档建立 Windows x64 Python 3.12 环境，然后运行以下命令。

```powershell
.venv\Scripts\python.exe scripts\lite_workbench\build.py --version 0.7.9 --output .tmp\lite-release
```
