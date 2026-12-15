"""启动入口：``python -m product_service``。"""

from __future__ import annotations

# argparse：解析 --host/--port/--config 等启动参数
import argparse
# asyncio：驱动 aiohttp 事件循环与启动协程
import asyncio
# socket：枚举本机局域网 IPv4 地址
# webbrowser：调用系统默认浏览器
import webbrowser
# Path：把 --config 参数转成路径
from pathlib import Path

# aiohttp 的 web 模块：AppRunner/TCPSite 负责监听端口
from aiohttp import web

# 包版本，用于 --version 和启动横幅
from . import __version__
# create_app：装配 aiohttp 应用（中间件、路由、生命周期）
from .app import create_app
# 配置加载与项目根目录
from .config import PROJECT_ROOT, AppConfig, load_config
# 动态网络：主机名与 .local 访问地址
from .keys import DISCOVERY
from .network import DiscoveryBroadcaster, fqdn, hostname, ipv4_interfaces

#它使用了 Python 内置的 argparse 标准库。它的核心作用是：让用户在终端启动程序时，可以通过附加参数（如 --port 8080）来动态控制程序的行为，而不用每次去修改源代码或配置文件。
def _parse_args() -> argparse.Namespace:
    """解析命令行参数；--config/--host/--port 覆盖配置，--no-browser 关闭自动开浏览器。"""
    #创建一个参数解析器实例，它会自动帮程序生成 -h / --help 帮助信息
    parser = argparse.ArgumentParser(
        # 程序名，显示在 --help 中
        #在帮助信息中强制指定程序名称为 product_service
        prog="product_service",
        # 帮助描述
        description="设备端应用产品服务层 + Web 控制台",
    )
    # 指定配置文件；为空时使用 config/app_config.json
    parser.add_argument("--config", type=str, default=None, help="配置文件路径（默认 config/app_config.json）")
    # 覆盖监听地址；例如 0.0.0.0 让局域网可访问
    parser.add_argument("--host", type=str, default=None, help="监听地址（覆盖配置）")
    # 覆盖监听端口
    parser.add_argument("--port", type=_valid_port, default=None, help="监听端口（覆盖配置）")
    # 服务启动后不自动打开浏览器（设备端常用）
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    # 端口被占用时直接失败，不尝试 candidate_ports
    parser.add_argument("--strict-port", action="store_true", help="端口被占用时直接失败，不尝试备用端口")
    # 打印版本后退出
    parser.add_argument("--version", action="version", version=f"product_service {__version__}")
    # 返回 argparse 解析结果
    #parse_args() 会自动读取系统接收到的命令行输入（底层即 sys.argv[1:]），按照上面定好的规则进行匹配、类型转换和校验。
    #最终把所有结果打包成一个 Namespace 对象返回。
    return parser.parse_args()


def _valid_port(value: str) -> int:
    """校验命令行端口，拒绝非法值，避免静默回退到其他端口。"""

    try:
        # 转成整数端口
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口必须是整数") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须位于 1 到 65535 之间")
    return port

#把“命令行指定的端口”和“配置文件里的备用端口”合并成一个干净、有序、合法的端口尝试列表，确保服务在启动时，如果首选端口被占用了，能顺着列表往后尝试，且保证列表绝对不为空。
#cfg: AppConfig：传入解析后的配置对象，里面包含配置文件（如 app_config.json）中的设置。
#requested: int | None：传入命令行指定的端口，如果用户没有指定，则为 None。
#返回值：list[int]：返回一个整数列表，表示最终要尝试绑定的端口号。
def _candidate_ports(cfg: AppConfig, requested: int | None) -> list[int]:
    """汇总显式端口与配置候选端口，去重并过滤非法值；全部非法时回退 18080。"""
    # 收集待尝试端口
    ports: list[int] = []
    # 命令行显式端口优先级最高
    if requested is not None:
        if isinstance(requested, bool) or not 1 <= requested <= 65535:
            raise ValueError(f"端口必须位于 1 到 65535 之间: {requested!r}")
        ports.append(requested)
    # 追加配置中的候选端口
    ports.extend(cfg.server.candidate_ports)
    # 已见过的端口，避免重复尝试
    #这里采用 seen 集合记录已见元素 + result 列表按原顺序收集 的经典算法
    seen: set[int] = set()
    # 过滤后的合法端口
    result: list[int] = []
    # 逐个检查端口范围与重复
    for port in ports:
        if port in seen or not (0 < port < 65536):
            continue
        # 标记已处理
        seen.add(port)
        # 加入结果
        result.append(port)
    # 至少保留 18080，避免空列表导致无法启动
    return result or [18080]


async def _serve(cfg: AppConfig, args: argparse.Namespace) -> None:
    """依次尝试候选端口启动 aiohttp 服务，打印访问地址并阻塞到退出；副作用是绑定端口、可能打开浏览器。"""
    # 命令行 --host 覆盖配置
    #命令行优先级最高：如果终端传入了 --host 或 --port，直接覆盖内存中的配置对象 cfg
    cfg.server.host = args.host or cfg.server.host
    # 命令行 --port 覆盖配置
    if args.port is not None:
        cfg.server.port = args.port
    # 只有未传 --no-browser 且配置允许时才自动打开浏览器
    cfg.server.open_browser = not args.no_browser and cfg.server.open_browser

    # strict-port 模式只试一个端口；否则尝试候选列表
    ports = [cfg.server.port] if args.strict_port else _candidate_ports(cfg, cfg.server.port)
    # 最终成功的 AppRunner
    #runner 这个变量在整个生命周期中，只允许存放两种类型的值——要么是 web.AppRunner 实例，要么是 None
    runner: web.AppRunner | None = None
    # 最终绑定的端口
    bound_port: int | None = None
    # 记录最后一次端口绑定错误
    last_error: OSError | None = None
    #cfg 是英文 Configuration（配置）的常用缩写
    # 按顺序尝试每个候选端口
    for port in ports:
        # 让 DiscoveryBroadcaster / 启动日志拿到真实尝试端口
        cfg.server.port = port
        # 每个候选端口都重新装配应用，避免复用失败实例
        app = create_app(cfg)
        # AppRunner 负责应用生命周期与信号处理
        candidate_runner = web.AppRunner(app, access_log=None)
        try:
            # 初始化应用（会触发 on_startup）
            await candidate_runner.setup()
            # 绑定指定地址和端口
            # site 持有监听器，启动后由 runner 管理
            site = web.TCPSite(candidate_runner, cfg.server.host, port)
            # 开始监听
            await site.start()
        except OSError as exc:
            # 记录错误，清理失败实例，继续尝试下一个端口
            last_error = exc
            await candidate_runner.cleanup()
            print(f"[WARN] 端口 {port} 不可用: {exc}")
            continue
        # 成功：保存 runner 和端口，退出循环
        runner = candidate_runner
        bound_port = port
        break

    # 所有候选端口都失败
    if runner is None or bound_port is None:
        # strict 模式直接退出，把错误暴露给运维
        if args.strict_port:
            raise SystemExit(f"指定的端口 {cfg.server.port} 无法绑定: {last_error}")
        # 非 strict 模式回退到系统分配端口（0）
        print("[WARN] 所有候选端口均不可用，回退到系统分配端口")
        # 系统分配端口前暂时关闭发现广播，绑定完成后再启动。
        # 暂存原发现开关，绑定后恢复
        discovery_enabled = cfg.network.discovery
        cfg.network.discovery = False
        # 重新装配应用
        app = create_app(cfg)
        # 新 runner
        runner = web.AppRunner(app, access_log=None)
        # 初始化应用
        await runner.setup()
        # 端口 0 表示由操作系统分配一个可用端口
        # site 持有监听器，启动后由 runner 管理
        site = web.TCPSite(runner, cfg.server.host, 0)
        # 开始监听
        await site.start()
        # 从 runner 地址中取实际端口
        bound_port = runner.addresses[0][1]
        cfg.server.port = bound_port
        cfg.network.discovery = discovery_enabled
        if discovery_enabled:
            # 发现广播器实例
            broadcaster = DiscoveryBroadcaster(cfg, port=cfg.network.discovery_port)
            broadcaster.start()
            app[DISCOVERY] = broadcaster

    # 把实际端口写回配置，供发现报文/日志使用
    cfg.server.port = bound_port
    # 监听地址形式的 URL（0.0.0.0 不能直接给浏览器访问）
    url = f"http://{cfg.server.host}:{bound_port}"
    # 是否只监听回环地址
    loopback = cfg.server.host in ("127.0.0.1", "localhost", "::1")
    # 本机访问地址：监听所有网卡时用 127.0.0.1
    local_url = url if loopback else f"http://127.0.0.1:{bound_port}"
    # 局域网访问地址列表；回环模式为空
    lan_addresses = [] if loopback else _lan_addresses(bound_port)
    # 启动横幅
    print("=" * 68)
    print(f" 设备端应用产品服务层  v{__version__}")
    print(f" Web 控制台: {local_url}")
    # mDNS 主机名地址，IP 变化时仍可访问
    print(f" 主机名访问: http://{fqdn(cfg.network.hostname)}:{bound_port}")
    # 逐个打印局域网地址
    for item in lan_addresses:
        print(f" 局域网访问: {item}")
    # 当前设备主机名
    print(f" 设备主机名: {hostname(cfg.network.hostname)}")
    # 媒体/数据库/日志根目录
    print(f" 存储目录  : {cfg.storage_root}")
    # 工程文档目录
    print(f" 工程文档  : {PROJECT_ROOT / 'docs'}")
    # 默认演示账户提示
    print(" 演示账户  : user / 123456   (普通用户)")
    print("             dev  / dev123456 (开发人员)")
    # 监听所有网卡时给出安全提醒
    if not loopback:
        print(" [安全提示] 当前监听所有网卡，请立即修改默认密码并配置防火墙")
    else:
        print(" 生产部署请修改 config/users.json 中的默认账户密码")
    print("=" * 68)

    # 需要自动打开浏览器时延迟 1 秒，等服务完成启动
    if cfg.server.open_browser:
        asyncio.get_running_loop().call_later(1.0, _open_browser, local_url)

    try:
        # 永久等待；Ctrl+C/信号触发退出
        await asyncio.Event().wait()
    finally:
        # 关闭 HTTP 监听、应用生命周期与后台任务
        await runner.cleanup()


def _open_browser(url: str) -> None:
    """在定时器线程中打开默认浏览器；异常静默，避免影响服务启动。"""
    try:
        # 调用系统默认浏览器；失败不影响服务
        webbrowser.open(url)
    except Exception:
        pass


def _lan_addresses(port: int) -> list[str]:
    """列出可用于局域网访问的本机 IPv4 地址（尽力而为，不阻塞启动）。"""

    # 去重后的 IPv4 集合
    ips: set[str] = {item.address for item in ipv4_interfaces()}
    # 转成浏览器可直接点击的 URL，按 IP 排序保证输出稳定
    return [f"http://{ip}:{port}" for ip in sorted(ips)]


def main() -> None:
    """进程入口：加载配置并运行 _serve，Ctrl+C 时打印停止提示。"""
    # 解析命令行
    args = _parse_args()
    # --config 指定时使用该路径，否则 load_config 用默认配置
    cfg = load_config(Path(args.config) if args.config else None)
    try:
        # 启动事件循环，运行服务直到退出
        asyncio.run(_serve(cfg, args))
    except KeyboardInterrupt:
        # 用户 Ctrl+C 的正常退出路径
        print("\n已停止。")


if __name__ == "__main__":
    # 直接执行模块时启动
    main()
