# LabGPU

轻量级局域网 GPU 静态共享桌面工具（面向 Windows + WSL2 + Docker Desktop 实验室环境）。

## 快速运行

```powershell
cd d:\Apps\Antigravity\workspace1\labgpu
pip install -r requirements.txt

# 正常启动桌面端（独立窗口 + Windows 系统托盘）
python main.py

# 一键初始化（自动创建 .venv + 安装依赖 + 生成无黑框桌面快捷方式，同门双击运行即可）
.\create_shortcut.bat

# 无 Docker Desktop / 单机联调测试模式（带模拟局域网节点）
python main.py --mock

# 仅以本地服务运行（浏览器访问 http://127.0.0.1:8765）
python main.py --browser --mock
```

## 打包为 Windows 免环境绿色版

```powershell
pip install pyinstaller
pyinstaller --noconfirm --onedir --windowed --name LabGPU --icon assets/labgpu.ico ^
  --add-data "frontend;frontend" ^
  --add-data "assets;assets" ^
  main.py
```
