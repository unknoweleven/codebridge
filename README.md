# CodeBridge

一个 Windows 桌面应用,把三个开源项目合成一个可配置的产品:**多个本地代码工程 × 多个 AI agent** 的统一接入层。

- [Serena](https://github.com/oraios/serena) — 基于 LSP 的语义检索/编辑 MCP 服务器(能力层)
- [mcpo](https://github.com/open-webui/mcpo) — 把 MCP 转成 REST/OpenAPI 网关(协议层)
- [frp](https://github.com/fatedier/frp) / [zrok](https://github.com/openziti/zrok) — 公网隧道(网络层,二选一,可插拔)

## 多工程模型(端口路由)

每个工程独立一条完整链路,双入口覆盖两类 agent:

```
                ┌─ MCP 入口(gw_mcp) ──→ [聚合 hub] ──→ Serena MCP(9121+i)
工程 i ── 网关 ──┤
                └─ REST 入口(gw_rest) ─→ mcpo(内部 8200+i)──→ [聚合 hub]
                          │
隧道层(机器级,可插拔)←──────┘   frp:单 frpc 进程,每工程两条 tcp proxy
                                      zrok:每工程两个 zrok2 share,输出公网 URL
```

- 能接入 MCP 的 agent → 用 **MCP 入口**(过访问网关到聚合 hub)
- 只能 HTTP 访问的 agent → 用 **REST 入口**(mcpo 自动生成 Swagger `/docs`)
- **聚合 hub 未启用时**两个入口都直连 Serena;启用后 MCP 入口 → hub、mcpo 上游 → hub
- **frp 是机器级传输层,与工程数量无关**:一个 frpc 进程,配置里含 N×2 条 proxy

### 端口表(第 i 个工程,自动分配,可改)

| 端口键 | 默认值 | 用途 |
|---|---|---|
| `serena` | 9121+i | Serena MCP(仅本机回环使用) |
| `mcpo_internal` | 8200+i | mcpo 内部端口(仅本机) |
| `gw_mcp` | 9201+i | **MCP 网关入口**(访问记录/拉黑) |
| `gw_rest` | 8123+i | **REST 网关入口**(访问记录/拉黑) |
| `hub` | 8400+i | 外部 MCP 聚合 hub(mcpo_internal+200,启用外部 MCP 时) |
| `remote_mcp` | 19201+i | frps 上的 MCP 远端端口 |
| `remote_rest` | 18123+i | frps 上的 REST 远端端口 |

调用链(隧道启用时):

```
frp:  远程 agent → frps:host:19201+i → frpc 隧道 → 访问网关(PROXY v2 真实 IP) → Serena / mcpo
zrok: 远程 agent → https://<token>.share.zrok.io → zrok2 share → 访问网关(XFF 真实 IP) → Serena / mcpo
```

## 功能

- **工程卡片界面**:每工程一张卡片,状态灯(Serena/mcpo/网关)、就绪徽章、
  MCP/REST/文档三个接入地址一键复制;添加/删除/启停/改端口/看日志;
  「测 MCP / 测 REST」按钮做真实探测(MCP 完整握手并数工具、REST 拉 openapi.json 并查文档页),
  Agent 须知里写了同样的自测命令与预期结果,agent 可自行验证入口可用
- **HTTP 反代网关**:访问网关按 HTTP 语义转发(重写 Host、逐请求鉴权),远程 MCP
  客户端经隧道直达 Serena 不再被 DNS-rebinding 防护拒绝(v0.4.x 的 421 已修复)
- **双入口统一鉴权**:设置 api_key 后 MCP 与 REST 入口都要求
  `Authorization: Bearer <api_key>`(或 `X-API-Key`),MCP 入口不再裸奔
- **配置生效语义**:改某工程只重启该工程;改隧道设置只同步 frpc/zrok;删工程自动停进程并同步隧道
- **端口自动分配与冲突校验**:本地端口与远端端口分开检查

### 外部 MCP 聚合(v0.6.29+)

除了 Serena 自带的工具,还可以把**任意其它 MCP server** 接进来,让同一个 agent 同时使用:

1. 界面「外部 MCP」面板 → 添加一个 MCP server:
   - **HTTP 型**:填 URL(如 `http://127.0.0.1:8511/mcp`)
   - **stdio 型**:填启动命令(如 `uvx mcp-server-time --local-timezone Asia/Shanghai`;
     `uvx` 开箱即用,`npx` 系需自行安装 Node.js)
   - **需要鉴权的外部源**:HTTP 型填「鉴权请求头」(每行一条 `Name: value`,如
     `Authorization: Bearer xxx`);stdio 型填「环境变量」(每行 `KEY=VALUE`,
     传给子进程)。**「测试」按钮和聚合 hub 都会带上它们**
   - **自签证书的内网 HTTPS 源**:勾选「跳过 HTTPS 证书校验」,
     「测试」和聚合 hub 都会跳过证书校验(逐源开关,默认仍严格校验)
2. 在工程的「设置」里勾选要接入的源 → 该工程的聚合 hub 自动带上它们
3. 命名规则:**Serena 工具保持原名**(`find_symbol` 等),外部工具自动加 `名字_` 前缀
   (如注册名 `time` 的工具变成 `time_get_current_time`),不会互相冲突
4. Agent 须知会自动列出该工程多出来的外部工具及前缀说明;体检条新增
   「外部 MCP」「外部 MCP hub 进程」两项

实现:每工程一个自动生成并托管的 [FastMCP](https://github.com/jlowin/fastmcp) 聚合进程,
代理(mount)Serena 与已勾选的外部源;注册表变化自动热重启受影响的运行中工程。

### 内置 OAuth 2.1 授权服务器(v0.6.33+,Gemini Apps 等)

除了工程 api_key(Bearer),MCP 公网入口现在还内置了一个**标准 OAuth 2.1 授权服务器**,
让只支持 OAuth 的客户端(如 **Gemini 应用「自定义应用」**)也能接入:

1. 设置弹窗 →「OAuth 客户端」→ 点「生成配对码」(形如 `XXXX-XXXX`,可随时换新)
2. 在 Gemini(或任意 OAuth 客户端)填入该工程的 MCP 公网 URL → 客户端自动完成
   发现(`/.well-known/oauth-authorization-server` / `oauth-protected-resource`)与
   **动态注册(DCR)**,注册出的客户端会出现在 CodeBridge 的客户端表里
3. 浏览器弹出**中文同意页**,输入配对码确认 → 授权码 + PKCE(S256)换取 token → 连接成功
4. 客户端可随时在表里**吊销**(存量 token 立即失效);refresh token 不轮换(Google 要求),
   配置里只存哈希

支持:发现元数据(RFC 8414/9728 + 401 `resource_metadata` 指针)、DCR、
授权码+PKCE、refresh_token、client_credentials(脚本型 agent)。
安全设计:同意页必须输配对码(防止公网上的陌生人自授权);签名密钥由工程 api_key 派生
(更换 api_key = 该工程所有 OAuth token 立即失效);客户端吊销即时生效。

- **默认客户端**:设置弹窗直接显示一对开箱即用的 `client_id` / `client_secret`
  (`codebridge-default` / 随机 secret),可复制、可一键换新(旧 secret 立即失效),
  供手动填写或脚本 agent 使用;不想用可以无视它,走 DCR 即可
- **旧功能不受影响**:api_key 的 `Authorization: Bearer <api_key>` 与 `X-API-Key` 用法照旧,
  两者可并存;OAuth 仅在 MCP 入口(9201/gw_mcp)启用,REST 入口不变
- **注意**:Gemini 连接需要工程开启公网隧道(zrok/frp);frp 使用自定义 https 域名时,
  发现元数据的 issuer 可能被判定为 http(边缘情况,如遇问题反馈)
- 授权码存内存,应用重启后进行中的授权流程需重新走一次同意页;已授权客户端凭 refresh token
  无需重新授权

### 隧道 provider 二选一

| | frp | zrok |
|---|---|---|
| 许可 | Apache-2.0,全开源 | Apache-2.0,全开源 |
| 需要 VPS | 需自备 frps | 官方 SaaS 免费,或完全自托管 |
| 远程入口 | 固定 IP:端口(remote_mcp/remote_rest) | 公网 HTTPS URL(启动后自动解析并显示) |
| 真实访客 IP | PROXY protocol v2 | X-Forwarded-For(网关仅信任回环对端的 XFF) |
| 多工程 | 单 frpc,N×2 条 proxy | 每工程 2 个 share 进程,随工程启停 |
| 稳定 URL | 天然固定 | 可选固定分享名(unique_names) |
| 注意 | frpc 可能被杀软误报 | SaaS 免费账户未验证时首次访问会显示防钓鱼页 |

两个 provider 同时启用会被配置校验拒绝。便携版 zip 已内含 `zrok2.exe` 以及**预装好的 Serena 与 mcpo 运行环境**(构建时安装进可搬迁的 `bundled/runtime`(便携 Python)+ `bundled/serena_pkg`、`bundled/mcpo_pkg`(依赖包目录),经 `bundled/entry_runner.py` 以相对路径启动,首次启动不再需要联网下载任何包,
这也是 zip 体积较大的主因);使用 zrok 只需在 zrok.io 注册获取账户 token 填入隧道设置。
- **诊断报告**:环境信息、uv/frpc 版本、每工程 4 项健康探测(含延迟)、配置安全警告、
  最近错误抽取,一键导出 JSON
- **访问监控**:每个请求记录时间、真实 IP(PROXY protocol v2)、请求行、状态码、流量、
  耗时,**按工程归因**(SQLite);界面可按工程筛选、拉黑/解封 IP、清空记录
- **进程守护**:子进程崩溃自动重启(2s/5s/10s 退避);进程树整体终止,无孤儿进程;
  Serena 以经典 `tools` 接口启动(21 个语义编辑工具,兼容所有 agent)
- **就绪探测**:Serena/mcpo 就绪后才开放网关端口,避免启动竞态
- **Serena 工具集按工程可配(context)**:每个工程可独立选择 Serena context——
  `claude-code`(默认,agent 自带文件/终端能力,Serena 只出 21 个语义工具)或
  `agent`(纯 HTTP agent 无本地工具,Serena 提供文件/终端/语义全套 28 个),以及其余
  官方 context;更换后仅重启该工程生效
- **Serena 高级配置(每工程)**:工程卡片 →「端口」→「Serena 高级配置」可设置——运行模式(mode,可叠加,如 one-shot)、
  工具执行超时(跑大套件测试时调大)、日志级别、Web 仪表盘开关、**只读模式**(read_only,移除全部编辑/写入/命令类
  工具,实测 claude-code 下 21 → 9 个纯检索工具)、**排除工具**(excluded_tools,按工程裁剪)、**忽略路径**
  (ignored_paths,大仓库/monorepo 必配)。后三项写入工程目录 `.serena/project.yml`(已有内容保留),首次保存会
  自动重启该工程一次使其生效;只读/排除工具仅对单工程模式 context(claude-code、ide、vscode 等)生效——
  `agent`/`chatgpt`/`codex` 允许切换工程,Serena 设计上忽略项目级工具裁剪
- **REST 文档全离线可用**:网关自动改写 mcpo 的 `/docs` 页面,bundled swagger-ui 资源本地直供
  (原版从 cdn.jsdelivr.net 拉取,国内经常整页空白)——`/docs` 与 `/openapi.json` 在本机、公网隧道均可用
- **Agent 接入须知(一键复制)**:工程卡片 →「Agent 须知」——按工程自动生成完整的 agent 交付文档
  (Markdown):全部入口 URL(本机/网关/公网隧道)+ 鉴权说明、本工程的 context 与工具数预期、只读/排除工具/
  忽略路径等能力边界、Serena shell 环境事实(uv 自组依赖、禁长驻进程、非交互)、推荐开发闭环;整段复制发给
  agent(或存进其系统提示词)即可开工,配置变更后自动更新
- **安全**:界面 HTTP Basic Auth(可选)、每工程独立 api_key(MCP/REST 双入口校验)、IP 拉黑
- **托盘常驻**:关闭窗口不退出,托盘 Show/Quit 管理

## 开发运行

```powershell
pip install -r requirements.txt
python -m app.main            # 打开桌面窗口(pywebview)
python -m app.main --headless # 无界面,浏览器访问 http://127.0.0.1:8300
```

源码运行需要已安装 [uv](https://docs.astral.sh/uv/)(用于拉起 serena 和 mcpo);
便携版 zip 无此要求(构建时已内嵌 uv 与 frpc)。

## 测试

```bash
python -m pytest tests -q                       # 101 项单测(配置/生成器/隧道 provider/share URL 解析/网关鉴权与 XFF/API/Serena 高级配置/Agent 须知)
python tests/e2e_multi_project.py               # 双工程真机 E2E(含模拟隧道 Host 的完整 MCP 握手)
FRP_DIR=<frp解压目录> python tests/e2e_tunnel.py # 真实 frps+frpc 隧道 E2E(全程回环,含 PROXY v2 真实 IP)
ZROK_TOKEN=<zrok账户token> python tests/e2e_zrok.py # 真实 zrok SaaS 公网 E2E(公网 URL MCP 握手 + Bearer + XFF;需 zrok2 在 PATH 或 ZROK_DIR)
```

## 故障排查(桌面窗口打不开时)

- **报 `Failed to resolve Python.Runtime.Loader.Initialize`**:下载的 zip 被 Windows 打上了
  Mark-of-the-Web 标记,拦住了 GUI 组件加载。v0.6.8 起启动时会自动清除本目录标记;若旧版本遇到,
  可在解压目录用 PowerShell 执行 `Get-ChildItem -Recurse | Unblock-File`,或解压前右键 zip →
  属性 → 勾选「解除锁定」
- **报 `Unable to configure formatter 'default'`**:v0.6.6 及以下的已知问题,升级即可
- **GUI 仍无法初始化**:v0.6.8 起会自动降级为浏览器模式(打开 http://127.0.0.1:8300),
  托盘图标常驻,功能不受影响

## 获取便携版 zip

**方式一(推荐):GitHub Release 下载**

每次 `app/version.py` 的版本号变更被推送到 main,会自动构建并发布 Release,
在 [Releases](https://github.com/unknoweleven/codebridge/releases) 页面下载
`CodeBridge-portable-vX.Y.Z.zip` 即可。也可在
[Actions](https://github.com/unknoweleven/codebridge/actions) 手动触发(Run workflow)。

**方式二(本地构建)**:在装有 Python 3.11+ 的 Windows 机器上执行 `./build.ps1`。

构建脚本会自动:下载 `frpc.exe`、`uv.exe`、`zrok2.exe` 到 `bundled/` → PyInstaller 冻结
Python 运行时和全部依赖 → 输出 **`CodeBridge-portable.zip`**。

最终用户拿到 zip 后解压运行 `CodeBridge.exe` 即可,**无需安装 Python、uv、frp、zrok 或任何依赖**。

## 升级(增量补丁)

已装好的 CodeBridge 升级不用重新下载 180MB 完整包:

- **界面内**:设置 → 软件更新 → 检查更新 → 一键升级。应用自动退出、应用补丁并重启,配置/入口/密钥全部保留。
- Release 附件里的 `CodeBridge-patch-<旧版>-to-<新版>.zip` 是增量补丁(只含变化的文件),`CodeBridge-manifest-<版本>.json` 是该版本全部文件的哈希清单;补丁按清单校验本地文件后才应用,发现安装目录被改动会中止并提示下载完整包。
- 含 Python 运行时更新的版本无法在线升级(补丁会提示),此时到 Release 页面下载完整 zip 覆盖即可。
- **手动覆盖完整 zip 时,不要直接解压到旧目录**——旧版残留文件可能与新版冲突(例如 0.6.40 的 `serena/dashboard.py` 残留会让新版 serena 启动即崩)。正确做法:退出应用 → 把安装目录里的 `config.yaml` 移出 → 删除安装目录 → 解压新 zip → `config.yaml` 放回。

补丁由 CI 自动生成:构建时对 dist 树做 SHA256 清单,与上一版 Release 的清单对比,只打包新增/变更文件(实现见 `packaging/make_patch.py`,应用逻辑在 `app/updater.py` + `packaging/update_helper.py`)。

## 杀毒软件报毒说明

- `frpc.exe` 是隧道工具,常被部分杀软判定为 `HackTool/Riskware`,对工具类别的
  惯例判定,从 frp 官方 Release 下载也一样;可用 [VirusTotal](https://www.virustotal.com)
  核对,检出仅少数几家且为 HackTool 类即可放心
- PyInstaller 打包的无签名 exe 可能被启发式误报为木马;如需根治,请配置代码签名证书
- 本仓库 zip 由 GitHub Actions 从公开源码在云端构建,供应链可审计;自己使用可在
  杀软中为程序目录添加信任区

## 安全注意

该能力包含"读写本地代码",暴露公网务必:

- 给每个工程设置强 `api_key`(设置后 MCP/REST 两个入口都会校验;MCP 客户端
  配置请求头 `Authorization: Bearer <api_key>` 即可)
- 使用自己可信的 frps 服务器,frps 侧启用 TLS 更佳;zrok 自托管可完全摆脱第三方
- 定期查看访问记录,异常 IP 及时拉黑
