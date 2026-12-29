"""命令行入口。

用法（python -m fathom <子命令>）：
  scan       执行一次扫描 + 生成日报 + 清理旧快照（launchd 每日调用）
  report     对比最近两个快照，输出 Markdown 到 stdout
  bigfiles   近期大文件 / 当前最大文件清单（stdout）
  status     状态总览
  serve      启动 Web 服务（launchd 常驻）
  install    安装 launchd 定时任务与常驻 Web 服务
  uninstall  卸载 launchd 任务
  upgrade-prepare   升级协调①-④：停写→旧 helper 退出→一致备份→journal（ISS-040C，
                    由桌面壳 updater_install 经冻结 helper 调用）
  upgrade-rollback  失败回滚：journal 清除、旧 helper 状态恢复（进程重启归壳）
  upgrade-finalize  成功收尾：清除升级 journal（候选清空由壳完成）
  upgrade-detect    半升级态检测（030A detect_upgrade_state 语义生产化）

版本与身份（ISS-029 G3）：``--version`` 输出单行 JSON 含 service/version/
protocol_version/python/machine/exe，应用壳以此做启动前握手。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import (
    SERVICE_IDENTITY,
    __protocol_version__,
    __version__,
    bigfiles,
    config,
    db,
    launchd,
    reports,
    scan_coordinator,
    upgrade,
)
# G1：对象导入位于 cmd_serve 内部（延迟导入），原因有二：
#  1. PyInstaller 静态分析仍可跟踪 from . import api；
#  2. api.app 在 import 时会按当时 config 挂载静态目录，延迟导入可确保
#     config.configure(...) 已被 main() 调用后再加载 api.app，使
#     frontend mount 跟随 CLI/resource-dir 覆盖，而不是父进程环境默认值。



def _last_measured_du_seconds(root: Path) -> float | None:
    """只读查询同一 root 上次成功快照的 du_seconds；无有效记录返回 None。

    只服务扫描开场提示（ISS-062），绝不影响扫描本身：库不存在、表缺失、
    读失败、du_seconds 缺失或非正数一律按「无实测记录」处理，不编造时长。
    以 mode=ro 只读打开，不建库、不触发迁移、不写任何数据。
    """
    try:
        uri = f"{Path(config.DB_PATH).as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            row = conn.execute(
                "SELECT du_seconds FROM snapshots WHERE root = ? ORDER BY id DESC LIMIT 1",
                (str(root),),
            ).fetchone()
        finally:
            conn.close()
        if row is None or row[0] is None:
            return None
        seconds = float(row[0])
        # 库中现存 inf/nan 时 int(minutes+0.5) 会 OverflowError；按 ISS-063 卫生波
        # 把守卫同时收紧到 isfinite（产品唯一写路径是 scanner 实测墙钟，本不应写入
        # inf/nan；此处只兜底不改变正常行为）。
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    except Exception:  # noqa: BLE001 - 提示逻辑绝不让扫描失败
        return None


def _scan_duration_hint(root: Path) -> str:
    """拼开场提示的时间段文案；分钟数取整，不足 1 分钟如实标注。"""
    limit_note = (
        f"本次安全时限 {config.DU_TIMEOUT_S:g} 秒，可用 FATHOM_DU_TIMEOUT_S 调整"
    )
    seconds = _last_measured_du_seconds(root)
    if seconds is None:
        return f"首次或无实测记录；{limit_note}"
    minutes = seconds / 60
    if minutes < 1:
        return f"上次实测 du 不到 1 分钟；{limit_note}"
    return f"上次实测 du 约 {int(minutes + 0.5)} 分钟；{limit_note}"


def _round_duration_hint(scopes: list[scan_coordinator.ScopeSpec]) -> str:
    """多范围开场提示：逐范围时限如实说明，**不**给「本轮共需 X 分钟」。

    成员是在不同时刻、逐个采的，把各范围实测拼成一个整轮预估就是伪造
    一个原子时点（同 ISS-154 轮次报告的诚实性约束）。因此这里只报「每个
    范围」的安全时限，以及**已有实测记录里最慢的那个**范围的上次实测——
    那是对单个范围的真实陈述，不是整轮总量。
    """
    limit_note = (
        f"每范围安全时限 {config.DU_TIMEOUT_S:g} 秒，"
        f"可用 FATHOM_DU_TIMEOUT_S 调整"
    )
    measured = [
        s for s in (_last_measured_du_seconds(spec.root) for spec in scopes)
        if s is not None
    ]
    if not measured:
        return f"逐个范围顺序采集；{limit_note}"
    slowest = max(measured) / 60
    if slowest < 1:
        return f"逐个范围顺序采集；已有实测中最慢的范围不到 1 分钟；{limit_note}"
    return (
        f"逐个范围顺序采集；已有实测中最慢的范围上次约 "
        f"{int(slowest + 0.5)} 分钟；{limit_note}"
    )


def scope_specs_from_paths(
    paths: list[str], ids: list[str] | None = None,
) -> list[scan_coordinator.ScopeSpec]:
    """由路径列表 + 可选范围 ID 列表构造范围规格（CLI/UI 共用唯一入口）。

    ISS-178：范围采集的执行体只有一处构造逻辑，CLI ``--scope`` 与设置页
    「开始首次采集」都经这里，因此两者落库的轮次/成员/计划身份必然同源
    （D1 曾是 UI 走单根旧路径、与 CLI 多范围路径分叉）。

    - 顺序即采集顺序（``roots`` 的顺序语义，ISS-155）。
    - ``ids`` 与 ``paths`` **按位置一一对应**；缺省时由 ``ScopeSpec.from_path``
      按规范根派生 path 型 ID——绝不就地伪造 ``apfs-volume:<uuid>``
      （ISS-153 身份合同）。
    - 空路径列表 → 空规格列表（调用方据此回落旧单根口径）。
    """
    paths = list(paths or [])
    ids = list(ids or [])
    if not paths:
        return []
    if ids and len(ids) != len(paths):
        raise scan_coordinator.ScanScopeError(
            f"范围 ID 必须与范围一一对应（给了 {len(ids)} 个 ID、"
            f"{len(paths)} 个范围）；不给 ID 时按路径派生"
        )
    return [
        scan_coordinator.ScopeSpec.from_path(
            path, scope_id=ids[index] if ids else None,
        )
        for index, path in enumerate(paths)
    ]


def _startup_scope_specs(selection: config.ScopeSelection) -> list[scan_coordinator.ScopeSpec]:
    """只采用本次只读发现确认的卷/容器与入口，不从 ID 前缀推测身份。"""
    from . import storage
    try:
        discovery = storage.discover_startup("/")
    except Exception as exc:
        raise scan_coordinator.ScanScopeError(f"启动盘身份发现失败，未开始采集：{exc}") from exc
    container = discovery.startup_container
    if (discovery.schema != storage.DISCOVERY_SCHEMA
            or discovery.version != storage.DISCOVERY_VERSION
            or container is None or not selection.container_id
            or container.container_id != selection.container_id):
        raise scan_coordinator.ScanScopeError("启动盘容器身份未知或已改变，未开始采集；请重新读取范围。")
    if not selection.scope_ids or len(selection.scope_ids) != len(selection.roots):
        raise scan_coordinator.ScanScopeError("启动盘范围缺少逐根卷身份，未开始采集。")
    # 核对完整入口映射，不只查所选 UUID 自己声称的挂载点。
    # 同卷 mount/snapshot 别名自然去重；未知归属也不能当成唯一卷证据。
    entry_owners: dict[str, set[tuple]] = {}
    def claim(path, owner):
        if path and Path(path).is_absolute():
            canonical = str(Path(os.path.realpath(path)))
            entry_owners.setdefault(canonical, set()).add(owner)
    for volume in discovery.startup_volumes:
        claim(volume.mount_point, ("volume", volume.container_id, volume.volume_id))
    for entry in discovery.visible_entries:
        claim(entry.visible_path, ("volume", entry.container_id, entry.volume_id))
    for device in discovery.other_devices:
        claim(device.mount_point, ("device", None, device.device_id))
    specs = []
    for root, scope_id in zip(selection.roots, selection.scope_ids):
        matches = [v for v in discovery.startup_volumes if v.volume_id == scope_id]
        if len(matches) != 1 or matches[0].container_id != container.container_id:
            raise scan_coordinator.ScanScopeError("启动盘卷身份未知、冲突或不属于当前容器，未开始采集。")
        volume = matches[0]
        entries = [e for e in discovery.visible_entries
                   if e.volume_id == volume.volume_id
                   and e.container_id == container.container_id]
        snapshot_entries = [e for e in entries if e.via == "snapshot_mount"]
        if volume.status != "accessible" and not (
                volume.status == "unmounted" and "system" in volume.roles
                and snapshot_entries):
            raise scan_coordinator.ScanScopeError("启动盘卷未挂载、锁定或入口身份未知，未开始采集。")
        candidates = [e.visible_path for e in entries]
        if volume.status == "accessible" and volume.mount_point:
            candidates.append(volume.mount_point)
        spec = scan_coordinator.ScopeSpec.from_path(
            root, scope_id=volume.volume_id, kind="apfs_volume",
            container_id=container.container_id,
            volume_group_id=volume.volume_group_id, display_name=volume.name)
        known_roots = {str(Path(os.path.realpath(p))) for p in candidates}
        if str(spec.root) not in known_roots or not spec.root.is_dir():
            raise scan_coordinator.ScanScopeError("启动盘扫描根与已发现卷入口不匹配，未开始采集。")
        if entry_owners.get(str(spec.root)) != {("volume", container.container_id, volume.volume_id)}:
            raise scan_coordinator.ScanScopeError("启动盘规范入口的卷归属不唯一或未知，未开始采集。")
        specs.append(spec)
    return specs


def scope_specs_from_effective_selection(*, apply_default: bool = False) -> list[scan_coordinator.ScopeSpec]:
    """从只读有效意图构造本轮规格；普通 release 固定当下启动盘。

    显式 CLI/env 根保持单根隔离。apply_default 保留调用兼容，不再保存范围
    或比较旧配置版本；范围保存的专用 CAS 事务独立保留。发现失败停止。
    """
    if config.process_scan_root_override():
        return []
    try:
        selection = config.effective_scope_selection()
    except Exception as exc:
        detail = getattr(exc, "detail", None) or str(exc)
        raise scan_coordinator.ScanScopeError(str(detail)) from exc
    if selection is None:
        return []
    if selection.mode == config.SCOPE_MODE_STARTUP:
        return _startup_scope_specs(selection)
    return scope_specs_from_paths(
        list(selection.roots), list(selection.scope_ids),
    )


def _scan_scopes(args: argparse.Namespace) -> list[scan_coordinator.ScopeSpec]:
    """由 CLI 参数构造范围规格列表（ISS-154 多范围消费者）。

    ``--scope`` 可重复：给出即走一轮多范围协调，采集顺序就是参数顺序。
    ``--scope-id`` 与 ``--scope`` 一一对应（按位置配对），用于把**真实
    发现结果**的范围稳定 ID 带进来；缺省时按规范根派生 path 型 ID——CLI
    绝不就地伪造 ``apfs-volume:<uuid>``（ISS-153 身份合同）。

    显式参数优先；无显式参数时，与设置页采集入口共用当前选择及桌面默认计划。
    """
    paths = list(getattr(args, "scope", None) or [])
    ids = list(getattr(args, "scope_id", None) or [])
    if paths or ids or getattr(args, "root", None):
        return scope_specs_from_paths(paths, ids)
    return scope_specs_from_effective_selection(apply_default=True)


def cmd_scan(args: argparse.Namespace) -> int:
    config.ensure_runtime_dirs()
    try:
        scopes = _scan_scopes(args)
    except scan_coordinator.ScanScopeError as exc:
        # ISS-155：范围参数自身的错配（如 --scope-id 与 --scope 不一一对应）
        # 是**用法错误**，与 --root 互斥同属 exit 1。此前这里直接抛到解释器
        # 顶层，用户看到的是 traceback 而不是可读原因。
        print(str(exc), file=sys.stderr)
        return 1
    root = Path(args.root).expanduser() if args.root else config.DEFAULT_ROOT
    source = args.source
    if source is None:
        source = (
            "scheduled"
            if os.environ.get("XPC_SERVICE_NAME") == config.SCAN_LABEL
            else "cli"
        )
    if scopes and args.root:
        print("显式范围与 --root 不能同时给出：二者都是采集入口", file=sys.stderr)
        return 1
    if scopes:
        print(f"开始扫描 {len(scopes)} 个范围（{_round_duration_hint(scopes)}）……")
    else:
        # 固定「5-15 分钟」与生产实测相悖（09-12 首扫约 47 分钟，09-14/15 超
        # 60 分钟被时限中断）：改为基于上次成功快照的实测 du_seconds 与配置上限。
        print(f"开始扫描 {root} ……（{_scan_duration_hint(root)}）")
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    def _cancel_on_sigterm(_signum, _frame):
        raise scan_coordinator.ScanCancelledError("收到 SIGTERM，扫描已取消")
    signal.signal(signal.SIGTERM, _cancel_on_sigterm)
    try:
        _run_id, result = scan_coordinator.run_scan(
            source=source, root=None if scopes else root, scopes=scopes,
            round_timeout_seconds=getattr(args, "round_timeout_s", None),
        )
    except scan_coordinator.ScanBusyError:
        print("已有扫描在进行中，本次未进入 du", file=sys.stderr)
        return 2
    except scan_coordinator.ScanScopeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except scan_coordinator.UpgradeWriteStopError as exc:
        # ISS-097 停写条件：升级事务进行中（journal 在位）——定时/CLI 扫描
        # 同样被拒（exit 3，与 scan_busy 的 2 区分）。
        print(str(exc), file=sys.stderr)
        return 3
    except (scan_coordinator.ScanCancelledError, KeyboardInterrupt):
        print("扫描已取消，子进程与扫描锁已回收", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"扫描失败：{exc}", file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)

    conn = db.connect()
    try:
        if scopes:
            _print_round_result(conn, result)
            for warning in result["warnings"]:
                print(f"提示：{warning}", file=sys.stderr)
            # A completed coordinator call is not itself a successful scan.
            # Preserve partial-success compatibility but signal when no scope
            # succeeded, and retain the existing cancellation exit convention.
            status = result.get("round_status")
            if status == "cancelled":
                return 130
            return 0 if status in {"full", "partial"} else 1
        sid = result["snapshot_id"]
        snap = conn.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
        print(
            f"完成：快照 #{sid}，目录 {snap['dir_count']} 个"
            f"（无权限 {snap['denied_count']}），总量 {snap['total_kb'] // 1024 // 1024} GB"
        )
        if result["pruned"]:
            print(f"已清理 {result['pruned']} 个过期快照")
        if result["report"]:
            print(f"日报已生成：{result['report']}")
        elif result["report_status"] == "not_available":
            print("当前只有 1 个快照，明天此时可生成首份对比日报")
        for warning in result["warnings"]:
            print(f"提示：{warning}", file=sys.stderr)
    finally:
        conn.close()
    return 0


_ROUND_STATUS_TEXT = {
    "full": "全部范围完成",
    "partial": "部分范围完成",
    "failed": "全部范围失败",
    "cancelled": "已取消",
}


def _print_round_result(conn, result: dict) -> None:
    """打印一轮多范围结果：轮次状态 + 逐范围事实 + 时间跨度 + 容量。

    刻意逐范围打印各自快照 id/时刻，不给「本轮总量」或整体百分比——
    成员是不同时刻采的，那种聚合会伪造一个原子时点。
    """
    status = result.get("round_status")
    print(
        f"轮次 #{result['round_id']} "
        f"{_ROUND_STATUS_TEXT.get(status, status)}：{result['scopes']} 个范围"
    )
    for member in result.get("members", []):
        sid = member.get("snapshot_id")
        where = f"快照 #{sid}" if sid else "无新快照（沿用上次样本）"
        reason = f"，原因：{member['reason']}" if member.get("reason") else ""
        print(f"  [{member['status']}] {member['root']} → {where}{reason}")
    span = result.get("time_span") or {}
    if span.get("started_at") and span.get("finished_at"):
        print(f"时间跨度：{span['started_at']} → {span['finished_at']}（各范围时刻不同）")
    capacity = result.get("capacity") or {}
    if capacity.get("status") == "sampled":
        free = capacity.get("free_bytes")
        free_text = f"{free / 1024**3:.1f} GB" if free is not None else "未知"
        print(f"整盘容量：{capacity.get('sampled_at')} 采样，共享剩余 {free_text}")
    else:
        print("整盘容量：本轮未更新（保持上次已知值）")
    if result.get("report"):
        print(f"轮次汇总：{result['report']}")
    for path in result.get("reports", []):
        if path != result.get("report"):
            print(f"范围日报：{path}")
    if result.get("pruned"):
        print(f"已清理 {result['pruned']} 个过期快照")


def cmd_report(args: argparse.Namespace) -> int:
    """对比并输出 Markdown 日报。

    与 API/日报一致（ISS-021/ISS-048）：选择基线 = ``reports.find_same_dataset_predecessor``，
    不再取全局最近两条。``--snapshot-id`` 指定 b（默认最新快照）；b 没有同数据集
    （同根同口径）前驱时输出明确文案并不伪造报告，非零退出。
    """
    conn = db.connect()
    try:
        if args.snapshot_id is not None:
            new_meta = conn.execute(
                "SELECT * FROM snapshots WHERE id = ?", (args.snapshot_id,)
            ).fetchone()
            if new_meta is None:
                print(f"快照 #{args.snapshot_id} 不存在", file=sys.stderr)
                return 1
        else:
            new_meta = conn.execute(
                "SELECT * FROM snapshots ORDER BY created_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if new_meta is None:
                print("当前没有任何快照，无法生成对比日报", file=sys.stderr)
                return 1
        old_meta = reports.find_same_dataset_predecessor(conn, new_meta["id"])
        if old_meta is None:
            # 首扫、升级后首个新口径快照或新监控根首扫都没有可比基线：
            # 协调器以此语义把报告阶段记为 not_available（ISS-021）。
            print(
                f"快照 #{new_meta['id']}（根 `{new_meta['root']}`，"
                f"min_kb={new_meta['min_kb']}）没有同数据集（同根同口径）前驱快照，"
                "无法生成对比日报",
                file=sys.stderr,
            )
            return 1
        diff = reports.compute_diff(
            reports.load_snapshot(conn, old_meta["id"]),
            reports.load_snapshot(conn, new_meta["id"]),
        )

        def vol(sid: int):
            r = conn.execute(
                "SELECT total_bytes, free_bytes FROM volume_stats WHERE snapshot_id = ?", (sid,)
            ).fetchone()
            return (r["total_bytes"], r["free_bytes"]) if r else None

        md = reports.render_markdown(
            diff, old_meta, new_meta,
            vol(old_meta["id"]), vol(new_meta["id"]),
            bigfiles.find_big_files() if args.with_bigfiles else None,
        )
        print(md)
    finally:
        conn.close()
    return 0


def cmd_bigfiles(args: argparse.Namespace) -> int:
    mode = getattr(args, "mode", "recent")
    raw_path = getattr(args, "path", None)
    try:
        root = bigfiles.resolve_query_root(raw_path)
    except bigfiles.BigfilesScopeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    try:
        files = bigfiles.find_big_files(root=root, days=args.days, min_mb=args.min_mb,
                                        topn=args.topn, mode=mode)
    except bigfiles.BigfilesError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    for f in files:
        size_gb = f["size"] / 1024**3
        print(f"{size_gb:8.2f} GB  {f['mtime']}  {f['path']}")
    if not files:
        if mode == "largest":
            print(f"目录内没有 >= {args.min_mb}MB 的普通文件（当前逻辑大小）")
        else:
            print(f"近 {args.days} 天没有 >= {args.min_mb}MB 的文件修改")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    import os

    conn = db.connect()
    try:
        count = conn.execute("SELECT COUNT(*) c FROM snapshots").fetchone()["c"]
        latest = conn.execute(
            "SELECT * FROM snapshots ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
        st = os.statvfs(config.DEFAULT_ROOT)
        free_gb = st.f_bavail * st.f_frsize / 1024**3
        total_gb = st.f_blocks * st.f_frsize / 1024**3
        print(f"监控根目录：{config.DEFAULT_ROOT}")
        print(f"磁盘剩余：{free_gb:.1f} GB / {total_gb:.1f} GB")
        print(f"快照数量：{count}")
        if latest:
            print(
                f"最近快照：#{latest['id']} {latest['created_at']}"
                f"（总量 {latest['total_kb'] // 1024 // 1024} GB）"
            )
        db_size = config.DB_PATH.stat().st_size / 1024 / 1024 if config.DB_PATH.exists() else 0
        print(f"数据库大小：{db_size:.1f} MB（{config.DB_PATH}）")
        print(f"Web 界面：http://{config.HOST}:{config.PORT}")
        print(f"运行根：{config.get_runtime_config().runtime_dir}")
    finally:
        conn.close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """启动 Web 服务；G6 端口策略与零击杀见模块 docstring。

    流程：
    1. ensure_runtime_dirs()：数据根按 release 模式落 Application Support；
       冻结产物下不写只读 bundle。
    2. 候选端口 [config.PORT, config.PORT+1, ..., config.PORT+port_range]：
       - 试 bind；成功则在该端口起 uvicorn 并写 port 文件。
       - 失败时 GET /health 探测身份：是同服务（service+protocol_version
         匹配）则让位退出 0；非本服务则跳过该端口继续候选。
       - 全部失败：输出结构化 ports-exhausted 事件和恢复动作，退 3。
    3. 永不发信号、永不杀进程、永不向占用进程发送任何请求。
    """
    config.ensure_runtime_dirs()
    target = config.PORT
    range_size = max(0, getattr(args, "port_range", config.PORT_RANGE))
    candidates = list(range(target, target + range_size + 1))

    blocked: list[dict] = []
    chosen: int | None = None
    for port in candidates:
        if _try_bind(config.HOST, port):
            chosen = port
            break
        # 端口被占用；探测身份，仅在「同服务」时让位退出 0
        kind, body = _probe_health(config.HOST, port)
        if kind == "ours":
            print(json.dumps({
                "event": "same-service-discovered",
                "service": SERVICE_IDENTITY,
                "port": port,
                "version": (body or {}).get("version"),
                "protocol_version": (body or {}).get("protocol_version"),
                "pid": (body or {}).get("pid"),
                "message": (
                    f"端口 {config.HOST}:{port} 已被同服务身份实例占用；"
                    "让位退出（exit 0），未触碰占用进程"
                ),
            }, ensure_ascii=False))
            return 0
        blocked.append({
            "port": port,
            "reason": "occupied-by-unknown",
            "probe": kind,
            "occupied_pid": _port_pids(port),
        })

    if chosen is None:
        first, last = candidates[0], candidates[-1]
        recovery = (
            f"端口 {config.HOST}:{first}..{last} 已被占用，未触碰占用进程；"
            "恢复动作："
            f"1) 检查端口 {first}..{last} 的占用进程"
            f"（lsof -tiTCP:<port> -sTCP:LISTEN -n -P），"
            "确认是否可安全停止；"
            "2) 若是其他服务，请释放端口或用 --port 指定其他起始端口；"
            "3) 若是旧 Fathom 实例，请通过应用壳的正常退出流程停止它；"
            "4) 本实例不会 kill 任何进程，未触碰任何占用者。"
        )
        print(json.dumps({
            "event": "ports-exhausted",
            "service": SERVICE_IDENTITY,
            "target_port": target,
            "candidates": candidates,
            "blocked": blocked,
            "recovery": recovery,
        }, ensure_ascii=False), file=sys.stderr)
        return 3

    write_helper_instance(chosen)
    # 实际绑定端口可能与 config.PORT（用户传入的目标端口）不同：让位后
    # _trusted_hosts() 与 /health.port 都必须反映真实监听端口，否则
    # 回环 Host 守卫会把 fallback 端口的 /health 拒为 403。
    if config.PORT != chosen:
        config.configure(port=chosen)

    def _exit_on_signal(signum, _frame):
        # uvicorn 自身的 should_exit 信号处理器在 0.52 版本下某些时序
        # 下不会让 uvicorn.run 干净返回（exit=143）。这里显式把
        # SIGTERM/SIGINT 转成 SystemExit，确保 finally 清理逻辑运行
        # 且进程以 0 退出——退出码合同：「优雅」即 0。
        raise SystemExit(0)

    # 仅在主线程注册；子线程下 Python 默认就会传播 SystemExit。
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _exit_on_signal)
        signal.signal(signal.SIGINT, _exit_on_signal)

    try:
        from . import api as _api  # 延迟导入（见模块顶部说明）
        import uvicorn
        uvicorn.run(_api.app, host=config.HOST, port=chosen,
                    log_level="info", reload=False)
    finally:
        remove_helper_instance(chosen)
    return 0


def _try_bind(host: str, port: int) -> bool:
    """无副作用占用检查；只在本进程内开闭 socket，绝不向占用者发任何信号。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def _probe_health(host: str, port: int) -> tuple[str, dict | None]:
    """探测 127.0.0.1:port 的 /health；与 /health 端点同源身份判定。

    返回 ``("ours", body)``：本服务同协议版本的健康实例
           ``("mismatch", body_or_none)``：有响应但身份不符（含旧协议/非 Fathom）
           ``("refused", None)``：连接被拒/超时/非 HTTP
    """
    url = "http://127.0.0.1:%d/health" % port
    req = urllib.request.Request(url, headers={"Host": "%s:%d" % (host, port)})
    try:
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            text = resp.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError:
        return "mismatch", None
    except Exception:  # noqa: BLE001 - 连接被拒/超时/协议错误一律 unknown
        return "refused", None
    try:
        info = json.loads(text)
    except ValueError:
        return "mismatch", None
    if not isinstance(info, dict):
        return "mismatch", None
    if (info.get("service") == SERVICE_IDENTITY
            and info.get("protocol_version") == __protocol_version__
            and info.get("status") == "ok"):
        return "ours", info
    return "mismatch", info


def _port_pids(port: int) -> list[int]:
    """只读查询端口占用 PID；lsof 失败/缺失返回空表，绝不杀进程。"""
    try:
        out = __import__("subprocess").run(
            ["/usr/sbin/lsof", "-tiTCP:%d" % port, "-sTCP:LISTEN", "-n", "-P"],
            capture_output=True, text=True, timeout=3,
        ).stdout
    except Exception:  # noqa: BLE001
        return []
    return [int(x) for x in out.split() if x.isdigit()]


def write_helper_instance(port: int) -> Path:
    """以 0600 原子写 helper-instance.json 到运行根，供应用壳读取。

    不含令牌/凭据/真实资源路径；只携带身份、进程与绑定端口。
    """
    record = {
        "service": SERVICE_IDENTITY,
        "protocol_version": __protocol_version__,
        "version": __version__,
        "instance_id": uuid.uuid4().hex[:12],
        "pid": os.getpid(),
        "port": port,
        "runtime_mode": config.get_runtime_config().mode,
        "started_at": round(time.time(), 3),
    }
    runtime_dir = config.get_runtime_config().runtime_dir
    runtime_dir.mkdir(parents=True, exist_ok=True)
    target = runtime_dir / config.HELPER_INSTANCE_FILENAME
    tmp = target.with_name(".%s.%d.tmp" % (target.name, os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
        os.chmod(target, 0o600)
        return target
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def remove_helper_instance(port: int) -> None:
    """优雅退出时清理自身 helper-instance.json（仅匹配本实例身份时）。"""
    runtime_dir = config.get_runtime_config().runtime_dir
    path = runtime_dir / config.HELPER_INSTANCE_FILENAME
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return
    if not isinstance(record, dict):
        return
    if (record.get("service") == SERVICE_IDENTITY
            and record.get("pid") == os.getpid()
            and record.get("port") == port):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def cmd_version(_: argparse.Namespace) -> int:
    """ISS-029 G3：单行 JSON 身份面（service/version/protocol_version/...）。"""
    print(json.dumps({
        "service": SERVICE_IDENTITY,
        "version": __version__,
        "protocol_version": __protocol_version__,
        "python": platform.python_version(),
        "machine": platform.machine(),
        "exe": sys.executable,
    }, ensure_ascii=False))
    return 0


# --------------------------------------------- 升级协调子命令（ISS-040C）
# 与桌面壳 updater_install 的合同：壳经冻结 helper（本入口 fathom/__main__.py）以
# ``--runtime-dir <rt> upgrade-prepare --from N --to N+1 --helper-dir <dir>
# --expected-helper-pid <pid>`` 等 argv 调用，结果以 stdout 最后一个非空行的
# 单行 JSON 返回（诊断走 stderr），退出码 0=ok:true、1=ok:false。协议语义见
# fathom/upgrade.py 模块说明。


def _frozen_helper_dir() -> str | None:
    """ISS-098：冻结形态下现役 helper onedir 根的缺省推导（``sys.executable``
    所在目录）；开发态（非冻结）返回 None——prepare 跳过恢复材料保存，
    rollback 走材料缺失分支（ISS-097 前语义），不误把 venv 当安装区。"""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).parent)
    return None


def cmd_upgrade_prepare(args: argparse.Namespace) -> int:
    """升级协调①-④：停写→旧 helper 退出→一致备份→（ISS-098 ③b 恢复材料
    落盘：旧 helper 副本 + manifest，磁盘预算不足即拒绝）→journal（协议失败
    自动回滚，结果 JSON 的 kind 区分 scan_busy/disk_full/backup 等）。

    ISS-110：``--expected-helper-pid``（壳生产形态总是传；本壳无 helper 时
    0）——prepare 在写 journal 之前据此检测外部同服务实例（launchd 常驻
    服务占用），在位即 kind=external_service_instance 明确拒绝并给手动
    DMG 安装指引（零信号、零副作用）。缺省（旧调用方）不做该检测。"""
    paths = upgrade.UpgradePaths.from_config()
    coord = upgrade.UpgradeCoordinator(
        paths,
        from_version=args.from_version,
        to_version=args.to_version,
        helper_dir=args.helper_dir or _frozen_helper_dir(),
        expected_helper_pid=getattr(args, "expected_helper_pid", None),
    )
    result = coord.run_prepare()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def cmd_upgrade_rollback(_: argparse.Namespace) -> int:
    """失败回滚/显式恢复入口（ISS-098：真实旧 bundle 与数据恢复）。

    恢复区材料在位时执行生产恢复链：停滞留 N+1 → 恢复旧 helper 文件 →
    恢复后身份核验 → 旧库校验（不可用时从一致备份恢复库）——**只有旧版
    文件已恢复、helper 身份与旧库校验通过才 ok=true 并清 journal**；恢复
    失败 ok=false、明确报错、恢复材料与 journal 保留（可重试接续）。
    材料缺失时维持既有语义（journal 清除 + 旧 helper 重启归壳）。

    进程重启仍归壳（本子进程不 spawn serve，见 fathom/upgrade.py 分工
    合同）。ISS-097：经 ``own_journal_only=False`` 允许清除在位 journal
    （含损坏与旧格式）——这是 journal 的唯一清除通道之一；自动回滚路径
    只清自己的 journal。"""
    paths = upgrade.UpgradePaths.from_config()
    try:
        upgrade.relocate_rollback_helper(paths)
    except (OSError, upgrade.RestoreFailed) as exc:
        print(json.dumps({"ok": False, "kind": "restore_failed", "error": str(exc),
                          "journal_preserved": True}, ensure_ascii=False))
        return 1
    coord = upgrade.UpgradeCoordinator(paths)
    result = coord.rollback(reason="cli upgrade-rollback", own_journal_only=False)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def cmd_upgrade_finalize(_: argparse.Namespace) -> int:
    """成功收尾：先数据库校验（ISS-098：integrity + schema 兼容 + 历史可读
    ≥ 备份基线——新 helper 迁移失败在此暴露为 ``db_verify_failed``），
    通过才清 journal 与恢复区材料；候选清空由壳侧 UpdaterState 完成。

    ISS-097：owner 侧成功收尾入口，仅由壳在新 helper 身份核验通过后调用。"""
    paths = upgrade.UpgradePaths.from_config()
    coord = upgrade.UpgradeCoordinator(paths)
    result = coord.finalize()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def cmd_upgrade_detect(args: argparse.Namespace) -> int:
    """半升级态检测（030A detect_upgrade_state 语义生产化）。

    ISS-097：附 journal 只读诊断（txn_id/phase 或损坏标记），供恢复决策。"""
    paths = upgrade.UpgradePaths.from_config()
    app_path = Path(args.app_path).expanduser() if args.app_path else None
    state = upgrade.detect_upgrade_state(paths, app_path=app_path)
    journal: dict | None
    if paths.journal_path.exists():
        probe = upgrade.read_journal(paths)
        journal = {"parse_error": True} if probe is None else {
            "txn_id": probe.get("txn_id"), "phase": probe.get("phase"),
            "from_version": probe.get("from_version"),
            "to_version": probe.get("to_version"),
        }
    else:
        journal = None
    print(json.dumps({
        "ok": True,
        "state": state,
        "journal": journal,
        "journal_path": str(paths.journal_path),
    }, ensure_ascii=False))
    return 0


def cmd_agent_supervisor(args: argparse.Namespace) -> int:
    """看门 shim 的隐藏子命令（ISS-035B 冻结包接缝）。

    PyInstaller 冻结 helper 下 ``sys.executable -c`` 不可用；
    analysis_manager 的 ``production_shim_argv_factory`` 在 ``sys.frozen``
    时以 ``fathom-helper _agent-supervisor <deadline> <grace> <fd> --
    <目标argv…>`` 启动进程看门。执行体与开发态 ``-c`` 形态是同一份
    ``agent_runtime._SUPERVISOR_SOURCE``（单一实现）。非产品功能面：
    不注册进共享 argparse（main 顶部直通分发），仅供 runner 的 shim
    注入使用。"""
    from . import agent_runtime  # 延迟导入：本子命令不触碰任何运行配置
    return agent_runtime.run_supervisor_command(list(args.supervisor_args))


class _SupervisorArgs:
    """直通分发时的最小 args 载荷（替代 argparse Namespace）。"""

    __slots__ = ("supervisor_args",)

    def __init__(self, supervisor_args: list[str]) -> None:
        self.supervisor_args = supervisor_args


def _build_parser() -> argparse.ArgumentParser:
    """构造共享 argparse（**不**做任何运行配置与分发）。

    ISS-154：把参数图从 ``main`` 拆出来，使「显式多范围消费者」
    （``scan --scope`` 可重复 / ``--scope-id`` 按位置配对 /
    ``--round-timeout-s``）与旧 ``scan --root`` 的兼容性可以被直接断言，
    而不必真的 configure 运行根再起进程。分发顺序与 configure 时机仍在
    ``main`` 里，未变。
    """
    parser = argparse.ArgumentParser(prog="fathom", description="Fathom ：目录大小历史追踪")
    parser.add_argument("--version", action="store_true",
                        help="输出身份/版本 JSON 并退出（ISS-029 G3）")
    parser.add_argument("--runtime-dir", help="可写运行根（data/reports/logs 均由此派生）")
    parser.add_argument("--scan-root", help="默认受监控根（API/status/scan 共用）")
    parser.add_argument("--port", type=int, help="回环 HTTP 端口")
    parser.add_argument("--port-range", type=int, default=config.PORT_RANGE,
                        help="G6：候选端口让位段大小（target..target+range）")
    parser.add_argument("--resource-dir", help="只读前端资源根")
    parser.add_argument("--runtime-mode", choices=("development", "release"))
    # 子命令可选；只有 ``--version`` / 子命令 二选一合法；两者皆缺时报用法。
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("scan", help="扫描一次并生成日报")
    p.add_argument("--root", help="扫描根路径（默认 $HOME）")
    p.add_argument("--source", choices=("cli", "scheduled"),
                   help=argparse.SUPPRESS)
    p.add_argument("--scope", action="append", metavar="PATH",
                   help=("显式扫描范围根，可重复；给出即走一轮多范围协调"
                         "（采集顺序=参数顺序）。不给则按 --root/默认根单范围"))
    p.add_argument("--scope-id", action="append", metavar="ID",
                   help=("与 --scope 一一对应的范围稳定 ID（按位置配对，"
                         "通常来自真实发现结果）；不给时按路径派生 path 型 ID"))
    p.add_argument("--round-timeout-s", type=float, default=None,
                   metavar="SECONDS",
                   help=("整轮有界时限（秒）。缺省为「每范围 du 时限 × 范围数」；"
                         "每范围时限另受 FATHOM_DU_TIMEOUT_S 约束"))
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("report", help="对比快照输出日报（默认最新；同数据集前驱）")
    p.add_argument("--snapshot-id", type=int,
                   help="作为 b 的快照 ID；缺省取最新快照。基线仍按同数据集前驱选")
    p.add_argument("--with-bigfiles", action="store_true", help="附加近期大文件清单")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("bigfiles", help="近期大文件 / 当前最大文件清单")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--min-mb", type=int, default=100)
    p.add_argument("--topn", type=int, default=30)
    p.add_argument("--mode", choices=("recent", "largest"), default="recent",
                   help="recent=近 N 天修改（默认）；largest=当前逻辑大小最大"
                        "（不受 mtime 限制，需完整遍历才算最大）")
    p.add_argument("--path", default=None,
                   help="限定查询目录（默认扫描根；仅接受根内的规范化子目录，"
                        "拒绝 ..、相似前缀根与符号链接越界）")
    p.set_defaults(func=cmd_bigfiles)

    p = sub.add_parser("status", help="状态总览")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("serve", help="启动 Web 服务")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("install", help="安装 launchd 任务")
    p.set_defaults(func=lambda a: (launchd.install(), 0)[1])

    p = sub.add_parser("uninstall", help="卸载 launchd 任务")
    p.set_defaults(func=lambda a: (launchd.uninstall(), 0)[1])

    # ISS-040C：升级协调子命令（由桌面壳 updater_install 经冻结 helper 调用；
    # --runtime-dir 全局参数在子命令之前，argv 合同见 lib.rs
    # upgrade_helper_command 的内联单测）。
    p = sub.add_parser(
        "upgrade-prepare",
        help="升级协调①-④：停写→旧 helper 退出→一致备份→journal",
    )
    p.add_argument("--from", dest="from_version", required=True,
                   help="当前版本 N（journal 记录）")
    p.add_argument("--to", dest="to_version", required=True,
                   help="目标版本 N+1（journal 记录）")
    p.add_argument(
        "--helper-dir", dest="helper_dir", default=None,
        help="现役 helper onedir 根（ISS-098 恢复材料来源；缺省冻结形态自动推导，"
             "开发态缺省不保存恢复材料）",
    )
    p.add_argument(
        "--expected-helper-pid", dest="expected_helper_pid", type=int, default=None,
        help="壳声明的本壳 helper pid（ISS-110；本壳无 helper 时 0）——据此在"
             "写 journal 之前检测外部同服务实例（launchd 常驻服务占用）并明确"
             "拒绝；缺省（旧调用方）不做该检测",
    )
    p.set_defaults(func=cmd_upgrade_prepare)

    p = sub.add_parser(
        "upgrade-rollback",
        help="失败回滚：journal 清除、旧 helper 状态恢复（进程重启归壳）",
    )
    p.set_defaults(func=cmd_upgrade_rollback)

    p = sub.add_parser(
        "upgrade-finalize",
        help="成功收尾：清除升级 journal（候选清空由壳完成）",
    )
    p.set_defaults(func=cmd_upgrade_finalize)

    p = sub.add_parser(
        "upgrade-detect",
        help="半升级态检测（journal 在位 → half_upgraded）",
    )
    p.add_argument("--app", dest="app_path", default=None,
                   help="可选的安装目录路径；缺失时视为半升级态")
    p.set_defaults(func=cmd_upgrade_detect)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()

    # ISS-035B 冻结包接缝：看门 shim 子命令**不注册**进共享 argparse——
    # 注册即使 help 抑制也会把名字暴露进用法 choices；生产形态
    # （fathom-helper _agent-supervisor …）在下方 main 顶部直通分发。
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list[:1] == ["_agent-supervisor"]:
        # 直通分发：不经共享 argparse，也不触碰任何运行配置——损坏的
        # settings.json 不得阻断 CLI 的有界回收。
        return cmd_agent_supervisor(
            _SupervisorArgs(supervisor_args=args_list[1:]))

    args = parser.parse_args(argv)
    if args.version:
        # --version 不需要先 configure 任何运行时：单一静态身份面
        return cmd_version(args)
    if not getattr(args, "cmd", None):
        parser.error("需要子命令（scan/report/bigfiles/status/serve/install/uninstall/upgrade-*）或 --version")
    config.configure(
        runtime_dir=args.runtime_dir,
        scan_root=args.scan_root,
        port=args.port,
        resource_dir=args.resource_dir,
        mode=args.runtime_mode,
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
