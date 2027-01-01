#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import glob
import time
import shutil
import platform
import threading
import subprocess
import urllib.parse
from handlers.base_handler import (
    BaseHandler, UPLOAD_DIR, get_cups_env,
    is_in_flight, cleanup_age_limit,
)

IGNORED_BACKENDS = {
    "beh", "ipps", "https", "http", "ipp", "socket", "lpd", 
    "smb", "scsi", "serial", "parallel", "cups-brf", "implicitclass"
}

MODEL_DIR = "/usr/share/cups/model"

# 添加打印机允许的设备 URI scheme（现有合法后端）；file/exec 等一律拒绝，
# 防 lpadmin -v 被塞入本地文件或命令执行类后端。
ALLOWED_URI_SCHEMES = {
    "usb", "hp", "hpfax", "hp-fax", "socket", "ipp", "ipps", "lpd",
    "dnssd", "mdns", "http", "https", "smb", "parallel", "serial", "scsi",
}

def validate_device_uri(uri):
    """校验设备 URI，合法返回规范化 URI，非法返回 None。"""
    text = str(uri or "").strip()
    if not text or text.startswith("-") or any(c.isspace() for c in text):
        return None
    m = re.match(r'^([a-zA-Z][a-zA-Z0-9+.\-]*)://?\S+$', text)
    if not m:
        return None
    if m.group(1).lower() not in ALLOWED_URI_SCHEMES:
        return None
    return text

def validate_ppd_bytes(body):
    """PPD 基本校验：文件头 + 型号关键词 + 纸张定义，挡坏文件假装安装成功。
    返回 (是否合法, 原因)。"""
    if not body:
        return False, "PPD 文件为空"
    text = body[:65536].decode("latin-1", errors="replace")
    first_line = text.lstrip("\ufeff \t\r\n").splitlines()[0] if text.strip() else ""
    if not first_line.startswith("*PPD-Adobe:"):
        return False, "不是标准 PPD 文件（缺少 *PPD-Adobe 文件头）"
    if not any(k in text for k in ["*ModelName:", "*NickName:", "*Manufacturer:"]):
        return False, "PPD 缺少型号信息（*ModelName/*NickName）"
    if "*PageSize" not in text and "*DefaultPageSize" not in text:
        return False, "PPD 缺少纸张定义（*PageSize）"
    return True, ""

def plugin_arch_suffix(machine=None):
    """HP 插件 .so 的架构后缀；认不出的架构返回 None，绝不随机装。"""
    machine = (machine or platform.machine() or "").lower()
    if machine in ["aarch64", "arm64"]:
        return "arm64"
    if machine.startswith("armv") or machine in ["arm", "armhf", "armel"]:
        return "arm32"
    if machine in ["x86_64", "amd64"]:
        return "x86_64"
    if machine in ["i386", "i486", "i586", "i686", "x86"]:
        return "x86_32"
    return None

def select_plugin_so_files(filenames, machine=None):
    """只挑与本机架构匹配的插件 .so；双架构包里另一半绝不能装。"""
    suffix = plugin_arch_suffix(machine)
    if suffix is None:
        return []
    return [f for f in filenames if f.endswith(f"-{suffix}.so")]

def _run_checked(cmd, env=None, timeout=10):
    """跑命令并如实返回 (是否成功, 错误信息)，超时也算失败不假装成功。"""
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=env, timeout=timeout)
        if res.returncode == 0:
            return True, ""
        return False, (res.stderr or res.stdout or "").strip() or f"{cmd[0]} 返回码 {res.returncode}"
    except subprocess.TimeoutExpired:
        return False, f"{cmd[0]} 执行超时（{timeout} 秒）"
    except Exception as e:
        return False, str(e)

def perform_cleanup(force=False):
    """清理只删自有目录/前缀的文件，正在打印与 1 小时内邮件附件不碰。
    旧版 rm 通配 /tmp/*.pdf|jpg|png|run 会误删他人文件，已收窄。
    force=True 为用户手动清理：普通临时文件立即删，在途/邮件附件仍保护。"""
    try:
        now = time.time()
        base_age = 0 if force else 3600
        if os.path.exists(UPLOAD_DIR):
            for item in os.listdir(UPLOAD_DIR):
                item_p = os.path.join(UPLOAD_DIR, item)
                try:
                    if is_in_flight(item_p):
                        continue
                    if os.path.isfile(item_p) or os.path.islink(item_p):
                        if now - os.path.getmtime(item_p) > cleanup_age_limit(item_p, base_age):
                            os.remove(item_p)
                    elif os.path.isdir(item_p):
                        if now - os.path.getmtime(item_p) > base_age:
                            shutil.rmtree(item_p, ignore_errors=True)
                except Exception:
                    pass
        for pattern in ["/tmp/mail_*", "/tmp/cups_*", "/tmp/hp-plugin-*"]:
            for item_p in glob.glob(pattern):
                try:
                    if is_in_flight(item_p):
                        continue
                    if now - os.path.getmtime(item_p) <= cleanup_age_limit(item_p, base_age):
                        continue
                    if os.path.isdir(item_p) and not os.path.islink(item_p):
                        shutil.rmtree(item_p, ignore_errors=True)
                    else:
                        os.remove(item_p)
                except Exception:
                    pass
    except Exception as e:
        print(f"[AutoClean] 定时清理异常: {e}", flush=True)

def daily_cleanup_daemon():
    while True:
        time.sleep(86400)
        perform_cleanup()

threading.Thread(target=daily_cleanup_daemon, daemon=True).start()

class PrinterAdminHandler(BaseHandler):
    def get(self):
        action = self.get_argument("action", "").strip()

        if action in ["discovered_devices", "discover"]:
            try:
                env = get_cups_env()
                res = subprocess.run(["lpinfo", "-v"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12, env=env)
                if res.returncode != 0:
                    # 回退重试
                    res = subprocess.run(["lpinfo", "-v"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12)
                if res.returncode != 0:
                    self.write_json(False, f"扫描物理端口失败: {res.stderr.strip() or 'lpinfo 返回码 ' + str(res.returncode)}")
                    return

                devices = []
                seen_uris = set()

                for line in res.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue

                    m = re.match(r'^([a-zA-Z0-9_\-]+)\s+(\S+)(?:\s+"([^"]+)")?(?:\s+"([^"]+)")?', line)
                    if not m:
                        continue

                    dev_type = m.group(1).lower()
                    uri = m.group(2).strip()
                    desc_model = m.group(3) or ""
                    desc_info = m.group(4) or ""

                    scheme = uri.split("://")[0].split(":")[0].lower()
                    if scheme in IGNORED_BACKENDS or uri.endswith("://") or uri.endswith(":/"):
                        continue
                    if any(uri.startswith(bad) for bad in ["cups-brf:", "hp-fax:", "beh:", "implicitclass:"]):
                        continue

                    if uri.startswith("hp:/usb/") or uri.startswith("usb://") or dev_type in ["direct"]:
                        friendly_name = desc_info or desc_model
                        if not friendly_name:
                            decoded_uri = urllib.parse.unquote(uri)
                            if "model=" in decoded_uri:
                                friendly_name = decoded_uri.split("model=")[-1].split("&")[0].replace("+", " ")
                            elif decoded_uri.startswith("hp:/usb/"):
                                path_part = decoded_uri.split("hp:/usb/")[-1].split("?")[0]
                                friendly_name = path_part.replace("/", " ").replace("_", " ").strip()
                            elif "://" in decoded_uri:
                                path_part = decoded_uri.split("://")[-1].split("?")[0]
                                friendly_name = path_part.replace("/", " ").replace("_", " ").strip()
                            elif ":/" in decoded_uri:
                                path_part = decoded_uri.split(":/")[-1].split("?")[0]
                                friendly_name = path_part.replace("/", " ").replace("_", " ").strip()

                        if not friendly_name:
                            friendly_name = urllib.parse.unquote(uri)

                        friendly_name = friendly_name.strip()
                        if uri not in seen_uris and uri not in ["hp", "usb", "direct"]:
                            devices.append({"uri": uri, "name": friendly_name, "info": friendly_name})
                            seen_uris.add(uri)

                self.write_json(True, "扫描物理端口成功", data=devices)
            except subprocess.TimeoutExpired:
                self.write_json(False, "扫描物理端口超时（lpinfo 12 秒无响应）")
            except Exception as e:
                self.write_json(False, f"扫描物理端口异常: {str(e)}")

        elif action in ["drivers", "search_drivers"]:
            q = self.get_argument("q", "").strip().lower()
            try:
                env = get_cups_env()
                res = subprocess.run(["lpinfo", "-m"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20, env=env)
                if res.returncode != 0:
                    res = subprocess.run(["lpinfo", "-m"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
                if res.returncode != 0:
                    self.write_json(False, f"检索驱动失败: {res.stderr.strip() or 'lpinfo 返回码 ' + str(res.returncode)}")
                    return

                drivers = []
                for line in res.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split(" ", 1)
                    drv_id = parts[0].strip()
                    drv_name = parts[1].strip() if len(parts) > 1 else drv_id

                    if not q:
                        if any(k in drv_id.lower() or k in drv_name.lower() for k in ["hplip", "foo2zjs", "laserjet", "series"]):
                            drivers.append({"id": drv_id, "name": drv_name, "info": drv_name})
                    else:
                        if q in drv_id.lower() or q in drv_name.lower():
                            drivers.append({"id": drv_id, "name": drv_name, "info": drv_name})

                    if len(drivers) >= 80:
                        break

                self.write_json(True, "检索系统驱动成功", data=drivers)
            except subprocess.TimeoutExpired:
                self.write_json(False, "检索驱动超时（lpinfo 20 秒无响应）")
            except Exception as e:
                self.write_json(False, f"检索驱动异常: {str(e)}")
        else:
            self.write_json(False, "未知操作请求")

    def post(self):
        action = self.get_argument("action", "").strip()
        printer = self.get_argument("printer", "").strip() or self.get_argument("name", "").strip()

        if printer and (printer.startswith("-") or not re.match(r'^[a-zA-Z0-9_.\-:+]+$', printer)):
            self.write_json(False, "非法打印机设备名称")
            return

        env = get_cups_env()

        if action == "resume_printer":
            if not printer:
                self.write_json(False, "未指定打印机名称")
                return
            try:
                pjl_signal = b"\x1b%-12345X@PJL\r\n@PJL RESET\r\n@PJL CONTINUE\r\n\x1b%-12345X"
                for dev in glob.glob("/dev/usb/lp*"):
                    try:
                        with open(dev, "wb") as f:
                            f.write(pjl_signal)
                    except Exception:
                        pass
                ok_enable, err_enable = _run_checked(["cupsenable", "-c", printer], env=env, timeout=10)
                ok_accept, err_accept = _run_checked(["cupsaccept", printer], env=env, timeout=10)
                if os.path.exists("/dev/bus/usb"):
                    _run_checked(["chmod", "-R", "666", "/dev/bus/usb"], timeout=10)
                if not (ok_enable and ok_accept):
                    self.write_json(False, f"恢复指令已发，但打印机启用失败: {err_enable or err_accept}")
                    return
                self.write_json(True, f"已向【{printer}】下发远程恢复指令！已模拟按下物理恢复键。")
            except Exception as e:
                self.write_json(False, f"远程恢复失败: {str(e)}")
            return

        elif action == "reset_usb":
            try:
                failures = []
                for cmd in [["cancel", "-a"], ["cupsenable"], ["cupsaccept"]]:
                    ok, err = _run_checked(cmd, env=env, timeout=10)
                    if not ok:
                        failures.append(f"{cmd[0]}: {err}")
                if os.path.exists("/dev/bus/usb"):
                    _run_checked(["chmod", "-R", "666", "/dev/bus/usb"], timeout=10)
                _run_checked(["hp-probe", "-busb"], timeout=15)
                if failures:
                    self.write_json(False, "USB 复位未完全成功: " + "；".join(failures))
                    return
                self.write_json(True, "USB 通信与驱动锁已成功复位！")
            except Exception as e:
                self.write_json(False, f"复位异常: {str(e)}")
            return

        elif action == "toggle_share":
            if not printer:
                self.write_json(False, "未指定打印机名称")
                return
            enable_str = self.get_argument("shared", "true").lower()
            is_share = enable_str in ["true", "1", "yes"]
            flag = "true" if is_share else "false"
            try:
                res = subprocess.run(["lpadmin", "-p", printer, "-o", f"printer-is-shared={flag}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=15)
                if res.returncode == 0:
                    ok_avahi, err_avahi = _run_checked(["service", "avahi-daemon", "restart"], timeout=20)
                    warn = "" if ok_avahi else f"（但 Avahi 重启失败，AirPrint 广播可能未刷新: {err_avahi}）"
                    self.write_json(True, f"已{'开启' if is_share else '关闭'} [{printer}] 的 AirPrint 局域网共享！{warn}")
                else:
                    self.write_json(False, f"设置共享失败: {res.stderr.strip()}")
            except Exception as e:
                self.write_json(False, f"设置共享异常: {str(e)}")
            return

        elif action == "set_default":
            if not printer:
                self.write_json(False, "未指定打印机名称")
                return
            try:
                res = subprocess.run(["lpadmin", "-d", printer], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=15)
                if res.returncode == 0:
                    self.write_json(True, f"已将 [{printer}] 设为默认打印机")
                else:
                    self.write_json(False, f"设置默认失败: {res.stderr.strip()}")
            except Exception as e:
                self.write_json(False, f"设置默认异常: {str(e)}")
            return

        elif action == "test_page":
            if not printer:
                self.write_json(False, "未指定打印机名称")
                return
            try:
                test_file = "/usr/share/cups/data/testprint"
                cmd = ["lp", "-d", printer, test_file] if os.path.exists(test_file) else ["lp", "-d", printer, "-o", "media=A4", "/etc/issue"]
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=15)
                if res.returncode == 0:
                    self.write_json(True, f"测试页已发送至 {printer}")
                else:
                    self.write_json(False, f"测试页发送失败: {res.stderr.strip()}")
            except Exception as e:
                self.write_json(False, f"测试页异常: {str(e)}")
            return

        elif action in ["cancel_all", "clean_jobs"]:
            try:
                ok, err = _run_checked(["cancel", "-a"], env=env, timeout=10)
                if not ok:
                    self.write_json(False, f"清空队列失败: {err}")
                    return
                self.write_json(True, "所有打印队列已清空")
            except Exception as e:
                self.write_json(False, f"清空队列异常: {str(e)}")
            return

        elif action == "upload_ppd":
            files = self.request.files.get("ppd_file", [])
            if not files:
                self.write_json(False, "未收到 PPD 驱动文件")
                return
            ppd = files[0]
            fname = os.path.basename(ppd["filename"])
            if not re.match(r'^[a-zA-Z0-9_\.\-]+\.ppd$', fname, re.I):
                self.write_json(False, "仅支持标准 .ppd 格式驱动文件")
                return
            valid, reason = validate_ppd_bytes(ppd["body"])
            if not valid:
                self.write_json(False, f"PPD 校验不通过，未安装: {reason}")
                return
            try:
                os.makedirs(MODEL_DIR, exist_ok=True)
                save_path = os.path.join(MODEL_DIR, fname)
                with open(save_path, "wb") as f:
                    f.write(ppd["body"])
                os.chmod(save_path, 0o644)
                # 有 cupstestppd 就用官方校验器复核；坏 PPD 删掉并如实报错
                if shutil.which("cupstestppd"):
                    ok, err = _run_checked(["cupstestppd", "-q", save_path], timeout=15)
                    if not ok:
                        try: os.remove(save_path)
                        except Exception: pass
                        self.write_json(False, f"PPD 官方校验不通过，未安装: {err}")
                        return
                self.write_json(True, f"驱动 [{fname}] 安装成功！")
            except Exception as e:
                self.write_json(False, f"安装驱动异常: {str(e)}")
            return

        elif action == "upload_scanner_plugin":
            files = self.request.files.get("plugin_file", [])
            if not files:
                self.write_json(False, "未收到插件安装包")
                return
            upload_file = files[0]
            fname = os.path.basename(upload_file["filename"])
            if not re.match(r'^[a-zA-Z0-9_\.\-]+\.run$', fname, re.I):
                self.write_json(False, "仅支持 HP 插件包 (*-plugin.run)")
                return
            
            tmp_plugin_path = f"/tmp/{fname}"
            extract_dir = "/tmp/hp-plugin-extracted"
            try:
                os.makedirs("/var/lib/hp", exist_ok=True)
                os.makedirs("/usr/share/hplip/scan/plugins", exist_ok=True)
                os.makedirs("/usr/share/hplip/data/plugins", exist_ok=True)
                os.makedirs("/usr/share/hplip/data/firmware", exist_ok=True)
                os.makedirs("/usr/lib/sane", exist_ok=True)
                os.makedirs("/usr/lib/arm-linux-gnueabihf/sane", exist_ok=True)
                os.makedirs("/usr/lib/aarch64-linux-gnu/sane", exist_ok=True)
                shutil.rmtree(extract_dir, ignore_errors=True)

                with open(tmp_plugin_path, "wb") as f:
                    f.write(upload_file["body"])
                os.chmod(tmp_plugin_path, 0o755)

                ok_extract, err_extract = _run_checked(
                    ["sh", tmp_plugin_path, "--target", extract_dir, "--noexec"], timeout=40)
                if not ok_extract:
                    self.write_json(False, f"插件包解压失败，未安装: {err_extract}")
                    return

                # 双架构包只装本机架构那一半；选不到明确报错，绝不随机装
                arch = plugin_arch_suffix()
                if arch is None:
                    self.write_json(False, f"无法识别本机架构 {platform.machine()}，未安装插件以免装错")
                    return
                extracted = os.listdir(extract_dir) if os.path.exists(extract_dir) else []
                so_files = select_plugin_so_files(extracted)
                if not so_files:
                    self.write_json(False, f"安装包中没有匹配本机架构（{platform.machine()} / {arch}）的插件库，未安装")
                    return

                installed_count = 0
                for item in so_files:
                    base_name = re.sub(r'-(arm32|arm64|x86_32|x86_64)\.so$', '.so', item)
                    src = os.path.join(extract_dir, item)
                    shutil.copy2(src, f"/usr/share/hplip/scan/plugins/{base_name}")
                    shutil.copy2(src, f"/usr/share/hplip/data/plugins/{base_name}")
                    shutil.copy2(src, f"/usr/lib/sane/{base_name}")
                    shutil.copy2(src, f"/usr/lib/arm-linux-gnueabihf/sane/{base_name}")
                    shutil.copy2(src, f"/usr/lib/aarch64-linux-gnu/sane/{base_name}")
                    shutil.copy2(src, f"/usr/lib/{base_name}")
                    installed_count += 1
                for item in extracted:
                    if item.endswith(".fw.gz"):
                        shutil.copy2(os.path.join(extract_dir, item), f"/usr/share/hplip/data/firmware/{item}")

                with open("/var/lib/hp/hplip.state", "w", encoding="utf-8") as sf:
                    sf.write("[plugin]\ninstalled = 1\neula = 1\nversion = 3.22.10\n\n[installation]\nversion = 3.22.10\n")

                ok_ld, err_ld = _run_checked(["ldconfig"], timeout=30)
                warn = "" if ok_ld else f"（ldconfig 失败，重启后生效: {err_ld}）"
                self.write_json(True, f"扫描插件 [{fname}] 已注册成功！({installed_count}个{arch}组件生效){warn}")
            except Exception as e:
                self.write_json(False, f"安装插件异常: {str(e)}")
            finally:
                if os.path.exists(tmp_plugin_path):
                    try: os.remove(tmp_plugin_path)
                    except Exception: pass
                shutil.rmtree(extract_dir, ignore_errors=True)
            return

        elif action in ["clean_disk", "clean_tmp"]:
            perform_cleanup(force=True)
            self.write_json(True, "临时缓存与碎片清理完成！（正在打印与 1 小时内邮件附件已保护未删）")
            return

        # 添加新打印机 (兼容 action 为空或 action=add_printer)
        try:
            uri = self.get_argument("uri", "").strip() or self.get_argument("device_uri", "").strip()
            name = self.get_argument("name", "").strip() or self.get_argument("printer_name", "").strip() or printer
            driver = self.get_argument("driver", "").strip() or self.get_argument("ppd_name", "").strip()
            description = self.get_argument("description", "").strip()
            ppd_file = self.request.files.get("ppd_file", [])

            uri = validate_device_uri(uri)
            if not uri:
                self.write_json(False, "设备端口 URI 非法或 scheme 不在白名单（usb/hp/socket/ipp/lpd/dnssd 等），请确认物理连接正常。")
                return
            if driver and (driver.startswith("-") or any(c.isspace() for c in driver)):
                self.write_json(False, "驱动名称非法")
                return

            if not name:
                self.write_json(False, "打印机名称不能为空！")
                return

            clean_name = re.sub(r'[^a-zA-Z0-9_-]', '_', urllib.parse.unquote(name)).strip('_') or "Printer_Device"
            cmd = ["lpadmin", "-p", clean_name, "-v", uri, "-E"]

            if description:
                cmd.extend(["-D", description])

            ppd_tmp = ""
            if ppd_file:
                valid, reason = validate_ppd_bytes(ppd_file[0]["body"])
                if not valid:
                    self.write_json(False, f"PPD 校验不通过，未添加打印机: {reason}")
                    return
                ppd_tmp = f"/tmp/{clean_name}.ppd"
                with open(ppd_tmp, "wb") as f:
                    f.write(ppd_file[0]["body"])
                cmd.extend(["-P", ppd_tmp])
            elif driver and driver != "raw":
                cmd.extend(["-m", driver])
            else:
                cmd.extend(["-m", "raw"])

            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=15)
            if ppd_tmp and os.path.exists(ppd_tmp):
                try: os.remove(ppd_tmp)
                except Exception: pass

            if res.returncode != 0:
                self.write_json(False, f"CUPS 核心拒绝配置: {res.stderr.strip()}")
                return

            ok_enable, err_enable = _run_checked(["cupsenable", clean_name], env=env, timeout=10)
            ok_accept, err_accept = _run_checked(["cupsaccept", clean_name], env=env, timeout=10)
            if not (ok_enable and ok_accept):
                self.write_json(False, f"打印机【{clean_name}】已添加，但启用/接受任务失败: {err_enable or err_accept}，请在设备管理里重试恢复")
                return
            ok_default, err_default = _run_checked(["lpadmin", "-d", clean_name], env=env, timeout=10)
            warn = "" if ok_default else f"（设为默认失败，可手动设置: {err_default}）"
            self.write_json(True, f"✔ 打印机【{clean_name}】安装成功并同步上线！{warn}")
        except subprocess.TimeoutExpired:
            self.write_json(False, "CUPS 系统通信超时")
        except Exception as e:
            self.write_json(False, f"配置打印机异常: {str(e)}")
