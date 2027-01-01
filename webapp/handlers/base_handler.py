#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import glob
import time
import subprocess
import threading
import tornado.web
from concurrent.futures import ThreadPoolExecutor

UPLOAD_DIR = "/tmp/cups_web_uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# 宽松像素上限：正常手机照片（含 48MP）远低于此值，只挡解压炸弹式超大图
MAX_IMAGE_PIXELS = 100_000_000
try:
    from PIL import Image as _PILImage
    _PILImage.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
except Exception:
    pass

# 限制工作线程池并发数为 2，防止 ARM 4 核设备由于密集调度引发高负载
THREAD_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="CupsWorker")

# 单请求上限 100MB（server.py 的 max_buffer_size 另留余量，好让这里能回明确 413）
MAX_REQUEST_BYTES = 100 * 1024 * 1024

# 邮件附件可能排队增强+出纸，60 秒兜底清理绝不能删它；保留 1 小时，
# 且正在打印的文件用下面的在途登记显式保护，双保险防清理竞态。
MAIL_ATTACHMENT_RETENTION_SECONDS = 3600
_IN_FLIGHT_PATHS = set()
_IN_FLIGHT_LOCK = threading.Lock()

def protect_in_flight(path):
    if path:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT_PATHS.add(os.path.abspath(path))

def unprotect_in_flight(path):
    if path:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT_PATHS.discard(os.path.abspath(path))

def is_in_flight(path):
    with _IN_FLIGHT_LOCK:
        return os.path.abspath(path) in _IN_FLIGHT_PATHS

def cleanup_age_limit(path, default_max_age):
    """该文件允许被兜底清理的最小年龄；邮件附件单独放宽。"""
    if os.path.basename(path).startswith("mail_"):
        return max(default_max_age, MAIL_ATTACHMENT_RETENTION_SECONDS)
    return default_max_age

PRINTER_NAME_RE = re.compile(r'^[a-zA-Z0-9_.\-:+]+$')

def is_valid_printer_name(printer):
    name = str(printer).strip() if printer else ""
    return bool(name) and not name.startswith("-") and bool(PRINTER_NAME_RE.match(name))

# 纸张白名单：键为前端传值（大写），值为 CUPS 规范名与 300dpi 画布像素。
# B5 按 JIS B5（182×257mm）= 2150×3035，与前端预览比例一致。
MEDIA_SPECS = {
    "A4": ("A4", (2480, 3508)),
    "A5": ("A5", (1748, 2480)),
    "B5": ("B5", (2150, 3035)),
    "LETTER": ("Letter", (2550, 3300)),
    "LEGAL": ("Legal", (2550, 4200)),
}

def canonical_media(media):
    """白名单校验纸张，返回 CUPS 规范名；非法返回 None。"""
    spec = MEDIA_SPECS.get(str(media or "").strip().upper())
    return spec[0] if spec else None

def canvas_size_for_media(media):
    """按纸张返回 300dpi 画布尺寸；未知纸张回退 A4（入口处已先做白名单拦截）。"""
    spec = MEDIA_SPECS.get(str(media or "").strip().upper())
    return spec[1] if spec else MEDIA_SPECS["A4"][1]

_PAGE_RANGES_RE = re.compile(r'^\d+(-\d+)?(,\d+(-\d+)?)*$')

def normalize_page_ranges(raw):
    """校验并规范化 page-ranges（防 CUPS 选项注入）。
    空返回 ""；合法返回逗号分隔的规范串（如 "1-5,8"）；非法返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    # 前端提示可写空格分隔（"1-5 8"），统一成 CUPS 的逗号形式再校验
    text = re.sub(r'[\s;]+', ',', text).strip(',')
    if not _PAGE_RANGES_RE.match(text):
        return None
    for part in text.split(","):
        bounds = [int(x) for x in part.split("-")]
        if bounds[0] < 1 or bounds[-1] > 9999 or bounds[0] > bounds[-1]:
            return None
    return text

def get_cups_env():
    env = os.environ.copy()
    # 彻底杜绝 Unix Domain Socket 权限阻断与死锁，统一走回环 TCP 端口 631
    env["CUPS_SERVER"] = "127.0.0.1:631"
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    return env

class BaseHandler(tornado.web.RequestHandler):
    def set_default_headers(self):
        self.set_header("Content-Type", "application/json; charset=UTF-8")
        # 控制台与接口同源，不需要 CORS 放行；不设 Allow-Origin 可挡跨站页面调用

    def prepare(self):
        # 超限先在这里回明确 413 文案，而不是让连接被底层直接掐断
        try:
            content_length = int(self.request.headers.get("Content-Length") or 0)
        except (ValueError, TypeError):
            content_length = 0
        if content_length > MAX_REQUEST_BYTES:
            self.set_status(413)
            self.write_json(False, "上传文件过大：单次请求上限 100MB，请压缩或分批上传")
            raise tornado.web.Finish()

    def options(self, *args, **kwargs):
        self.set_status(204)
        self.finish()

    def write_json(self, success=True, msg="", data=None, **kwargs):
        resp = {
            "success": bool(success),
            "msg": str(msg),
            "message": str(msg)
        }
        if data is not None:
            resp["data"] = data
        resp.update(kwargs)
        self.write(resp)

    def clean_old_files(self, max_age_seconds=60):
        """后台低频兜底清理 (缩减至 60 秒)"""
        def _cleanup():
            try:
                now = time.time()
                for f in glob.glob(os.path.join(UPLOAD_DIR, "*")):
                    try:
                        if is_in_flight(f):
                            continue
                        if os.path.isfile(f) and (now - os.path.getmtime(f) > cleanup_age_limit(f, max_age_seconds)):
                            os.remove(f)
                    except Exception:
                        pass
            except Exception:
                pass
        THREAD_POOL.submit(_cleanup)

    def execute_lp(self, printer, copies, file_path, extra_opts=None, timeout=20, auto_unlink=True):
        clean_printer = str(printer).strip() if printer else ""
        if clean_printer and not is_valid_printer_name(clean_printer):
            return False, "非法打印机设备名称"

        try:
            copies_int = int(copies)
            if not (1 <= copies_int <= 99):
                copies_int = 1
        except (ValueError, TypeError):
            copies_int = 1

        if not file_path or not os.path.exists(file_path):
            return False, "待打印文件不存在"

        env = get_cups_env()

        cmd = ["lp"]
        if clean_printer:
            cmd.extend(["-d", clean_printer])
        cmd.extend([
            "-n", str(copies_int),
            "-o", "fit-to-page",
            "-o", "position=center"
        ])

        if extra_opts and isinstance(extra_opts, list):
            for opt in extra_opts:
                opt_str = str(opt).strip()
                if opt_str and not opt_str.startswith("-") and "=" in opt_str:
                    cmd.extend(["-o", opt_str])

        cmd.append(file_path)

        protect_in_flight(file_path)
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                timeout=timeout
            )
            if res.returncode == 0:
                job_id = res.stdout.strip()
                return True, job_id
            else:
                return False, res.stderr.strip() or "CUPS 拒绝作业"
        except subprocess.TimeoutExpired:
            return False, "打印机通信超时"
        except Exception as e:
            return False, f"调度进程异常: {str(e)}"
        finally:
            unprotect_in_flight(file_path)
            # 核心改进：即发即删，彻底杜绝闪存与磁盘文件泄漏
            if auto_unlink and file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            self.clean_old_files()
