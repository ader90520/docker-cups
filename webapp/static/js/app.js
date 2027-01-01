/**
 * CUPS 智能工作台前端核心驱动 (app.js)
 * 具备功能：灰度实时修复、强力清除缓存档位切换、流式出纸、大屏自适应渲染
 */

// 把动态文本以 textContent 方式写入带颜色的 span，避免服务端 msg 被当 HTML 解析
function setColoredText(el, text, color) {
    el.textContent = "";
    const span = document.createElement("span");
    span.style.color = color;
    span.textContent = text;
    el.appendChild(span);
}

function setPreviewEmpty(containerId, empty) {
    const box = document.getElementById(containerId);
    if (box) box.classList.toggle("is-empty", !!empty);
}

// 上传上限 100MB：超限要明确提示，不能误报成网络异常
const MAX_UPLOAD_BYTES = 100 * 1024 * 1024;
function oversizeError(totalBytes) {
    const mb = (totalBytes / 1024 / 1024).toFixed(1);
    const err = new Error(`❌ 文件总大小 ${mb}MB，超过 100MB 上限，请删减或压缩后再提交`);
    err.isOversize = true;
    return err;
}
function checkUploadSize(files, alertBox) {
    const total = Array.from(files || []).reduce((sum, f) => sum + (f.size || 0), 0);
    if (total > MAX_UPLOAD_BYTES) {
        const err = oversizeError(total);
        if (alertBox) setColoredText(alertBox, err.message, "#ef4444");
        logToConsole(err.message, "error");
        return false;
    }
    return true;
}
async function parseJsonResponse(resp) {
    if (resp.status === 413) {
        const err = new Error("❌ 文件总大小超过 100MB 上限，服务器已拒绝（413），请删减或压缩后再提交");
        err.isOversize = true;
        throw err;
    }
    return resp.json();
}
function uploadErrorText(err) {
    return err && err.isOversize ? err.message : `网络异常: ${err.message}`;
}
// 把 value 设为 select 当前值；选项里没有就补一个同名选项，避免已保存值被静默丢掉
function ensureSelectValue(select, value) {
    if (!select || !value) return;
    if (!Array.from(select.options).some(o => o.value === value)) {
        const opt = document.createElement("option");
        opt.value = value;
        opt.text = value;
        select.appendChild(opt);
    }
    select.value = value;
}

function logToConsole(msg, level = "info") {
    const consoleBox = document.getElementById("ai-diag-console");
    if (!consoleBox) return;
    const emptyTip = document.getElementById("diag-empty-tip");
    if (emptyTip) emptyTip.remove();
    const time = new Date().toTimeString().split(' ')[0];
    let color = "#38bdf8";
    if (level === "error") color = "#f87171";
    if (level === "warn") color = "#fbbf24";
    if (level === "success") color = "#4ade80";

    const row = document.createElement("div");
    row.style.marginBottom = "3px";
    const timeSpan = document.createElement("span");
    timeSpan.style.color = "#64748b";
    timeSpan.textContent = `[${time}]`;
    const msgSpan = document.createElement("span");
    msgSpan.style.color = color;
    msgSpan.textContent = msg;
    row.appendChild(timeSpan);
    row.appendChild(document.createTextNode(" "));
    row.appendChild(msgSpan);
    consoleBox.appendChild(row);
    consoleBox.scrollTop = consoleBox.scrollHeight;
}

function switchNavTab(tabName) {
    document.querySelectorAll(".tab-panel-container").forEach(el => el.style.display = "none");
    document.querySelectorAll(".top-navbar .nav-btn").forEach(btn => btn.classList.remove("active"));

    const targetPanel = document.getElementById(`panel-${tabName}`);
    if (targetPanel) targetPanel.style.display = "block";

    const navBtns = document.querySelectorAll(".top-navbar .nav-btn");
    const map = { "print": 0, "scan": 1, "devices": 2, "mail": 3 };
    if (navBtns[map[tabName]]) navBtns[map[tabName]].classList.add("active");

    if (tabName === "devices") {
        DashboardService.loadPrinters(false);
    } else if (tabName === "scan") {
        ScanService.loadScanDevices();
        ScanService.loadScanList();
    } else if (tabName === "mail") {
        MailService.loadConfig();
    }
}

// ==================== 1. 后端 OpenCV 直通渲染引擎 ====================
window.EnhanceEngine = {
    canvas: null,
    ctx: null,
    currentRawImage: null,
    pdfDoc: null,
    currentPage: 1,
    totalPages: 0,
    zoomScale: 1.0,
    isLocked: true,
    rotationDeg: 0,

    init: function() {
        this.canvas = document.getElementById("canvas-preview");
        if (this.canvas) {
            this.ctx = this.canvas.getContext("2d");
        }
    },

    toggleLock: function() {
        this.isLocked = !this.isLocked;
        const badge = document.getElementById("preview-lock-badge");
        const lockText = document.getElementById("lock-text");
        if (badge) {
            badge.className = `preview-lock-badge ${this.isLocked ? "locked" : "unlocked"}`;
        }
        if (lockText) {
            lockText.innerText = this.isLocked ? "点击激活操作" : "缩放已解锁";
        }
    },

    onViewportClick: function() {
        if (this.isLocked) {
            this.toggleLock();
        }
    },

    adjustZoom: function(delta) {
        this.zoomScale = Math.max(0.5, Math.min(2.5, this.zoomScale + delta));
        this.render();
    },

    resetZoom: function() {
        this.zoomScale = 1.0;
        this.rotationDeg = 0;
        this.render();
    },

    rotate: function(angleDelta) {
        this.rotationDeg = (this.rotationDeg + angleDelta + 360) % 360;
        logToConsole(`画幅旋转: ${this.rotationDeg}°`);
        this.render();
    },

    changePage: function(delta) {
        if (!this.pdfDoc) return;
        const target = this.currentPage + delta;
        if (target >= 1 && target <= this.totalPages) {
            this.currentPage = target;
            this.renderPdfPage();
        }
    },

    render: function() {
        if (!this.canvas || !this.ctx) return;
        if (PrintManager.currentSubTab === "idcard") {
            IdCardManager.updateCanvasPreview();
            return;
        }

        if (PrintManager.isMultiMergeEnabled() && PrintManager.loadedImages.length > 1) {
            this.renderMultiImagesGrid();
            return;
        }

        if (!this.currentRawImage && !this.pdfDoc) return;

        const tip = document.getElementById("viewport-empty-tip");
        if (tip) tip.style.display = "none";
        setPreviewEmpty("print-preview-container", false);

        const media = (document.getElementById("p-media")?.value || "A4").toUpperCase();
        const orientation = PrintManager.orientation;
        const colorMode = PrintManager.colorMode;
        const enhance = (document.getElementById("p-enhance")?.value === "true");

        const viewport = document.getElementById("a4-viewport");
        if (viewport) {
            viewport.className = `sheet-a4-viewport media-${media.toLowerCase()} ${orientation === 'landscape' ? 'landscape' : ''}`;
        }

        if (this.pdfDoc) {
            this.renderPdfPage();
            return;
        }

        let img = this.currentRawImage;
        let isEnhancedLoaded = false;

        if (enhance) {
            if (colorMode === "color" && img._enhancedColor) {
                img = img._enhancedColor;
                isEnhancedLoaded = true;
            } else if (colorMode === "monochrome" && img._enhancedMono) {
                img = img._enhancedMono;
                isEnhancedLoaded = true;
            }
        }

        const canvas = this.canvas;
        const ctx = this.ctx;

        let targetW = 1240;
        let targetH = 1754;
        if (media === "A5") { targetW = 874; targetH = 1240; }
        if (media === "B5") { targetW = 1037; targetH = 1476; }

        if (orientation === "landscape") {
            const tmp = targetW; targetW = targetH; targetH = tmp;
        }

        canvas.width = targetW;
        canvas.height = targetH;

        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, targetW, targetH);

        const rad = (this.rotationDeg * Math.PI) / 180;
        const isSwapped = (this.rotationDeg === 90 || this.rotationDeg === 270);
        const bboxW = isSwapped ? img.height : img.width;
        const bboxH = isSwapped ? img.width : img.height;

        const scale = Math.min((targetW * 0.96) / bboxW, (targetH * 0.96) / bboxH) * this.zoomScale;
        const drawW = Math.round(img.width * scale);
        const drawH = Math.round(img.height * scale);

        ctx.save();
        ctx.translate(targetW / 2, targetH / 2);
        ctx.rotate(rad);
        ctx.drawImage(img, -drawW / 2, -drawH / 2, drawW, drawH);
        ctx.restore();

        // 核心修复：未开启增强或增强未载入时，黑白模式下将画布转为纯正灰度，绝不显现彩色原底
        if (colorMode === "monochrome" && (!enhance || !isEnhancedLoaded)) {
            const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
            const data = imgData.data;
            for (let i = 0; i < data.length; i += 4) {
                const gray = Math.round(0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2]);
                data[i] = gray;
                data[i + 1] = gray;
                data[i + 2] = gray;
            }
            ctx.putImageData(imgData, 0, 0);
        }
    },

    renderMultiImagesGrid: function() {
        const tip = document.getElementById("viewport-empty-tip");
        if (tip) tip.style.display = "none";
        setPreviewEmpty("print-preview-container", false);
        const imgs = PrintManager.loadedImages;
        const canvas = this.canvas;
        const ctx = this.ctx;
        const count = imgs.length;

        const targetW = 1240;
        const targetH = 1754;
        canvas.width = targetW;
        canvas.height = targetH;

        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, targetW, targetH);

        let cols = 1, rows = 2;
        if (count >= 3 && count <= 4) { cols = 2; rows = 2; }
        else if (count >= 5 && count <= 6) { cols = 2; rows = 3; }
        else if (count > 6) { cols = 2; rows = 4; }

        const cellW = targetW / cols;
        const cellH = targetH / rows;
        const padding = 20;

        imgs.slice(0, cols * rows).forEach((item, idx) => {
            const col = idx % cols;
            const row = Math.floor(idx / cols);
            let img = item.img;
            if (PrintManager.colorMode === "monochrome" && img._enhancedMono) {
                img = img._enhancedMono;
            } else if (PrintManager.colorMode === "color" && img._enhancedColor) {
                img = img._enhancedColor;
            }

            const maxBoxW = cellW - padding * 2;
            const maxBoxH = cellH - padding * 2;
            const ratio = Math.min(maxBoxW / img.width, maxBoxH / img.height);
            const drawW = img.width * ratio;
            const drawH = img.height * ratio;

            const posX = col * cellW + (cellW - drawW) / 2;
            const posY = row * cellH + (cellH - drawH) / 2;

            ctx.drawImage(img, posX, posY, drawW, drawH);
            ctx.strokeStyle = "#cbd5e1";
            ctx.lineWidth = 1;
            ctx.strokeRect(posX, posY, drawW, drawH);
        });
    },

    renderPdfPage: function() {
        if (!this.pdfDoc) return;
        const tip = document.getElementById("viewport-empty-tip");
        if (tip) tip.style.display = "none";
        setPreviewEmpty("print-preview-container", false);
        this.pdfDoc.getPage(this.currentPage).then(page => {
            const viewportDef = page.getViewport({ scale: 1.5 });
            const canvas = this.canvas;
            const ctx = this.ctx;

            canvas.width = viewportDef.width;
            canvas.height = viewportDef.height;

            const renderContext = { canvasContext: ctx, viewport: viewportDef };
            page.render(renderContext).promise.then(() => {
                if (PrintManager.colorMode === "monochrome") {
                    const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
                    const data = imgData.data;
                    for (let i = 0; i < data.length; i += 4) {
                        const gray = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
                        data[i] = gray;
                        data[i + 1] = gray;
                        data[i + 2] = gray;
                    }
                    ctx.putImageData(imgData, 0, 0);
                }
            });

            const counter = document.getElementById("page-counter-lbl");
            if (counter) counter.innerText = `${this.currentPage} / ${this.totalPages}`;
        });
    }
};

// ==================== 2. 打印交互管理器 ====================
window.PrintManager = {
    colorMode: "monochrome",
    orientation: "portrait",
    selectedFiles: [],
    loadedImages: [],
    currentActiveIndex: 0,
    currentSubTab: "normal",
    isPrinting: false,
    _enhancingToken: 0,

    init: function() {
        const dropZone = document.getElementById("drag-drop-zone-normal");
        if (dropZone) {
            dropZone.addEventListener("click", () => document.getElementById("file-input-normal").click());
            dropZone.addEventListener("dragover", (e) => { e.preventDefault(); dropZone.classList.add("drag-over"); });
            dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
            dropZone.addEventListener("drop", (e) => {
                e.preventDefault();
                dropZone.classList.remove("drag-over");
                this.onFilesSelected(e.dataTransfer.files);
            });
        }
    },

    isMultiMergeEnabled: function() {
        return document.getElementById("chk-normal-merge")?.checked || false;
    },

    switchSubTab: function(tab) {
        this.currentSubTab = tab;
        document.getElementById("tab-sub-normal")?.classList.toggle("active", tab === "normal");
        document.getElementById("tab-sub-idcard")?.classList.toggle("active", tab === "idcard");
        document.getElementById("sec-upload-normal").style.display = (tab === "normal" ? "block" : "none");
        document.getElementById("sec-upload-idcard").style.display = (tab === "idcard" ? "block" : "none");

        const enhanceBox = document.getElementById("item-enhance-box");
        const densityBox = document.getElementById("item-density-box");
        const pageRangesBox = document.getElementById("item-page-ranges-box");
        if (tab === "idcard") {
            if (enhanceBox) enhanceBox.style.display = "none";
            if (densityBox) densityBox.style.display = "none";
            if (pageRangesBox) pageRangesBox.style.display = "none";
            IdCardManager.updateCanvasPreview();
        } else {
            if (enhanceBox) enhanceBox.style.display = "block";
            if (densityBox) densityBox.style.display = "block";
            if (pageRangesBox) pageRangesBox.style.display = "block";
            EnhanceEngine.render();
        }
    },

    setColorMode: function(mode) {
        this.colorMode = mode;
        document.getElementById("btn-color-mono")?.classList.toggle("active", mode === "monochrome");
        document.getElementById("btn-color-rgb")?.classList.toggle("active", mode === "color");
        logToConsole(`颜色模式切换: ${mode === "monochrome" ? "黑白" : "彩色"}`);
        this.triggerCurrentEnhance();
        EnhanceEngine.render();
    },

    setOrientation: function(orient) {
        this.orientation = orient;
        document.getElementById("btn-orient-port")?.classList.toggle("active", orient === "portrait");
        document.getElementById("btn-orient-land")?.classList.toggle("active", orient === "landscape");
        logToConsole(`排版方向切换: ${orient === "portrait" ? "纵向" : "横向"}`);
        EnhanceEngine.render();
    },

    onPaperSizeChange: function() { EnhanceEngine.render(); },
    onEnhanceChange: function() {
        this.triggerCurrentEnhance();
        EnhanceEngine.render();
    },

    // 核心修复：浓黑度变更时彻底粉碎缓存，实现瞬时重新请求与刷新
    onDensityChange: function() {
        const d = document.getElementById("p-density")?.value || "normal";
        logToConsole(`文字清晰度切换为: ${d === 'ultra' ? '超浓黑' : (d === 'dark' ? '浓黑' : '细净清晰')}`);
        
        if (EnhanceEngine.currentRawImage) {
            delete EnhanceEngine.currentRawImage._enhancedMono;
            delete EnhanceEngine.currentRawImage._enhancedColor;
        }
        this.loadedImages.forEach(item => {
            if (item.img) {
                delete item.img._enhancedMono;
                delete item.img._enhancedColor;
            }
        });

        this._enhancingToken++;
        this.triggerCurrentEnhance();
    },

    onMergeChange: function() {
        logToConsole(`多图同页拼版: ${this.isMultiMergeEnabled() ? "开启" : "关闭"}`);
        EnhanceEngine.render();
    },

    onFilesSelected: function(files) {
        if (!files || files.length === 0) return;
        const incoming = Array.from(files);

        incoming.forEach(newF => {
            if (!this.selectedFiles.some(f => f.name === newF.name && f.size === newF.size)) {
                this.selectedFiles.push(newF);
            }
        });

        this.updateFileListUI();
        this.loadSelectedFile(this.selectedFiles.length - 1);
    },

    fetchEnhancedImage: async function(file, mode) {
        if (file.size > MAX_UPLOAD_BYTES) throw oversizeError(file.size);
        const fd = new FormData();
        fd.append("file", file);
        fd.append("color_mode", mode);
        const density = document.getElementById("p-density")?.value || "normal";
        fd.append("density", density);

        const resp = await fetch("/api/preview/enhance?t=" + Date.now(), { method: "POST", body: fd });
        if (resp.status === 413) throw oversizeError(file.size);
        if (!resp.ok) throw new Error("处理错误: " + resp.status);
        const blob = await resp.blob();
        return new Promise((resolve, reject) => {
            const img = new Image();
            img.onload = () => resolve(img);
            img.onerror = reject;
            img.src = URL.createObjectURL(blob);
        });
    },

    triggerCurrentEnhance: async function() {
        const isEnhanceOn = (document.getElementById("p-enhance")?.value === "true");
        if (!isEnhanceOn || !EnhanceEngine.currentRawImage) return;

        const rawImg = EnhanceEngine.currentRawImage;
        const file = this.selectedFiles[this.currentActiveIndex];
        if (!file || file.name.toLowerCase().endsWith(".pdf")) return;

        const currentMode = this.colorMode;
        if (currentMode === "color" && rawImg._enhancedColor) return;
        if (currentMode === "monochrome" && rawImg._enhancedMono) return;

        const thisToken = ++this._enhancingToken;
        try {
            const t0 = performance.now();
            const enhImg = await this.fetchEnhancedImage(file, currentMode);
            if (thisToken !== this._enhancingToken) return;

            if (currentMode === "color") {
                rawImg._enhancedColor = enhImg;
            } else {
                rawImg._enhancedMono = enhImg;
            }
            const speed = Math.round(performance.now() - t0);
            const speedTag = document.getElementById("diag-metric-speed");
            if (speedTag) speedTag.innerText = `${speed}ms`;
            logToConsole(`✔ 宿主 OpenCV 处理完成: 纯白底与净边就绪 (${speed}ms)`, "success");
            EnhanceEngine.render();
        } catch (err) {
            logToConsole(`增强跳过: ${err.message}`, "warn");
        }
    },

    loadSelectedFile: function(idx) {
        if (idx < 0 || idx >= this.selectedFiles.length) return;
        this.currentActiveIndex = idx;
        const file = this.selectedFiles[idx];
        const ext = file.name.split('.').pop().toLowerCase();

        this.updateFileListUI();
        logToConsole(`装载预览: ${file.name}`);

        if (ext === "pdf") {
            EnhanceEngine.currentRawImage = null;
            const reader = new FileReader();
            reader.onload = function(e) {
                const typedarray = new Uint8Array(e.target.result);
                pdfjsLib.getDocument(typedarray).promise.then(pdf => {
                    EnhanceEngine.pdfDoc = pdf;
                    EnhanceEngine.currentPage = 1;
                    EnhanceEngine.totalPages = pdf.numPages;
                    EnhanceEngine.renderPdfPage();
                });
            };
            reader.readAsArrayBuffer(file);
        } else {
            EnhanceEngine.pdfDoc = null;
            const reader = new FileReader();
            reader.onload = (e) => {
                const rawImg = new Image();
                rawImg.onload = () => {
                    EnhanceEngine.currentRawImage = rawImg;
                    EnhanceEngine.render();
                    this.triggerCurrentEnhance();
                };
                rawImg.src = e.target.result;

                let existing = this.loadedImages.find(item => item.name === file.name);
                if (!existing) {
                    this.loadedImages.push({ name: file.name, img: rawImg });
                } else {
                    existing.img = rawImg;
                }
            };
            reader.readAsDataURL(file);
        }
    },

    updateFileListUI: function() {
        const box = document.getElementById("file-list-normal");
        if (!box) return;
        if (this.selectedFiles.length === 0) {
            box.style.display = "none";
            box.textContent = "";
            return;
        }
        box.style.display = "flex";
        box.textContent = "";
        this.selectedFiles.forEach((f, i) => {
            const active = i === this.currentActiveIndex;
            const row = document.createElement("div");
            row.style.cssText = `display:flex; justify-content:space-between; align-items:center; padding:5px 8px; background:${active ? '#eff6ff' : '#f8fafc'}; border:1px solid ${active ? '#3b82f6' : '#e2e8f0'}; border-radius:4px; font-size:11px; cursor:pointer;`;
            row.addEventListener("click", () => PrintManager.loadSelectedFile(i));
            const label = document.createElement("div");
            label.style.cssText = `overflow:hidden; text-overflow:ellipsis; white-space:nowrap; flex:1; font-weight:${active ? '700' : '400'}; color:${active ? '#1d4ed8' : '#334155'};`;
            label.textContent = `${active ? '👉 ' : ''}📄 [${i + 1}] ${f.name}`;
            const del = document.createElement("button");
            del.type = "button";
            del.style.cssText = "background:none; border:none; color:#ef4444; font-weight:700; cursor:pointer; padding:0 4px;";
            del.textContent = "×";
            del.addEventListener("click", (e) => { e.stopPropagation(); PrintManager.removeFile(i); });
            row.appendChild(label);
            row.appendChild(del);
            box.appendChild(row);
        });
    },

    removeFile: function(idx) {
        if (idx < 0 || idx >= this.selectedFiles.length) return;
        const removed = this.selectedFiles.splice(idx, 1)[0];
        this.loadedImages = this.loadedImages.filter(item => item.name !== removed.name);
        this.updateFileListUI();

        if (this.selectedFiles.length > 0) {
            const nextIdx = Math.max(0, Math.min(this.selectedFiles.length - 1, idx));
            this.loadSelectedFile(nextIdx);
        } else {
            this.clearFiles();
        }
    },

    clearFiles: function() {
        this.selectedFiles = [];
        this.loadedImages = [];
        this.updateFileListUI();
        EnhanceEngine.currentRawImage = null;
        EnhanceEngine.pdfDoc = null;
        const ctx = EnhanceEngine.ctx;
        if (ctx && EnhanceEngine.canvas) {
            ctx.clearRect(0, 0, EnhanceEngine.canvas.width, EnhanceEngine.canvas.height);
        }
        const tip = document.getElementById("viewport-empty-tip");
        if (tip) tip.style.display = "block";
        setPreviewEmpty("print-preview-container", true);
    },

    submitJob: async function() {
        if (this.isPrinting) return;

        const printer = document.getElementById("printer-select")?.value;
        const alertBox = document.getElementById("print-alert");
        const btn = document.getElementById("btn-submit");

        if (!printer) {
            setColoredText(alertBox, "未选择可用打印机", "#ef4444");
            return;
        }

        const copies = document.getElementById("p-copies")?.value || "1";
        const duplex = document.getElementById("p-duplex")?.value || "none";
        const media = document.getElementById("p-media")?.value || "A4";
        const enhance = document.getElementById("p-enhance")?.value || "false";
        const density = document.getElementById("p-density")?.value || "normal";
        const pageRanges = document.getElementById("p-page-ranges")?.value || "";
        const isMultiMerge = this.isMultiMergeEnabled();
        const rotation = EnhanceEngine.rotationDeg;

        if (this.currentSubTab === "idcard") {
            // 正反面任一缺失直接拦截，不生成排版图、不发请求
            for (let i = 0; i < IdCardManager.persons.length; i++) {
                const person = IdCardManager.persons[i];
                if (!person.front || !person.back) {
                    const missing = !person.front && !person.back ? "正面和反面" : (!person.front ? "正面（人像面）" : "反面（国徽面）");
                    setColoredText(alertBox, `❌ 第 ${i + 1} 人身份证${missing}照片未上传，请补齐正面和反面后再提交`, "#ef4444");
                    return;
                }
            }
            const blob = await IdCardManager.getMergedBlob();
            if (!blob) {
                setColoredText(alertBox, "身份证照片尚未排版完整", "#ef4444");
                return;
            }
            if (!checkUploadSize([blob], alertBox)) return;
            const fd = new FormData();
            fd.append("printer", printer);
            fd.append("copies", copies);
            fd.append("color_mode", this.colorMode);
            fd.append("media", media);
            fd.append("file", blob, "idcard_merged.jpg");
            btn.disabled = true;
            btn.innerText = "⏳ 正在出纸中...";
            try {
                const resp = await fetch("/api/print", { method: "POST", body: fd });
                const res = await parseJsonResponse(resp);
                if (res.success) {
                    setColoredText(alertBox, `✔ ${res.msg}`, "#10b981");
                    logToConsole(`✔ 身份证下发成功: ${res.job || ''}`, "success");
                    IdCardManager.clearAll();
                } else {
                    setColoredText(alertBox, `❌ 失败: ${res.msg}`, "#ef4444");
                }
            } catch (err) {
                setColoredText(alertBox, uploadErrorText(err), "#ef4444");
            } finally {
                btn.disabled = false;
                btn.innerText = "🖨️ 提交打印";
            }
            return;
        }

        if (this.selectedFiles.length === 0) {
            setColoredText(alertBox, "请选取待打印文档或图片", "#ef4444");
            return;
        }

        // 拼版是一次请求传全部文件，按总大小拦截；逐张打印在循环里按单文件拦截
        if (isMultiMerge && this.selectedFiles.length > 1 && !checkUploadSize(this.selectedFiles, alertBox)) return;

        this.isPrinting = true;
        btn.disabled = true;
        alertBox.textContent = "";

        if (isMultiMerge && this.selectedFiles.length > 1) {
            const total = this.selectedFiles.length;
            btn.innerText = `⏳ 正在拼版单页 (${total}张)...`;
            logToConsole(`正在拼版 ${total} 张图片至单张 A4...`);
            const fd = new FormData();
            fd.append("printer", printer);
            fd.append("copies", copies);
            fd.append("duplex", duplex);
            fd.append("color_mode", this.colorMode);
            fd.append("media", media);
            fd.append("enhance", enhance);
            fd.append("density", density);
            fd.append("page_ranges", pageRanges);
            fd.append("multi_merge", "true");
            fd.append("rotation", rotation);
            this.selectedFiles.forEach(f => fd.append("file", f));

            try {
                const resp = await fetch("/api/print", { method: "POST", body: fd });
                const res = await parseJsonResponse(resp);
                if (res.success) {
                    setColoredText(alertBox, `✔ ${res.msg}`, "#10b981");
                    logToConsole(`✔ 拼版打印成功派发`, "success");
                    this.clearFiles();
                } else {
                    setColoredText(alertBox, `❌ 失败: ${res.msg}`, "#ef4444");
                }
            } catch (err) {
                setColoredText(alertBox, uploadErrorText(err), "#ef4444");
            } finally {
                this.isPrinting = false;
                btn.disabled = false;
                btn.innerText = "🖨️ 提交打印";
            }
            return;
        }

        // 独立多图流式出纸 (打一张消一张)
        const total = this.selectedFiles.length;
        let successCount = 0;
        let errorCount = 0;
        let oversizeMsg = "";

        for (let i = 0; i < total; i++) {
            const currentFile = this.selectedFiles[0];
            if (currentFile.size > MAX_UPLOAD_BYTES) {
                oversizeMsg = oversizeError(currentFile.size).message;
                errorCount++;
                logToConsole(oversizeMsg, "error");
                break;
            }
            const currentDisplayIndex = i + 1;

            btn.innerText = `⏳ 正在打印 [${currentDisplayIndex}/${total}]...`;
            logToConsole(`正在派发出纸 (${currentDisplayIndex}/${total}): ${currentFile.name}...`);

            const fd = new FormData();
            fd.append("printer", printer);
            fd.append("copies", copies);
            fd.append("duplex", duplex);
            fd.append("color_mode", this.colorMode);
            fd.append("media", media);
            fd.append("enhance", enhance);
            fd.append("density", density);
            fd.append("page_ranges", pageRanges);
            fd.append("multi_merge", "false");
            fd.append("rotation", rotation);
            fd.append("file", currentFile);

            try {
                const resp = await fetch("/api/print", { method: "POST", body: fd });
                const res = await parseJsonResponse(resp);
                if (res.success) {
                    successCount++;
                    logToConsole(`✔ 第 ${currentDisplayIndex} 张出纸成功: ${currentFile.name}`, "success");
                    this.removeFile(0);
                } else {
                    errorCount++;
                    logToConsole(`❌ 第 ${currentDisplayIndex} 张出纸失败: ${res.msg}`, "error");
                    this.removeFile(0);
                }
            } catch (e) {
                errorCount++;
                if (e.isOversize) {
                    oversizeMsg = e.message;
                    logToConsole(e.message, "error");
                    break;
                }
                logToConsole(`❌ 传输异常: ${e.message}`, "error");
                this.removeFile(0);
            }

            await new Promise(r => setTimeout(r, 200));
        }

        this.isPrinting = false;
        btn.disabled = false;
        btn.innerText = "🖨️ 提交打印";

        if (oversizeMsg) {
            setColoredText(alertBox, oversizeMsg, "#ef4444");
        } else if (errorCount === 0) {
            setColoredText(alertBox, `✔ 全部 ${successCount} 份文件已打印下发，任务列表已自动清空！`, "#10b981");
            logToConsole(`✔ 批量打印圆满完成！共 ${successCount} 张`, "success");
            this.clearFiles();
        } else {
            setColoredText(alertBox, `⚠️ 打印完成: 成功 ${successCount} 张，失败 ${errorCount} 张`, "#eab308");
        }
    }
};

// ==================== 3. 身份证标准排版引擎 ====================
window.IdCardManager = {
    persons: [{ front: null, back: null }],

    addPerson: function() {
        if (this.persons.length >= 3) {
            alert("单张 A4 纸最多排版 3 人身份证！");
            return;
        }
        const idx = this.persons.length;
        this.persons.push({ front: null, back: null });

        const container = document.getElementById("idcard-person-container");
        const card = document.createElement("div");
        card.style.background = "#f8fafc";
        card.style.border = "1px solid #e2e8f0";
        card.style.borderRadius = "6px";
        card.style.padding = "10px";
        card.style.marginBottom = "8px";
        card.id = `idcard-person-${idx}`;
        card.innerHTML = `
            <div style="font-size:12px; font-weight:700; color:#334155; margin-bottom:8px;">第 ${idx + 1} 人身份证信息</div>
            <div class="idcard-ratio-grid">
                <div class="idcard-ratio-box" id="idcard-slot-front-${idx}">
                    <div class="idcard-ratio-placeholder" id="placeholder-front-${idx}">
                        <div class="icon">👤</div>
                        <div class="title">正面 (人像面)</div>
                        <div class="sub">点击上传</div>
                    </div>
                    <img id="preview-front-${idx}" class="idcard-ratio-img" style="display:none;" alt="正面">
                    <input type="file" id="file-idcard-front-${idx}" accept="image/*" style="display:none;" onchange="IdCardManager.onSideUploaded(${idx}, 'front', this.files)">
                </div>
                <div class="idcard-ratio-box" id="idcard-slot-back-${idx}">
                    <div class="idcard-ratio-placeholder" id="placeholder-back-${idx}">
                        <div class="icon">🇨🇳</div>
                        <div class="title">反面 (国徽面)</div>
                        <div class="sub">点击上传</div>
                    </div>
                    <img id="preview-back-${idx}" class="idcard-ratio-img" style="display:none;" alt="反面">
                    <input type="file" id="file-idcard-back-${idx}" accept="image/*" style="display:none;" onchange="IdCardManager.onSideUploaded(${idx}, 'back', this.files)">
                </div>
            </div>
        `;
        container.appendChild(card);
        this.bindBoxEvents(idx);
        this.updateCanvasPreview();
    },

    removePerson: function() {
        if (this.persons.length <= 1) {
            alert("至少保留一人身份证！");
            return;
        }
        const idx = this.persons.length - 1;
        this.persons.pop();
        const card = document.getElementById(`idcard-person-${idx}`);
        if (card) card.remove();
        logToConsole(`已移除第 ${idx + 1} 人身份证卡片`);
        this.updateCanvasPreview();
    },

    clearAll: function() {
        this.persons = [{ front: null, back: null }];
        const container = document.getElementById("idcard-person-container");
        if (container) container.textContent = "";
        ['front', 'back'].forEach(s => {
            const p = document.getElementById(`placeholder-${s}-0`);
            const prev = document.getElementById(`preview-${s}-0`);
            if (p) p.style.display = "block";
            if (prev) prev.style.display = "none";
        });
        const ctx = EnhanceEngine.ctx;
        if (ctx && EnhanceEngine.canvas) {
            ctx.clearRect(0, 0, EnhanceEngine.canvas.width, EnhanceEngine.canvas.height);
        }
        const tip = document.getElementById("viewport-empty-tip");
        if (tip) tip.style.display = "block";
        setPreviewEmpty("print-preview-container", true);
    },

    bindBoxEvents: function(idx) {
        ['front', 'back'].forEach(side => {
            const box = document.getElementById(`idcard-slot-${side}-${idx}`);
            const input = document.getElementById(`file-idcard-${side}-${idx}`);
            if (box && input) {
                box.onclick = () => input.click();
            }
        });
    },

    onSideUploaded: function(idx, side, files) {
        if (!files || files.length === 0) return;
        const file = files[0];
        const reader = new FileReader();
        reader.onload = (e) => {
            const img = new Image();
            img.onload = () => {
                this.persons[idx][side] = img;
                const holder = document.getElementById(`placeholder-${side}-${idx}`);
                if (holder) holder.style.display = "none";
                const pImg = document.getElementById(`preview-${side}-${idx}`);
                if (pImg) {
                    pImg.src = e.target.result;
                    pImg.style.display = "block";
                }
                logToConsole(`第 ${idx + 1} 人 [${side === 'front' ? '正面' : '反面'}] 照片就绪`);
                this.updateCanvasPreview();
            };
            img.src = e.target.result;
        };
        reader.readAsDataURL(file);
    },

    updateCanvasPreview: function() {
        const canvas = EnhanceEngine.canvas;
        const ctx = EnhanceEngine.ctx;
        if (!canvas || !ctx) return;

        const tip = document.getElementById("viewport-empty-tip");
        if (tip) tip.style.display = "none";
        setPreviewEmpty("print-preview-container", false);

        canvas.width = 1654;
        canvas.height = 2338;
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, canvas.width, canvas.height);

        const cardW = 674;
        const cardH = 425;
        const count = this.persons.length;

        if (count === 1) {
            const p = this.persons[0];
            const gapY = 240;
            const startY = (canvas.height - (cardH * 2 + gapY)) / 2;
            const posX = (canvas.width - cardW) / 2;

            if (p.front) {
                ctx.drawImage(p.front, posX, startY, cardW, cardH);
                ctx.strokeStyle = "#cbd5e1";
                ctx.strokeRect(posX, startY, cardW, cardH);
            }
            if (p.back) {
                ctx.drawImage(p.back, posX, startY + cardH + gapY, cardW, cardH);
                ctx.strokeStyle = "#cbd5e1";
                ctx.strokeRect(posX, startY + cardH + gapY, cardW, cardH);
            }
        } else {
            const gapX = 120;
            const gapY = 160;
            const totalRowW = cardW * 2 + gapX;
            const startX = (canvas.width - totalRowW) / 2;
            const totalH = count * cardH + (count - 1) * gapY;
            const startY = (canvas.height - totalH) / 2;

            this.persons.forEach((p, idx) => {
                const currentY = startY + idx * (cardH + gapY);
                if (p.front) {
                    ctx.drawImage(p.front, startX, currentY, cardW, cardH);
                    ctx.strokeStyle = "#cbd5e1";
                    ctx.strokeRect(startX, currentY, cardW, cardH);
                }
                if (p.back) {
                    ctx.drawImage(p.back, startX + cardW + gapX, currentY, cardW, cardH);
                    ctx.strokeStyle = "#cbd5e1";
                    ctx.strokeRect(startX + cardW + gapX, currentY, cardW, cardH);
                }
            });
        }
    },

    getMergedBlob: function() {
        return new Promise(resolve => {
            EnhanceEngine.canvas.toBlob(blob => resolve(blob), "image/jpeg", 0.92);
        });
    }
};

// ==================== 4. 扫描硬件服务 ====================
window.ScanService = {
    loadScanDevices: async function() {
        const select = document.getElementById("scan-dev-select");
        const showEmpty = () => {
            if (!select) return;
            select.textContent = "";
            const opt = document.createElement("option");
            opt.value = "";
            opt.text = "未检测到扫描设备";
            select.appendChild(opt);
        };
        try {
            const resp = await fetch("/api/scan/devices");
            const res = await resp.json();
            if (!select) return;
            select.textContent = "";
            const devs = res.data?.devices || [];
            if (devs.length === 0) {
                showEmpty();
                return;
            }
            devs.forEach(d => {
                const opt = document.createElement("option");
                opt.value = d.id;
                opt.text = d.name;
                select.appendChild(opt);
            });
        } catch (e) {
            showEmpty();
            logToConsole(`获取扫描仪失败: ${e.message}`, "error");
        }
    },

    loadScanList: async function() {
        try {
            const resp = await fetch("/api/scan/list");
            const res = await resp.json();
            const listContainer = document.getElementById("scan-file-list");
            if (!listContainer) return;
            const files = res.files || [];
            if (files.length === 0) {
                listContainer.innerHTML = '<div style="font-size:11px; color:#94a3b8;">暂无扫描件历史</div>';
                return;
            }
            listContainer.textContent = "";
            files.forEach(f => {
                const row = document.createElement("div");
                row.style.cssText = "background:#fff; border:1px solid #e2e8f0; border-radius:4px; padding:6px 8px; display:flex; justify-content:space-between; align-items:center; font-size:11px;";
                const label = document.createElement("div");
                label.style.cssText = "overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:180px;";
                const nameEl = document.createElement("b");
                nameEl.textContent = `📄 ${f.filename}`;
                const sizeEl = document.createElement("span");
                sizeEl.style.color = "#64748b";
                sizeEl.textContent = `(${f.size})`;
                label.appendChild(nameEl);
                label.appendChild(document.createTextNode(" "));
                label.appendChild(sizeEl);
                const actions = document.createElement("div");
                actions.style.cssText = "display:flex; gap:4px; align-items:center;";
                const viewBtn = document.createElement("button");
                viewBtn.type = "button";
                viewBtn.className = "nav-btn";
                viewBtn.style.cssText = "border:1px solid #cbd5e1; padding:2px 6px;";
                viewBtn.textContent = "查看";
                viewBtn.addEventListener("click", () => ScanService.viewScan(f.url));
                const dl = document.createElement("a");
                dl.href = (/^https?:\/\//.test(f.download_url || "") || (f.download_url || "").startsWith("/")) ? f.download_url : "#";
                dl.className = "nav-btn";
                dl.style.cssText = "border:1px solid #cbd5e1; padding:2px 6px; text-decoration:none;";
                dl.textContent = "下载";
                const delBtn = document.createElement("button");
                delBtn.type = "button";
                delBtn.className = "btn-text-danger";
                delBtn.style.cssText = "padding:2px 4px; font-weight:700;";
                delBtn.title = "删除此条";
                delBtn.textContent = "×";
                delBtn.addEventListener("click", () => ScanService.deleteScan(f.filename));
                actions.appendChild(viewBtn);
                actions.appendChild(dl);
                actions.appendChild(delBtn);
                row.appendChild(label);
                row.appendChild(actions);
                listContainer.appendChild(row);
            });
        } catch (e) {
            logToConsole(`获取扫描存档失败: ${e.message}`, "error");
        }
    },

    deleteScan: async function(filename) {
        if (!confirm(`确定要彻底删除文件 ${filename} 吗？`)) return;
        try {
            const resp = await fetch("/api/scan/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ filename: filename })
            });
            const res = await resp.json();
            if (res.success) {
                logToConsole(`✔ ${res.msg}`, "success");
                this.loadScanList();
            } else {
                logToConsole(`❌ 删除失败: ${res.msg}`, "error");
            }
        } catch (e) {
            logToConsole(`删除通信异常: ${e.message}`, "error");
        }
    },

    clearAllScans: async function() {
        if (!confirm("确定要清空所有已扫描保存的文件吗？")) return;
        try {
            const resp = await fetch("/api/scan/list");
            const res = await resp.json();
            const files = res.files || [];
            for (const f of files) {
                await fetch("/api/scan/delete", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ filename: f.filename })
                });
            }
            logToConsole("✔ 扫描历史已彻底清空", "success");
            this.loadScanList();
            document.getElementById("scan-empty-tip").style.display = "block";
            setPreviewEmpty("scan-preview-container", true);
            const liveImg = document.getElementById("scan-live-img");
            if (liveImg) { liveImg.style.display = "none"; liveImg.src = ""; }
        } catch (e) {
            logToConsole(`清空历史异常: ${e.message}`, "error");
        }
    },

    viewScan: function(url) {
        const liveImg = document.getElementById("scan-live-img");
        document.getElementById("scan-empty-tip").style.display = "none";
        setPreviewEmpty("scan-preview-container", false);
        liveImg.src = url;
        liveImg.style.display = "block";
    },

    startScan: async function() {
        const device = document.getElementById("scan-dev-select")?.value;
        const resVal = document.getElementById("scan-res")?.value;
        const mode = document.getElementById("scan-mode")?.value;
        const alertBox = document.getElementById("scan-alert");
        const btn = document.getElementById("btn-start-scan");

        btn.disabled = true;
        btn.innerText = "⏳ 正在物理扫描，请勿移动纸张...";
        alertBox.textContent = "";
        logToConsole("下发硬件扫描指令...");

        const fd = new FormData();
        fd.append("device", device);
        fd.append("resolution", resVal);
        fd.append("mode", mode);

        try {
            const resp = await fetch("/api/scan", { method: "POST", body: fd });
            const res = await resp.json();
            if (res.success) {
                setColoredText(alertBox, `✔ ${res.msg}`, "#10b981");
                this.viewScan(res.data.url);
                this.loadScanList();
                logToConsole("✔ 扫描作业成功完成", "success");
            } else {
                setColoredText(alertBox, `❌ 扫描失败: ${res.msg}`, "#ef4444");
                logToConsole(`扫描错误: ${res.msg}`, "error");
            }
        } catch (e) {
            setColoredText(alertBox, `通讯异常: ${e.message}`, "#ef4444");
        } finally {
            btn.disabled = false;
            btn.innerText = "📷 启动硬件扫描并呈现图像";
        }
    }
};

// ==================== 5. 设备管理与硬件自适应服务 ====================
window.DashboardService = {
    loadPrinters: async function(showToast = false) {
        try {
            const resp = await fetch("/api/devices");
            const res = await resp.json();
            const select = document.getElementById("printer-select");
            const mailSelect = document.getElementById("mail-default-printer");
            const statusTag = document.getElementById("printer-status-tag");
            const queueCount = document.getElementById("dash-queue-count");
            const cardList = document.getElementById("device-card-list");

            if (!select) return;
            // 重建列表前先记下邮件默认打印机的当前选择（含已保存回填值），刷新不能把它冲掉
            const mailPreserved = (mailSelect && mailSelect.value) || (window.MailService && window.MailService._savedDefaultPrinter) || "";
            select.innerHTML = "";
            if (mailSelect) mailSelect.innerHTML = "";

            const printers = (res.data && res.data.printers) ? res.data.printers : (res.printers || []);
            const defaultPrinter = (res.data && res.data.default) ? res.data.default : (res.default || "");

            if (printers.length === 0) {
                select.innerHTML = '<option value="">无可用打印机</option>';
                if (mailSelect) {
                    if (mailPreserved) ensureSelectValue(mailSelect, mailPreserved);
                    else mailSelect.innerHTML = '<option value="">无可用设备</option>';
                }
                if (statusTag) {
                    statusTag.className = "printer-status-badge badge-offline";
                    statusTag.innerText = "状态: 离线";
                }
                if (queueCount) queueCount.innerText = "0";
                if (cardList) cardList.innerHTML = '<div style="font-size:11px; color:#94a3b8; padding:8px;">暂未安装打印机，请在下方检索端口添加</div>';
                return;
            }

            printers.forEach(p => {
                const opt = document.createElement("option");
                opt.value = p.name;
                opt.text = p.name;
                if (p.name === defaultPrinter || p.is_default) {
                    opt.selected = true;
                }
                select.appendChild(opt);

                if (mailSelect) {
                    const optM = document.createElement("option");
                    optM.value = p.name;
                    optM.text = p.name;
                    if (!mailPreserved && (p.name === defaultPrinter || p.is_default)) optM.selected = true;
                    mailSelect.appendChild(optM);
                }
            });
            if (mailSelect && mailPreserved) ensureSelectValue(mailSelect, mailPreserved);

            this._printers = printers;
            const selectedPrinter = printers.find(p => p.name === select.value) || printers[0];
            const currentStatus = selectedPrinter.status || "就绪";
            if (statusTag) {
                statusTag.className = `printer-status-badge ${currentStatus.includes("忙") ? 'badge-busy' : 'badge-idle'}`;
                statusTag.innerText = `状态: ${currentStatus}`;
            }
            if (queueCount) queueCount.innerText = (res.data ? res.data.queue_count : res.queue_count) || "0";

            if (cardList) {
                cardList.textContent = "";
                printers.forEach(p => {
                    const row = document.createElement("div");
                    row.style.cssText = "background:#fff; border:1px solid #e2e8f0; border-radius:6px; padding:8px 10px; display:flex; justify-content:space-between; align-items:center;";
                    const left = document.createElement("div");
                    const nameEl = document.createElement("b");
                    nameEl.textContent = `🖨️ ${p.name}`;
                    const statusEl = document.createElement("span");
                    statusEl.style.cssText = `font-size:11px; color:${p.has_error ? '#ef4444' : '#10b981'}; font-weight:600;`;
                    statusEl.textContent = `● ${p.status || '就绪'}`;
                    left.appendChild(nameEl);
                    left.appendChild(document.createTextNode(" "));
                    left.appendChild(statusEl);
                    if (p.is_default) {
                        const badge = document.createElement("span");
                        badge.style.cssText = "font-size:10px; background:#dbeafe; color:#1d4ed8; padding:1px 4px; border-radius:3px; margin-left:4px;";
                        badge.textContent = "默认";
                        left.appendChild(badge);
                    }
                    const actions = document.createElement("div");
                    actions.style.cssText = "display:flex; gap:6px;";
                    const testBtn = document.createElement("button");
                    testBtn.type = "button";
                    testBtn.className = "nav-btn";
                    testBtn.style.cssText = "border:1px solid #cbd5e1; padding:2px 8px; font-size:11px;";
                    testBtn.textContent = "测试页";
                    testBtn.addEventListener("click", () => DashboardService.testPage(p.name));
                    const defBtn = document.createElement("button");
                    defBtn.type = "button";
                    defBtn.className = "nav-btn";
                    defBtn.style.cssText = "border:1px solid #cbd5e1; padding:2px 8px; font-size:11px;";
                    defBtn.textContent = "设为默认";
                    defBtn.addEventListener("click", () => DashboardService.setDefault(p.name));
                    actions.appendChild(testBtn);
                    actions.appendChild(defBtn);
                    row.appendChild(left);
                    row.appendChild(actions);
                    cardList.appendChild(row);
                });
            }

            if (showToast) logToConsole("打印机列表刷新完成", "success");
        } catch (e) {
            logToConsole(`打印机列表获取失败: ${e.message}`, "error");
        }
    },

    onPrinterChange: function() {
        const p = document.getElementById("printer-select")?.value;
        const found = (this._printers || []).find(x => x.name === p);
        const statusTag = document.getElementById("printer-status-tag");
        if (found && statusTag) {
            const st = found.status || "就绪";
            statusTag.className = `printer-status-badge ${st.includes("忙") ? 'badge-busy' : 'badge-idle'}`;
            statusTag.innerText = `状态: ${st}`;
        }
        logToConsole(`当前目标打印机切换为: ${p}`);
    },

    testPage: async function(pName) {
        logToConsole(`向打印机 [${pName}] 派发测试页...`);
        try {
            const resp = await fetch("/api/printer_admin", {
                method: "POST",
                headers: { "Content-Type": "application/x-www-form-urlencoded" },
                body: `action=test_page&printer=${encodeURIComponent(pName)}`
            });
            const res = await resp.json();
            logToConsole(res.msg, res.success ? "success" : "error");
        } catch (e) {
            logToConsole(`测试页下发异常: ${e.message}`, "error");
        }
    },

    setDefault: async function(pName) {
        logToConsole(`设置 [${pName}] 为系统默认打印机...`);
        try {
            const resp = await fetch("/api/printer_admin", {
                method: "POST",
                headers: { "Content-Type": "application/x-www-form-urlencoded" },
                body: `action=set_default&printer=${encodeURIComponent(pName)}`
            });
            const res = await resp.json();
            logToConsole(res.msg, res.success ? "success" : "error");
            this.loadPrinters(true);
        } catch (e) {
            logToConsole(`设置默认异常: ${e.message}`, "error");
        }
    },

    loadDiscoveredDevices: async function(isManual = false) {
        if (isManual !== true) return;

        logToConsole("正在扫描硬件物理端口与 USB 直通设备...");
        const select = document.getElementById("discovered-device-select");
        if (!select) return;
        try {
            const resp = await fetch("/api/printer_admin?action=discovered_devices");
            const res = await resp.json();
            select.innerHTML = '<option value="">-- 请选择硬件端口 --</option>';
            const devs = res.data || [];

            if (devs.length === 0) {
                logToConsole("未发现可用的物理打印机端口", "warn");
                return;
            }

            devs.forEach(d => {
                const opt = document.createElement("option");
                opt.value = d.uri;
                opt.text = `${d.name || d.info} (${d.uri})`;
                select.appendChild(opt);
            });

            logToConsole(`发现 ${devs.length} 个物理硬件端口`, "success");

            let targetDevice = devs.find(d => !d.uri.includes("socket://") && !d.uri.includes("ipp://")) || devs[0];
            if (targetDevice && !select.value) {
                select.value = targetDevice.uri;
                logToConsole(`✔ 已选定物理打印机端口: ${targetDevice.name || targetDevice.info}`);
                this.onDiscoveredDeviceSelect(select);
            }
        } catch (e) {
            logToConsole(`扫描端口失败: ${e.message}`, "error");
        }
    },

    onDiscoveredDeviceSelect: function(selectEl) {
        if (!selectEl) return;
        const val = selectEl.value;
        if (!val) return;
        const nameInput = document.getElementById("add-printer-name");
        let guess = "Printer_Device";
        let searchKeyword = "";

        if (val.includes("model=")) {
            guess = val.split("model=")[1].split("&")[0].replace(/\+/g, "_");
            searchKeyword = guess.replace(/_/g, " ");
        } else if (val.includes("hp:/usb/")) {
            guess = val.split("hp:/usb/")[1].split("?")[0].replace(/[^a-zA-Z0-9]/g, "_");
            searchKeyword = guess.replace(/_/g, " ");
        } else if (val.includes("usb://")) {
            const cleanUri = decodeURIComponent(val.replace("usb://", ""));
            guess = cleanUri.split("?")[0].replace(/[^a-zA-Z0-9]/g, "_");
            searchKeyword = guess.replace(/_/g, " ");
        }

        if (nameInput) nameInput.value = guess;

        const match = searchKeyword.match(/\b([A-Za-z]+)?\s*([0-9]{3,4}[A-Za-z]*)\b/) || searchKeyword.match(/([0-9]{3,4})/);
        const kw = match ? match[0] : searchKeyword;

        if (kw) {
            const kwInput = document.getElementById("driver-search-kw");
            if (kwInput) {
                kwInput.value = kw.trim();
            }
        }
    },

    _isSearchingDriver: false,
    searchDrivers: async function(autoPick = false) {
        if (this._isSearchingDriver) return;

        const kw = document.getElementById("driver-search-kw")?.value.trim();
        const box = document.getElementById("driver-search-results");
        const hiddenDriver = document.getElementById("driver-input-val");
        const ppdBox = document.querySelector("#panel-devices .ppd-upload-box") || document.getElementById("ppd-file-input")?.parentElement;

        if (!kw) return;
        this._isSearchingDriver = true;
        logToConsole(`正在检索容器内驱动: ${kw}...`);

        try {
            const resp = await fetch(`/api/printer_admin?action=drivers&q=${encodeURIComponent(kw)}`);
            const res = await resp.json();
            const drvs = res.data || [];

            if (box) box.style.display = "block";

            if (drvs.length > 0) {
                const bestDrv = drvs.find(d => d.id.includes("foo2zjs") || d.id.includes("hplip") || d.id.includes("splix")) || drvs[0];

                if (box) {
                    box.textContent = "";
                    drvs.forEach(d => {
                        const row = document.createElement("div");
                        row.style.cssText = "padding:6px 8px; border-bottom:1px solid #f1f5f9; cursor:pointer;";
                        row.addEventListener("click", () => DashboardService.pickDriver(d.id));
                        const idEl = document.createElement("b");
                        idEl.style.color = "#0284c7";
                        idEl.textContent = d.id;
                        const infoEl = document.createElement("span");
                        infoEl.style.cssText = "color:#64748b; font-size:10px;";
                        infoEl.textContent = d.name || d.info || "";
                        row.appendChild(idEl);
                        row.appendChild(document.createElement("br"));
                        row.appendChild(infoEl);
                        box.appendChild(row);
                    });
                }

                if (autoPick && bestDrv) {
                    this.pickDriver(bestDrv.id);
                    logToConsole(`✔ 已自动选定最佳驱动: ${bestDrv.id}`, "success");
                    if (box) box.style.display = "none";
                    if (ppdBox) ppdBox.style.border = "1px dashed #cbd5e1";
                }
            } else {
                if (hiddenDriver) {
                    hiddenDriver.value = "";
                    hiddenDriver.placeholder = "未找到内置驱动，请在下方上传 PPD 驱动文件";
                }
                if (box) {
                    box.innerHTML = '<div style="padding:8px; color:#ef4444; font-size:11px;">⚠️ 容器未收录该型号驱动，已自动切换为【上传本地 PPD 驱动安装】</div>';
                }
                logToConsole(`⚠️ 未匹配到 [${kw}] 预置驱动，请上传 .ppd 驱动文件`, "warn");

                if (ppdBox) {
                    ppdBox.style.border = "2px dashed #f59e0b";
                    ppdBox.style.backgroundColor = "#fffbeb";
                    ppdBox.scrollIntoView({ behavior: 'smooth', block: 'center' });
                }
            }
        } catch (e) {
            logToConsole(`驱动搜索失败: ${e.message}`, "error");
        } finally {
            this._isSearchingDriver = false;
        }
    },

    pickDriver: function(drvId) {
        const hiddenDriver = document.getElementById("driver-input-val");
        if (hiddenDriver) {
            hiddenDriver.value = drvId;
            hiddenDriver.placeholder = drvId;
        }
        const box = document.getElementById("driver-search-results");
        if (box) box.style.display = "none";
        logToConsole(`✔ 已选定驱动: ${drvId}`, "success");
    },

    submitAddPrinter: async function() {
        const uri = document.getElementById("discovered-device-select")?.value;
        const name = document.getElementById("add-printer-name")?.value.trim();
        const driver = document.getElementById("driver-input-val")?.value.trim();
        const ppdFileInput = document.getElementById("ppd-file-input");
        const alertBox = document.getElementById("add-printer-alert");

        if (!uri) {
            if (alertBox) setColoredText(alertBox, "请选取物理硬件端口", "#ef4444");
            return;
        }
        if (!name) {
            if (alertBox) setColoredText(alertBox, "请输入打印机标识名称", "#ef4444");
            return;
        }

        const fd = new FormData();
        fd.append("action", "add_printer");
        fd.append("uri", uri);
        fd.append("name", name);

        if (ppdFileInput && ppdFileInput.files.length > 0) {
            if (!checkUploadSize(ppdFileInput.files, alertBox)) return;
            fd.append("ppd_file", ppdFileInput.files[0]);
            logToConsole(`正在使用本地 PPD 驱动 [${ppdFileInput.files[0].name}] 部署设备...`);
        } else {
            if (!driver) {
                if (alertBox) setColoredText(alertBox, "未匹配到内置驱动，请在下方选取 .ppd 驱动文件后再安装", "#ef4444");
                return;
            }
            fd.append("driver", driver);
        }

        try {
            const resp = await fetch("/api/printer_admin", { method: "POST", body: fd });
            const res = await parseJsonResponse(resp);
            if (alertBox) setColoredText(alertBox, res.msg, res.success ? "#10b981" : "#ef4444");
            logToConsole(res.msg, res.success ? "success" : "error");
            if (res.success) {
                this.loadPrinters(true);
                if (ppdFileInput) ppdFileInput.value = "";
            }
        } catch (e) {
            if (alertBox) setColoredText(alertBox, e.isOversize ? e.message : `添加设备异常: ${e.message}`, "#ef4444");
            logToConsole(e.isOversize ? e.message : `添加设备异常: ${e.message}`, "error");
        }
    },

    resetUsb: async function() {
        logToConsole("⚡ 正在触发 USB 总线重置...");
        try {
            const resp = await fetch("/api/printer_admin", {
                method: "POST",
                headers: { "Content-Type": "application/x-www-form-urlencoded" },
                body: "action=reset_usb"
            });
            const res = await resp.json();
            logToConsole(res.msg, res.success ? "success" : "error");
        } catch (e) {
            logToConsole(`USB 重置异常: ${e.message}`, "error");
        }
    },

    cleanJobs: async function() {
        logToConsole("🗑️ 正在清空等待队列...");
        try {
            const resp = await fetch("/api/printer_admin", {
                method: "POST",
                headers: { "Content-Type": "application/x-www-form-urlencoded" },
                body: "action=cancel_all"
            });
            const res = await resp.json();
            logToConsole(res.msg, res.success ? "success" : "error");
            this.loadPrinters(false);
        } catch (e) {
            logToConsole(`清空队列异常: ${e.message}`, "error");
        }
    },

    cleanDisk: async function() {
        logToConsole("🧹 正在释放临时缓存...");
        try {
            const resp = await fetch("/api/printer_admin", {
                method: "POST",
                headers: { "Content-Type": "application/x-www-form-urlencoded" },
                body: "action=clean_disk"
            });
            const res = await resp.json();
            logToConsole(res.msg, res.success ? "success" : "error");
        } catch (e) {
            logToConsole(`清理缓存异常: ${e.message}`, "error");
        }
    }
};

// ==================== 6. 云邮箱服务 ====================
window.MailService = {
    _savedDefaultPrinter: "",
    loadConfig: async function() {
        try {
            const resp = await fetch("/api/mail_config");
            const res = await resp.json();
            const cfg = res.data || res.config || {};
            const enableEl = document.getElementById("mail-enable");
            if (enableEl) enableEl.checked = (cfg.enable === true || cfg.enable === "true");
            if (document.getElementById("mail-server")) document.getElementById("mail-server").value = cfg.server || "imap.qq.com";
            if (document.getElementById("mail-port")) document.getElementById("mail-port").value = cfg.port || 993;
            if (document.getElementById("mail-user")) document.getElementById("mail-user").value = cfg.user || "";
            const pwdEl = document.getElementById("mail-pwd");
            if (pwdEl) {
                pwdEl.value = cfg.password || "";
                if (cfg.password) pwdEl.placeholder = "已保存（圆点显示，不改直接保存）";
            }
            // 默认打印机回填：列表还没加载完也先补一个同名选项占住已保存值，保存时不会被冲掉
            this._savedDefaultPrinter = cfg.default_printer || "";
            ensureSelectValue(document.getElementById("mail-default-printer"), this._savedDefaultPrinter);
            if (document.getElementById("mail-keyword")) document.getElementById("mail-keyword").value = cfg.keyword || "";
            if (document.getElementById("mail-whitelist")) document.getElementById("mail-whitelist").value = cfg.whitelist || "";
            const tokenEl = document.getElementById("mail-pushplus-token");
            if (tokenEl) {
                tokenEl.value = cfg.pushplus_token || "";
                if (cfg.pushplus_token) tokenEl.placeholder = "已保存（圆点显示；清空保存=删除，输入新值=更新）";
            }
        } catch (e) {
            logToConsole(`读取邮箱配置异常: ${e.message}`, "error");
        }
    },

    saveConfig: async function(e) {
        if (e) e.preventDefault();
        const alertBox = document.getElementById("mail-alert");
        const form = document.getElementById("mail-cfg-form");
        if (!form) return;
        const fd = new FormData(form);
        if (!fd.has("enable")) {
            fd.append("enable", "false");
        }
        // select 为空（列表未加载完）时用已保存值兜底，绝不静默覆盖成空
        const mailPrinterSel = document.getElementById("mail-default-printer");
        const mailPrinterVal = (mailPrinterSel && mailPrinterSel.value) || this._savedDefaultPrinter || "";
        fd.set("default_printer", mailPrinterVal);

        try {
            const resp = await fetch("/api/mail_config", { method: "POST", body: fd });
            const res = await resp.json();
            if (res.success) this._savedDefaultPrinter = mailPrinterVal;
            if (alertBox) setColoredText(alertBox, res.msg, res.success ? "#10b981" : "#ef4444");
            logToConsole(`云邮箱配置更新: ${res.msg}`, res.success ? "success" : "error");
        } catch (e) {
            if (alertBox) setColoredText(alertBox, `保存失败: ${e.message}`, "#ef4444");
        }
    }
};

document.addEventListener("DOMContentLoaded", () => {
    EnhanceEngine.init();
    PrintManager.init();
    IdCardManager.bindBoxEvents(0);
    DashboardService.loadPrinters(false);
});
