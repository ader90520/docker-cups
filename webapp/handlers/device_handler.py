#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import glob
import time
import subprocess
from handlers.base_handler import BaseHandler, get_cups_env

CUPS_PPD_DIR = "/etc/cups/ppd"
DIAG_CACHE = {"data": [], "last_time": 0}

def run_cmd(cmd, env=None, timeout=3):
    if env is None:
        env = get_cups_env()
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=timeout)
        # 如果 127.0.0.1:631 遇到通信抖动，自动回退到默认系统环境重试一次
        if res.returncode != 0 and "CUPS_SERVER" in env:
            fallback_env = env.copy()
            del fallback_env["CUPS_SERVER"]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=fallback_env, timeout=timeout)
        return res.returncode == 0, res.stdout.strip(), res.stderr.strip()
    except Exception as e:
        return False, "", str(e)

def filter_jobs_for_printer(printer_name, pending_jobs_output):
    """只留本台的 pending jobs：job id 形如 <打印机名>-<数字>。
    别的打印机的任务/报错关键词绝不能串到本台状态上。"""
    prefix = f"{printer_name}-"
    kept = []
    for line in (pending_jobs_output or "").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        job_id = parts[0]
        if job_id.startswith(prefix) and job_id[len(prefix):].isdigit():
            kept.append(line)
    return "\n".join(kept)

def filter_lpstat_p_for_printer(printer_name, lpstat_p_output):
    """只留本台的 lpstat -p 状态行（printer <名> is idle/disabled...）。"""
    kept = []
    for line in (lpstat_p_output or "").splitlines():
        stripped = line.strip()
        for head in (f"printer {printer_name}", f"打印机 {printer_name}"):
            if stripped == head or stripped.startswith(head + " ") or stripped.startswith(head + "\t"):
                kept.append(line)
                break
    return "\n".join(kept)

def parse_printer_detailed_status(printer_name, lpstat_l_output, pending_jobs_output, lpstat_p_output):
    status_info = {
        "is_shared": False,
        "media_empty": False,
        "paper_jam": False,
        "door_open": False,
        "toner_low": False,
        "toner_empty": False,
        "error_code": "",
        "error_desc": "",
        "state_message": "空闲 (就绪)"
    }

    printer_block = ""
    is_target = False
    for line in lpstat_l_output.splitlines():
        # 名字后必须跟空白/行尾，防止 PrinterA 误吞 PrinterA2 的 block
        if any(line == head or line.startswith(head + " ") or line.startswith(head + "\t")
               for head in (f"printer {printer_name}", f"打印机 {printer_name}")):
            is_target = True
            printer_block += line + "\n"
        elif is_target:
            if line and not line.startswith(" ") and not line.startswith("\t"):
                break
            printer_block += line + "\n"

    own_jobs = filter_jobs_for_printer(printer_name, pending_jobs_output)
    block_lower = printer_block.lower()
    jobs_lower = own_jobs.lower()
    p_lower = filter_lpstat_p_for_printer(printer_name, lpstat_p_output).lower()

    if "shared" in block_lower or "printer-is-shared=true" in block_lower:
        status_info["is_shared"] = True

    # 精准捕获真实硬件错误，防止 paused / idle 被误判为缺纸
    is_e1 = any(k in block_lower for k in ["media-empty", "out-of-paper", "out of paper", "media-needed", "tray-empty", "缺纸"]) or \
            any(k in jobs_lower for k in ["waiting for paper", "media-needed", "out of paper", "tray empty", "load paper"])
    is_e2 = any(k in block_lower for k in ["cover-open", "door-open", "door open", "机盖"])
    is_e3 = any(k in block_lower for k in ["media-jam", "paper jam", "jam", "卡纸"])
    is_e4 = any(k in block_lower for k in ["toner-empty", "out of toner", "marker-supply-empty", "无墨", "更换耗材"])

    if is_e1:
        status_info["media_empty"] = True
        status_info["error_code"] = "E1"
        status_info["error_desc"] = "进纸盒缺纸 / 纸张不匹配 (E1)"
    elif is_e2:
        status_info["door_open"] = True
        status_info["error_code"] = "E2"
        status_info["error_desc"] = "打印机门盖开启 (E2)"
    elif is_e3:
        status_info["paper_jam"] = True
        status_info["error_code"] = "E3"
        status_info["error_desc"] = "打印机内部卡纸 (E3)"
    elif is_e4:
        status_info["toner_empty"] = True
        status_info["error_code"] = "E4"
        status_info["error_desc"] = "耗材耗尽 / 硒鼓异常 (E4)"

    if any(k in block_lower for k in ["toner-low", "low on toner", "墨粉低"]):
        status_info["toner_low"] = True

    # 提取状态描述文本
    for line in printer_block.splitlines():
        line_s = line.strip()
        if line_s.startswith("Status:") or line_s.startswith("状态:"):
            status_info["state_message"] = line_s.split(":", 1)[-1].strip()

    if status_info["error_code"]:
        status_info["state_message"] = f"【{status_info['error_code']}】{status_info['error_desc']}"
    elif own_jobs.strip():
        status_info["state_message"] = "正在打印出纸中..."
    elif "idle" in p_lower:
        status_info["state_message"] = "空闲"

    return status_info

def perform_system_diagnostics(has_any_printer):
    global DIAG_CACHE
    now = time.time()
    if now - DIAG_CACHE["last_time"] < 30 and DIAG_CACHE["data"]:
        return DIAG_CACHE["data"]

    issues = []
    if not os.path.exists("/dev/bus/usb"):
        issues.append({
            "level": "danger",
            "title": "USB 设备节点未挂载",
            "detail": "宿主机 /dev/bus/usb 未映射进容器，打印机与扫描仪无法通信。"
        })

    ok_avahi, out_a, _ = run_cmd(["sh", "-c", "pgrep -x avahi-daemon || ps -ef | grep [a]vahi-daemon"], timeout=1)
    if not ok_avahi or not out_a:
        issues.append({
            "level": "danger",
            "title": "Avahi mDNS 服务离线",
            "detail": "Avahi 广播未运行，苹果 iPhone/Mac 无法通过隔空打印搜索到设备。"
        })

    if not has_any_printer:
        issues.append({
            "level": "warning",
            "title": "系统未添加打印机",
            "detail": "当前未配置有效队列，请在【设备管理】中添加打印机硬件。"
        })

    DIAG_CACHE["data"] = issues
    DIAG_CACHE["last_time"] = now
    return issues

class DevicesHandler(BaseHandler):
    def get(self):
        printers_list = []
        default_printer = ""
        queue_count = 0
        completed_jobs = []

        try:
            env = get_cups_env()

            # 抓取队列与状态
            _, out_p, _ = run_cmd(["lpstat", "-p"], env=env, timeout=2)
            _, out_l, _ = run_cmd(["lpstat", "-p", "-l"], env=env, timeout=2)
            _, out_d, _ = run_cmd(["lpstat", "-d"], env=env, timeout=1)
            _, out_jobs, _ = run_cmd(["lpstat", "-o"], env=env, timeout=1)

            # 解析打印机列表
            for line in out_p.splitlines():
                line = line.strip()
                if line.startswith("printer ") or line.startswith("打印机 "):
                    parts = line.split()
                    if len(parts) >= 2:
                        p = parts[1].strip()
                        if p and p not in printers_list:
                            printers_list.append(p)

            # 解析默认打印机
            for line in out_d.splitlines():
                if ":" in line or "：" in line:
                    val = line.replace("：", ":").split(":")[-1].strip()
                    if val and "no system default" not in val.lower():
                        default_printer = val

            if not default_printer and printers_list:
                default_printer = printers_list[0]

            # 统计队列任务数
            for line in out_jobs.splitlines():
                if line.strip():
                    queue_count += 1

            # 最近打印记录
            _, out_comp, _ = run_cmd(["lpstat", "-W", "completed", "-o"], env=env, timeout=2)
            for line in reversed(out_comp.splitlines()[-10:]):
                line_s = line.strip()
                if line_s:
                    parts = line_s.split()
                    completed_jobs.append({
                        "job_id": parts[0] if len(parts) > 0 else "N/A",
                        "user": parts[1] if len(parts) > 1 else "local",
                        "time": " ".join(parts[3:6]) if len(parts) >= 6 else "已完成"
                    })

        except Exception as e:
            print(f"[DevicesHandler] 设备提取异常: {e}", flush=True)
            out_l = out_p = out_jobs = ""

        devices = []
        for p in printers_list:
            details = parse_printer_detailed_status(p, out_l, out_jobs, out_p)
            devices.append({
                "name": p,
                "status": details["state_message"],
                "status_msg": details["state_message"],
                "is_default": (p == default_printer),
                "is_shared": details["is_shared"],
                "media_empty": details["media_empty"],
                "paper_jam": details["paper_jam"],
                "door_open": details["door_open"],
                "toner_low": details["toner_low"],
                "toner_empty": details["toner_empty"],
                "error_code": details["error_code"],
                "error_desc": details["error_desc"],
                "pending_jobs": len([l for l in filter_jobs_for_printer(p, out_jobs).splitlines() if l.strip()]),
                "has_error": bool(details["error_code"])
            })

        self.write_json(True, "", data={
            "printers": devices,
            "default": default_printer,
            "diagnostics": perform_system_diagnostics(has_any_printer=bool(printers_list)),
            "queue_count": queue_count,
            "completed_jobs": completed_jobs
        })
