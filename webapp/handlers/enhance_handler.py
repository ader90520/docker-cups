#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from handlers.base_handler import BaseHandler
from handlers.image_enhance import enhance_camscanner_precise

class EnhancePreviewHandler(BaseHandler):
    def post(self):
        try:
            files = self.request.files.get("file", [])
            color_mode = self.get_argument("color_mode", "monochrome").strip().lower()
            if color_mode not in ["monochrome", "color"]:
                color_mode = "monochrome"
            density = self.get_argument("density", "normal").strip().lower()
            if density not in ["normal", "dark", "ultra"]:
                density = "normal"

            if not files:
                self.set_status(400)
                self.write("未收到预览数据")
                return

            raw_bytes = files[0]["body"]
            processed_bytes = enhance_camscanner_precise(raw_bytes, color_mode=color_mode, density=density)
            self.set_header("Content-Type", "image/jpeg")
            self.set_header("Content-Length", str(len(processed_bytes)))
            self.set_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.write(processed_bytes)
            self.finish()
        except Exception as e:
            self.set_status(500)
            self.write(str(e))
