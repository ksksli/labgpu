# LabGPU

轻量级局域网 GPU 静态共享桌面工具（面向 Windows + WSL2 + Docker Desktop 实验室环境）。

## 快速运行

```powershell
cd d:\Apps\Antigravity\workspace1\labgpu
pip install -r requirements.txt

# 正常启动桌面端（独立窗口 + Windows 系统托盘）
python main.py

# 无 Docker Desktop / 单机联调测试模式（带模拟局域网节点）
python main.py --mock

# 仅以本地服务运行（浏览器访问 http://127.0.0.1:8765）
python main.py --browser --mock
```

## 打包为 Windows 免环境绿色版

```powershell
pip install pyinstaller
pyinstaller --noconfirm --onedir --windowed --name LabGPU ^
  --add-data "frontend;frontend" ^
  main.py
```

打包完成后，将 `dist\LabGPU\` 目录拷贝给同门，双击 `LabGPU.exe` 即可运行。
