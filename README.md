# CodeBridge

一个 Windows 桌面应用，把三个开源项目合成一个可配置的产品：

- [Serena](https://github.com/oraios/serena) — 基于 LSP 的语义检索/编辑 MCP 服务器（能力层）
- [mcpo](https://github.com/open-webui/mcpo) — 把 MCP 转成 REST/OpenAPI 网关（协议层）
- [frp](https://github.com/fatedier/frp) — 内网穿透，把本地服务暴露到公网（网络层）

调用链：

```
远程客户端 → frps → frpc 隧道 → mcpo (REST + Swagger) → Serena (MCP) → 本地代码库
```

## 功能

- 配置界面：代码库路径、端口、API Key、frp 服务器/token、TCP/STCP 模式
- 一键启动/停止三个子进程，实时状态灯与日志
- 动态生成 `frpc.toml`（保存配置即可预览）
- STCP 模式：不在公网开端口，访客需持 secretKey，安全性更高

## 开发运行

```powershell
pip install -r requirements.txt
python -m app.main            # 打开桌面窗口（pywebview）
python -m app.main --headless # 无界面，浏览器访问 http://127.0.0.1:8300
```

源码运行需要：已安装 [uv](https://docs.astral.sh/uv/)（用于拉起 serena 和 mcpo）；
便携版 zip 无此要求（构建时已内嵌 uv 与 frpc）。

## 打包（便携版 zip，无安装器）

在 Windows 构建机上执行一次：

```powershell
.\build.ps1
```

脚本会自动：创建虚拟环境 → 下载 `frpc.exe` 和 `uv.exe` 到 `bundled/` → PyInstaller 冻结
Python 运行时和全部依赖 → 输出 **`CodeBridge-portable.zip`**。

最终用户拿到 zip 后解压运行 `CodeBridge.exe` 即可，**无需安装 Python、uv、frp 或任何依赖**。
正式分发建议配置代码签名，避免 Windows SmartScreen 拦截。

## 安全注意

该能力包含"读写本地代码"，暴露公网务必：

- 设置强 `api_key`（mcpo 鉴权）
- 优先使用 STCP + secretKey，或 frps 侧启用 TLS
- 只信任自己的 frps 服务器

## 状态

原型阶段：配置管理、进程编排、REST API、Web/桌面界面、打包脚本已就绪；
托盘图标、开机自启（除安装器选项外）、多代码库管理尚未实现。
