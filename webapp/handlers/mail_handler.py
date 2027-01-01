#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import re
import json
import time
import uuid
import shutil
import subprocess
import threading
import email
from email.header import decode_header
from email.utils import parseaddr
import hashlib
import imaplib
import tempfile
import urllib.request
import urllib.parse
from handlers.base_handler import (
    BaseHandler, UPLOAD_DIR, get_cups_env,
    protect_in_flight, unprotect_in_flight, MAX_IMAGE_PIXELS,
)
from handlers.print_handler import process_image_fast_enhance

DATA_DIR = "/opt/webapp/data"
CONFIG_FILE = os.path.join(DATA_DIR, "mail_config.json")
MASKED_SECRET = "******"
# 宽松附件上限：正常邮件附件远低于此值，只挡超大附件把设备内存/磁盘打爆
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
# 打印失败不丢件方案：失败不标已读，按退避重试；已打成功的附件记入失败
# 记录的 done 清单，重试时跳过，防重复出纸；重试满上限才标已读+PushPlus
# 提醒（邮件本体仍留在收件箱，不删）。超限/无可打附件属永久失败，重试
# 无意义，直接 PushPlus 提醒并标已读。
MAX_MAIL_PRINT_ATTEMPTS = 5
MAIL_RETRY_BASE_SECONDS = 60
MAIL_RETRY_MAX_SECONDS = 1800
FAILURE_FILE = os.path.join(DATA_DIR, "mail_failures.json")
mail_wake_event = threading.Event()

def imap_connection_identity(cfg):
    """决定 IMAP 连接的四要素；任一变化都必须重连（改服务器/端口也算）。"""
    try:
        port = int(cfg.get("port", 993))
    except (ValueError, TypeError):
        port = 993
    return (
        str(cfg.get("server", "imap.qq.com") or "imap.qq.com").strip(),
        port,
        str(cfg.get("user", "") or ""),
        str(cfg.get("password", "") or ""),
    )

def needs_imap_reconnect(conn, last_identity, cfg):
    return conn is None or last_identity != imap_connection_identity(cfg)

def mail_retry_delay(attempts):
    """第 attempts 次失败后的退避秒数：60,120,240,480... 上限 30 分钟。"""
    return min(MAIL_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)), MAIL_RETRY_MAX_SECONDS)

def _atomic_write_json(path, data):
    """临时文件 + fsync + os.replace 原子写，断电/崩溃不留半截 JSON。"""
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        raise

def load_failure_records():
    try:
        if os.path.isfile(FAILURE_FILE):
            with open(FAILURE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                # 清掉 7 天前的陈旧记录（邮件多半已被人工处理）
                cutoff = time.time() - 7 * 86400
                return {k: v for k, v in data.items()
                        if isinstance(v, dict) and v.get("last_time", 0) > cutoff}
    except Exception as e:
        print(f"[MailWorker] 失败记录读取异常（按空记录处理）: {e}", flush=True)
    return {}

def save_failure_records(records):
    try:
        ensure_config_dir()
        _atomic_write_json(FAILURE_FILE, records)
    except Exception as e:
        print(f"[MailWorker] 失败记录保存异常: {e}", flush=True)

def record_mail_failure(records, key, error, done=None):
    """记一次失败，返回 (attempts, 是否已达上限该放弃)。"""
    rec = records.get(key) or {"attempts": 0, "done": []}
    rec["attempts"] = int(rec.get("attempts", 0)) + 1
    rec["last_time"] = time.time()
    rec["last_error"] = str(error)
    if done is not None:
        rec["done"] = list(done)
    records[key] = rec
    save_failure_records(records)
    return rec["attempts"], rec["attempts"] >= MAX_MAIL_PRINT_ATTEMPTS

def mail_retry_due(records, key, now=None):
    """未到退避时间不重试，避免 3 秒轮询把打印机/CUPS 打爆。"""
    rec = records.get(key)
    if not rec:
        return True
    now = time.time() if now is None else now
    return now >= rec.get("last_time", 0) + mail_retry_delay(int(rec.get("attempts", 1)))

def ensure_config_dir():
    try:
        os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
        # 配置目录含邮箱凭据，收紧为仅属主（root 服务）可读写
        os.chmod(DATA_DIR, 0o700)
    except Exception as e:
        print(f"[MailConfig] 目录初始化异常: {e}", flush=True)

def is_sender_allowed(clean_from_addr, whitelist):
    """白名单匹配：条目为完整邮箱时精确匹配；为域名或 @域名 时只匹配该域名。
    无有效条目时不拦截（保持原行为）。"""
    addr = (clean_from_addr or "").strip().lower()
    entries = [w.strip().lower() for w in (whitelist or "").split(",") if w.strip()]
    if not entries:
        return True
    for w in entries:
        if w.startswith("@"):
            if addr.endswith(w):
                return True
        elif "@" in w:
            if addr == w:
                return True
        else:
            if addr.endswith("@" + w):
                return True
    return False

def load_mail_config():
    ensure_config_dir()
    if os.path.exists(CONFIG_FILE) and os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        return parsed
                    raise ValueError("配置不是 JSON 对象")
        except Exception as e:
            # 坏 JSON 只回默认给调用方，绝不改动/清空原文件（保存时先备份）
            print(f"[MailConfig] 读取配置异常（原文件保留不动）: {e}", flush=True)
    return {
        "enable": False,
        "server": "imap.qq.com",
        "port": 993,
        "user": "",
        "password": "",
        "keyword": "",
        "whitelist": "",
        "pushplus_token": "",
        "default_printer": ""
    }

def save_mail_config(cfg):
    try:
        ensure_config_dir()
        if os.path.exists(CONFIG_FILE) and os.path.isdir(CONFIG_FILE):
            shutil.rmtree(CONFIG_FILE, ignore_errors=True)

        # 已有配置若是坏 JSON，先原样备份再覆盖，凭据不因一次保存被清掉
        if os.path.isfile(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    existing = f.read().strip()
                if existing:
                    json.loads(existing)
            except Exception:
                backup = f"{CONFIG_FILE}.corrupt-{int(time.time())}"
                shutil.copy2(CONFIG_FILE, backup)
                print(f"[MailConfig] 原配置为坏 JSON，已备份到 {backup}", flush=True)

        _atomic_write_json(CONFIG_FILE, cfg)

        mail_wake_event.set()
        return True, ""
    except Exception as e:
        err = str(e)
        print(f"[MailConfig] 保存配置失败: {err}", flush=True)
        return False, err

def push_wechat_notice(token, title, content):
    if not token:
        return
    try:
        url = "https://www.pushplus.plus/send"
        data = json.dumps({
            "token": token,
            "title": title,
            "content": content,
            "template": "html"
        }).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        urllib.request.urlopen(req, timeout=8)
    except Exception as e:
        print(f"[PushPlus] 微信通知推送异常: {e}", flush=True)

def get_target_printer(preferred_printer=""):
    env = get_cups_env()
    if preferred_printer:
        try:
            check = subprocess.run(["lpstat", "-p", preferred_printer], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, timeout=3)
            if check.returncode == 0:
                return preferred_printer
        except Exception:
            pass

    try:
        res = subprocess.run(["lpstat", "-d"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, timeout=3)
        for line in res.stdout.splitlines():
            if ":" in line or "：" in line:
                dest = line.replace("：", ":").split(":")[-1].strip()
                if dest and "no system default" not in dest.lower():
                    return dest
    except Exception:
        pass

    try:
        res_a = subprocess.run(["lpstat", "-a"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, timeout=3)
        lines = res_a.stdout.splitlines()
        for l in lines:
            parts = l.split()
            if parts and parts[0]:
                return parts[0].strip()
    except Exception:
        pass

    return ""

def decode_header_safely(header_value):
    if not header_value:
        return ""
    try:
        decoded_fragments = decode_header(header_value)
        text_parts = []
        for fragment, encoding in decoded_fragments:
            if isinstance(fragment, bytes):
                encoding = encoding or "utf-8"
                try:
                    text_parts.append(fragment.decode(encoding, errors="replace"))
                except LookupError:
                    text_parts.append(fragment.decode("utf-8", errors="replace"))
            else:
                text_parts.append(str(fragment))
        return "".join(text_parts).strip()
    except Exception:
        return str(header_value).strip()

def extract_safe_filename(part):
    filename = part.get_filename()
    if not filename:
        for param in part.get_params(header="content-disposition", failobj=[]):
            if isinstance(param, tuple) and len(param) == 2:
                k, v = param
                if k.lower() in ["filename*", "name*"]:
                    try:
                        filename = urllib.parse.unquote(v.split("''")[-1])
                    except Exception:
                        filename = v
                elif k.lower() in ["filename", "name"]:
                    filename = v
    if not filename:
        return ""

    decoded = decode_header_safely(filename)
    clean_name = os.path.basename(decoded).replace("/", "").replace("\\", "")
    return re.sub(r'[\r\n\t]', '', clean_name)

def async_print_attachment_task(file_path, printer_name="", skip_filter=False, token="", notify_failure=True):
    """打印一个邮件附件，返回 (是否成功, 错误信息)。
    调用方据此决定标已读还是退避重试；notify_failure=False 时失败通知
    由重试逻辑在放弃时统一发，避免每次重试都刷屏。"""
    target_file = file_path
    enhanced_path = None
    protect_in_flight(file_path)
    try:
        printer = get_target_printer(printer_name)
        filename = os.path.basename(file_path)

        if not printer:
            err = "未发现物理打印机队列"
            print(f"[MailWorker] 错误：未找到可用打印队列: {filename}", flush=True)
            if notify_failure:
                push_wechat_notice(token, "⚠️ 云打印失败", f"未发现物理打印机队列，附件 <b>{filename}</b> 未能出纸。")
            return False, err

        ext = os.path.splitext(file_path)[-1].lower()
        if not skip_filter and ext in [".jpg", ".jpeg", ".png", ".bmp", ".webp", ".heic"]:
            enhanced_path = file_path + f"_{time.time_ns()}_enhanced.jpg"
            protect_in_flight(enhanced_path)
            try:
                if process_image_fast_enhance(file_path, enhanced_path, color_mode="monochrome", density="normal"):
                    target_file = enhanced_path
            except Exception as e:
                print(f"[MailWorker] 增强处理受阻，回退原图: {e}", flush=True)

        env = get_cups_env()

        cmd = [
            "lp",
            "-d", printer,
            "-n", "1",
            "-o", "media=A4",
            "-o", "PageSize=A4",
            "-o", "fit-to-page",
            "-o", "position=center",
            "-o", "ColorModel=K",
            "-o", "print-color-mode=monochrome",
            target_file
        ]

        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=20)

        if res.returncode == 0:
            job_info = res.stdout.strip()
            print(f"[MailWorker] ✔ 附件成功出纸: {target_file} ({job_info})", flush=True)
            push_wechat_notice(token, "🖨️ 邮件附件打印成功", f"文件 <b>{filename}</b> 已送达打印机【{printer}】！<br>任务信息: {job_info}")
            return True, ""
        else:
            err = res.stderr.strip() or "CUPS 拒绝作业"
            print(f"[MailWorker] ❌ CUPS 拒绝打印: {err}", flush=True)
            if notify_failure:
                push_wechat_notice(token, "⚠️ CUPS 拒绝打印", f"文件 <b>{filename}</b> 出纸失败。<br>原因: {err}")
            return False, err

    except subprocess.TimeoutExpired:
        err = "打印管道超时，可能出现卡纸或端口锁死"
        print(f"[MailWorker] ❌ {err}", flush=True)
        if notify_failure:
            push_wechat_notice(token, "⚠️ 打印超时告警", f"文件 <b>{os.path.basename(file_path)}</b> 打印超时。")
        return False, err
    except Exception as e:
        print(f"[MailWorker] ❌ 邮件出纸进程异常: {e}", flush=True)
        return False, str(e)
    finally:
        unprotect_in_flight(file_path)
        unprotect_in_flight(enhanced_path)
        for p in [file_path, enhanced_path]:
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

def _message_key(msg, num):
    """失败记录的键：优先 Message-ID（跨轮询稳定），没有就用发件人+主题+日期哈希。"""
    message_id = str(msg.get("Message-ID", "") or "").strip()
    if message_id:
        return f"mid:{message_id}"
    seed = "|".join([
        str(msg.get("From", "") or ""),
        str(msg.get("Subject", "") or ""),
        str(msg.get("Date", "") or ""),
    ])
    return "hash:" + hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:32]

def _save_done_attachments(records, key, done):
    rec = records.get(key) or {"attempts": 0, "last_time": time.time()}
    rec["done"] = list(done)
    records[key] = rec
    save_failure_records(records)

def process_mail_attachments(attachments, records, key, print_fn, notify_fn, unsupported_names=None):
    """逐个附件同步打印，决定这封邮件能否标已读。返回 (mark_seen, status)。

    attachments: [{"name": str, "payload": bytes|None, "oversize": bool}]
    print_fn(att) -> (ok, err)；notify_fn(title, content) 发 PushPlus 提醒。
    - 全部打完（含此前重试已打的 done 清单）-> 标已读
    - 打印失败 -> 不标已读，记失败次数退避重试；满上限 -> 提醒+标已读
    - 超限/空附件/无可打附件 -> 永久失败，提醒+标已读（邮件本体不删）
    """
    done = list((records.get(key) or {}).get("done", []))
    permanent_errors = []

    if not attachments:
        detail = "没有可打印的附件（支持 PDF/JPG/PNG/BMP/WEBP）"
        if unsupported_names:
            detail += "，收到的是: " + "、".join(unsupported_names)
        notify_fn("⚠️ 云打印无可打附件", detail + "。邮件已标已读，本体仍在收件箱。")
        records.pop(key, None)
        save_failure_records(records)
        return True, "no_printable_attachment"

    for att in attachments:
        name = att.get("name", "")
        payload = att.get("payload")
        if att.get("oversize"):
            permanent_errors.append(f"{name} 超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB 上限")
            continue
        if not payload:
            permanent_errors.append(f"{name} 内容为空")
            continue
        # 像素超限图片属永久失败：不回退原图送 CUPS，也不重试
        if os.path.splitext(name)[-1].lower() in [".jpg", ".jpeg", ".png", ".bmp", ".webp"]:
            try:
                import io as _io
                from PIL import Image as _PILImage
                with _PILImage.open(_io.BytesIO(payload)) as _chk:
                    if _chk.width * _chk.height > MAX_IMAGE_PIXELS:
                        permanent_errors.append(f"{name} 像素数超过上限")
                        continue
            except Exception as _e:
                if type(_e).__name__ == "DecompressionBombError":
                    permanent_errors.append(f"{name} 像素数超过上限")
                    continue
        att_id = name + ":" + hashlib.sha256(payload).hexdigest()[:16]
        if att_id in done:
            continue  # 上一轮已出纸，重试绝不重复打
        ok, err = print_fn(att)
        if ok:
            done.append(att_id)
            _save_done_attachments(records, key, done)
        else:
            attempts, give_up = record_mail_failure(records, key, err, done=done)
            if give_up:
                notify_fn(
                    "⚠️ 云打印最终失败",
                    f"附件 <b>{name}</b> 重试 {attempts} 次仍失败，已标已读不再重试，"
                    f"邮件本体仍在收件箱可手动处理。<br>原因: {err}",
                )
                records.pop(key, None)
                save_failure_records(records)
                return True, "give_up"
            print(f"[MailWorker] 附件 {name} 打印失败（第 {attempts} 次），"
                  f"{mail_retry_delay(attempts)} 秒后重试，邮件保持未读: {err}", flush=True)
            return False, "retry"

    if permanent_errors:
        notify_fn(
            "⚠️ 云打印附件无法打印",
            "；".join(permanent_errors) + "。其余附件已处理，邮件已标已读，本体仍在收件箱。",
        )
    records.pop(key, None)
    save_failure_records(records)
    return True, "done"

def mail_polling_worker():
    print(">>> [MailWorker] 云邮箱常驻守护线程已就绪...", flush=True)
    conn = None
    last_identity = None
    failure_records = load_failure_records()

    while True:
        try:
            cfg = load_mail_config()
            if cfg.get("enable", False) and cfg.get("user") and cfg.get("password"):
                identity = imap_connection_identity(cfg)
                server_host, server_port, cur_user, cur_pwd = identity

                # 服务器地址/端口/账号/密码任一变化都重连，不能只比账号密码
                if needs_imap_reconnect(conn, last_identity, cfg):
                    if conn:
                        try: conn.logout()
                        except Exception: pass
                        conn = None
                    try:
                        conn = imaplib.IMAP4_SSL(server_host, server_port, timeout=15)
                        conn.login(cur_user, cur_pwd)
                        last_identity = identity
                        print(f"[MailWorker] IMAP 连接认证成功: {cur_user}@{server_host}:{server_port}", flush=True)
                    except Exception as e:
                        print(f"[MailWorker] 邮箱登录认证受阻，5秒后重试: {e}", flush=True)
                        conn = None
                        time.sleep(5)
                        continue

                try:
                    status, _ = conn.select("INBOX")
                    if status != "OK":
                        raise IOError("Select INBOX failed")
                except Exception:
                    try: conn.close()
                    except Exception: pass
                    conn = None
                    time.sleep(3)
                    continue

                typ, data = conn.search(None, "UNSEEN")
                if typ == "OK" and data[0]:
                    msg_ids = data[0].split()
                    for num in msg_ids:
                        key = f"seq:{num.decode('ascii', 'replace') if isinstance(num, bytes) else num}"
                        try:
                            if not mail_retry_due(failure_records, key):
                                continue
                            typ_m, msg_data = conn.fetch(num, "(RFC822)")
                            if typ_m != "OK" or not msg_data or not msg_data[0]:
                                raise IOError("Fetch mail failed")

                            raw_email = msg_data[0][1]
                            msg = email.message_from_bytes(raw_email)
                            key = _message_key(msg, num)
                            if not mail_retry_due(failure_records, key):
                                continue  # 还在退避期，保持未读等下一轮

                            raw_from = decode_header_safely(msg.get("From", ""))
                            _, clean_from_addr = parseaddr(raw_from)
                            clean_from_addr = clean_from_addr.lower().strip()

                            whitelist = str(cfg.get("whitelist", "") or "").strip()
                            if whitelist and not is_sender_allowed(clean_from_addr, whitelist):
                                print(f"[MailWorker] 拦截未授权发件人: {clean_from_addr}", flush=True)
                                conn.store(num, "+FLAGS", "\\Seen")
                                continue

                            subject = decode_header_safely(msg.get("Subject", ""))
                            keyword = str(cfg.get("keyword", "") or "").strip()
                            if keyword and (keyword.lower() not in subject.lower()):
                                print(f"[MailWorker] 拦截未命中暗号邮件: {subject}", flush=True)
                                conn.store(num, "+FLAGS", "\\Seen")
                                continue

                            skip_filter = ("原图" in subject or "直打" in subject)
                            attachments = []
                            unsupported_names = []
                            for part in msg.walk():
                                if part.get_content_maintype() == "multipart":
                                    continue
                                clean_fname = extract_safe_filename(part)
                                if not clean_fname:
                                    continue
                                ext = os.path.splitext(clean_fname)[-1].lower()
                                if ext in [".pdf", ".jpg", ".jpeg", ".png", ".bmp", ".webp"]:
                                    payload = part.get_payload(decode=True)
                                    oversize = bool(payload) and len(payload) > MAX_ATTACHMENT_BYTES
                                    if oversize:
                                        print(f"[MailWorker] 附件过大: {clean_fname} ({len(payload)} bytes)", flush=True)
                                    attachments.append({
                                        "name": clean_fname,
                                        "payload": None if oversize else payload,
                                        "oversize": oversize,
                                    })
                                else:
                                    unsupported_names.append(clean_fname)

                            token = cfg.get("pushplus_token", "")

                            def print_one(att, _cfg=cfg, _skip=skip_filter, _token=token):
                                # 同步打印：拿到成败才决定标已读，杜绝先标已读后丢件；
                                # 代价是轮询被单附件占用至多增强+lp 超时（约 20 秒级）
                                os.makedirs(UPLOAD_DIR, exist_ok=True)
                                safe_name = f"mail_{int(time.time())}_{uuid.uuid4().hex[:6]}_{att['name']}"
                                save_path = os.path.join(UPLOAD_DIR, safe_name)
                                protect_in_flight(save_path)
                                try:
                                    with open(save_path, "wb") as f:
                                        f.write(att["payload"])
                                except Exception as e:
                                    unprotect_in_flight(save_path)
                                    return False, f"附件落盘失败: {e}"
                                return async_print_attachment_task(
                                    save_path, _cfg.get("default_printer", ""),
                                    _skip, _token, notify_failure=False,
                                )

                            mark_seen, status = process_mail_attachments(
                                attachments, failure_records, key, print_one,
                                lambda title, content: push_wechat_notice(token, title, content),
                                unsupported_names=unsupported_names,
                            )
                            print(f"[MailWorker] 邮件 [{subject}] 处理结果: {status}，附件 {len(attachments)} 个", flush=True)
                            if mark_seen:
                                conn.store(num, "+FLAGS", "\\Seen")

                        except Exception as item_err:
                            # 处理异常同样不丢件：记失败退避重试，满上限才提醒+标已读
                            print(f"[MailWorker] 单件处理受阻: {item_err}", flush=True)
                            attempts, give_up = record_mail_failure(
                                failure_records, key, item_err,
                                done=(failure_records.get(key) or {}).get("done", []),
                            )
                            if give_up:
                                push_wechat_notice(
                                    cfg.get("pushplus_token", ""), "⚠️ 云打印最终失败",
                                    f"一封邮件重试 {attempts} 次仍处理失败，已标已读不再重试，"
                                    f"本体仍在收件箱。<br>原因: {item_err}",
                                )
                                failure_records.pop(key, None)
                                save_failure_records(failure_records)
                                try:
                                    conn.store(num, "+FLAGS", "\\Seen")
                                except Exception:
                                    conn = None
                                    break

            else:
                if conn:
                    try: conn.logout()
                    except Exception: pass
                    conn = None
                    last_identity = None

        except Exception as e:
            print(f"[MailWorker] 轮询异常，5秒后重试: {e}", flush=True)
            conn = None
            time.sleep(5)

        mail_wake_event.wait(timeout=3)
        mail_wake_event.clear()

mail_thread = threading.Thread(target=mail_polling_worker, daemon=True)
mail_thread.start()

class MailConfigHandler(BaseHandler):
    def get(self):
        cfg = load_mail_config()
        safe_cfg = cfg.copy()
        if safe_cfg.get("password"):
            safe_cfg["password"] = MASKED_SECRET
        if safe_cfg.get("pushplus_token"):
            safe_cfg["pushplus_token"] = MASKED_SECRET
        self.write_json(True, "", data=safe_cfg)

    def post(self):
        try:
            body_data = {}
            if self.request.body:
                try:
                    body_data = json.loads(self.request.body.decode("utf-8"))
                except Exception:
                    # 请求体坏 JSON 时绝不能拿默认值覆盖已有配置
                    self.write_json(False, "请求数据格式错误，未修改原邮箱配置")
                    return
                if not isinstance(body_data, dict):
                    self.write_json(False, "请求数据格式错误，未修改原邮箱配置")
                    return

            def fetch(key, default=""):
                if key in body_data:
                    return body_data[key]
                return self.get_argument(key, default)

            raw_enable = fetch("enable", "false")
            enable = raw_enable if isinstance(raw_enable, bool) else (str(raw_enable).lower() in ["true", "1", "on"])
            server = str(fetch("server", "imap.qq.com")).strip()
            try: port = int(fetch("port", 993))
            except Exception: port = 993

            user = str(fetch("user", "")).strip()
            password = str(fetch("password", "")).strip()
            keyword = str(fetch("keyword", "")).strip()
            whitelist = str(fetch("whitelist", "")).strip()
            pushplus_token = str(fetch("pushplus_token", "")).strip()
            default_printer = str(fetch("default_printer", "")).strip()

            old_cfg = load_mail_config()
            if password == "******" or not password:
                password = old_cfg.get("password", "")
            if pushplus_token == MASKED_SECRET:
                pushplus_token = old_cfg.get("pushplus_token", "")

            if not default_printer:
                default_printer = old_cfg.get("default_printer", "")

            new_cfg = {
                "enable": enable,
                "server": server,
                "port": port,
                "user": user,
                "password": password,
                "keyword": keyword,
                "whitelist": whitelist,
                "pushplus_token": pushplus_token,
                "default_printer": default_printer
            }

            ok, err = save_mail_config(new_cfg)
            if ok:
                self.write_json(True, "云邮箱设置已保存并立即生效！")
            else:
                self.write_json(False, f"保存失败: {err}")
        except Exception as e:
            self.write_json(False, f"配置写入异常: {str(e)}")
