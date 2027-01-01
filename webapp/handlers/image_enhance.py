#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拍照去黑底图像增强（预览端与打印端共用同一套算法）。

两端有意保留的差异通过参数传入，不要合并掉：
- 预览端（enhance_camscanner_precise）：白边 12px、最大边 2200、JPEG 输出
- 打印端（process_image_fast_enhance）：白边 16px、最大边 2600、按输出扩展名写文件（打印为 PNG）
"""

import io

import numpy as np

HAVE_OPENCV = False
try:
    import cv2
    HAVE_OPENCV = True
except Exception:
    HAVE_OPENCV = False

# 宽松像素上限：正常手机照片（含 48MP）远低于此值，只挡解压炸弹式超大图
MAX_IMAGE_PIXELS = 100_000_000


def _exceeds_pixel_limit(source):
    """只读图片头判断像素数是否超限；读不出尺寸时返回 False，交给原有解码路径处理。"""
    try:
        from PIL import Image
        if isinstance(source, (bytes, bytearray)):
            source = io.BytesIO(source)
        with Image.open(source) as img:
            return img.width * img.height > MAX_IMAGE_PIXELS
    except Exception:
        return False


def _order_quad(pts):
    pts = np.array(pts, dtype=np.float32).reshape(4, 2)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).ravel()
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)],
                     pts[np.argmax(s)], pts[np.argmax(d)]], dtype=np.float32)


def _quad_from_contour(contour, frame_area):
    ratio = cv2.contourArea(contour) / float(frame_area)
    if ratio < 0.30 or ratio > 0.97:
        return None
    peri = cv2.arcLength(contour, True)
    for eps in (0.02, 0.03, 0.015, 0.04, 0.05):
        approx = cv2.approxPolyDP(contour, eps * peri, True)
        if len(approx) == 4:
            quad = _order_quad(approx.reshape(4, 2).astype(np.float32))
            if cv2.isContourConvex(quad.astype(np.int32)):
                return quad
    hull = cv2.convexHull(contour)
    peri = cv2.arcLength(hull, True)
    for eps in (0.02, 0.03, 0.04, 0.05, 0.06):
        approx = cv2.approxPolyDP(hull, eps * peri, True)
        if len(approx) == 4:
            quad = _order_quad(approx.reshape(4, 2).astype(np.float32))
            if cv2.isContourConvex(quad.astype(np.int32)):
                return quad
    return None


def _paperlike_mask(hsv):
    """亮且低饱和 = 纸面像素（书页/试卷），花布/桌面/深色背景不在此列。"""
    return (hsv[:, :, 2] > 170) & (hsv[:, :, 1] < 45)


def _is_full_frame_paper(img):
    """书页占满画面判定：纸面像素占绝大多数时四角不可靠，禁止透视/切边，只做渲染。

    实测：书本内页纸面占比 0.70-0.84，干净试卷 0.92；
    纸在花布上 0.46、深色桌面 0.10，均低于阈值，仍走四角检测。
    """
    h, w = img.shape[:2]
    scale = 560.0 / max(h, w)
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    return float(np.mean(_paperlike_mask(hsv))) > 0.62


def _validate_quad(small, hsv, quad):
    """严格校验纸张四边形（small 坐标），不可靠返回 False，宁可不拉正也不能裁正文。

    几何：面积、对边比、内角、四角位置、包围盒覆盖。
    内容（最关键）：四边形外若仍有大量纸面像素，说明它切的是纸面内部
    （书页占满画面时 GrabCut 会把白色区域误分割成任意四边形），必须拒绝。
    实测四边形外纸面占比：书页 0.61-0.81，花布 0.02，深色桌面 0.00。
    """
    sh, sw = small.shape[:2]
    area_ratio = cv2.contourArea(quad) / float(sw * sh)
    if area_ratio < 0.42 or area_ratio > 0.93:
        return False
    edges = [np.linalg.norm(quad[(i + 1) % 4] - quad[i]) for i in range(4)]
    if min(edges) < 0.25 * max(sw, sh):
        return False
    # 对边长度比（透视下允许一定差异，误分割的斜切四边形对边差悬殊）
    if min(edges[0], edges[2]) / max(edges[0], edges[2]) < 0.68:
        return False
    if min(edges[1], edges[3]) / max(edges[1], edges[3]) < 0.68:
        return False
    for i in range(4):
        a = quad[i - 1] - quad[i]
        b = quad[(i + 1) % 4] - quad[i]
        cosang = np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-6)
        angle = np.degrees(np.arccos(np.clip(cosang, -1, 1)))
        if angle < 62 or angle > 118:
            return False
    tl, tr, br, bl = quad
    if not (tl[0] < 0.38 * sw and tl[1] < 0.38 * sh):
        return False
    if not (tr[0] > 0.62 * sw and tr[1] < 0.38 * sh):
        return False
    if not (br[0] > 0.62 * sw and br[1] > 0.62 * sh):
        return False
    if not (bl[0] < 0.38 * sw and bl[1] > 0.62 * sh):
        return False
    if (quad[:, 0].max() - quad[:, 0].min()) < 0.72 * sw:
        return False
    if (quad[:, 1].max() - quad[:, 1].min()) < 0.68 * sh:
        return False
    # 内容校验：四边形外不能还有成片纸面（否则拉正会裁掉正文）
    inside = np.zeros((sh, sw), np.uint8)
    cv2.fillPoly(inside, [quad.astype(np.int32)], 255)
    outside = inside == 0
    if np.count_nonzero(outside) > 200:
        paperlike = _paperlike_mask(hsv)
        if float(np.mean(paperlike[outside])) > 0.25:
            return False
        if float(np.mean(paperlike & outside)) > 0.04:
            return False
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray_in = gray[inside > 0].mean()
        gray_out = gray[outside].mean()
        sat_in = hsv[:, :, 1][inside > 0].mean()
        sat_out = hsv[:, :, 1][outside].mean()
        # 外部与内部同样亮、同样低饱和 = 外部也是纸面
        if gray_out > gray_in - 35 and sat_out < sat_in + 25:
            return False
    return True


def _trim_nonpaper_edges(img, max_frac=0.05):
    """书页占满画面时，只裁掉画面边缘连续的非纸面带（桌面/桌沿），不碰正文。

    从四边向内逐行/列检查纸面像素占比，占比低的边缘带裁掉，
    一遇到纸面行/列立即停；每边最多裁 5%，页眉页脚不会被裁。
    """
    h, w = img.shape[:2]
    scale = 560.0 / max(h, w)
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    paperlike = _paperlike_mask(hsv).astype(np.float32)
    sh, sw = small.shape[:2]
    row_frac = paperlike.mean(axis=1)
    col_frac = paperlike.mean(axis=0)

    def band(frac, limit):
        n = 0
        while n < limit and frac[n] < 0.30:
            n += 1
        return n

    def band_rev(frac, limit):
        n = 0
        while n < limit and frac[len(frac) - 1 - n] < 0.30:
            n += 1
        return n

    top = band(row_frac, int(sh * max_frac))
    bottom = band_rev(row_frac, int(sh * max_frac))
    left = band(col_frac, int(sw * max_frac))
    right = band_rev(col_frac, int(sw * max_frac))
    y1, y2 = int(top / scale), h - int(bottom / scale)
    x1, x2 = int(left / scale), w - int(right / scale)
    if y2 - y1 < h * 0.8 or x2 - x1 < w * 0.8:
        return img
    return img[y1:y2, x1:x2]


def _find_paper_quad(img):
    """找纸张四角（原图坐标），找不到返回 None。

    主策略 GrabCut 分割：花布/桌面与纸面颜色模型不同，能把亮花布和纸分开，
    这是旧亮度投影做不到的。干净扫描图（纸面占满画面）直接跳过，避免裁坏；
    GrabCut 失败再试低饱和亮区轮廓，最后由调用方回退投影切边。
    """
    h, w = img.shape[:2]
    scale = 560.0 / max(h, w)
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    bright_clean = np.mean((hsv[:, :, 2] > 200) & (hsv[:, :, 1] < 30))
    if bright_clean > 0.80:
        return None

    try:
        mask = np.full((sh, sw), cv2.GC_PR_BGD, np.uint8)
        mask[int(sh * 0.06):int(sh * 0.94), int(sw * 0.06):int(sw * 0.94)] = cv2.GC_PR_FGD
        mask[int(sh * 0.30):int(sh * 0.70), int(sw * 0.30):int(sw * 0.70)] = cv2.GC_FGD
        mask[:3, :] = cv2.GC_BGD
        mask[-3:, :] = cv2.GC_BGD
        mask[:, :3] = cv2.GC_BGD
        mask[:, -3:] = cv2.GC_BGD
        bgd = np.zeros((1, 65), np.float64)
        fgd = np.zeros((1, 65), np.float64)
        cv2.grabCut(small, mask, None, bgd, fgd, 4, cv2.GC_INIT_WITH_MASK)
        seg = np.where((mask == cv2.GC_BGD) | (mask == cv2.GC_PR_BGD), 0, 255).astype(np.uint8)
        seg = cv2.morphologyEx(seg, cv2.MORPH_CLOSE, np.ones((11, 11), np.uint8), iterations=2)
        contours, _ = cv2.findContours(seg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if contours:
            quad = _quad_from_contour(max(contours, key=cv2.contourArea), sw * sh)
            if quad is not None and _validate_quad(small, hsv, quad):
                return quad / scale
    except Exception:
        pass

    # 兜底：低饱和亮区（纸面）最大轮廓，须与外部有明显饱和度/亮度差才采信
    try:
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        for s_max, v_min in ((45, 100), (35, 120)):
            m = cv2.inRange(hsv, np.array([0, 0, v_min]), np.array([180, s_max, 255]))
            m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8), iterations=2)
            contours, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not contours:
                continue
            quad = _quad_from_contour(max(contours, key=cv2.contourArea), sw * sh)
            if quad is None or not _validate_quad(small, hsv, quad):
                continue
            inside = np.zeros((sh, sw), np.uint8)
            cv2.fillPoly(inside, [quad.astype(np.int32)], 255)
            inside_er = cv2.erode(inside, np.ones((15, 15), np.uint8))
            outside = cv2.bitwise_not(cv2.dilate(inside, np.ones((15, 15), np.uint8)))
            if cv2.countNonZero(inside_er) < 500 or cv2.countNonZero(outside) < 200:
                continue
            vin = gray[inside_er > 0].mean()
            vout = gray[outside > 0].mean()
            sin = hsv[:, :, 1][inside_er > 0].mean()
            sout = hsv[:, :, 1][outside > 0].mean()
            if vin > vout + 25 or sout > sin + 8:
                return quad / scale
    except Exception:
        pass
    return None


def _warp_paper(img, quad, border):
    """四点透视拉正；四角向内收 1.2% 去掉纸边阴影/背景残条，再补白边。"""
    center = quad.mean(axis=0)
    quad = quad + (center - quad) * 0.012
    tl, tr, br, bl = quad
    out_w = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    out_h = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
    if out_w < 50 or out_h < 50:
        return None
    dst = np.array([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], np.float32)
    matrix = cv2.getPerspectiveTransform(quad, dst)
    warped = cv2.warpPerspective(img, matrix, (out_w, out_h),
                                  flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))
    # 再裁掉一圈纸边阴影带，避免渲染出灰色暗角框（正文边距远大于此）
    mx = max(2, int(out_w * 0.006))
    my = max(2, int(out_h * 0.006))
    # 白边由调用方在渲染后补：先补白边再渲染会在纸边形成灰色暗角框
    return warped[my:out_h - my, mx:out_w - mx]


def _projection_crop(img, border=12):
    """基于亮度投影精准切除多余桌面与边缘杂质，border 为四周补的白边宽度（px）"""
    if img is None:
        return img

    h, w = img.shape[:2]
    scale = 300.0 / max(h, w)
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    row_means = np.mean(gray, axis=1)
    mid_brightness = np.median(row_means)
    thresh_val = max(55.0, mid_brightness * 0.65)

    top = 0
    for r in range(len(row_means)):
        if row_means[r] >= thresh_val:
            top = r
            break

    bottom = len(row_means) - 1
    for r in range(len(row_means) - 1, -1, -1):
        if row_means[r] >= thresh_val:
            bottom = r
            break

    col_means = np.mean(gray, axis=0)
    left = 0
    for c in range(len(col_means)):
        if col_means[c] >= thresh_val:
            left = c
            break

    right = len(col_means) - 1
    for c in range(len(col_means) - 1, -1, -1):
        if col_means[c] >= thresh_val:
            right = c
            break

    y1 = int(top / scale)
    y2 = int(bottom / scale)
    x1 = int(left / scale)
    x2 = int(right / scale)

    if (y2 - y1) < h * 0.5 or (x2 - x1) < w * 0.5:
        pad_x, pad_y = int(w * 0.015), int(h * 0.015)
        y1, y2, x1, x2 = pad_y, h - pad_y, pad_x, w - pad_x

    y1 = min(h - 10, y1 + 4)
    y2 = max(y1 + 10, y2 - 4)
    x1 = min(w - 10, x1 + 4)
    x2 = max(x1 + 10, x2 - 4)

    return img[y1:y2, x1:x2]  # 白边由调用方渲染后补，理由同 _warp_paper


def detect_and_crop_paper_content(img, border=12):
    """切除纸外背景并拉正：先找纸张四角做透视变换，找不到回退亮度投影切边。"""
    if img is None:
        return img
    try:
        if _is_full_frame_paper(img):
            return _trim_nonpaper_edges(img)  # 书页占满画面：不拉正，只裁边缘桌面带
        quad = _find_paper_quad(img)
        if quad is not None:
            warped = _warp_paper(img, quad, border)
            if warped is not None:
                return warped
    except Exception:
        pass
    return _projection_crop(img, border=border)


def heal_broken_strokes_and_sharpen(gray_u8, density="dark"):
    """
    专治原图发虚、断笔、浅灰断线：
    1. 横纵微线性闭运算，把发虚断口自动桥接发实，且不让字体变胖
    2. 局部反差压黑，让淡字骨沉黑清晰
    """
    # 1. 在白底黑字中，灰度闭运算（MORPH_CLOSE）会将夹在深色笔画之间的浅灰断缝填充为深色
    # 使用极细的 1x2 纵向核与 2x1 横向核，只修补断笔，绝不增加笔画整体宽度
    k_h = cv2.getStructuringElement(cv2.MORPH_RECT, (2, 1))
    k_v = cv2.getStructuringElement(cv2.MORPH_RECT, (1, 2))
    healed_h = cv2.morphologyEx(gray_u8, cv2.MORPH_CLOSE, k_h)
    healed_v = cv2.morphologyEx(gray_u8, cv2.MORPH_CLOSE, k_v)
    # 取两者最小值（最黑实的部分），把横竖断线全部连上
    healed = np.minimum(healed_h, healed_v)

    # 2. 与原图按比例融合，保留圆润自然的抗锯齿边
    blend_ratio = 0.75 if density == "ultra" else (0.55 if density == "dark" else 0.30)
    merged = cv2.addWeighted(healed, blend_ratio, gray_u8, 1.0 - blend_ratio, 0)

    # 3. 轻度高频边缘收紧（Unsharp Mask），消除拍摄失焦带来的发虚雾感
    blur = cv2.GaussianBlur(merged, (0, 0), 1.1)
    crisp = cv2.addWeighted(merged, 1.45, blur, -0.45, 0)
    return crisp


def render_vector_like_document(img, is_color=False, density="dark"):
    """
    矢量级纤细高清文本引擎（含原图发虚断线发实修复）
    """
    h, w = img.shape[:2]

    # 1. 光照估计：缩略图上大核闭运算抹掉深色文字，只剩纸面亮度场。
    #    旧版高斯模糊会把文字行带进背景，归一化后浅笔画被一起漂白发虚。
    ds = 240.0 / max(h, w)
    small = cv2.resize(img, (int(w * ds), int(h * ds)), interpolation=cv2.INTER_AREA)
    k = max(5, int(max(small.shape[:2]) / 12) | 1)
    bg_small = cv2.morphologyEx(small, cv2.MORPH_CLOSE,
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    bg_small = cv2.GaussianBlur(bg_small, (0, 0), 3)
    bg = cv2.resize(bg_small, (w, h), interpolation=cv2.INTER_LINEAR)

    # 2. 照度归一消除纸张泛黄与阴影
    norm = cv2.divide(img, np.maximum(bg, 1), scale=255)

    if not is_color:
        gray = np.min(norm, axis=2).astype(np.float32)

        # 3. 软自适应二值化：笔画只要比周围纸面暗就保留，
        #    光线不匀/反光处浅笔画不被全局阈值吃掉；密度档位调增益与门槛。
        block = max(31, int(max(h, w) / 28) | 1)
        local = cv2.blur(gray, (block, block))
        diff = local - gray
        # off 抬高压掉背面透字（与纸面亮度差小），gain 加陡保正面笔画实黑
        if density == "ultra":
            gain, off = 10.0, 13.0
        elif density == "normal":
            gain, off = 6.0, 23.0
        else:  # dark (推荐)
            gain, off = 8.0, 18.0
        ink = np.clip((diff - off) * gain, 0, 255)
        # 大面积实黑区局部均值也暗，补一条全局暗度通道
        glob = np.clip((215.0 - gray) * 2.0, 0, 255)
        ink = np.maximum(ink, glob * (gray < 115))
        result = (255.0 - ink).astype(np.uint8)

        # 4. 断笔桥接发实（沿用原方向性闭运算）
        result = heal_broken_strokes_and_sharpen(result, density=density)
        result[result >= 242] = 255

        return cv2.cvtColor(result, cv2.COLOR_GRAY2BGR)
    else:
        # 彩色模式保持原色彩并推白背景
        hsv = cv2.cvtColor(norm, cv2.COLOR_BGR2HSV).astype(np.float32)
        s = hsv[:, :, 1]
        v = hsv[:, :, 2]

        color_mask = (s > 20) & (v > 35)
        # 彩色插图保色增艳；低饱和区（正文/背面透字）去色，白点抬高把透字漂白
        hsv[:, :, 1] = np.where(color_mask, np.clip(s * 1.3, 0, 255), s * 0.35)
        v_stretched = np.clip((v - 30.0) / (200.0 - 30.0) * 255.0, 0, 255)
        hsv[:, :, 2] = np.where(color_mask, v, v_stretched)

        result = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
        # 锐化：彩色路径此前无锐化，字体发虚；unsharp 后再把近白底压纯白去光晕
        blur = cv2.GaussianBlur(result, (0, 0), 1.2)
        result = cv2.addWeighted(result, 1.5, blur, -0.5, 0)
        gray_chk = cv2.cvtColor(result, cv2.COLOR_BGR2GRAY)
        result[gray_chk >= 238] = [255, 255, 255]
        return result


def enhance_camscanner_precise(raw_bytes, color_mode="monochrome", density="dark"):
    """预览端：白边 12px、最大边 2200、JPEG 输出；失败时原样返回输入字节。"""
    try:
        if not HAVE_OPENCV:
            return raw_bytes
        if _exceeds_pixel_limit(raw_bytes):
            return raw_bytes
        nparr = np.frombuffer(raw_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            return raw_bytes

        img = detect_and_crop_paper_content(img, border=12)

        h, w = img.shape[:2]
        if max(h, w) > 2200:
            scale = 2200.0 / max(h, w)
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

        is_color = (str(color_mode).strip().lower() == "color")
        result = render_vector_like_document(img, is_color=is_color, density=density)
        if result is None:
            result = img
        result = cv2.copyMakeBorder(result, 12, 12, 12, 12,
                                    cv2.BORDER_CONSTANT, value=[255, 255, 255])

        _, enc = cv2.imencode(".jpg", result, [int(cv2.IMWRITE_JPEG_QUALITY), 97])
        return enc.tobytes()
    except Exception:
        return raw_bytes


def process_image_fast_enhance(in_path, out_path, color_mode="monochrome", density="dark"):
    """打印端：白边 16px、最大边 2600、按 out_path 扩展名写文件（打印为 PNG，邮件增强为 JPG）。"""
    if not HAVE_OPENCV:
        return False

    try:
        if _exceeds_pixel_limit(in_path):
            return False
        raw_img = cv2.imread(in_path, cv2.IMREAD_COLOR)
        if raw_img is None:
            return False

        # 1. 投影切边消除暗边
        img = detect_and_crop_paper_content(raw_img, border=16)
        h, w = img.shape[:2]

        # 2. 原生保持 2600px 渲染尺寸，不额外缩放
        max_dim = max(h, w)
        if max_dim > 2600:
            scale = 2600.0 / max_dim
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

        is_color = (str(color_mode).strip().lower() == "color")
        result = render_vector_like_document(img, is_color=is_color, density=density)
        result = cv2.copyMakeBorder(result, 16, 16, 16, 16,
                                    cv2.BORDER_CONSTANT, value=[255, 255, 255])

        # 3. 无损 PNG 交付 CUPS（扩展名决定实际编码，与原行为一致）
        cv2.imwrite(out_path, result)
        return True
    except Exception as e:
        print(f"[FastEnhance] 出纸增强异常: {e}", flush=True)
        return False
