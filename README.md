# CodeBridge

一个 Windows 桌面应用，把三个开源项目合成一个可配置的产品：

- [Serena](https://github.com/oraios/serena) — 基于 LSP 的语义检索/编辑 MCP 服务器（能力层）
- [mcpo](https://github.com/open-webui/mcpo) — 把 MCP 转成 REST/OpenAPI 网关（协议层）
- [frp](https://github.com/fatedier/frp) — 内网穿透，把本地服务暴露到公网（网络层）

调用链：

```
远程客户端 → frps → frpc 隧道 → CodeBridge 访问网关 (记录/管控) → mcpo (REST + Swagger) → Serena (MCP) → 本地代码库
```

mcpo 运行在内部端口（默认 8124），对外端口（默认 8123）由 CodeBridge 的访问网关监听：
每个请求记录时间、来源 IP、请求行、状态码、流量与耗时（SQLite），界面可查看访问记录、
按 IP 拉黑。frp 默认启用 PROXY protocol v2，网关可解析出访客的真实公网 IP。

## 功能

- 配置界面：多代码库管理、端口、API Key、frp 服务器/token、TCP/STCP 模式
- 一键启动/停止，实时状态灯与日志；子进程崩溃自动重启（2s/5s/10s 退避）
- Serena/mcpo 就绪探测后再开放对外端口，避免启动竞态
- 动态生成 `frpc.toml`（含 PROXY protocol v2，支持 TCP/STCP）
- **诊断报告**：环境信息、uv/frpc 版本、组件健康探测（含延迟）、配置安全警告、
  最近错误抽取，一键导出 JSON
- **访问监控**：访客真实 IP、请求行、状态码、流量、耗时全部入库；界面展示
  访问记录 / 来源 TOP / 24h 统计，支持 IP 拉黑与解封
- **界面访问控制**：设置密码后启用 HTTP Basic Auth（浏览器自动弹登录框）
- **托盘常驻**：关闭窗口不退出，托盘 Show/Quit 管理

## 开发运行

```powershell
pip install -r requirements.txt
python -m app.main            # 打开桌面窗口（pywebview）
python -m app.main --headless # 无界面，浏览器访问 http://127.0.0.1:8300
```

源码运行需要：已安装 [uv](https://docs.astral.sh/uv/)（用于拉起 serena 和 mcpo）；
便携版 zip 无此要求（构建时已内嵌 uv 与 frpc）。

## 获取便携版 zip

**方式一（推荐）：GitHub Release 下载**

每次 `app/version.py` 的版本号变更被推送到 main,会自动构建并发布 Release,
在 [Releases](https://github.com/unknoweleven/codebridge/releases) 页面下载
`CodeBridge-portable-vX.Y.Z.zip` 即可。也可在
[Actions](https://github.com/unknoweleven/codebridge/actions) 手动触发
（Run workflow）,或推送 `v*` 标签构建。

**方式二（本地构建）**：在装有 Python 3.11+ 的 Windows 机器上执行 `./build.ps1`。

构建脚本会自动：下载 `frpc.exe` 和 `uv.exe` 到 `bundled/` → PyInstaller 冻结
Python 运行时和全部依赖 → 输出 **`CodeBridge-portable.zip`**。

最终用户拿到 zip 后解压运行 `CodeBridge.exe` 即可，**无需安装 Python、uv、frp 或任何依赖**。

## 杀毒软件报毒说明

- `frpc.exe` 是隧道工具,常被部分杀软判定为 `HackTool/Riskware`,对工具类别的
  惯例判定,从 frp 官方 Release 下载也一样;可用 [VirusTotal](https://www.virustotal.com)
  核对,检出仅少数几家且为 HackTool 类即可放心
- PyInstaller 打包的无签名 exe 可能被启发式误报为木马；如需根治,请配置代码签名证书
- 本仓库 zip 由 GitHub Actions 从公开源码在云端构建,供应链可审计；自己使用可在
  杀软中为程序目录添加信任区

## 安全注意

该能力包含"读写本地代码"，暴露公网务必：

- 设置强 `api_key`（mcpo 鉴权）
- 优先使用 STCP + secretKey，或 frps 侧启用 TLS
- 只信任自己的 frps 服务器

## 状态

原型阶段：配置管理、进程编排、REST API、Web/桌面界面、打包脚本已就绪；
托盘图标、开机自启（除安装器选项外）、多代码库管理尚未实现。
