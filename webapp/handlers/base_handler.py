#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import glob
import time
import subprocess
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
                        if os.path.isfile(f) and (now - os.path.getmtime(f) > max_age_seconds):
                            os.remove(f)
                    except Exception:
                        pass
            except Exception:
                pass
        THREAD_POOL.submit(_cleanup)

    def execute_lp(self, printer, copies, file_path, extra_opts=None, timeout=20, auto_unlink=True):
        clean_printer = str(printer).strip() if printer else ""
        if clean_printer and (clean_printer.startswith("-") or not re.match(r'^[a-zA-Z0-9_.\-:+]+$', clean_printer)):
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
            # 核心改进：即发即删，彻底杜绝闪存与磁盘文件泄漏
            if auto_unlink and file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            self.clean_old_files()
