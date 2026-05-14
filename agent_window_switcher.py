#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional

import fcntl

from enum_clients import list_instances_snapshot

DEFAULT_STATE_FILE = Path(__file__).resolve().parent / ".state" / "agent-window-switcher" / "state.json"
STATE_FILE = Path(os.environ.get("AGENT_SWITCHER_STATE_FILE", str(DEFAULT_STATE_FILE)))
POLL_INTERVAL = 0.5
DEFAULT_TARGET_TYPES = {"opencode", "codex", "claude"}


def run_cmd(cmd: str, timeout: int = 2) -> str:
    try:
        res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return res.stdout.strip()
    except Exception:
        return ""


@contextmanager
def locked_state_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        f.seek(0)
        raw = f.read().strip()
        if raw:
            try:
                data = json.loads(raw)
            except Exception:
                data = default_state()
        else:
            data = default_state()

        yield data

        f.seek(0)
        f.truncate(0)
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def default_state() -> dict:
    return {
        "instances": {},
        "idle_cycle_order": [],
        "idle_cycle_index": -1,
        "updated_at": 0,
    }


def parse_active_window_id() -> Optional[str]:
    out = run_cmd("xprop -root _NET_ACTIVE_WINDOW 2>/dev/null")
    if not out:
        return None
    # _NET_ACTIVE_WINDOW(WINDOW): window id # 0x5800005
    if "0x" not in out:
        return None
    wid = out.split("0x", 1)[1].strip().split()[0]
    if not wid:
        return None
    return "0x" + wid.lower()


def normalize_window_id(wid: Optional[str]) -> Optional[str]:
    if not wid:
        return None
    wid = wid.strip().lower()
    if not wid.startswith("0x"):
        return None
    return wid


def window_exists(wid: Optional[str]) -> bool:
    wid = normalize_window_id(wid)
    if not wid:
        return False
    out = run_cmd(f"xprop -id {wid} _NET_WM_PID 2>/dev/null")
    return bool(out)


def window_has_urgency(wid: Optional[str]) -> bool:
    wid = normalize_window_id(wid)
    if not wid:
        return False
    hints = run_cmd(f"xprop -id {wid} WM_HINTS 2>/dev/null")
    return "UrgencyHint" in hints


def set_window_urgency(wid: Optional[str]) -> bool:
    wid = normalize_window_id(wid)
    if not wid:
        return False
    cmd = f"xdotool set_window --urgency 1 {wid}"
    result = subprocess.run(cmd, shell=True)
    return result.returncode == 0


def focus_window(wid: Optional[str]) -> bool:
    wid = normalize_window_id(wid)
    if not wid:
        return False

    r1 = subprocess.run(f"wmctrl -ia {wid}", shell=True)
    if r1.returncode == 0:
        return True

    r2 = subprocess.run(f"xdotool windowactivate {wid}", shell=True)
    return r2.returncode == 0


def make_instance_id(inst: dict) -> str:
    ctype = inst.get("client_type", "unknown")
    details = inst.get("details") or {}
    merged = details.get("merged_member_pids")
    if isinstance(merged, list) and merged:
        merged_key = ",".join(str(x) for x in sorted(int(v) for v in merged if str(v).isdigit()))
        if merged_key:
            return f"{ctype}:members:{merged_key}"

    pid = inst.get("pid")
    return f"{ctype}:pid:{pid}"


def status_rank(status: str) -> int:
    if status == "WORKING":
        return 3
    if status == "WAITING_USER_INPUT":
        return 2
    if status == "IDLE":
        return 1
    return 0


def refresh_idle_cycle(state: dict, instances: List[dict]):
    idle_windows = []
    for inst in instances:
        status = inst.get("status")
        wid = normalize_window_id(inst.get("window_id"))
        if status in {"IDLE", "WAITING_USER_INPUT"} and wid and window_exists(wid):
            idle_windows.append(wid)

    # 去重并稳定排序
    unique_idle = sorted(set(idle_windows))
    old_order = [normalize_window_id(w) for w in state.get("idle_cycle_order", []) if normalize_window_id(w)]
    old_order = [w for w in old_order if w in unique_idle]

    for w in unique_idle:
        if w not in old_order:
            old_order.append(w)

    state["idle_cycle_order"] = old_order
    if not old_order:
        state["idle_cycle_index"] = -1
    elif state.get("idle_cycle_index", -1) >= len(old_order):
        state["idle_cycle_index"] = -1


def mark_need_review_transitions(state: dict, instances: List[dict], now_ts: float):
    state_instances = state.setdefault("instances", {})
    current_ids = set()

    for inst in instances:
        if inst.get("client_type") not in DEFAULT_TARGET_TYPES:
            continue
        inst_id = make_instance_id(inst)
        current_ids.add(inst_id)

        rec = state_instances.setdefault(inst_id, {
            "last_status": "UNKNOWN",
            "need_review": False,
            "completed_at": 0.0,
            "last_window_id": None,
            "last_seen_at": 0.0,
            "window_title": "",
            "client_type": inst.get("client_type"),
            "pid": inst.get("pid"),
        })

        cur_status = str(inst.get("status") or "UNKNOWN")
        last_status = str(rec.get("last_status") or "UNKNOWN")
        wid = normalize_window_id(inst.get("window_id"))

        rec["client_type"] = inst.get("client_type")
        rec["pid"] = inst.get("pid")
        rec["last_window_id"] = wid
        rec["window_title"] = inst.get("window_title") or ""
        rec["last_seen_at"] = now_ts

        # 工作中 -> 空闲/等待用户输入: 标记待查看
        if last_status == "WORKING" and cur_status in {"IDLE", "WAITING_USER_INPUT"}:
            rec["need_review"] = True
            rec["completed_at"] = now_ts
            if wid and window_exists(wid) and not window_has_urgency(wid):
                set_window_urgency(wid)

        rec["last_status"] = cur_status

    # 清理太久未出现的实例
    stale_ids = []
    for inst_id, rec in state_instances.items():
        if inst_id not in current_ids and now_ts - float(rec.get("last_seen_at", 0.0)) > 120:
            stale_ids.append(inst_id)
    for inst_id in stale_ids:
        state_instances.pop(inst_id, None)


def clear_need_review_if_focused(state: dict, focused_wid: Optional[str]):
    if not focused_wid:
        return
    focused_wid = normalize_window_id(focused_wid)
    if not focused_wid:
        return

    for rec in state.get("instances", {}).values():
        if normalize_window_id(rec.get("last_window_id")) == focused_wid and rec.get("need_review"):
            rec["need_review"] = False


def choose_switch_target(state: dict) -> Optional[str]:
    instances = state.get("instances", {})

    # 1) 优先待用户查看（完成上轮对话）
    need_review = []
    for rec in instances.values():
        wid = normalize_window_id(rec.get("last_window_id"))
        if rec.get("need_review") and wid and window_exists(wid):
            need_review.append((float(rec.get("completed_at") or 0), wid))

    if need_review:
        need_review.sort(key=lambda x: x[0], reverse=True)
        return need_review[0][1]

    # 2) 空闲轮转
    order = [normalize_window_id(w) for w in state.get("idle_cycle_order", []) if normalize_window_id(w)]
    order = [w for w in order if window_exists(w)]
    state["idle_cycle_order"] = order

    if not order:
        return None

    idx = int(state.get("idle_cycle_index", -1))
    idx = (idx + 1) % len(order)
    state["idle_cycle_index"] = idx
    return order[idx]


def clear_need_review_by_window(state: dict, wid: str):
    wid = normalize_window_id(wid)
    if not wid:
        return
    for rec in state.get("instances", {}).values():
        if normalize_window_id(rec.get("last_window_id")) == wid and rec.get("need_review"):
            rec["need_review"] = False


def snapshot_instances() -> List[dict]:
    all_items = list_instances_snapshot()
    return [i for i in all_items if i.get("client_type") in DEFAULT_TARGET_TYPES]


def run_daemon():
    if not os.environ.get("DISPLAY"):
        print("DISPLAY 未设置，无法在 X11 下运行 daemon", file=sys.stderr)
        sys.exit(1)

    print("agent_window_switcher daemon started")
    while True:
        now_ts = time.time()
        instances = snapshot_instances()
        focused = parse_active_window_id()

        with locked_state_file(STATE_FILE) as state:
            mark_need_review_transitions(state, instances, now_ts)
            clear_need_review_if_focused(state, focused)
            refresh_idle_cycle(state, instances)
            state["updated_at"] = now_ts

        time.sleep(POLL_INTERVAL)


def run_switch():
    with locked_state_file(STATE_FILE) as state:
        # switch 被单独调用时，也做一次轻量刷新，减少 stale
        now_ts = time.time()
        instances = snapshot_instances()
        mark_need_review_transitions(state, instances, now_ts)
        clear_need_review_if_focused(state, parse_active_window_id())
        refresh_idle_cycle(state, instances)

        target = choose_switch_target(state)
        if not target:
            state["updated_at"] = now_ts
            print("no target window")
            return

        ok = focus_window(target)
        if ok:
            clear_need_review_by_window(state, target)
            state["updated_at"] = now_ts
            print(target)
        else:
            state["updated_at"] = now_ts
            print(f"failed to focus {target}")


def run_status():
    with locked_state_file(STATE_FILE) as state:
        print(json.dumps(state, ensure_ascii=False, indent=2))


def run_install_hotkey(script_path: Path):
    home = Path.home()
    xbindrc = home / ".xbindkeysrc"
    marker_begin = "# BEGIN agent-window-switcher"
    marker_end = "# END agent-window-switcher"
    block = (
        f"{marker_begin}\n"
        f"\"python3 {script_path} switch\"\n"
        f"  F5\n"
        f"{marker_end}\n"
    )

    if xbindrc.exists():
        content = xbindrc.read_text(encoding="utf-8")
    else:
        content = ""

    if marker_begin in content and marker_end in content:
        pre = content.split(marker_begin, 1)[0]
        post = content.split(marker_end, 1)[1]
        content = pre.rstrip() + "\n\n" + block + post
    else:
        if content and not content.endswith("\n"):
            content += "\n"
        content += "\n" + block

    xbindrc.write_text(content, encoding="utf-8")

    subprocess.run("xbindkeys -p", shell=True)
    # 不确定是否已启动，先尝试 HUP，不行再启动
    hup = subprocess.run("killall -HUP xbindkeys", shell=True)
    if hup.returncode != 0:
        subprocess.run("xbindkeys", shell=True)

    print("installed F5 hotkey via xbindkeys")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent window switcher")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="Run polling daemon")
    sub.add_parser("switch", help="Run one window switch")
    sub.add_parser("status", help="Show state file")
    sub.add_parser("install-hotkey", help="Install F5 hotkey with xbindkeys")
    return parser


def main():
    args = build_parser().parse_args()
    if args.cmd == "daemon":
        run_daemon()
    elif args.cmd == "switch":
        run_switch()
    elif args.cmd == "status":
        run_status()
    elif args.cmd == "install-hotkey":
        run_install_hotkey(Path(__file__).resolve())


if __name__ == "__main__":
    main()
