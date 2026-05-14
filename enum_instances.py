#!/usr/bin/env python3
import os
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Tuple

class ProcessInfo:
    def __init__(self, pid: int, ppid: int, name: str, cmdline: str, status: str):
        self.pid = pid
        self.ppid = ppid
        self.name = name
        self.cmdline = cmdline
        self.status = status

class InstanceStatus:
    IDLE = "空闲"
    WAITING_USER_INPUT = "等待用户输入"
    WORKING = "工作中"
    UNKNOWN = "未知"

class CodexInstance:
    def __init__(self, pid: int, main_pid: int, core_pid: int, work_dir: str, status: str):
        self.pid = pid
        self.main_pid = main_pid
        self.core_pid = core_pid
        self.work_dir = work_dir
        self.status = status
        self.lock_file = None
        self.session_log = None
        self.last_activity = None

class OpenCodeInstance:
    def __init__(self, pid: int, work_dir: str, status: str):
        self.pid = pid
        self.work_dir = work_dir
        self.status = status
        self.log_file = None
        self.session_id = None
        self.last_activity = None

def run_command(cmd: str) -> str:
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
        return result.stdout.strip()
    except subprocess.TimeoutExpired:
        return ""
    except Exception as e:
        print(f"命令执行失败: {cmd}, 错误: {e}")
        return ""

def get_process_list() -> List[ProcessInfo]:
    processes = []
    
    ps_output = run_command("ps -e -o pid=,ppid=,stat=,args=")
    
    for line in ps_output.split('\n'):
        if not line.strip():
            continue
        
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            status = parts[2]
            cmdline = parts[3]
            
            name = cmdline.split()[0] if cmdline else ""
            
            processes.append(ProcessInfo(pid, ppid, name, cmdline, status))
        except (ValueError, IndexError):
            continue
    
    return processes

def find_codex_processes(processes: List[ProcessInfo]) -> List[Tuple[int, int]]:
    codex_pairs = []
    
    codex_processes = []
    for proc in processes:
        if re.search(r'codex(-cli)?', proc.name, re.IGNORECASE):
            codex_processes.append(proc)
    
    for proc in codex_processes:
        if 'node' in proc.name.lower() and 'codex' in proc.cmdline.lower():
            for child in codex_processes:
                if child.ppid == proc.pid and 'codex' in child.name.lower():
                    codex_pairs.append((proc.pid, child.pid))
                    break
    
    if not codex_pairs:
        for proc in codex_processes:
            codex_pairs.append((proc.pid, proc.pid))
    
    return codex_pairs

def find_opencode_processes(processes: List[ProcessInfo]) -> List[int]:
    opencode_pids = []
    
    for proc in processes:
        if re.search(r'opencode', proc.name, re.IGNORECASE):
            opencode_pids.append(proc.pid)
        elif re.search(r'opencode', proc.cmdline, re.IGNORECASE):
            opencode_pids.append(proc.pid)
    
    return opencode_pids

def get_codex_work_dir(pid: int) -> str:
    cwd_path = f"/proc/{pid}/cwd"
    if os.path.exists(cwd_path):
        try:
            return os.readlink(cwd_path)
        except:
            pass
    
    return "未知"

def get_opencode_work_dir(pid: int) -> str:
    cwd_path = f"/proc/{pid}/cwd"
    if os.path.exists(cwd_path):
        try:
            return os.readlink(cwd_path)
        except:
            pass
    
    return "未知"

def check_codex_lock_file(work_dir: str) -> Optional[str]:
    codex_home = Path.home() / ".codex"
    
    lock_files = list(codex_home.glob("tmp/arg*/*.lock"))
    for lock_file in lock_files:
        if lock_file.exists():
            return str(lock_file)
    
    return None

def check_codex_session_log(work_dir: str) -> Optional[str]:
    codex_home = Path.home() / ".codex"
    sessions_dir = codex_home / "sessions"
    
    if not sessions_dir.exists():
        return None
    
    today = datetime.now()
    today_dir = sessions_dir / str(today.year) / f"{today.month:02d}" / f"{today.day:02d}"
    
    if not today_dir.exists():
        return None
    
    jsonl_files = list(today_dir.glob("rollout-*.jsonl"))
    if jsonl_files:
        return str(max(jsonl_files, key=os.path.getmtime))
    
    return None

def get_codex_last_activity(session_log: str) -> Optional[datetime]:
    if not session_log or not os.path.exists(session_log):
        return None
    
    try:
        with open(session_log, 'r') as f:
            lines = f.readlines()
            
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            
            timestamp_match = re.search(r'"timestamp"\s*:\s*"([^"]+)"', line)
            if timestamp_match:
                timestamp_str = timestamp_match.group(1)
                try:
                    return datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
                except:
                    continue
    except:
        pass
    
    return None

def determine_codex_status(pid: int, core_pid: int, work_dir: str) -> str:
    lock_file = check_codex_lock_file(work_dir)
    
    session_log = check_codex_session_log(work_dir)
    last_activity = get_codex_last_activity(session_log)
    
    status_output = run_command(f"ps -p {core_pid} -o stat=")
    proc_status = status_output.strip()
    
    if not lock_file:
        if last_activity:
            time_diff = datetime.now() - last_activity.replace(tzinfo=None)
            if time_diff < timedelta(minutes=5):
                return InstanceStatus.WAITING_USER_INPUT
            else:
                return InstanceStatus.IDLE
        else:
            return InstanceStatus.IDLE
    
    if 'R' in proc_status:
        return InstanceStatus.WORKING
    elif 'S' in proc_status:
        return InstanceStatus.WAITING_USER_INPUT
    else:
        return InstanceStatus.UNKNOWN

def check_opencode_log_file(pid: int) -> Optional[str]:
    log_dir = Path.home() / ".local/share/opencode/log"
    
    if not log_dir.exists():
        return None
    
    log_files = list(log_dir.glob("*.log"))
    if not log_files:
        return None
    
    latest_log = max(log_files, key=os.path.getmtime)
    
    try:
        with open(latest_log, 'r') as f:
            lines = f.readlines()
        
        for line in reversed(lines):
            if "session.idle" in line:
                return InstanceStatus.IDLE
            elif "message.part.delta" in line or "message.part.updated" in line:
                return InstanceStatus.WORKING
            elif "session.status" in line:
                return InstanceStatus.WAITING_USER_INPUT
    except:
        pass
    
    return None

def determine_opencode_status(pid: int) -> str:
    if has_active_network_connection(pid):
        return InstanceStatus.WORKING
    
    log_status = check_opencode_log_file(pid)
    if log_status:
        return log_status
    
    cpu_usage = get_process_cpu_usage(pid)
    if cpu_usage > 5.0:
        return InstanceStatus.WORKING
    
    status_output = run_command(f"ps -p {pid} -o stat=")
    proc_status = status_output.strip()
    
    if 'R' in proc_status:
        return InstanceStatus.WORKING
    elif 'S' in proc_status:
        return InstanceStatus.WAITING_USER_INPUT
    
    return InstanceStatus.UNKNOWN

def get_process_cpu_usage(pid: int) -> float:
    try:
        output = run_command(f"ps -p {pid} -o %cpu=")
        cpu_str = output.strip()
        if cpu_str:
            return float(cpu_str)
    except:
        pass
    return 0.0

def has_active_network_connection(pid: int) -> bool:
    output = run_command(f"lsof -p {pid} | grep -i 'tcp\\|udp' | grep ESTABLISHED")
    return bool(output.strip())

def main():
    print("=" * 80)
    print("枚举所有运行中的 codex 和 opencode 实例")
    print("=" * 80)
    
    print("\n[1/4] 获取进程列表...")
    processes = get_process_list()
    print(f"找到 {len(processes)} 个进程")
    
    print("\n[2/4] 查找 codex 实例...")
    codex_pairs = find_codex_processes(processes)
    print(f"找到 {len(codex_pairs)} 个 codex 实例")
    
    print("\n[3/4] 查找 opencode 实例...")
    opencode_pids = find_opencode_processes(processes)
    print(f"找到 {len(opencode_pids)} 个 opencode 实例")
    
    print("\n[4/4] 分析实例状态...")
    codex_instances = []
    for main_pid, core_pid in codex_pairs:
        work_dir = get_codex_work_dir(main_pid)
        status = determine_codex_status(main_pid, core_pid, work_dir)
        
        instance = CodexInstance(main_pid, main_pid, core_pid, work_dir, status)
        instance.lock_file = check_codex_lock_file(work_dir)
        instance.session_log = check_codex_session_log(work_dir)
        instance.last_activity = get_codex_last_activity(instance.session_log)
        
        codex_instances.append(instance)
    
    opencode_instances = []
    for pid in opencode_pids:
        work_dir = get_opencode_work_dir(pid)
        status = determine_opencode_status(pid)
        
        instance = OpenCodeInstance(pid, work_dir, status)
        
        log_dir = Path.home() / ".local/share/opencode/log"
        if log_dir.exists():
            log_files = list(log_dir.glob("*.log"))
            if log_files:
                instance.log_file = str(max(log_files, key=os.path.getmtime))
        
        opencode_instances.append(instance)
    
    print("\n" + "=" * 80)
    print("枚举结果")
    print("=" * 80)
    
    print(f"\n【Codex 实例】共 {len(codex_instances)} 个")
    print("-" * 40)
    for i, instance in enumerate(codex_instances, 1):
        print(f"实例 {i}:")
        print(f"  主进程 PID: {instance.main_pid}")
        print(f"  核心进程 PID: {instance.core_pid}")
        print(f"  工作目录: {instance.work_dir}")
        print(f"  状态: {instance.status}")
        if instance.lock_file:
            print(f"  锁文件: {instance.lock_file}")
        if instance.session_log:
            print(f"  会话日志: {instance.session_log}")
        if instance.last_activity:
            print(f"  最后活动: {instance.last_activity}")
        print()
    
    print(f"\n【OpenCode 实例】共 {len(opencode_instances)} 个")
    print("-" * 40)
    for i, instance in enumerate(opencode_instances, 1):
        print(f"实例 {i}:")
        print(f"  进程 PID: {instance.pid}")
        print(f"  工作目录: {instance.work_dir}")
        print(f"  状态: {instance.status}")
        if instance.log_file:
            print(f"  日志文件: {instance.log_file}")
        if instance.session_id:
            print(f"  会话 ID: {instance.session_id}")
        if instance.last_activity:
            print(f"  最后活动: {instance.last_activity}")
        print()
    
    print("=" * 80)
    print("统计信息")
    print("=" * 80)
    
    codex_status_count = {}
    for instance in codex_instances:
        status = instance.status
        codex_status_count[status] = codex_status_count.get(status, 0) + 1
    
    opencode_status_count = {}
    for instance in opencode_instances:
        status = instance.status
        opencode_status_count[status] = opencode_status_count.get(status, 0) + 1
    
    print(f"\nCodex 状态分布:")
    for status, count in codex_status_count.items():
        print(f"  {status}: {count}")
    
    print(f"\nOpenCode 状态分布:")
    for status, count in opencode_status_count.items():
        print(f"  {status}: {count}")
    
    print("\n" + "=" * 80)
    print("完成!")
    print("=" * 80)

if __name__ == "__main__":
    main()