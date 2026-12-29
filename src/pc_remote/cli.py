"""命令行入口：serve / pair / revoke / doctor / init。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import uvicorn

from .auth import OAuthStore
from .config import AppConfig, load_config
from .mcp_server import build_context, create_app
from .security import AuditLogger
from .tools.system import collect_doctor_report

# 源码仓库根目录（通过 uv 可编辑安装时始终指向项目根目录，便于全局命令定位配置）
_REPO_ROOT = Path(__file__).resolve().parents[2]

# 非可编辑安装（如 wheel / uv tool）缺少仓库根目录 config.example.toml 时的内嵌安全模板
_DEFAULT_CONFIG_TEMPLATE = """# pc-remote-mcp 配置文件
listen_host = "127.0.0.1"
listen_port = 18731

# 对外暴露的公网 HTTPS 源地址（不要带路径，不要带末尾斜杠）
public_url = "https://example.ts.net"

# 状态目录（保存 OAuth 令牌摘要、任务账本、审计日志、Chrome 桥接凭证）
# 安全规则：必须位于所有共享工作区目录之外！
state_dir = "state"

# 默认权限等级：read | write | project | full
access_level = "read"

denied_globs = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    "credentials.json",
    "secrets.json",
]

oauth_redirect_hosts = [
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
    "vertexaisearch.cloud.google.com",
]

allow_loopback_redirect = true

max_read_bytes = 524288
max_file_results = 200
max_search_matches = 200
job_retention_count = 200

desktop_overlay_enabled = true

# 扩展插件目录（可选，放入自定义 *.py 并实现 register_tools(registry, ctx)）
plugins_dir = "plugins"

# 允许 AI 访问的工作区（必须放在文件末尾，避免 TOML 将后续顶层配置吞入 [[workspaces]]）
[[workspaces]]
name = "demo"
path = "demo-workspace"
host = "local"
"""


def _configure_utf8_stdio() -> None:
    """在非 UTF-8 控制台/管道（如英文 Windows CP1252）下避免打印中文触发 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def discover_config_path(
    explicit: str | Path | None = None,
    *,
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> Path | None:
    """按优先级自动定位 config.toml：

    1. 显式传入的 --config / -c（即使不存在也直接返回，便于快速报错）；
    2. 环境变量 PC_REMOTE_CONFIG；
    3. 当前工作目录下的 config.toml；
    4. 项目仓库根目录下的 config.toml（支持全局命令在任意目录执行）；
    5. 均不存在时返回 None（回退到默认配置 + CLI 覆盖项）。
    """
    if explicit:
        return Path(explicit).expanduser()

    env_cfg = os.environ.get("PC_REMOTE_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()

    cwd_cfg = (cwd or Path.cwd()) / "config.toml"
    if cwd_cfg.is_file():
        return cwd_cfg

    root_cfg = (repo_root or _REPO_ROOT) / "config.toml"
    if root_cfg.is_file():
        return root_cfg

    return None


def _load_cfg_with_source(args: argparse.Namespace) -> tuple[AppConfig, Path | None]:
    cfg_path = discover_config_path(getattr(args, "config", None))
    overrides: dict[str, object] = {}
    for attr in ("listen_host", "listen_port", "public_url", "state_dir", "access_level", "workspace_root"):
        val = getattr(args, attr, None)
        if val is not None:
            overrides[attr] = val
    return load_config(cfg_path, **overrides), cfg_path


def _load_cfg_from_args(args: argparse.Namespace) -> AppConfig:
    cfg, _ = _load_cfg_with_source(args)
    return cfg


def cmd_init(args: argparse.Namespace) -> int:
    base = Path(args.dir).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    demo_ws = base / "demo-workspace"
    demo_ws.mkdir(parents=True, exist_ok=True)
    sample = demo_ws / "README.md"
    if not sample.exists():
        sample.write_text("# Demo Workspace\n\n这是供 pc-remote-mcp 首次调试使用的安全演示工作区。\n", encoding="utf-8")
    (base / "plugins").mkdir(parents=True, exist_ok=True)
    (base / "state").mkdir(parents=True, exist_ok=True)

    cfg_target = base / "config.toml"
    if not cfg_target.exists():
        example = _REPO_ROOT / "config.example.toml"
        if example.is_file():
            text = example.read_text(encoding="utf-8")
            text = text.replace("D:/gemini-mcp-remote", base.as_posix())
        else:
            text = _DEFAULT_CONFIG_TEMPLATE
        cfg_target.write_text(text, encoding="utf-8")
        print(f"已创建配置文件：{cfg_target}")
    else:
        print(f"配置文件已存在，未覆盖：{cfg_target}")
    print(f"演示工作区：{demo_ws}")
    return 0


def _build_uvicorn_log_config() -> dict[str, object]:
    """为 uvicorn 默认日志与访问日志补充本地时间戳，并在非 TTY 下关闭 ANSI 颜色。"""
    import copy
    from uvicorn.config import LOGGING_CONFIG

    cfg = copy.deepcopy(LOGGING_CONFIG)
    use_colors = bool(sys.stderr and getattr(sys.stderr, "isatty", lambda: False)())
    cfg["formatters"]["default"]["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
    cfg["formatters"]["default"]["datefmt"] = "%Y-%m-%d %H:%M:%S"
    cfg["formatters"]["default"]["use_colors"] = use_colors
    cfg["formatters"]["access"]["fmt"] = '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    cfg["formatters"]["access"]["datefmt"] = "%Y-%m-%d %H:%M:%S"
    cfg["formatters"]["access"]["use_colors"] = use_colors
    return cfg


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = _load_cfg_from_args(args)
    app = create_app(cfg, start_bridge=True)
    print(f"pc-remote-mcp 正在监听 http://{cfg.listen_host}:{cfg.listen_port}")
    print(f"公网 MCP 端点：{cfg.public_url}/mcp  (权限等级: {cfg.access_level})")
    print(f"状态目录：{cfg.state_dir}")
    print("提示：新开终端运行 `pc-remote pair` 生成 10 分钟一次性配对码。")
    uvicorn.run(
        app,
        host=cfg.listen_host,
        port=cfg.listen_port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1,::1",
        log_config=_build_uvicorn_log_config(),
    )
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_cfg_with_source(args)
    audit = AuditLogger(cfg.state_dir / "audit.jsonl")
    store = OAuthStore(cfg.state_dir, audit)
    code, exp = store.create_pairing_code(ttl_sec=int(args.ttl))
    exp_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp))
    print("=== 一次性授权配对码（请勿发给聊天机器人或陌生人）===")
    print(f"配对码：{code}")
    print(f"有效期至：{exp_str}（单次使用，连续输错 5 次自动作废）")
    if cfg_path is not None:
        print(f"配置文件：{cfg_path.resolve()}")
    print(f"状态目录：{cfg.state_dir}")
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_cfg_with_source(args)
    audit = AuditLogger(cfg.state_dir / "audit.jsonl")
    store = OAuthStore(cfg.state_dir, audit)
    count = store.revoke_all()
    print(f"已撤销全部授权令牌、授权码与配对码（共 {count} 条）。")
    if cfg_path is not None:
        print(f"配置文件：{cfg_path.resolve()}")
    print(f"状态目录：{cfg.state_dir}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _load_cfg_from_args(args)
    ctx = build_context(cfg)
    print(json.dumps(collect_doctor_report(ctx), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pc-remote", description="Windows 远程 MCP 网关")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="初始化配置、状态目录与安全演示工作区")
    p_init.add_argument("--dir", default=".")
    p_init.set_defaults(func=cmd_init)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--config",
            "-c",
            help="config.toml 路径（留空时自动按 PC_REMOTE_CONFIG > 当前目录 > 项目根目录查找）",
        )
        p.add_argument("--state-dir", dest="state_dir", help="覆盖 state_dir")
        p.add_argument("--public-url", dest="public_url", help="覆盖公网 HTTPS 地址")
        p.add_argument("--listen-host", dest="listen_host", help="默认 127.0.0.1")
        p.add_argument("--listen-port", dest="listen_port", type=int, help="默认 18731")
        p.add_argument("--access", dest="access_level", choices=["read", "write", "project", "full"])
        p.add_argument("--workspace", dest="workspace_root", help="临时追加一个工作区目录")

    p_serve = sub.add_parser("serve", help="启动本地 Streamable HTTP MCP + OAuth 网关")
    add_common(p_serve)
    p_serve.set_defaults(func=cmd_serve)

    p_pair = sub.add_parser("pair", help="生成 10 分钟有效的一次性 OAuth 配对码")
    add_common(p_pair)
    p_pair.add_argument("--ttl", type=int, default=600)
    p_pair.set_defaults(func=cmd_pair)

    p_revoke = sub.add_parser("revoke", help="立即撤销所有已发放的令牌与配对码")
    add_common(p_revoke)
    p_revoke.set_defaults(func=cmd_revoke)

    p_doc = sub.add_parser("doctor", help="输出本机能力自检 JSON")
    add_common(p_doc)
    p_doc.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
