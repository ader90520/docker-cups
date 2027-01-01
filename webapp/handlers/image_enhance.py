#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拍照去黑底图像增强（预览端与打印端共用同一套算法）。

两端有意保留的差异通过参数传入，不要合并掉：
- 预览端（enhance_camscanner_precise）：白边 12px、最大边 2200、JPEG 输出
- 打印端（process_image_fast_enhance）：白边 16px、最大边 2600、按输出扩展名写文件（打印为 PNG）
"""

import io
import os
import warnings

import numpy as np

# 宽松像素上限：正常手机照片（含 48MP）远低于此值，只挡解压炸弹式超大图
MAX_IMAGE_PIXELS = 100_000_000
# 检测/渲染前的处理长边上限：打印成品最大边 2600、预览 2200，
# 先缩到 3000 再检测渲染，避免 48MP 全图 float 运算的内存峰值；
# 成品尺寸由 _fit_render_size 按原始比例折算，保持不变。
PROCESS_MAX_EDGE = 3000

# cv2 解码的第二道闸：图片头读不出尺寸时（PIL 不认识的格式等），
# cv2 仍拒绝解码超过像素上限的图，而不是先把全图分配出来再检查。
# 必须在 import cv2 之前设置；已有更严的外部设置则尊重外部值。
try:
    _cv2_pixel_cap = int(os.environ.get("OPENCV_IO_MAX_IMAGE_PIXELS", ""))
except ValueError:
    _cv2_pixel_cap = 0
if not 0 < _cv2_pixel_cap <= MAX_IMAGE_PIXELS:
    os.environ["OPENCV_IO_MAX_IMAGE_PIXELS"] = str(MAX_IMAGE_PIXELS)

HAVE_OPENCV = False
try:
    import cv2
    HAVE_OPENCV = True
except Exception:
    HAVE_OPENCV = False

try:
    from PIL import Image as _PILImage
    # PIL 规则：像素 > MAX_IMAGE_PIXELS 警告、> 2 倍抛 DecompressionBombError。
    # 设为上限的一半，使抛错阈值正好对齐本模块的像素上限；
    # 不能依赖其他模块的设置（导入顺序不同结果不同，曾因此被绕过）。
    _PILImage.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS // 2
except Exception:
    _PILImage = None


class _ImageTooLargeError(ValueError):
    """像素数超过上限：明确拒绝，绝不解码全图。"""


def _pil_image_module():
    if _PILImage is not None:
        return _PILImage
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS // 2
    return Image


def _exceeds_pixel_limit(source):
    """只读图片头判断像素数是否超限。

    超限（含 PIL 抛 DecompressionBombError）返回 True；
    尺寸读不出且非炸弹时返回 False，交给原有解码路径，
    但解码仍受 OPENCV_IO_MAX_IMAGE_PIXELS 与解码后复查限制。
    """
    try:
        Image = _pil_image_module()
    except Exception:
        return False
    # 防其他模块改掉全局设置后阈值漂移（同值赋值，竞态无害）
    if Image.MAX_IMAGE_PIXELS != MAX_IMAGE_PIXELS // 2:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS // 2
    try:
        if isinstance(source, (bytes, bytearray)):
            source = io.BytesIO(source)
        with warnings.catch_warnings():
            # 50MP 以上 PIL 会警告；本模块有明确的尺寸复查，警告只刷日志
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(source) as img:
                return img.width * img.height > MAX_IMAGE_PIXELS
    except Image.DecompressionBombError:
        return True
    except Exception:
        return False


def _shrink_to_process_edge(img):
    """长边超过 PROCESS_MAX_EDGE 先缩小，返回 (图, 原长边/现长边 折算系数)。"""
    h, w = img.shape[:2]
    long_edge = max(h, w)
    if long_edge <= PROCESS_MAX_EDGE:
        return img, 1.0
    scale = PROCESS_MAX_EDGE / float(long_edge)
    resized = cv2.resize(img, (max(1, int(round(w * scale))),
                               max(1, int(round(h * scale)))),
                         interpolation=cv2.INTER_AREA)
    return resized, long_edge / float(PROCESS_MAX_EDGE)


def _fit_render_size(img, cap, factor):
    """裁切后折算回成品尺寸：目标长边 = min(成品上限, 裁切长边×折算系数)。

    未预缩（factor=1）时与原行为一致（只缩不放）；
    预缩过且裁切占比小时补放大回原成品尺寸，最终尺寸不变。
    """
    h, w = img.shape[:2]
    long_edge = max(h, w)
    target = min(cap, int(round(long_edge * factor)))
    if target == long_edge or target < 1:
        return img
    scale = target / float(long_edge)
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    return cv2.resize(img, (max(1, int(round(w * scale))),
                            max(1, int(round(h * scale)))),
                      interpolation=interp)


def _decode_alpha_on_white(source):
    """带透明通道的图用 PIL 合成到白底，返回 (BGR uint8, 折算系数)。

    无透明通道或 PIL 读不了时返回 None，调用方走原 cv2 路径
    （cv2.IMREAD_COLOR 会把透明区按黑处理，故透明图不能走那条路；
    IMREAD_UNCHANGED 又不应用 EXIF 方向，手机照片会躺倒）。
    像素超限抛 _ImageTooLargeError，绝不解码。
    """
    try:
        Image = _pil_image_module()
    except Exception:
        return None
    try:
        if isinstance(source, (bytes, bytearray)):
            source = io.BytesIO(source)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(source) as img:
                if img.width * img.height > MAX_IMAGE_PIXELS:
                    raise _ImageTooLargeError(
                        f"图片像素数 {img.width}x{img.height} 超过上限 {MAX_IMAGE_PIXELS}")
                has_alpha = (img.mode in ("RGBA", "LA", "PA", "RGBa")
                             or (img.mode == "P" and "transparency" in img.info))
                if not has_alpha:
                    return None
                try:
                    orientation = img.getexif().get(274, 1)
                except Exception:
                    orientation = 1
                orig_long = max(img.width, img.height)
                # 转预乘 alpha（RGBa）再缩小：透明区的 RGB 不会渗进边缘形成黑边；
                # 合成公式随之简化为 预乘RGB + (255-alpha)
                work = img.convert("RGBA").convert("RGBa")
                if orig_long > PROCESS_MAX_EDGE:
                    work.thumbnail((PROCESS_MAX_EDGE, PROCESS_MAX_EDGE),
                                   Image.LANCZOS)
                factor = orig_long / float(max(work.width, work.height))
                transpose = getattr(Image, "Transpose", Image)
                method = {
                    2: transpose.FLIP_LEFT_RIGHT,
                    3: transpose.ROTATE_180,
                    4: transpose.FLIP_TOP_BOTTOM,
                    5: transpose.TRANSPOSE,
                    6: transpose.ROTATE_270,
                    7: transpose.TRANSVERSE,
                    8: transpose.ROTATE_90,
                }.get(orientation)
                if method is not None:
                    work = work.transpose(method)
                arr = np.asarray(work).astype(np.uint16)
                alpha = arr[:, :, 3:4]
                rgb = np.minimum(arr[:, :, :3] + (255 - alpha), 255)
                bgr = np.ascontiguousarray(rgb[:, :, ::-1].astype(np.uint8))
                return bgr, factor
    except _ImageTooLargeError:
        raise
    except Image.DecompressionBombError:
        raise _ImageTooLargeError(f"图片像素数超过上限 {MAX_IMAGE_PIXELS}")
    except Exception:
        return None


def _decode_bgr(source):
    """解码为 BGR uint8 并预缩到处理长边，返回 (图或 None, 折算系数)。

    source 为 bytes（预览端）或文件路径（打印端）。
    透明图合成白底；灰度/16 位/CMYK 等由 cv2.IMREAD_COLOR 归一，
    与原行为一致。像素超限抛 _ImageTooLargeError。
    """
    alpha_result = _decode_alpha_on_white(source)
    if alpha_result is not None:
        return alpha_result
    try:
        if isinstance(source, (bytes, bytearray)):
            img = cv2.imdecode(np.frombuffer(source, np.uint8), cv2.IMREAD_COLOR)
        else:
            img = cv2.imread(source, cv2.IMREAD_COLOR)
    except cv2.error as e:
        # 图片头读不出尺寸、靠 cv2 像素上限拦下的超大图，同样明确拒绝，
        # 不能被上层当普通失败把原图回吐/回退
        if "MAX_IMAGE_PIXELS" in str(e) or "pixels <=" in str(e):
            raise _ImageTooLargeError(f"图片像素数超过上限 {MAX_IMAGE_PIXELS}")
        raise
    if img is None:
        return None, 1.0
    # 图片头读不出尺寸时的兜底复查：超限图不进入检测/渲染
    if img.shape[0] * img.shape[1] > MAX_IMAGE_PIXELS:
        raise _ImageTooLargeError(
            f"图片像素数 {img.shape[1]}x{img.shape[0]} 超过上限 {MAX_IMAGE_PIXELS}")
    return _shrink_to_process_edge(img)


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


def _dewarp_full_frame(img):
    """满幅书页弯曲校正：文字行基线偏差的稳健多项式重映射。

    检测文字连通域底边（基线），按行聚类后取每行基线中位数，
    每个字相对本行中位数的偏差 d 拟合为
    d(x,y) = (a+b*yn)*xn + (c+e*yn)*(xn^2-1/3)（xn/yn 为 [-1,1] 归一化坐标），
    a/c 是整页倾斜与弓形弯曲，b/e 允许弯曲随纵向变化（书脊侧更弯）。
    IRLS 稳健拟合抗插图/拼音离群点。安全门（任一不满足直接跳过，宁可不校正）：
    有效行 >=4、字数 >=60、拟合后残差明显下降、最大位移 <=1.1% 画面高、
    位移太小（<0.15%）也不做，避免无谓重采样发虚。
    """
    h, w = img.shape[:2]
    scale = 1100.0 / max(h, w)
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                cv2.THRESH_BINARY_INV, 51, 25)
    n, _lab, stats, _cents = cv2.connectedComponentsWithStats(ink, 8)
    comps = []
    for i in range(1, n):
        x, y, cw, ch, area = stats[i]
        if 4 <= cw <= 34 and 6 <= ch <= 34 and area >= 10 and 0.04 * sw < x < 0.97 * sw:
            comps.append((x + cw / 2.0, y + ch))
    if len(comps) < 60:
        return img
    comps = np.array(comps)
    comps = comps[np.argsort(comps[:, 1])]
    lines, cur = [], [comps[0]]
    for c in comps[1:]:
        if abs(c[1] - np.median([q[1] for q in cur])) < 9:
            cur.append(c)
        else:
            lines.append(cur)
            cur = [c]
    lines.append(cur)
    pts, n_lines = [], 0
    for line in lines:
        line = np.array(line)
        if len(line) >= 7 and line[:, 0].max() - line[:, 0].min() > sw * 0.35:
            n_lines += 1
            med = np.median(line[:, 1])
            for x, y in line:
                pts.append((x / sw, y / sh, y - med))
    if n_lines < 4 or len(pts) < 60:
        return img
    pts = np.array(pts)
    xn = (pts[:, 0] - 0.5) * 2
    yn = (pts[:, 1] - 0.5) * 2
    d = pts[:, 2]
    basis = np.column_stack([xn, xn * yn, xn ** 2 - 1.0 / 3, (xn ** 2 - 1.0 / 3) * yn])
    wgt = np.ones(len(d))
    coef = np.zeros(4)
    for _ in range(30):
        bw = basis * np.sqrt(wgt)[:, None]
        coef = np.linalg.solve(bw.T @ bw + np.diag([0.01, 0.5, 0.01, 0.5]),
                               bw.T @ (d * np.sqrt(wgt)))
        resid = d - basis @ coef
        sigma = 1.4826 * np.median(np.abs(resid - np.median(resid))) + 1e-6
        wgt = 1.0 / np.maximum(1.0, np.abs(resid) / (2.5 * sigma))
    before = 1.4826 * np.median(np.abs(d - np.median(d)))
    max_disp = float(np.abs(basis @ coef).max())  # 小图坐标 px
    if sigma > before * 0.85:  # 拟合解释不了偏差 = 估计不可靠
        return img
    if max_disp < 0.0015 * sh or max_disp > 0.011 * sh:
        return img
    # 全图重映射：输出 (x,y) 取源图 y + d(x,y)，把弯曲的文字行拉直
    xs = (np.arange(w, dtype=np.float32) / w - 0.5) * 2
    ys = (np.arange(h, dtype=np.float32) / h - 0.5) * 2
    xn_g, yn_g = np.meshgrid(xs, ys)
    disp = ((coef[0] + coef[1] * yn_g) * xn_g
            + (coef[2] + coef[3] * yn_g) * (xn_g ** 2 - 1.0 / 3)) / scale
    map_x = np.tile(np.arange(w, dtype=np.float32), (h, 1))
    map_y = np.arange(h, dtype=np.float32)[:, None] + disp.astype(np.float32)
    return cv2.remap(img, map_x, map_y, cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))


def _clean_edge_residue(img):
    """满幅书页边缘残留清理：与画面边缘连通的非纸面残条漂白成白边。

    桌面木条（高饱和）、相邻页暗条/字迹残片（低亮度）只在贴边窄带内、
    且与边缘连通时才漂白；正文/页眉/页码被纸面白区包围、不与边缘连通，
    不会被误伤。掩膜羽化后与原图融合，避免硬边。
    """
    h, w = img.shape[:2]
    scale = 1100.0 / max(h, w)
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    nonpaper = (((hsv[:, :, 1] > 32) & (hsv[:, :, 2] < 235))
                | ((hsv[:, :, 1] > 18) & (hsv[:, :, 2] < 185))
                | (hsv[:, :, 2] < 95)).astype(np.uint8)
    # 只允许贴边窄带：左右 3.0% 宽、上下 2.2% 高（再宽会吃到页眉横幅）
    band = np.zeros((sh, sw), bool)
    band[:, :int(sw * 0.030)] = True
    band[:, int(sw * 0.970):] = True
    band[:int(sh * 0.022), :] = True
    band[int(sh * 0.978):, :] = True
    nonpaper = (nonpaper & band).astype(np.uint8)
    n, lab = cv2.connectedComponents(nonpaper, 8)
    border_labels = set(np.unique(np.concatenate(
        [lab[0, :], lab[-1, :], lab[:, 0], lab[:, -1]]))) - {0}
    mask = np.isin(lab, list(border_labels)).astype(np.uint8) * 255 if border_labels \
        else np.zeros((sh, sw), np.uint8)
    # 淡蓝色相邻页条饱和度太低抓不住：贴边列平均呈冷色（蓝-红为正）且
    # 从边缘连续出现才整列漂白，暖色纸面列蓝-红为负，不会误伤
    cool = ((small[:, :, 0].astype(np.int16) - small[:, :, 2].astype(np.int16)) > 15).mean(axis=0)
    limit = int(sw * 0.035)
    x = 0
    while x < limit and cool[x] > 0.15:
        mask[:, x] = 255
        x += 1
    x = sw - 1
    while x > sw - 1 - limit and cool[x] > 0.15:
        mask[:, x] = 255
        x -= 1
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=1)
    mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_LINEAR)
    alpha = cv2.GaussianBlur(mask, (0, 0), 2).astype(np.float32)[:, :, None] / 255.0
    return (img * (1 - alpha) + 255 * alpha).astype(np.uint8)


def detect_and_crop_paper_content(img, border=12):
    """切除纸外背景并拉正：先找纸张四角做透视变换，找不到回退亮度投影切边。"""
    if img is None:
        return img
    try:
        if _is_full_frame_paper(img):
            # 书页占满画面：不做透视（防误裁），裁边缘桌面带后做弯曲校正+残留清理
            img = _trim_nonpaper_edges(img)
            try:
                img = _dewarp_full_frame(img)
            except Exception:
                pass
            try:
                img = _clean_edge_residue(img)
            except Exception:
                pass
            return img
        quad = _find_paper_quad(img)
        if quad is not None:
            warped = _warp_paper(img, quad, border)
            if warped is not None:
                return warped
    except Exception:
        pass
    return _projection_crop(img, border=border)


def _stroke_sharpen_delta(gray_f32, amount_small, amount_mid):
    """笔画加权双层 unsharp 的增量（只算增量，调用方加到各通道保色相）。

    小半径（sigma 0.8）收紧笔画边缘，中半径（sigma 2.4）提局部反差；
    权重随像素变暗而增大——白底/亮区几乎不锐，透字和噪点不会被锐出来；
    正增量（笔画旁的亮过冲=白边光晕）只保留 22%，负增量（笔画压黑）全量，
    所以能用比普通 unsharp 大得多的量而不出光晕、不粘连。
    """
    detail = (amount_small * (gray_f32 - cv2.GaussianBlur(gray_f32, (0, 0), 0.8))
              + amount_mid * (gray_f32 - cv2.GaussianBlur(gray_f32, (0, 0), 2.4)))
    detail = np.where(detail > 0, detail * 0.22, detail)
    # 门槛抬到 215：背面透字约 200 灰度权重只剩三成，不会被锐出来
    weight = np.clip((215.0 - gray_f32) / 80.0, 0, 1) ** 0.7
    return detail * weight


def _blacken_curve_bgr(img, gamma):
    """黑度曲线：低饱和区（正文笔画）中间调压黑、黑度足；
    高饱和彩色插图只轻微压，避免发脏。白底（v=255）曲线不动。"""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    s, v = hsv[:, :, 1], hsv[:, :, 2]
    curved = 255.0 * (v / 255.0) ** gamma
    t = np.clip((55.0 - s) / 40.0, 0, 1)
    hsv[:, :, 2] = v * (1.0 - t) + curved * t
    return cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)


def heal_broken_strokes_and_sharpen(gray_u8, density="normal"):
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

    # 2. 与原图按比例融合，保留圆润自然的抗锯齿边。
    #    桥接量已大幅回调：旧版 dark 0.55 会把相邻笔画间的浅灰缝也填黑，
    #    密排正文因此发毛粘连（v5 试卷实测），只保留少量修断笔。
    blend_ratio = 0.35 if density == "ultra" else (0.15 if density == "dark" else 0.10)
    merged = cv2.addWeighted(healed, blend_ratio, gray_u8, 1.0 - blend_ratio, 0)

    # 3. 笔画加权双层锐化 + 黑度曲线：只轻微收紧边缘。
    #    黑白渲染已近二值化，后锐化/压黑过量只会把笔画撑粗撑毛，
    #    清晰度主要靠渲染前的预锐化 + 高阈值偏移（见 render 的黑白分支）。
    if density == "ultra":
        a_small, a_mid, gamma = 0.55, 0.25, 1.10
    elif density == "normal":
        a_small, a_mid, gamma = 0.25, 0.10, 0.98
    else:  # dark
        a_small, a_mid, gamma = 0.30, 0.12, 1.00
    gray_f = merged.astype(np.float32)
    crisp = np.clip(gray_f + _stroke_sharpen_delta(gray_f, a_small, a_mid), 0, 255)
    crisp = 255.0 * (crisp / 255.0) ** gamma
    return crisp.astype(np.uint8)


def render_vector_like_document(img, is_color=False, density="normal"):
    """
    矢量级纤细高清文本引擎（含原图发虚断线发实修复）
    """
    h, w = img.shape[:2]

    # 1. 光照估计：缩略图上大核闭运算抹掉深色文字，只剩纸面亮度场。
    #    旧版高斯模糊会把文字行带进背景，归一化后浅笔画被一起漂白发虚。
    ds = 240.0 / max(h, w)
    small = cv2.resize(img, (int(w * ds), int(h * ds)), interpolation=cv2.INTER_AREA)
    # 核取小一些让背景场跟随书脊侧窄阴影带，归一化才能把阴影漂白均匀；
    # 文字笔画远细于此核，闭运算仍能把文字从背景估计中抹掉
    k = max(5, int(max(small.shape[:2]) / 18) | 1)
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
        #    v6 重新标定：旧版 off=18 太低，笔画边缘的浅灰抗锯齿带
        #    （diff 18-50）全被判成墨，笔画撑粗约一圈、边缘发毛粘连；
        #    抬高 off 并加陡 gain，只让真正的笔画芯变黑，粗细接近原印刷。
        #    阈值前先预锐化把被拍照模糊摊开的边缘收紧，阈值切口更干净；
        #    预锐化同时抬高笔画芯的 diff，浅笔画不因 off 抬高而断掉。
        if density == "ultra":
            gain, off_delta, pre = 11.0, -14.0, 1.0
        elif density == "normal":
            gain, off_delta, pre = 13.0, 6.0, 1.2
        else:  # dark (推荐)
            gain, off_delta, pre = 14.0, 0.0, 1.2
        gray = np.clip(gray + pre * (gray - cv2.GaussianBlur(gray, (0, 0), 0.9)), 0, 255)
        block = max(31, int(max(h, w) / 28) | 1)
        local = cv2.blur(gray, (block, block))
        diff = local - gray
        # off 按笔画对比度自适应：原图发虚时笔画芯 diff 本身就小
        # （实测糊页芯中位 122 vs 清晰页 150-169），固定 off=56 会把
        # 竖笔画吃断，糊页须降到约 30 才保完整；清晰页用满 56 最干净。
        # 线性映射两端：芯 122->29、芯 169->55。取画面内部统计，
        # 避开边缘花布残条污染。档位差异在自适应基准上加减，
        # 保证 normal/dark/ultra 在任何清晰度下都拉得开。
        inner = diff[int(h * 0.06):int(h * 0.94), int(w * 0.06):int(w * 0.94)]
        core = inner[inner > 60]
        base_off = 48.0
        if core.size > 500:
            base_off = float(np.clip(0.55 * np.median(core) - 38.0, 28.0, 56.0))
        off = base_off + off_delta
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
        # 黑度曲线 + 笔画加权双层锐化：正文笔画压实黑、边缘收紧，
        # 增量同加三通道保色相，亮区不锐防光晕/透字被锐出
        if density == "ultra":
            a_small, a_mid, gamma = 1.35, 0.70, 1.36
        elif density == "normal":
            a_small, a_mid, gamma = 0.90, 0.42, 1.18
        else:  # dark
            a_small, a_mid, gamma = 1.15, 0.58, 1.28
        result = _blacken_curve_bgr(result, gamma)
        gray_f = cv2.cvtColor(result, cv2.COLOR_BGR2GRAY).astype(np.float32)
        delta = _stroke_sharpen_delta(gray_f, a_small, a_mid)
        result = np.clip(result.astype(np.float32) + delta[:, :, None], 0, 255).astype(np.uint8)
        gray_chk = cv2.cvtColor(result, cv2.COLOR_BGR2GRAY)
        result[gray_chk >= 240] = [255, 255, 255]
        return result


def enhance_camscanner_precise(raw_bytes, color_mode="monochrome", density="normal"):
    """预览端：白边 12px、最大边 2200、JPEG 输出；一般失败时原样返回输入字节。

    像素超限是例外：抛 ValueError 明确拒绝（调用方已有异常处理回 500），
    不能把超大原图原样回给浏览器解码。
    """
    if not HAVE_OPENCV:
        return raw_bytes
    if _exceeds_pixel_limit(raw_bytes):
        raise _ImageTooLargeError(f"图片像素数超过上限 {MAX_IMAGE_PIXELS}，已拒绝处理")
    try:
        img, factor = _decode_bgr(raw_bytes)
        if img is None:
            return raw_bytes

        img = detect_and_crop_paper_content(img, border=12)
        img = _fit_render_size(img, 2200, factor)

        is_color = (str(color_mode).strip().lower() == "color")
        result = render_vector_like_document(img, is_color=is_color, density=density)
        if result is None:
            result = img
        result = cv2.copyMakeBorder(result, 12, 12, 12, 12,
                                    cv2.BORDER_CONSTANT, value=[255, 255, 255])

        ok, enc = cv2.imencode(".jpg", result, [int(cv2.IMWRITE_JPEG_QUALITY), 97])
        if not ok or enc is None:
            return raw_bytes
        return enc.tobytes()
    except _ImageTooLargeError:
        raise
    except Exception:
        return raw_bytes


def process_image_fast_enhance(in_path, out_path, color_mode="monochrome", density="normal"):
    """打印端：白边 16px、最大边 2600、按 out_path 扩展名写文件（打印为 PNG，邮件增强为 JPG）。"""
    if not HAVE_OPENCV:
        return False

    try:
        if _exceeds_pixel_limit(in_path):
            print(f"[FastEnhance] 图片像素数超过上限 {MAX_IMAGE_PIXELS}，已拒绝处理: {in_path}",
                  flush=True)
            return False
        raw_img, factor = _decode_bgr(in_path)
        if raw_img is None:
            return False

        # 1. 投影切边消除暗边（解码时已预缩到处理长边，检测/渲染不再吃全图）
        img = detect_and_crop_paper_content(raw_img, border=16)

        # 2. 折算回 2600px 成品渲染尺寸，最终尺寸与预缩前一致
        img = _fit_render_size(img, 2600, factor)

        is_color = (str(color_mode).strip().lower() == "color")
        result = render_vector_like_document(img, is_color=is_color, density=density)
        result = cv2.copyMakeBorder(result, 16, 16, 16, 16,
                                    cv2.BORDER_CONSTANT, value=[255, 255, 255])

        # 3. 无损 PNG 交付 CUPS（扩展名决定实际编码，与原行为一致）；
        #    写失败如实返回 False，不能假报成功让调用方拿不存在的文件去打印
        if not cv2.imwrite(out_path, result):
            print(f"[FastEnhance] 写出增强图失败: {out_path}", flush=True)
            return False
        return True
    except _ImageTooLargeError as e:
        print(f"[FastEnhance] {e}: {in_path}", flush=True)
        return False
    except Exception as e:
        print(f"[FastEnhance] 出纸增强异常: {e}", flush=True)
        return False
