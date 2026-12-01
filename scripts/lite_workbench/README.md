# 卫星仿真工作台 · 简版

将 Windows x64 运行包完整解压。在 Windows 10 或 Windows 11 双击 `SatAgentWorkbenchLite.exe`，程序会打开默认浏览器。解压目录中的 `runtime` 和 `source` 应与可执行文件放在一起。运行环境随包提供。

启动终端会显示本机访问地址。默认优先使用 8000，占用时会选择可用端口。仿真数据保存在当前用户的 `%LOCALAPPDATA%\SatAgentWorkbench`。运行结束后可在「实时归档」查看当前服务可用的封存记录。

命令行支持 `--port`、`--data-dir` 和 `--no-browser`。服务绑定到本机回环地址。

源码包包含简版前端、所需仿真后端和打包脚本。要重新制作运行包，在仓库中按项目安装文档建立 Windows x64 Python 3.12 环境，然后运行以下命令。

```powershell
.venv\Scripts\python.exe scripts\lite_workbench\build.py --version 0.7.8 --output .tmp\lite-release
```
