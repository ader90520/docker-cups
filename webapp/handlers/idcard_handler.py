#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import io
import os
import re
import uuid
import subprocess
from PIL import Image
from handlers.base_handler import (
    BaseHandler, UPLOAD_DIR, get_cups_env, MAX_IMAGE_PIXELS,
    is_valid_printer_name, canonical_media, canvas_size_for_media,
)

# A4 基准布局（2480×3508 @300dpi）；其他纸张按等比缩放，A4 时与旧版逐像素一致
BASE_CANVAS = (2480, 3508)

def open_idcard_image(body):
    with Image.open(io.BytesIO(body)) as img:
        if img.width * img.height > MAX_IMAGE_PIXELS:
            raise ValueError("图片尺寸过大")
        # 先缩到卡面所需量级再 convert，防大图全尺寸解码 OOM
        img.thumbnail((1600, 1600), Image.Resampling.BICUBIC)
        return img.convert("RGB")

def crop_to_idcard_ratio(img):
    w, h = img.size
    target_ratio = 85.6 / 54.0
    current_ratio = w / float(h)
    if current_ratio > target_ratio:
        new_w = int(h * target_ratio)
        left = (w - new_w) // 2
        return img.crop((left, 0, left + new_w, h))
    else:
        new_h = int(w / target_ratio)
        top = (h - new_h) // 2
        return img.crop((0, top, w, top + new_h))

def idcard_layout(media, total_persons):
    """返回 (画布宽, 画布高, 卡宽, 卡高)；卡面等比缩放不拉伸。"""
    canvas_w, canvas_h = canvas_size_for_media(media)
    scale = min(canvas_w / BASE_CANVAS[0], canvas_h / BASE_CANVAS[1])
    if total_persons == 1:
        card_w, card_h = int(1010 * scale), int(638 * scale)
    else:
        card_w, card_h = int(960 * scale), int(606 * scale)
    return canvas_w, canvas_h, card_w, card_h

class IDCardHandler(BaseHandler):
    def post(self):
        merged_path = None
        try:
            printer = self.get_argument("printer", "").strip()
            copies = self.get_argument("copies", "1").strip()
            color_mode = self.get_argument("color_mode", "monochrome").strip().lower()
            if color_mode not in ["monochrome", "color"]:
                color_mode = "monochrome"
            media_raw = self.get_argument("media", "A4").strip()
            front_files = self.request.files.get("front", [])
            back_files = self.request.files.get("back", [])

            if not front_files or not back_files:
                self.write_json(False, "必须同时包含正面与反面照片")
                return

            if not is_valid_printer_name(printer):
                self.write_json(False, "非法打印机设备名称")
                return

            media = canonical_media(media_raw)
            if media is None or media not in ["A4", "A5", "B5", "Letter"]:
                self.write_json(False, f"不支持的纸张大小: {media_raw}（可选 A4/A5/B5/Letter）")
                return

            try:
                copies_int = int(copies)
                if not (1 <= copies_int <= 99):
                    copies_int = 1
            except (ValueError, TypeError):
                copies_int = 1

            token = uuid.uuid4().hex[:8]
            total_persons = min(len(front_files), len(back_files), 3)

            canvas_w, canvas_h, card_w, card_h = idcard_layout(media, total_persons)
            canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))

            if total_persons == 1:
                img_f = crop_to_idcard_ratio(open_idcard_image(front_files[0]["body"]))
                rf = img_f.resize((card_w, card_h), Image.Resampling.BICUBIC)
                canvas.paste(rf, ((canvas_w - card_w) // 2, int(700 * canvas_h / BASE_CANVAS[1])))

                img_b = crop_to_idcard_ratio(open_idcard_image(back_files[0]["body"]))
                rb = img_b.resize((card_w, card_h), Image.Resampling.BICUBIC)
                canvas.paste(rb, ((canvas_w - card_w) // 2, int(1900 * canvas_h / BASE_CANVAS[1])))
            else:
                scale = min(canvas_w / BASE_CANVAS[0], canvas_h / BASE_CANVAS[1])
                gap_x = int(200 * scale)
                start_x = (canvas_w - (card_w * 2 + gap_x)) // 2
                gap_y = canvas_h // (total_persons + 1)
                for idx in range(total_persons):
                    img_f = crop_to_idcard_ratio(open_idcard_image(front_files[idx]["body"]))
                    rf = img_f.resize((card_w, card_h), Image.Resampling.BICUBIC)
                    img_b = crop_to_idcard_ratio(open_idcard_image(back_files[idx]["body"]))
                    rb = img_b.resize((card_w, card_h), Image.Resampling.BICUBIC)
                    pos_y = int((idx + 0.5) * gap_y)
                    canvas.paste(rf, (start_x, pos_y))
                    canvas.paste(rb, (start_x + card_w + gap_x, pos_y))

            merged_path = os.path.join(UPLOAD_DIR, f"idcard_{token}.jpg")
            canvas.save(merged_path, format="JPEG", quality=90, dpi=(300, 300))
            canvas.close()

            if color_mode == "color":
                color_opts = ["ColorModel=RGB", "print-color-mode=color"]
            else:
                color_opts = ["ColorModel=K", "print-color-mode=monochrome"]

            env = get_cups_env()
            cmd = [
                "lp",
                "-d", printer,
                "-n", str(copies_int),
                "-o", f"media={media}",
                "-o", f"PageSize={media}",
                "-o", "fit-to-page",
                "-o", "position=center",
            ]
            for opt in color_opts:
                cmd.extend(["-o", opt])
            cmd.append(merged_path)
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=15)

            if res.returncode == 0:
                self.write_json(True, f"已将 {total_persons} 人身份证拼版下发打印！", job=res.stdout.strip())
            else:
                self.write_json(False, f"CUPS 拒绝: {res.stderr.strip()}")
        except subprocess.TimeoutExpired:
            self.write_json(False, "身份证拼版打印超时，请检查打印机连接状态")
        except Exception as e:
            self.write_json(False, f"拼版异常: {str(e)}")
        finally:
            if merged_path and os.path.exists(merged_path):
                try:
                    os.remove(merged_path)
                except Exception:
                    pass
            self.clean_old_files()
