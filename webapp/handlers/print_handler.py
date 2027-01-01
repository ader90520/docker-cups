#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import io
import time
import uuid
from PIL import Image
from handlers.base_handler import (
    BaseHandler, UPLOAD_DIR, MAX_IMAGE_PIXELS,
    is_valid_printer_name, canonical_media, canvas_size_for_media,
    normalize_page_ranges, is_in_flight, cleanup_age_limit,
)
# 保持原导入路径可用（mail_handler 从本模块导入 process_image_fast_enhance）
from handlers.image_enhance import process_image_fast_enhance

# 拼版上限：2 列 × 4 行，超过明确报错，绝不静默丢图
MAX_MERGE_IMAGES = 8
IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".bmp", ".webp"]

def ensure_upload_dir():
    try:
        if not os.path.exists(UPLOAD_DIR):
            os.makedirs(UPLOAD_DIR, mode=0o777, exist_ok=True)
    except Exception as e:
        print(f"[UploadDir] 创建目录失败: {e}", flush=True)

def clean_old_tmp_files(upload_dir, max_age=60):
    try:
        if not os.path.exists(upload_dir):
            return
        now = time.time()
        for f in os.listdir(upload_dir):
            p = os.path.join(upload_dir, f)
            # 正在打印的文件与邮件附件（保留 1 小时）不许被 60 秒清理误删
            if is_in_flight(p):
                continue
            if os.path.isfile(p) and (now - os.path.getmtime(p) > cleanup_age_limit(p, max_age)):
                try:
                    os.remove(p)
                except Exception:
                    pass
    except Exception:
        pass

def merge_layout(count):
    """拼版行列：2 张上下，3-4 张 2x2，5-6 张 2x3，7-8 张 2x4。"""
    if count <= 2:
        return 1, 2
    if count <= 4:
        return 2, 2
    if count <= 6:
        return 2, 3
    return 2, 4

class PrintHandler(BaseHandler):
    def post(self):
        saved_files = []
        try:
            ensure_upload_dir()

            printer = self.get_argument("printer", "").strip()
            copies = self.get_argument("copies", "1").strip()
            duplex = self.get_argument("duplex", "none").strip()
            color_mode = self.get_argument("color_mode", "monochrome").strip().lower()
            if color_mode not in ["monochrome", "color"]:
                color_mode = "monochrome"
            media_raw = self.get_argument("media", "A4").strip()
            enhance_val = self.get_argument("enhance", "false").strip().lower()
            density = self.get_argument("density", "normal").strip().lower()
            if density not in ["normal", "dark", "ultra"]:
                density = "normal"
            page_ranges_raw = self.get_argument("page_ranges", "").strip()
            multi_merge = self.get_argument("multi_merge", "false").strip().lower() == "true"
            try:
                rotation = int(self.get_argument("rotation", "0").strip() or 0)
            except ValueError:
                rotation = 0

            need_enhance = (enhance_val in ["true", "1", "yes", "on"])

            if not printer:
                self.write_json(False, "未选定物理打印机")
                return
            if not is_valid_printer_name(printer):
                self.write_json(False, "非法打印机设备名称")
                return

            media = canonical_media(media_raw)
            if media is None:
                self.write_json(False, f"不支持的纸张大小: {media_raw}（可选 A4/A5/B5/Letter/Legal）")
                return

            page_ranges = normalize_page_ranges(page_ranges_raw)
            if page_ranges is None:
                self.write_json(False, f"页面范围格式非法: {page_ranges_raw}（示例 1-5,8）")
                return

            files = self.request.files.get("file", [])
            if not files:
                self.write_json(False, "未收到上传文件")
                return

            extra_opts = [
                f"media={media}",
                f"PageSize={media}",
            ]
            if duplex == "long":
                extra_opts.append("sides=two-sided-long-edge")
            elif duplex == "short":
                extra_opts.append("sides=two-sided-short-edge")
            else:
                extra_opts.append("sides=one-sided")

            if color_mode == "monochrome":
                extra_opts.extend(["ColorModel=K", "print-color-mode=monochrome"])
            else:
                extra_opts.extend(["ColorModel=RGB", "print-color-mode=color"])

            if page_ranges:
                extra_opts.append(f"page-ranges={page_ranges}")

            if rotation in [90, 180, 270]:
                extra_opts.append(f"orientation-requested={(rotation // 90) + 3}")

            job_ids = []

            # 模式 A: 多图拼版合为单张输出
            if multi_merge and len(files) > 1:
                if len(files) > MAX_MERGE_IMAGES:
                    self.write_json(False, f"拼版最多 {MAX_MERGE_IMAGES} 张，本次收到 {len(files)} 张，请分批拼版")
                    return
                for f_item in files:
                    ext = os.path.splitext(f_item["filename"])[-1].lower()
                    if ext not in IMAGE_EXTS:
                        self.write_json(False, f"拼版仅支持图片，文件 {f_item['filename']} 不是可拼版的图片")
                        return

                token = uuid.uuid4().hex[:8]
                merged_path = os.path.join(UPLOAD_DIR, f"merged_{token}.png")
                saved_files.append(merged_path)

                count = len(files)
                targetW, targetH = canvas_size_for_media(media)
                cols, rows = merge_layout(count)
                cellW, cellH = targetW // cols, targetH // rows
                pad = 30
                max_w, max_h = cellW - pad * 2, cellH - pad * 2

                canvas = Image.new("RGB", (targetW, targetH), (255, 255, 255))
                for idx, f_item in enumerate(files):
                    fname = f_item["filename"]
                    if need_enhance:
                        # 与预览一致：每张先走去黑底增强（color_mode/density 同参数）再拼
                        safe_fname = re.sub(r'[^a-zA-Z0-9_\.-]', '_', fname)
                        tmp_src = os.path.join(UPLOAD_DIR, f"merged_{token}_{idx}_src_{safe_fname}")
                        tmp_enh = os.path.join(UPLOAD_DIR, f"merged_{token}_{idx}_enh.png")
                        saved_files.extend([tmp_src, tmp_enh])
                        with open(tmp_src, "wb") as f_out:
                            f_out.write(f_item["body"])
                        if not process_image_fast_enhance(tmp_src, tmp_enh, color_mode=color_mode, density=density):
                            self.write_json(False, f"图片 {fname} 去黑底增强失败，未下发打印")
                            return
                        img_source = tmp_enh
                    else:
                        img_source = io.BytesIO(f_item["body"])

                    try:
                        with Image.open(img_source) as _im:
                            if _im.width * _im.height > MAX_IMAGE_PIXELS:
                                self.write_json(False, f"图片 {fname} 尺寸过大（{_im.width}×{_im.height}），未下发打印")
                                return
                            # 先 thumbnail 缩到格子大小再 convert，避免大图全尺寸解码拼版 OOM
                            _im.thumbnail((max_w, max_h), Image.Resampling.BICUBIC)
                            im = _im.convert("RGB")
                    except Exception as e:
                        self.write_json(False, f"图片 {fname} 读取失败: {e}")
                        return

                    c, r = idx % cols, idx // cols
                    pos_x = c * cellW + (cellW - im.width) // 2
                    pos_y = r * cellH + (cellH - im.height) // 2
                    canvas.paste(im, (pos_x, pos_y))
                    im.close()

                canvas.save(merged_path, format="PNG", dpi=(300, 300))
                canvas.close()
                ok, jid = self.execute_lp(printer, copies, merged_path, extra_opts=extra_opts, timeout=20, auto_unlink=True)
                if ok:
                    self.write_json(True, "多图拼版已下发打印！", job=jid)
                else:
                    self.write_json(False, f"CUPS拒绝: {jid}")
                return

            # 模式 B: 独立多图流式出纸 (无损 PNG 提交)
            for f_item in files:
                fname = f_item["filename"]
                ext = os.path.splitext(fname)[-1].lower()
                token = uuid.uuid4().hex[:6]
                safe_fname = re.sub(r'[^a-zA-Z0-9_\.-]', '_', fname)
                tmp_src = os.path.join(UPLOAD_DIR, f"task_{token}_{safe_fname}")

                with open(tmp_src, "wb") as f_out:
                    f_out.write(f_item["body"])
                saved_files.append(tmp_src)

                # 像素超限图不回退原图送 CUPS（防解压炸弹打爆下游），明确报错
                if ext in IMAGE_EXTS:
                    try:
                        with Image.open(tmp_src) as _chk:
                            if _chk.width * _chk.height > MAX_IMAGE_PIXELS:
                                self.write_json(False, f"图片 {fname} 像素数超过上限，已拒绝打印")
                                return
                    except Image.DecompressionBombError:
                        self.write_json(False, f"图片 {fname} 像素数超过上限，已拒绝打印")
                        return
                    except Exception:
                        pass

                target_to_print = tmp_src

                if need_enhance and ext in IMAGE_EXTS:
                    tmp_enhanced = os.path.join(UPLOAD_DIR, f"task_{token}_enh_{safe_fname}.png")
                    saved_files.append(tmp_enhanced)
                    t0 = time.time()
                    if process_image_fast_enhance(tmp_src, tmp_enhanced, color_mode=color_mode, density=density):
                        target_to_print = tmp_enhanced
                        print(f"[FastEnhance] 出纸断笔桥接发实完成，耗时: {round((time.time()-t0)*1000, 1)}ms", flush=True)

                ok, jid = self.execute_lp(printer, copies, target_to_print, extra_opts=extra_opts, timeout=20, auto_unlink=False)
                if ok:
                    job_ids.append(jid)
                else:
                    self.write_json(False, f"打印机拒绝文件 {fname}: {jid}")
                    return

            self.write_json(True, "文件已成功发送至打印机！", jobs=job_ids)
        except Exception as e:
            self.write_json(False, f"出纸调度异常: {str(e)}")
        finally:
            for p in saved_files:
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            clean_old_tmp_files(UPLOAD_DIR)
