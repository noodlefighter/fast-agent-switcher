#!/usr/bin/env python3
import json
import os
import re
import socket
import subprocess
import time
from datetime import datetime
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional

try:
    import requests
except ImportError:
    requests = None

try:
    import websocket
except ImportError:
    websocket = None


class InstanceStatus(Enum):
    IDLE = "空闲"
    WAITING_USER_INPUT = "等待用户输入"
    WORKING = "工作中"
    UNKNOWN = "未知"


@dataclass
class ClientInstance:
    client_type: str
    pid: int
    work_dir: str
    status: InstanceStatus
    api_endpoint: Optional[str] = None
    window_id: Optional[str] = None
    window_pid: Optional[int] = None
    window_title: Optional[str] = None
    window_match_distance: Optional[int] = None
    details: dict = field(default_factory=dict)


def run_cmd(cmd: str, timeout: int = 5) -> str:
    try:
        result = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout
        )
        return result.stdout.strip()
    except:
        return ""


def get_work_dir(pid: int) -> str:
    cwd_path = f"/proc/{pid}/cwd"
    if Path(cwd_path).exists():
        try:
            return Path(cwd_path).readlink()
        except:
            pass
    return "未知"


def check_port(port: int) -> bool:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        result = sock.connect_ex(('127.0.0.1', port))
        sock.close()
        return result == 0
    except Exception:
        return False


def find_opencode_instances() -> List[dict]:
    instances = []
    ps_output = run_cmd("ps -e -o pid=,args=")
    for line in ps_output.split('\n'):
        if not line.strip() or 'opencode' not in line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            args = parts[1]
            if '.opencode' in args or ('opencode' in args and 'node' in args):
                instances.append({
                    "pid": pid,
                    "work_dir": get_work_dir(pid),
                    "args": args
                })
        except ValueError:
            continue
    return instances


def scan_opencode_ports() -> List[int]:
    if not requests:
        return []
    open_ports = []
    for port in range(4096, 4120):
        try:
            resp = requests.get(f"http://127.0.0.1:{port}/global/health", timeout=1)
            if resp.status_code == 200:
                open_ports.append(port)
        except:
            continue
    return open_ports


def get_opencode_status_sse(port: int) -> InstanceStatus:
    if not requests:
        return InstanceStatus.UNKNOWN
    try:
        resp = requests.get(f"http://127.0.0.1:{port}/session/status", timeout=2)
        if resp.status_code == 200:
            data = resp.json()
            return parse_opencode_status_payload(data)
    except:
        pass
    return InstanceStatus.UNKNOWN


def status_from_priority(statuses: List[InstanceStatus]) -> InstanceStatus:
    if not statuses:
        return InstanceStatus.UNKNOWN
    return max(statuses, key=status_priority)


def parse_opencode_status_value(raw_status: str) -> InstanceStatus:
    normalized = re.sub(r"[^a-z0-9]+", "_", raw_status.strip().lower()).strip("_")
    if not normalized:
        return InstanceStatus.UNKNOWN

    idle_values = {"idle", "session_idle"}
    working_values = {
        "busy",
        "working",
        "active",
        "streaming",
        "running",
        "in_progress",
        "processing",
        "retry",
    }
    waiting_values = {"pending", "waiting", "waiting_user_input", "awaiting_input", "paused"}

    if normalized in idle_values:
        return InstanceStatus.IDLE
    if normalized in working_values:
        return InstanceStatus.WORKING
    if normalized in waiting_values:
        return InstanceStatus.WAITING_USER_INPUT
    return InstanceStatus.UNKNOWN


def parse_opencode_status_payload(data) -> InstanceStatus:
    raw_values = []

    if isinstance(data, dict):
        top_status = data.get("status")
        if isinstance(top_status, str):
            raw_values.append(top_status)

        for value in data.values():
            if isinstance(value, str):
                raw_values.append(value)
            elif isinstance(value, dict):
                nested_status = value.get("status")
                if isinstance(nested_status, str):
                    raw_values.append(nested_status)
                nested_state = value.get("state")
                if isinstance(nested_state, str):
                    raw_values.append(nested_state)
    elif isinstance(data, list):
        for value in data:
            if isinstance(value, str):
                raw_values.append(value)
            elif isinstance(value, dict):
                nested_status = value.get("status")
                if isinstance(nested_status, str):
                    raw_values.append(nested_status)

    statuses = [parse_opencode_status_value(v) for v in raw_values]
    statuses = [s for s in statuses if s != InstanceStatus.UNKNOWN]
    return status_from_priority(statuses)


def parse_status_from_log_line(line: str) -> InstanceStatus:
    line_lower = line.lower()
    if "session.idle" in line_lower:
        return InstanceStatus.IDLE

    if "session.status" in line_lower:
        status_match = re.search(r'["\']status["\']\s*[:=]\s*["\']?([a-zA-Z0-9._-]+)', line)
        if status_match:
            return parse_opencode_status_value(status_match.group(1))

        if " idle" in line_lower or "status=idle" in line_lower:
            return InstanceStatus.IDLE
        if " busy" in line_lower or "status=busy" in line_lower:
            return InstanceStatus.WORKING
        if " pending" in line_lower or "status=pending" in line_lower:
            return InstanceStatus.WAITING_USER_INPUT

    has_message_part_publish = (
        ("type=message.part.delta" in line_lower or "type=message.part.updated" in line_lower)
        and "publishing" in line_lower
    )
    if has_message_part_publish:
        return InstanceStatus.WORKING

    return InstanceStatus.UNKNOWN


def extract_log_timestamp_epoch(line: str) -> Optional[float]:
    m = re.search(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\b", line)
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1)).timestamp()
    except:
        return None


def get_process_start_epoch(pid: int) -> Optional[float]:
    proc_path = Path(f"/proc/{pid}")
    if not proc_path.exists():
        return None
    try:
        return proc_path.stat().st_ctime
    except:
        return None


def choose_opencode_log_file(pid: int, log_files: List[Path]) -> Optional[Path]:
    if not log_files:
        return None

    proc_start = get_process_start_epoch(pid)
    sorted_logs = sorted(log_files, key=lambda f: f.stat().st_mtime, reverse=True)
    if proc_start is None:
        return sorted_logs[0]

    for log_file in sorted_logs:
        try:
            if log_file.stat().st_mtime >= proc_start - 120:
                return log_file
        except:
            continue
    return sorted_logs[0]


def get_opencode_status_log(pid: int) -> InstanceStatus:
    log_dir = Path.home() / ".local/share/opencode/log"
    if not log_dir.exists():
        return InstanceStatus.UNKNOWN
    log_files = list(log_dir.glob("*.log"))
    if not log_files:
        return InstanceStatus.UNKNOWN

    latest_log = choose_opencode_log_file(pid, log_files)
    if latest_log is None:
        return InstanceStatus.UNKNOWN

    try:
        with open(latest_log, 'r') as f:
            lines = f.readlines()
        now = time.time()
        for line in reversed(lines[-500:]):
            status = parse_status_from_log_line(line)
            if status == InstanceStatus.UNKNOWN:
                continue

            if status == InstanceStatus.WORKING:
                event_ts = extract_log_timestamp_epoch(line)
                if event_ts is not None and now - event_ts > 90:
                    return InstanceStatus.IDLE

            return status
    except:
        pass
    return InstanceStatus.UNKNOWN


def find_codex_instances() -> List[dict]:
    instances = []
    ps_output = run_cmd("ps -e -o pid=,ppid=,args=")
    seen_main = set()
    for line in ps_output.split('\n'):
        if not line.strip() or 'codex' not in line.lower():
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            args = parts[2]
            if 'codex-linux' in args or ('codex' in args and 'vendor' in args):
                if ppid not in seen_main:
                    instances.append({
                        "pid": ppid,
                        "core_pid": pid,
                        "work_dir": get_work_dir(ppid),
                        "args": args
                    })
                    seen_main.add(ppid)
        except ValueError:
            continue
    return instances


def get_codex_status_ws(port: int) -> InstanceStatus:
    if not websocket:
        return InstanceStatus.UNKNOWN
    try:
        ws = websocket.create_connection(f"ws://127.0.0.1:{port}", timeout=3)
        init_msg = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "status-checker", "version": "1.0"},
                "capabilities": {}
            }
        })
        ws.send(init_msg)
        ws.settimeout(3)
        result = ws.recv()
        ws.close()
        data = json.loads(result)
        if "result" in data:
            return InstanceStatus.IDLE
    except:
        pass
    return InstanceStatus.UNKNOWN


def get_codex_status_process(pid: int) -> InstanceStatus:
    lock_files = list(Path.home().glob(".codex/tmp/arg*/*.lock"))
    if not lock_files:
        return InstanceStatus.IDLE
    cpu_str = run_cmd(f"ps -p {pid} -o %cpu=")
    try:
        cpu = float(cpu_str.strip())
        if cpu > 1.0:
            return InstanceStatus.WORKING
    except:
        pass
    return InstanceStatus.WAITING_USER_INPUT


def find_claude_instances() -> List[dict]:
    instances = []
    ps_output = run_cmd("ps -e -o pid=,args=")
    for line in ps_output.split('\n'):
        if not line.strip() or 'claude' not in line.lower():
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            args = parts[1]
            if args.strip() == 'claude' or (args.startswith('claude') and 'node' not in args):
                instances.append({
                    "pid": pid,
                    "work_dir": get_work_dir(pid),
                    "args": args
                })
        except ValueError:
            continue
    return instances


def get_claude_status_history() -> InstanceStatus:
    history_file = Path.home() / ".claude" / "history.jsonl"
    if not history_file.exists():
        return InstanceStatus.UNKNOWN
    try:
        with open(history_file, 'r') as f:
            lines = f.readlines()
        if not lines:
            return InstanceStatus.UNKNOWN
        last_line = lines[-1].strip()
        if last_line:
            data = json.loads(last_line)
            timestamp = data.get("timestamp", 0)
            if timestamp > 1e12:
                timestamp = timestamp / 1000
            now = time.time()
            if now - timestamp < 300:
                return InstanceStatus.WORKING
            elif now - timestamp < 3600:
                return InstanceStatus.IDLE
    except:
        pass
    return InstanceStatus.UNKNOWN


def get_opencode_status_log_with_details(pid: int) -> tuple[InstanceStatus, dict]:
    details = {}
    log_dir = Path.home() / ".local/share/opencode/log"
    if not log_dir.exists():
        details["log_reason"] = "log_dir_missing"
        return InstanceStatus.UNKNOWN, details

    log_files = list(log_dir.glob("*.log"))
    if not log_files:
        details["log_reason"] = "log_files_missing"
        return InstanceStatus.UNKNOWN, details

    latest_log = choose_opencode_log_file(pid, log_files)
    if latest_log is None:
        details["log_reason"] = "log_select_failed"
        return InstanceStatus.UNKNOWN, details

    details["log_file"] = str(latest_log)
    try:
        details["log_mtime"] = int(latest_log.stat().st_mtime)
    except:
        pass

    try:
        with open(latest_log, 'r') as f:
            lines = f.readlines()
        now = time.time()
        for line in reversed(lines[-500:]):
            status = parse_status_from_log_line(line)
            if status == InstanceStatus.UNKNOWN:
                continue

            details["log_last_status_line"] = line.strip()[:220]
            event_ts = extract_log_timestamp_epoch(line)
            if event_ts is not None:
                details["log_last_status_age_sec"] = int(max(0, now - event_ts))

            if status == InstanceStatus.WORKING and event_ts is not None and now - event_ts > 90:
                details["log_working_stale"] = True
                return InstanceStatus.IDLE, details

            return status, details
    except:
        details["log_reason"] = "log_read_failed"
        return InstanceStatus.UNKNOWN, details

    details["log_reason"] = "no_status_event"
    return InstanceStatus.UNKNOWN, details


def status_priority(status: InstanceStatus) -> int:
    if status == InstanceStatus.WORKING:
        return 3
    if status == InstanceStatus.WAITING_USER_INPUT:
        return 2
    if status == InstanceStatus.IDLE:
        return 1
    return 0


def build_ppid_map() -> Dict[int, int]:
    ppid_map = {}
    ps_output = run_cmd("ps -e -o pid=,ppid=")
    for line in ps_output.split('\n'):
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            ppid_map[pid] = ppid
        except ValueError:
            continue
    return ppid_map


def is_ancestor(ancestor: int, descendant: int, ppid_map: Dict[int, int], max_depth: int = 64) -> bool:
    current = descendant
    depth = 0
    seen = set()
    while current > 0 and depth <= max_depth and current not in seen:
        if current == ancestor:
            return True
        seen.add(current)
        parent = ppid_map.get(current)
        if parent is None or parent == current:
            break
        current = parent
        depth += 1
    return False


def are_related_pids(pid_a: int, pid_b: int, ppid_map: Dict[int, int]) -> bool:
    return is_ancestor(pid_a, pid_b, ppid_map) or is_ancestor(pid_b, pid_a, ppid_map)


def merge_related_instances(instances: List[ClientInstance]) -> List[ClientInstance]:
    ppid_map = build_ppid_map()
    merged = []

    for client_type in ["opencode", "codex", "claude"]:
        group = [inst for inst in instances if inst.client_type == client_type]
        visited = set()

        for i, inst in enumerate(group):
            if i in visited:
                continue

            cluster_indices = {i}
            changed = True
            while changed:
                changed = False
                for j, other in enumerate(group):
                    if j in cluster_indices:
                        continue
                    if any(are_related_pids(group[k].pid, other.pid, ppid_map) for k in cluster_indices):
                        cluster_indices.add(j)
                        changed = True

            for idx in cluster_indices:
                visited.add(idx)

            cluster = [group[idx] for idx in sorted(cluster_indices)]
            best = max(cluster, key=lambda x: status_priority(x.status))
            merged_inst = ClientInstance(
                client_type=client_type,
                pid=min(c.pid for c in cluster),
                work_dir=best.work_dir,
                status=best.status,
                api_endpoint=best.api_endpoint,
                details=dict(best.details),
            )
            member_pids = sorted(c.pid for c in cluster)
            merged_inst.details["merged_member_pids"] = member_pids
            merged_inst.details["merged_member_count"] = len(member_pids)
            if len(member_pids) > 1:
                merged_inst.details["merged_by_process_relation"] = True

            merged.append(merged_inst)

    return merged


def get_ancestor_distances(start_pid: int, ppid_map: Dict[int, int], max_depth: int = 64) -> Dict[int, int]:
    distances = {}
    current = start_pid
    depth = 0
    while current > 0 and depth <= max_depth and current not in distances:
        distances[current] = depth
        parent = ppid_map.get(current)
        if parent is None or parent == current:
            break
        current = parent
        depth += 1
    return distances


def parse_xprop_title(xprop_output: str) -> str:
    for key in ["_NET_WM_NAME", "WM_NAME"]:
        for line in xprop_output.split('\n'):
            if not line.startswith(key):
                continue
            if "= " not in line:
                continue
            value = line.split("= ", 1)[1].strip()
            if value.startswith('"') and value.endswith('"') and len(value) >= 2:
                value = value[1:-1]
            return value
    return ""


def list_x11_windows() -> List[dict]:
    if not os.environ.get("DISPLAY"):
        return []

    root_props = run_cmd("xprop -root _NET_CLIENT_LIST_STACKING 2>/dev/null")
    if not root_props:
        root_props = run_cmd("xprop -root _NET_CLIENT_LIST 2>/dev/null")
    if not root_props:
        return []

    window_ids = re.findall(r"0x[0-9a-fA-F]+", root_props)
    windows = []
    for wid in window_ids:
        props = run_cmd(f"xprop -id {wid} _NET_WM_PID _NET_WM_NAME WM_NAME 2>/dev/null")
        if not props:
            continue
        pid_match = re.search(r"_NET_WM_PID\(CARDINAL\) = (\d+)", props)
        if not pid_match:
            continue
        try:
            wpid = int(pid_match.group(1))
        except ValueError:
            continue

        windows.append({
            "id": wid,
            "pid": wpid,
            "title": parse_xprop_title(props),
        })
    return windows


def attach_x11_windows(instances: List[ClientInstance]) -> dict:
    windows = list_x11_windows()
    if not windows:
        return {"window_count": 0, "matched_instances": 0}

    ppid_map = build_ppid_map()
    matched_instances = 0

    for inst in instances:
        root_pids = [inst.pid]
        member_pids = inst.details.get("merged_member_pids")
        if isinstance(member_pids, list):
            for member_pid in member_pids:
                if isinstance(member_pid, int) and member_pid > 0 and member_pid not in root_pids:
                    root_pids.append(member_pid)

        core_pid = inst.details.get("core_pid")
        if isinstance(core_pid, int) and core_pid > 0:
            if core_pid not in root_pids:
                root_pids.append(core_pid)
        elif isinstance(core_pid, str) and core_pid.isdigit():
            core_pid_int = int(core_pid)
            if core_pid_int not in root_pids:
                root_pids.append(core_pid_int)

        ancestor_maps = []
        for root_pid in root_pids:
            ancestor_maps.append((root_pid, get_ancestor_distances(root_pid, ppid_map)))

        best_match = None
        candidate_count = 0
        for win in windows:
            wpid = win["pid"]
            best_distance = None
            matched_root_pid = None

            for root_pid, distances in ancestor_maps:
                if wpid not in distances:
                    continue
                distance = distances[wpid]
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    matched_root_pid = root_pid

            if best_distance is None:
                continue

            candidate_count += 1
            score = (best_distance, 0 if wpid in root_pids else 1)
            if best_match is None or score < best_match["score"]:
                best_match = {
                    "window": win,
                    "score": score,
                    "distance": best_distance,
                    "matched_root_pid": matched_root_pid,
                }

        inst.details["x11_candidate_count"] = candidate_count
        if not best_match:
            continue

        matched_instances += 1
        inst.window_id = best_match["window"]["id"]
        inst.window_pid = best_match["window"]["pid"]
        inst.window_title = best_match["window"]["title"] or "未知"
        inst.window_match_distance = best_match["distance"]
        inst.details["x11_matched_root_pid"] = best_match["matched_root_pid"]

    return {"window_count": len(windows), "matched_instances": matched_instances}


def collect_all_instances(verbose: bool = True) -> List[ClientInstance]:
    instances = []

    if verbose:
        print("\n[1/4] 检测 opencode 实例 (SSE API)...")
    opencode_list = find_opencode_instances()
    sse_ports = scan_opencode_ports()
    sse_available = len(sse_ports) > 0
    for inst in opencode_list:
        if sse_available:
            status = get_opencode_status_sse(sse_ports[0])
            endpoint = f"http://127.0.0.1:{sse_ports[0]}"
            opencode_debug = {}
        else:
            status, opencode_debug = get_opencode_status_log_with_details(inst["pid"])
            endpoint = None
        instances.append(ClientInstance(
            client_type="opencode",
            pid=inst["pid"],
            work_dir=inst["work_dir"],
            status=status,
            api_endpoint=endpoint,
            details={"sse_available": sse_available, "ports": sse_ports, **opencode_debug}
        ))
    if verbose:
        print(f"  找到 {len(opencode_list)} 个实例, SSE {'可用 (端口: ' + str(sse_ports) + ')' if sse_available else '不可用 (使用日志检测)'}")

    if verbose:
        print("\n[2/4] 检测 codex 实例 (JSON-RPC WebSocket)...")
    codex_list = find_codex_instances()
    ws_port = None
    for port in [37173, 18080, 18081]:
        if check_port(port):
            ws_port = port
            break
    ws_available = ws_port is not None
    for inst in codex_list:
        if ws_available:
            status = get_codex_status_ws(ws_port)
            endpoint = f"ws://127.0.0.1:{ws_port}"
        else:
            status = get_codex_status_process(inst["pid"])
            endpoint = None
        instances.append(ClientInstance(
            client_type="codex",
            pid=inst["pid"],
            work_dir=inst["work_dir"],
            status=status,
            api_endpoint=endpoint,
            details={"core_pid": inst.get("core_pid"), "ws_available": ws_available}
        ))
    if verbose:
        print(f"  找到 {len(codex_list)} 个实例, WebSocket {'可用 (端口: ' + str(ws_port) + ')' if ws_available else '不可用 (使用进程检测)'}")

    if verbose:
        print("\n[3/4] 检测 claude 实例 (JSON Stream)...")
    claude_list = find_claude_instances()
    for inst in claude_list:
        status = get_claude_status_history()
        if status == InstanceStatus.UNKNOWN:
            status = InstanceStatus.IDLE
        instances.append(ClientInstance(
            client_type="claude",
            pid=inst["pid"],
            work_dir=inst["work_dir"],
            status=status,
            details={"json_stream": "claude --print --output-format stream-json"}
        ))
    if verbose:
        print(f"  找到 {len(claude_list)} 个实例")

    before_merge_count = len(instances)
    instances = merge_related_instances(instances)
    if verbose and len(instances) != before_merge_count:
        print(
            f"\n[归并] 检测到从属关系进程: "
            f"{before_merge_count} -> {len(instances)} 个实例"
        )

    if verbose:
        print("\n[4/4] 匹配 X11 窗口...")
    x11_stats = attach_x11_windows(instances)
    if verbose:
        if x11_stats["window_count"] == 0:
            print("  未发现可用 X11 窗口信息 (DISPLAY/xprop 或窗口属性不可用)")
        else:
            print(
                f"  扫描到 {x11_stats['window_count']} 个窗口, "
                f"匹配到 {x11_stats['matched_instances']}/{len(instances)} 个实例"
            )

    return instances


def list_instances_snapshot() -> List[dict]:
    instances = collect_all_instances(verbose=False)
    snapshot = []
    for inst in instances:
        snapshot.append({
            "client_type": inst.client_type,
            "pid": inst.pid,
            "work_dir": str(inst.work_dir),
            "status": inst.status.name,
            "status_text": inst.status.value,
            "api_endpoint": inst.api_endpoint,
            "window_id": inst.window_id,
            "window_pid": inst.window_pid,
            "window_title": inst.window_title,
            "window_match_distance": inst.window_match_distance,
            "details": dict(inst.details),
        })
    return snapshot


def print_results(instances: List[ClientInstance]):
    print("\n" + "=" * 80)
    print("枚举结果")
    print("=" * 80)

    for client_type, label, api_name in [
        ("opencode", "OpenCode", "SSE API"),
        ("codex", "Codex", "JSON-RPC WebSocket"),
        ("claude", "Claude Code", "JSON Stream")
    ]:
        type_instances = [i for i in instances if i.client_type == client_type]
        print(f"\n【{label} 实例】共 {len(type_instances)} 个 ({api_name})")
        print("-" * 40)
        for i, inst in enumerate(type_instances, 1):
            print(f"  实例 {i}:")
            print(f"    PID: {inst.pid}")
            print(f"    工作目录: {inst.work_dir}")
            print(f"    状态: {inst.status.value}")
            if inst.window_id:
                print(f"    X11 窗口: {inst.window_id}")
                print(f"    窗口 PID: {inst.window_pid}")
                print(f"    窗口标题: {inst.window_title}")
                print(f"    匹配距离: {inst.window_match_distance}")
            else:
                print("    X11 窗口: 未匹配")
            if inst.api_endpoint:
                print(f"    API 端点: {inst.api_endpoint}")
            if inst.details:
                extra = ", ".join(f"{k}={v}" for k, v in inst.details.items())
                print(f"    详情: {extra}")
        print()

    print("=" * 80)
    print("统计信息")
    print("=" * 80)
    by_type = {}
    by_status = {}
    for inst in instances:
        by_type[inst.client_type] = by_type.get(inst.client_type, 0) + 1
        by_status[inst.status.value] = by_status.get(inst.status.value, 0) + 1
    matched_windows = sum(1 for inst in instances if inst.window_id)
    print("\n按客户端类型:")
    for t, c in by_type.items():
        print(f"  {t}: {c}")
    print("\n按状态:")
    for s, c in by_status.items():
        print(f"  {s}: {c}")
    print(f"\nX11 窗口匹配: {matched_windows}/{len(instances)}")

    print("\n" + "=" * 80)
    print("API 使用说明")
    print("=" * 80)
    print("""
1. OpenCode SSE API:
   - 启动服务: opencode serve --port 4096
   - 连接 SSE: GET http://localhost:4096/global/event
   - 查询状态: GET http://localhost:4096/session/status

2. Codex JSON-RPC WebSocket:
   - 启动服务: codex app-server --listen ws://127.0.0.1:18080
   - 初始化: {"jsonrpc":"2.0","id":1,"method":"initialize",...}
   - 获取线程: {"jsonrpc":"2.0","id":2,"method":"thread/loaded/list",...}

3. Claude Code JSON Stream:
   - 非交互模式: claude --print --output-format json "prompt"
   - 流式输出: claude --print --output-format stream-json "prompt"
""")


def main():
    print("=" * 80)
    print("枚举所有运行中的 opencode/codex/claude 实例")
    print("=" * 80)
    instances = collect_all_instances()
    print_results(instances)


if __name__ == "__main__":
    main()
