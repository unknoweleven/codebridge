"""Generate a per-project "agent onboarding briefing" (Markdown).

One click in the UI copies everything an AI agent needs to know before
developing through CodeBridge: entry URLs + auth, what its toolset looks
like, the sandbox facts of Serena's shell, and the recommended workflow.
"""
from __future__ import annotations

from . import generators
from .generators import tunnel_provider
from .probe import is_zrok_public

# expected exposed-tool counts, measured on real Serena (v2.1.x)
CONTEXT_TOOL_COUNTS = {"claude-code": 21, "agent": 28}

_SINGLE_PROJECT_CONTEXTS = (
    "claude-code", "ide", "vscode", "antigravity", "codebuddy", "copilot-cli",
    "grok", "jb-ai-assistant", "jb-copilot-plugin", "junie", "zcode",
)


def _entries(cfg: dict, project: dict, endpoints: dict) -> list[tuple[str, str, str]]:
    """(purpose, url, auth) rows for the briefing table.

    Public tunnel entries come first (remote agents need them most); local
    entries always follow. When a tunnel provider is enabled but its public
    address is not resolved yet, we say so explicitly instead of silently
    omitting it."""
    ports = project["ports"]
    rows: list[tuple[str, str, str]] = []
    # tunnel_pending means "tunnel enabled but no public URL yet": the local
    # address in the endpoints dict is a FALLBACK, never a public entrance.
    # Without this check the briefing labeled 127.0.0.1:9201 as "公网入口(zrok
    # 隧道)" while the share was still down -- exactly the misleading state
    # users reported ("须知里也是 127.0.0.1").
    has_public = bool(endpoints.get("via_tunnel") and endpoints.get("mcp")
                      and not endpoints.get("tunnel_pending"))
    provider = tunnel_provider(cfg)
    if provider == "zrok":
        if has_public:
            rows.append(("MCP 公网入口(zrok 隧道)", endpoints["mcp"], "Bearer"))
            rows.append(("REST 公网入口(zrok 隧道, 文档在 /docs)",
                         endpoints["rest"], "Bearer"))
        else:
            rows.append(("zrok 公网入口(已启用, 地址未就绪 —— 请确认隧道已启动、本工程已开启;"
                         "分享建立后重新获取本须知)", "(等待分享 URL)", "-"))
    elif provider == "cloudflare":
        if has_public:
            rows.append(("MCP 公网入口(Cloudflare 隧道)", endpoints["mcp"], "Bearer"))
            rows.append(("REST 公网入口(Cloudflare 隧道, 文档在 /docs)",
                         endpoints["rest"], "Bearer"))
        else:
            rows.append(("Cloudflare 公网入口(已启用, 地址未就绪 —— 设置页查看隧道自检;"
                         "隧道就绪后重新获取本须知)", "(等待隧道就绪)", "-"))
    elif provider == "frp" and has_public:
        rows.append(("MCP 公网入口(frp 隧道)", endpoints["mcp"], "Bearer"))
        rows.append(("REST 公网入口(frp 隧道, 文档在 /docs)",
                     endpoints["rest"], "Bearer"))
    rows += [
        ("MCP 直连(本机/局域网, 无鉴权)",
         f"http://127.0.0.1:{ports['serena']}/mcp", "无"),
        ("MCP 网关(本机, 带鉴权+访问记录)",
         f"http://127.0.0.1:{ports['gw_mcp']}/mcp", "Bearer"),
        ("REST 网关(本机, API 文档在 /docs)",
         f"http://127.0.0.1:{ports['gw_rest']} (文档: http://127.0.0.1:{ports['gw_rest']}/docs)",
         "Bearer"),
    ]
    return rows


def build_briefing(cfg: dict, project: dict, endpoints: dict) -> str:
    name = project.get("name", "")
    ctx = project.get("serena_context") or "claude-code"
    api_key = project.get("api_key", "")
    read_only = bool(project.get("serena_read_only"))
    excluded = project.get("serena_excluded_tools") or []
    ignored = project.get("serena_ignored_paths") or []
    mode = (project.get("serena_mode") or "").strip()
    timeout = project.get("serena_tool_timeout")
    status = project.get("status") or {}
    running = bool(status.get("serena") or status.get("ready", {}).get("serena"))

    lines: list[str] = []
    add = lines.append
    add(f"# CodeBridge Agent 接入须知 — 工程「{name}」")
    add("")
    add("> 本文档由 CodeBridge 自动生成;按顺序读完即可开工。")

    add("")
    add("## 1. 连接入口")
    add("")
    add("| 用途 | URL | 鉴权 |")
    add("|---|---|---|")
    for purpose, url, auth in _entries(cfg, project, endpoints):
        add(f"| {purpose} | `{url}` | {auth} |")
    add("")
    add("协议说明:MCP 入口为 **Streamable HTTP**,路径 `/mcp`,标准 initialize 握手;")
    add("局域网设备访问本机入口时,把 `127.0.0.1` 换成本机的局域网 IP。")
    add("REST 入口由 mcpo 自动生成,浏览器打开 `/docs` 可看全部 API。")
    add("推荐:能连 MCP 的 agent 用 MCP 入口;只能 HTTP 的 agent 用 REST 入口。")
    if tunnel_provider(cfg) == "zrok" and endpoints.get("via_tunnel"):
        add("")
        add("**zrok 公网入口必读**:zrok 免费账户的公网分享首次被访问时可能弹出防钓鱼确认页。"
            "浏览器访问的话点一次确认即可;程序化访问(agent/curl)只要带上请求头 "
            "`skip_zrok_interstitial: 1` 就会直接放行,不会遇到确认页。")
    if tunnel_provider(cfg) is None:
        add("")
        add("ℹ️ 目前没有公网入口:上面的地址只有本机和同一局域网里的设备能连。"
            "要远程访问——在 CodeBridge 界面「隧道」区启用 zrok 并填 account token"
            "(zrok.io 控制台免费获取;或改用自备 frps 服务器的 frp)。"
            "隧道跑起来后重新获取本须知,公网地址会出现在表格最上面。")
    if api_key:
        add("")
        add(f"**鉴权(本工程 api_key:`{api_key}`)**:网关与公网入口请求头二选一 ——")
        add("")
        add("```")
        add(f"Authorization: Bearer {api_key}")
        add(f"X-API-Key: {api_key}")
        add("```")
        add("")
        add("⚠️ 本文档包含明文密钥:只发给你的 agent,不要公开张贴;泄露后请在 CodeBridge 界面更换 api_key。")
        add("")
        add("**OAuth 方式接入(仅 MCP 入口)**:本入口内置 OAuth 2.1 授权服务器,"
            "支持动态客户端注册(DCR)与授权码 + PKCE(S256),适合 Gemini Apps 等"
            "只支持 OAuth 的客户端 ——")
        add("")
        add("```")
        add("发现:  GET  /.well-known/oauth-authorization-server")
        add("注册:  POST /register   (DCR,自动获得 client_id/client_secret)")
        add("授权:  GET  /authorize   (浏览器要求输入 CodeBridge 设置中显示的配对码)")
        add("换票:  POST /token       (authorization_code / refresh_token / client_credentials)")
        add("```")
        add("")
        mcp_url = endpoints.get("mcp") or ""
        if mcp_url:
            add("自测可用(复制整行执行;开始干活前先跑一遍确认钥匙与地址都对):")
            body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
            add("```")
            interstitial = ("-H 'skip_zrok_interstitial: 1' "
                            if tunnel_provider(cfg) == "zrok" and is_zrok_public(mcp_url)
                            else "")
            add(f"curl -X POST {mcp_url} -H 'Content-Type: application/json' "
                "-H 'Accept: application/json, text/event-stream' "
                f"{interstitial}-H 'Authorization: Bearer {api_key}' -d '{body}'")
            add("```")
            add('预期:HTTP 200,返回体里含 `"result"`(serverInfo 能看到 serena)。'
                "拿到它之后再发 `tools/list`(带上响应头里的 mcp-session-id)列出你的工具。")
        rest_url = endpoints.get("rest") or ""
        if rest_url:
            add("")
            add("REST 自测(只能 HTTP 的 agent 用这个):")
            add("```")
            interstitial = ("-H 'skip_zrok_interstitial: 1' "
                            if tunnel_provider(cfg) == "zrok" and is_zrok_public(rest_url)
                            else "")
            add(f"curl -s {interstitial}-H 'Authorization: Bearer {api_key}' {rest_url}/openapi.json")
            add("```")
            add('预期:返回 JSON,含 `"paths"`;浏览器打开 '
                f'{endpoints.get("docs") or rest_url + "/docs"} 能看到 API 文档页。')
        add("")
        add("验证不便时,CodeBridge 界面卡片上的「测 MCP / 测 REST」按钮跑的就是同样的探测。")
    else:
        add("")
        add("⚠️ 本工程未设置 api_key:任何能连到这些入口的 agent 都可以访问。")
        add("如果用了公网隧道,请让主人在 CodeBridge 界面给工程设置 api_key。")

    add("")
    add("## 2. 本工程的 Serena 配置(你的能力边界)")
    add("")
    expect = CONTEXT_TOOL_COUNTS.get(ctx)
    ctx_note = f"约 {expect} 个工具" if expect else "工具数以 tools/list 实测为准"
    add(f"- **context**: `{ctx}`({ctx_note};先 `tools/list` 探明自己有什么,不要猜)")
    if read_only:
        add("- **只读模式已开启**:没有任何编辑/写入/命令类工具,你只能检索与分析,改代码请走别的通道")
    if excluded:
        add(f"- **被排除的工具**: {', '.join(excluded)}(不在 tools/list 里,别尝试调用)")
    if ignored:
        add(f"- **忽略路径**: {', '.join(ignored)}(这些目录语义索引覆盖不到,搜不到≠不存在)")
    if mode:
        add(f"- **运行模式**: {mode}")
    if timeout:
        add(f"- **工具执行超时**: {timeout} 秒/次")
    if not _single(ctx) and (read_only or excluded):
        add(f"- 注意:`{ctx}` context 允许切换工程,Serena 设计上不应用项目级工具裁剪;"
            f"如需强制只读,请让主人把 context 换成 claude-code 等")

    ext_sources = generators.project_mcp_sources(cfg, project)
    if ext_sources:
        add("")
        add("### 外部 MCP 工具(除 Serena 外你还拥有的能力)")
        add("")
        for src in ext_sources:
            ns = src.get("namespace") or ""
            label = src.get("name") or ns
            origin = "远程服务" if src.get("transport") == "http" else "本地子进程"
            desc = (src.get("description") or "").strip()
            lead = f"{desc}——" if desc else ""
            add(f"- **{ns}_\\***:{lead}来自外部 MCP「{label}」({origin})——"
                f"工具名以 `{ns}_` 开头,如 `{ns}_<工具名>`")
        add("- Serena 自身工具名**没有前缀**(find_symbol 等保持原名);"
            "以 `tools/list` 实测为准,不要猜工具名")

    add("")
    add("## 3. Shell 环境事实(不知道会白折腾)")
    add("")
    add("1. `execute_shell_command` 运行在 **Serena 的 uvx venv**:只有 Python 标准库,"
        "没有 pytest/requests 等第三方包;`python3 -m pytest` 会直接失败")
    add("2. **装依赖的唯一可靠姿势**:`uv run --with pytest python -m pytest tests -q`;"
        "`--with` 可叠加(`uv run --with fastapi --with httpx ...`),数秒内自动就位")
    add("3. shell 工具**没有 timeout/env 参数**:长测试实测可跑 200 秒以上;"
        "但**严禁起长驻进程**(dev server / watcher)——会话结束后进程会被收走且你收不到输出")
    add("4. **非交互**:不能跑任何需要 stdin 交互的命令(如 `git rebase -i`、需要确认的安装器)")

    add("")
    add("## 4. 开发闭环(推荐工具链)")
    add("")
    add("```")
    add("tools/list 探明工具 → list_dir / get_symbols_overview 建立代码地图")
    add("→ find_symbol 精确定位 → replace_symbol_body / insert_* 语义编辑(勿全文重写)")
    add("→ find_referencing_symbols 查影响面 → get_diagnostics_for_file 验证")
    add("→ uv run --with ... 跑测试 → write_memory 沉淀经验(下次接手不用重摸)")
    add("```")
    add("")
    add("核心原则:**优先语义工具而非文本搜索/整文件替换**;每次编辑后必看诊断;"
        "有 write_memory 就把构建/测试命令记下来。")

    add("")
    add(f"## 5. 状态")
    add("")
    add(f"- Serena: {'运行中 ✅' if running else '未运行(请让主人在 CodeBridge 界面启动工程)'}")
    add(f"- 生成时间: 由 CodeBridge 按当前配置即时生成,配置变更后请重新获取")
    return "\n".join(lines) + "\n"


def build_entry_briefing(cfg: dict, entry: dict, project: dict | None,
                         endpoints: dict) -> str:
    """Per-ENTRY briefing: same skeleton as the project briefing, but the
    addresses and credentials are the ENTRY's and the header names the
    entry->project pairing. Regenerated live: after a hot pairing switch the
    next fetch already describes the new backend (agents are told to
    re-fetch when the pairing changes)."""
    entry_name = entry.get("name", "")
    pname = (project or {}).get("name") or entry.get("project") or ""
    if not pname:
        return (
            f"# CodeBridge Agent 接入须知 — 入口「{entry_name}」\n\n"
            "> ⚠️ 该入口尚未配对工程 —— 请主人先在 CodeBridge 的「入口」面板"
            "为它选择后端工程,再重新获取本须知。\n")
    if project is None:
        # the paired project vanished from the config (out-of-band edit):
        # self-report instead of crashing with dict(None)
        return (
            f"# CodeBridge Agent 接入须知 — 入口「{entry_name}」\n\n"
            f"> ⚠️ 该入口配对的工程「{pname}」已不存在 —— "
            "请主人在 CodeBridge 的「入口」面板为它重新配对,"
            "再重新获取本须知。\n")
    enriched = dict(project)
    enriched["api_key"] = entry.get("api_key", "")
    text = build_briefing(cfg, enriched, endpoints)
    lines = text.split("\n")
    if lines and lines[0].startswith("# "):
        lines[0] = f"# CodeBridge Agent 接入须知 — 入口「{entry_name}」→ 工程「{pname}」"
    # insert the hot-pairing note right after the docintro line
    for i, ln in enumerate(lines):
        if ln.startswith("> 本文档由 CodeBridge 自动生成"):
            lines.insert(i + 1,
                         "> 入口与工程是热配对:入口地址/密钥/OAuth 永远不变,"
                         "后端工程可随时切换;切换后正在进行的 MCP 会话需要"
                         "重新 initialize,本须知内容也会变,请重新获取。")
            break
    return "\n".join(lines) + "\n"


def _single(ctx: str) -> bool:
    return ctx in _SINGLE_PROJECT_CONTEXTS
