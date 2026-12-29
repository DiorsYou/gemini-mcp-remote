"""配置加载、校验与权限层级定义。"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

AccessLevel = Literal["read", "write", "project", "full"]

ACCESS_ORDER: dict[str, int] = {
    "read": 1,
    "write": 2,
    "project": 3,
    "full": 4,
}

DEFAULT_DENIED_GLOBS: list[str] = [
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

DEFAULT_REDIRECT_HOSTS: list[str] = [
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
    "vertexaisearch.cloud.google.com",
]


def has_access(current: str, required: str) -> bool:
    """判断当前权限等级是否覆盖目标工具所需等级。"""
    return ACCESS_ORDER.get(current, 0) >= ACCESS_ORDER.get(required, 99)


def is_loopback_host(host: str) -> bool:
    """强制判断监听地址是否为本机回环地址，防止误暴露裸 HTTP 到局域网/公网。"""
    clean = host.strip().strip("[]").lower()
    if clean == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def allowed_hostnames(config: "AppConfig") -> set[str]:
    """返回允许出现在 HTTP Host 请求头中的主机名集合（防 DNS Rebinding）。"""
    names = {"127.0.0.1", "localhost", "::1"}
    parsed = urlparse(config.public_url)
    if parsed.hostname:
        names.add(parsed.hostname.lower())
    return names


_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    labels = host.split(".")
    return all(bool(_HOSTNAME_LABEL_RE.fullmatch(label)) for label in labels)


def normalize_public_url(url: str) -> str:
    """校验并标准化公网 HTTPS 源地址（不带路径/查询参数/末尾斜杠）。"""
    raw = (url or "").strip().rstrip("/")
    if not raw or len(raw) > 2048:
        raise ValueError(f"public_url 非法: {url!r}")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw) or any(ch in raw for ch in ("\\", "<", ">", '"', "'", "`", "@")):
        raise ValueError(f"public_url 包含非法字符: {url!r}")
    parsed = urlparse(raw)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"public_url 必须是 https:// 地址: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"public_url 不能包含用户信息: {url!r}")
    host = (parsed.hostname or "").lower()
    if not _is_valid_hostname(host):
        raise ValueError(f"public_url 主机名非法: {url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"public_url 端口非法: {url!r}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"public_url 端口越界: {url!r}")
    # 仅允许本机回环地址在单元测试/本地调试中使用 http
    if parsed.scheme == "http" and not is_loopback_host(host):
        raise ValueError(f"非本机地址必须使用 https://: {url!r}")
    if not parsed.netloc or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"public_url 只能包含协议、主机和可选端口，不能带路径: {url!r}")
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    return f"{parsed.scheme}://{netloc}"


def is_path_within(child: Path, parent: Path) -> bool:
    """判断 child 是否位于 parent 目录内（基于 resolve 后的绝对路径）。"""
    c = child.resolve()
    p = parent.resolve()
    try:
        c.relative_to(p)
        return True
    except ValueError:
        return False


@dataclass
class WorkspaceConfig:
    """单个受管工作区配置（预留 host 字段以支持后续多机扩展）。"""

    name: str
    path: Path
    host: str = "local"

    def normalized(self) -> "WorkspaceConfig":
        return WorkspaceConfig(name=self.name.strip(), path=self.path.resolve(), host=self.host.strip() or "local")


@dataclass
class AppConfig:
    """应用全局配置。"""

    listen_host: str = "127.0.0.1"
    listen_port: int = 18731
    public_url: str = "http://127.0.0.1:18731"
    state_dir: Path = Path("state")
    access_level: AccessLevel = "read"
    workspaces: list[WorkspaceConfig] = field(default_factory=list)
    denied_globs: list[str] = field(default_factory=lambda: list(DEFAULT_DENIED_GLOBS))
    oauth_redirect_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_REDIRECT_HOSTS))
    allow_loopback_redirect: bool = True
    max_read_bytes: int = 524_288
    max_file_results: int = 200
    max_search_matches: int = 200
    job_retention_count: int = 200
    desktop_overlay_enabled: bool = True
    plugins_dir: Path | None = None
    allow_sensitive_reads: bool = False

    def validate(self) -> None:
        if not is_loopback_host(self.listen_host):
            raise ValueError(f"出于安全考虑，网关强制仅监听回环地址（127.0.0.1/::1），收到: {self.listen_host!r}")
        if not (1 <= self.listen_port <= 65535):
            raise ValueError(f"listen_port 非法: {self.listen_port}")
        if self.access_level not in ACCESS_ORDER:
            raise ValueError(f"access_level 必须是 {list(ACCESS_ORDER)} 之一，收到: {self.access_level!r}")
        self.public_url = normalize_public_url(self.public_url)
        self.state_dir = self.state_dir.resolve()
        self.workspaces = [ws.normalized() for ws in self.workspaces]
        if self.plugins_dir is not None:
            self.plugins_dir = self.plugins_dir.resolve()

        names: set[str] = set()
        for ws in self.workspaces:
            if not ws.name:
                raise ValueError("工作区 name 不能为空")
            if ws.name in names:
                raise ValueError(f"工作区名称重复: {ws.name}")
            names.add(ws.name)
            # 严禁状态目录（含 OAuth 摘要与桥接密钥）或插件目录落在任何共享工作区内，也不允许反过来包住
            if is_path_within(self.state_dir, ws.path) or is_path_within(ws.path, self.state_dir):
                raise ValueError(
                    f"安全冲突：state_dir ({self.state_dir}) 不能与工作区 ({ws.path}) 互相包含"
                )
            if self.plugins_dir is not None and (
                is_path_within(self.plugins_dir, ws.path) or is_path_within(ws.path, self.plugins_dir)
            ):
                raise ValueError(
                    f"安全冲突：plugins_dir ({self.plugins_dir}) 不能与工作区 ({ws.path}) 互相包含"
                )


def load_config(config_path: Path | None = None, **overrides: object) -> AppConfig:
    """从 TOML 文件加载配置并合并 CLI 覆盖项。"""
    data: dict[str, object] = {}
    base_dir = Path.cwd()
    if config_path is not None:
        resolved = config_path.resolve()
        base_dir = resolved.parent
        with resolved.open("rb") as fh:
            data = tomllib.load(fh)

    def resolve_path(raw: object, default: Path) -> Path:
        if raw is None:
            return default
        p = Path(str(raw)).expanduser()
        return p if p.is_absolute() else (base_dir / p)

    ws_list: list[WorkspaceConfig] = []
    raw_ws = data.get("workspaces")
    if isinstance(raw_ws, list):
        for item in raw_ws:
            if isinstance(item, dict) and "name" in item and "path" in item:
                ws_list.append(
                    WorkspaceConfig(
                        name=str(item["name"]),
                        path=resolve_path(item["path"], base_dir),
                        host=str(item.get("host", "local")),
                    )
                )

    cfg = AppConfig(
        listen_host=str(overrides.get("listen_host") or data.get("listen_host", "127.0.0.1")),
        listen_port=int(overrides.get("listen_port") or data.get("listen_port", 18731)),
        public_url=str(overrides.get("public_url") or data.get("public_url", "http://127.0.0.1:18731")),
        state_dir=resolve_path(overrides.get("state_dir") or data.get("state_dir"), base_dir / "state"),
        access_level=str(overrides.get("access_level") or data.get("access_level", "read")),  # type: ignore[arg-type]
        workspaces=ws_list,
        denied_globs=list(data.get("denied_globs", DEFAULT_DENIED_GLOBS)),  # type: ignore[arg-type]
        oauth_redirect_hosts=list(data.get("oauth_redirect_hosts", DEFAULT_REDIRECT_HOSTS)),  # type: ignore[arg-type]
        allow_loopback_redirect=bool(data.get("allow_loopback_redirect", True)),
        max_read_bytes=int(data.get("max_read_bytes", 524_288)),
        max_file_results=int(data.get("max_file_results", 200)),
        max_search_matches=int(data.get("max_search_matches", 200)),
        job_retention_count=int(data.get("job_retention_count", 200)),
        desktop_overlay_enabled=bool(data.get("desktop_overlay_enabled", True)),
        plugins_dir=(
            resolve_path(data["plugins_dir"], base_dir / "plugins") if data.get("plugins_dir") else None
        ),
        allow_sensitive_reads=bool(data.get("allow_sensitive_reads", False)),
    )
    extra_root = overrides.get("workspace_root")
    if extra_root:
        root_path = Path(str(extra_root)).expanduser().resolve()
        if not any(ws.path.resolve() == root_path for ws in cfg.workspaces):
            name = root_path.name or "default"
            if any(ws.name == name for ws in cfg.workspaces):
                name = "cli-root"
            cfg.workspaces.insert(0, WorkspaceConfig(name=name, path=root_path))

    cfg.validate()
    return cfg
