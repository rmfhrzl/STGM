/* STGM - Uji Performa Video
   Tampilan dan perilaku sama dengan Monitoring; sumbernya file rekaman.
   Palang otomatis memakai waktu video, monitoring live dijeda saat diputar. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  // ---------------- navigasi ----------------
  const navMonitor = $("navMonitor");
  const navPerf = $("navPerf");
  const viewMonitor = $("viewMonitor");
  const viewPerf = $("viewPerf");

  // ---------------- sumber rekaman / stage ----------------
  const perfStageCard = $("perfStageCard");
  const perfBtnUpload = $("perfBtnUpload");
  const perfVideoSelect = $("perfVideoSelect");
  const perfFile = $("perfFile");
  const perfStageName = $("perfStageName");
  const perfPlaceholder = $("perfPlaceholder");
  const perfStream = $("perfStream");
  const perfCanvas = $("perfCanvas");
  const perfCanvasCtx = perfCanvas ? perfCanvas.getContext("2d") : null;
  const perfBarrierOverlay = $("perfBarrierOverlay");
  const perfBarrierText = $("perfBarrierText");
  const perfStatusText = $("perfStatusText");
  const perfStagePos = $("perfStagePos");

  // ---------------- playback & palang ----------------
  const perfBtnPlay = $("perfBtnPlay");
  const perfBtnPause = $("perfBtnPause");
  const perfBtnRestart = $("perfBtnRestart");
  const perfBtnResetStats = $("perfBtnResetStats");
  const perfBtnBarrierAuto = $("perfBtnBarrierAuto");
  const perfBtnBarrierManual = $("perfBtnBarrierManual");
  const perfBtnBarrierUp = $("perfBtnBarrierUp");
  const perfBtnBarrierDown = $("perfBtnBarrierDown");

  // ---------------- ROI & garis hitung ----------------
  const perfBtnRoi = $("perfBtnRoi");
  const perfBtnRoiSave = $("perfBtnRoiSave");
  const perfBtnRoiClear = $("perfBtnRoiClear");
  const perfBtnLine = $("perfBtnLine");
  const perfBtnLineFlip = $("perfBtnLineFlip");
  const perfBtnLineSave = $("perfBtnLineSave");
  const perfBtnLineClear = $("perfBtnLineClear");

  // ---------------- statistik ----------------
  const perfStatTotalDay = $("perfStatTotalDay");
  const perfStatActive = $("perfStatActive");
  const perfStatTowardGate = $("perfStatTowardGate");
  const perfStatGateSmall = $("perfStatGateSmall");
  const perfStatGateBig = $("perfStatGateBig");
  const perfStatBarrier = $("perfStatBarrier");
  const perfStatHint = $("perfStatHint");

  // ---------------- ESP32 ----------------
  const perfEspIp = $("perfEspIp");
  const perfEspEnabled = $("perfEspEnabled");
  const perfBtnEspSave = $("perfBtnEspSave");
  const perfBtnEspTest = $("perfBtnEspTest");
  const perfEspNote = $("perfEspNote");

  // ---------------- aturan kuota ----------------
  const perfRuleEnabled = $("perfRuleEnabled");
  const perfRuleWindow = $("perfRuleWindow");
  const perfRuleMinBig = $("perfRuleMinBig");
  const perfBtnRuleSave = $("perfBtnRuleSave");
  const perfRuleNote = $("perfRuleNote");

  // ---------------- sistem AI ----------------
  const perfSysBuild = $("perfSysBuild");
  const perfSysModel = $("perfSysModel");
  const perfModelSelect = $("perfModelSelect");
  const perfBtnApplyModel = $("perfBtnApplyModel");
  const perfModelNote = $("perfModelNote");
  const perfSysYolo = $("perfSysYolo");
  const perfSysTrack = $("perfSysTrack");
  const perfSysDevice = $("perfSysDevice");
  const perfSysFps = $("perfSysFps");
  const perfSysDensity = $("perfSysDensity");
  const perfSysBarrier = $("perfSysBarrier");

  // ---------------- state ----------------
  let session = null;
  let lastLive = null;
  let videos = [];
  let activeView = "monitor";
  let sessionPoll = null;
  let metaPoll = null;
  let uploading = false;
  let uploadPct = 0;
  let opening = false;
  let maxUpload = 500 * 1024 * 1024;
  let allowedExt = [".mp4", ".avi", ".mkv", ".mov", ".webm", ".m4v", ".ts", ".mpg", ".mpeg"];
  let perfLiveHeld = false;
  let streamVideoId = null;
  let streamReady = false;
  let streamToken = 0;
  let streamRetry = null;
  let statusOverride = null;
  let espNoteText = "";
  let ruleNoteText = "";

  let roiEdit = false;
  let roiPoints = [];
  let lineEdit = false;
  let linePoints = [];
  let lineFlip = false;

  // ---------------- util ----------------
  function api(url, opts) {
    return fetch(url, opts || {}).then(async (res) => {
      let data = null;
      try { data = await res.json(); } catch (e) { data = null; }
      if (!res.ok) {
        const msg = (data && (data.detail || data.message)) || ("HTTP " + res.status);
        const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
        err.status = res.status;
        err.data = data;
        throw err;
      }
      return data;
    });
  }

  function fmtBytes(n) {
    const v = Number(n) || 0;
    if (v >= 1024 * 1024 * 1024) return (v / (1024 * 1024 * 1024)).toFixed(2) + " GB";
    if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + " MB";
    if (v >= 1024) return (v / 1024).toFixed(0) + " KB";
    return v + " B";
  }

  function fmtNum(n, digits) {
    const v = Number(n);
    if (!Number.isFinite(v)) return "—";
    return v.toLocaleString("id-ID", {
      minimumFractionDigits: digits || 0,
      maximumFractionDigits: digits || 0,
    });
  }

  function fmtClock(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const mm = String(m).padStart(2, "0");
    const ss = String(r).padStart(2, "0");
    return h ? h + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function fmtCountdown(sec) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m + ":" + String(s).padStart(2, "0");
  }

  function extOf(name) {
    const m = String(name || "").toLowerCase().match(/\.[a-z0-9]+$/);
    return m ? m[0] : "";
  }

  function debounce(fn, wait) {
    let t = null;
    return function () {
      clearTimeout(t);
      t = setTimeout(fn, wait);
    };
  }

  function setText(el, value) {
    if (el) el.textContent = value == null ? "—" : String(value);
  }

  function flashBtn(btn, text, restore, ms) {
    if (!btn) return;
    btn.textContent = text;
    clearTimeout(btn._flashTimer);
    btn._flashTimer = setTimeout(() => { btn.textContent = restore; }, ms || 1200);
  }

  function setPerfModelNote(msg, kind) {
    if (!perfModelNote) return;
    perfModelNote.textContent = msg || "";
    perfModelNote.className = "model-note" + (kind ? " " + kind : "");
  }

  function showStatus(text, isErr) {
    statusOverride = { text: text || "", err: !!isErr, until: Date.now() + 3500 };
    renderStatusText();
  }

  function hasVideo(s) {
    return !!(s && s.video && s.video.id);
  }

  function sessionLabel(status) {
    if (status === "playing") return "Memutar";
    if (status === "paused") return "Dijeda";
    if (status === "ended") return "Selesai";
    if (status === "error") return "Gagal";
    if (status === "ready") return "Siap";
    return "Idle";
  }

  function setPlaceholder(text) {
    if (!perfPlaceholder) return;
    perfPlaceholder.textContent = "";
    const span = document.createElement("span");
    span.textContent = text || "";
    perfPlaceholder.appendChild(span);
  }

  // ---------------- status & tombol ----------------
  function renderStatusText() {
    if (!perfStatusText) return;
    if (uploading) {
      perfStatusText.textContent = "Mengunggah " + uploadPct + "%";
      perfStatusText.style.color = "var(--primary)";
      return;
    }
    if (statusOverride && Date.now() < statusOverride.until) {
      perfStatusText.textContent = statusOverride.text;
      perfStatusText.style.color = statusOverride.err ? "var(--red)" : "var(--green)";
      return;
    }
    statusOverride = null;
    const s = session;
    let txt = "Siap";
    let color = "";
    if (s && s.status) {
      txt = sessionLabel(s.status);
      if (s.status === "playing") {
        if (s.use_bytetrack) txt += " · ByteTrack";
        if (s.proc_fps) txt += " · " + fmtNum(s.proc_fps, 1) + " fps";
      } else if (s.status === "paused" && s.proc_fps) {
        txt += " · " + fmtNum(s.proc_fps, 1) + " fps";
      } else if (s.status === "error") {
        txt = "Gagal" + (s.error ? ": " + s.error : "");
        color = "var(--red)";
      }
    }
    perfStatusText.textContent = txt;
    perfStatusText.style.color = color;
  }

  function syncButtons() {
    const has = hasVideo(session);
    const playing = !!(session && session.status === "playing");
    const busy = opening || uploading;

    if (perfBtnPlay) perfBtnPlay.disabled = !has || playing || busy;
    if (perfBtnPause) perfBtnPause.disabled = !has || !playing;
    [perfBtnRestart, perfBtnResetStats, perfBtnRoi, perfBtnLine,
      perfBtnBarrierAuto, perfBtnBarrierManual].forEach((b) => {
      if (b) b.disabled = !has || busy;
    });
    if (perfBtnBarrierUp) perfBtnBarrierUp.disabled = !has || busy;
    if (perfBtnBarrierDown) perfBtnBarrierDown.disabled = !has || busy;

    if (perfBtnRoiSave) perfBtnRoiSave.hidden = !roiEdit;
    if (perfBtnRoiClear) perfBtnRoiClear.hidden = !roiEdit;
    if (perfBtnLineSave) perfBtnLineSave.hidden = !lineEdit;
    if (perfBtnLineClear) perfBtnLineClear.hidden = !lineEdit;
    if (perfBtnLineFlip) perfBtnLineFlip.hidden = !lineEdit;

    if (perfVideoSelect) perfVideoSelect.disabled = opening;
    if (perfBtnUpload) perfBtnUpload.disabled = uploading;
    if (perfModelSelect) perfModelSelect.disabled = playing;
    if (perfBtnApplyModel) {
      perfBtnApplyModel.disabled = playing || !perfModelSelect || !perfModelSelect.value;
    }
  }

  // ---------------- daftar rekaman ----------------
  function renderVideos(items) {
    videos = Array.isArray(items) ? items : [];
    if (!perfVideoSelect) return;
    const activeId = hasVideo(session) ? session.video.id : "";
    perfVideoSelect.textContent = "";

    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = videos.length ? "Pilih rekaman..." : "Belum ada rekaman";
    perfVideoSelect.appendChild(empty);

    videos.forEach((item) => {
      const opt = document.createElement("option");
      opt.value = item.id;
      let label = item.name || item.id;
      if (item.size) label += " · " + fmtBytes(item.size);
      // nama file bisa sama (unggahan berulang); tambahkan waktu unggah
      if (item.uploaded_label) label += " · " + item.uploaded_label;
      opt.textContent = label;
      opt.title = item.uploaded_label ? ("Diunggah " + item.uploaded_label) : "";
      perfVideoSelect.appendChild(opt);
    });
    syncVideoSelect(activeId);
  }

  function syncVideoSelect(activeId) {
    if (!perfVideoSelect) return;
    const id = activeId != null ? activeId : (hasVideo(session) ? session.video.id : "");
    perfVideoSelect.value = videos.some((v) => v.id === id) ? id : "";
  }

  // ---------------- stage ----------------
  function stageSize() {
    if (perfStream && perfStream.naturalWidth && perfStream.naturalHeight) {
      return { w: perfStream.naturalWidth, h: perfStream.naturalHeight };
    }
    const v = (session && session.video) || {};
    return { w: Number(v.width) || 1920, h: Number(v.height) || 1080 };
  }

  function stageRect() {
    if (!perfStream) return null;
    const r = perfStream.getBoundingClientRect();
    if (!r.width || !r.height) return null;
    return r;
  }

  function drawStageOverlay() {
    if (!perfCanvas || !perfCanvasCtx) return;
    const rect = stageRect();
    if (!rect) return;
    const cw = Math.max(1, Math.round(rect.width));
    const ch = Math.max(1, Math.round(rect.height));
    if (perfCanvas.width !== cw || perfCanvas.height !== ch) {
      perfCanvas.width = cw;
      perfCanvas.height = ch;
    }
    const ctx = perfCanvasCtx;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, cw, ch);
    if (!roiEdit && !lineEdit) return;

    const { w: vw, h: vh } = stageSize();
    const scale = Math.min(cw / vw, ch / vh);
    const ox = (cw - vw * scale) / 2;
    const oy = (ch - vh * scale) / 2;
    const ptxy = (p) => [ox + p[0] * vw * scale, oy + p[1] * vh * scale];
    ctx.font = '12px "Inter", system-ui, sans-serif';

    if (roiEdit && roiPoints.length >= 2) {
      const pts = roiPoints.map(ptxy);
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i += 1) ctx.lineTo(pts[i][0], pts[i][1]);
      if (pts.length >= 3) {
        ctx.closePath();
        ctx.fillStyle = "rgba(45,212,191,.12)";
        ctx.fill();
      }
      ctx.strokeStyle = "#2dd4bf";
      ctx.lineWidth = 2;
      ctx.setLineDash([6, 4]);
      ctx.stroke();
      ctx.setLineDash([]);
      pts.forEach(([px, py]) => {
        ctx.beginPath();
        ctx.arc(px, py, 4, 0, Math.PI * 2);
        ctx.fillStyle = "#2dd4bf";
        ctx.fill();
        ctx.strokeStyle = "#06222b";
        ctx.lineWidth = 1;
        ctx.stroke();
      });
      ctx.restore();
    }

    if (lineEdit && linePoints.length >= 1) {
      if (linePoints.length === 2) {
        const a = ptxy(linePoints[0]);
        const b = ptxy(linePoints[1]);
        ctx.save();
        ctx.strokeStyle = "#f59e0b";
        ctx.lineWidth = 2;
        ctx.setLineDash([10, 5]);
        ctx.beginPath();
        ctx.moveTo(a[0], a[1]);
        ctx.lineTo(b[0], b[1]);
        ctx.stroke();
        ctx.setLineDash([]);
        const dx = b[0] - a[0], dy = b[1] - a[1];
        let nx = -dy, ny = dx;
        if (lineFlip ? ny > 0 : ny < 0) { nx = -nx; ny = -ny; }
        const nl = Math.hypot(nx, ny) || 1;
        nx /= nl;
        ny /= nl;
        const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2;
        const axp = mx + nx * 26, ayp = my + ny * 26;
        ctx.strokeStyle = "#f59e0b";
        ctx.beginPath();
        ctx.moveTo(mx, my);
        ctx.lineTo(axp, ayp);
        ctx.stroke();
        const ang = Math.atan2(ny, nx);
        ctx.fillStyle = "#f59e0b";
        ctx.beginPath();
        ctx.moveTo(axp, ayp);
        ctx.lineTo(axp - 9 * Math.cos(ang - 0.4), ayp - 9 * Math.sin(ang - 0.4));
        ctx.lineTo(axp - 9 * Math.cos(ang + 0.4), ayp - 9 * Math.sin(ang + 0.4));
        ctx.closePath();
        ctx.fill();
        ctx.fillStyle = "#fde68a";
        ctx.fillText("GARIS HITUNG → GERBANG", a[0], a[1] - 6);
        ctx.restore();
      }
      linePoints.forEach((p) => {
        const [px, py] = ptxy(p);
        ctx.beginPath();
        ctx.arc(px, py, 4, 0, Math.PI * 2);
        ctx.fillStyle = "#f59e0b";
        ctx.fill();
        ctx.strokeStyle = "#3a2503";
        ctx.lineWidth = 1;
        ctx.stroke();
      });
    }
  }

  function stageCoordsFromEvent(e) {
    const rect = perfCanvas.getBoundingClientRect();
    const cw = perfCanvas.width || rect.width;
    const ch = perfCanvas.height || rect.height;
    const px = (e.clientX - rect.left) * (cw / (rect.width || cw));
    const py = (e.clientY - rect.top) * (ch / (rect.height || ch));
    const { w: vw, h: vh } = stageSize();
    const scale = Math.min(cw / vw, ch / vh);
    const ox = (cw - vw * scale) / 2;
    const oy = (ch - vh * scale) / 2;
    let vx = (px - ox) / scale;
    let vy = (py - oy) / scale;
    vx = Math.max(0, Math.min(vw, vx));
    vy = Math.max(0, Math.min(vh, vy));
    return [vx / vw, vy / vh];
  }

  function ensureStream() {
    if (!perfStream) return;
    const v = session && session.video;
    if (!v || !v.id) return;
    if (streamVideoId !== v.id) {
      streamVideoId = v.id;
      streamReady = false;
      streamToken = Date.now();
      perfStream.src = "/api/perf/live.mjpg?t=" + streamToken;
      if (!uploading) setPlaceholder("Memuat rekaman...");
    } else if (!perfStream.getAttribute("src")) {
      streamToken = Date.now();
      perfStream.src = "/api/perf/live.mjpg?t=" + streamToken;
    }
  }

  function renderStage() {
    const has = hasVideo(session);
    const v = (session && session.video) || {};

    if (perfStageName) {
      perfStageName.textContent = v.name || "Belum ada rekaman";
      perfStageName.title = v.name || "";
    }
    if (perfStagePos) {
      if (has) {
        const dur = session.duration_s || v.duration_s || 0;
        perfStagePos.textContent = fmtClock(session.position_s || 0) + " / " + fmtClock(dur);
      } else {
        perfStagePos.textContent = "00:00 / 00:00";
      }
    }
    if (perfStream) perfStream.hidden = !has;
    if (perfPlaceholder) {
      if (uploading) {
        perfPlaceholder.hidden = false;
      } else if (!has) {
        perfPlaceholder.hidden = false;
        setPlaceholder("Tarik video ke sini atau klik Unggah Video.");
      } else if (!streamReady) {
        perfPlaceholder.hidden = false;
        setPlaceholder("Memuat rekaman...");
      } else {
        perfPlaceholder.hidden = true;
      }
    }
    drawStageOverlay();
  }

  // ---------------- render panel ----------------
  function renderStats(s) {
    const st = (s && s.stats) || {};
    setText(perfStatTotalDay, st.total != null ? fmtNum(st.total) : "—");
    setText(perfStatActive, st.active != null ? fmtNum(st.active) : "—");
    setText(perfStatTowardGate, st.toward_gate != null ? fmtNum(st.toward_gate) : "—");
    setText(perfStatGateSmall, st.gate_small_count != null ? fmtNum(st.gate_small_count) : "—");
    setText(perfStatGateBig, st.gate_big_count != null ? fmtNum(st.gate_big_count) : "—");
    if (perfStatHint) {
      perfStatHint.textContent = (s && s.proc_fps) ? fmtNum(s.proc_fps, 1) + " fps" : "Rekaman";
    }
    renderStatusText();
  }

  function renderBarrier(s) {
    const closed = !!(s && s.barrier);
    if (perfStatBarrier) {
      perfStatBarrier.textContent = closed ? "HALANG" : "Terbuka";
      perfStatBarrier.className = "stat-val " + (closed ? "stat-barrier-alert" : "stat-barrier-ok");
    }
    if (perfBarrierOverlay) {
      const manualDown = !!(s && s.barrier_manual === true);
      perfBarrierOverlay.hidden = !manualDown;
      if (manualDown && perfBarrierText) {
        perfBarrierText.textContent = "PALANG DITUTUP (MANUAL)";
      }
    }
    const mode = (s && s.barrier_manual !== null && s.barrier_manual !== undefined) ? "manual" : "auto";
    if (perfBtnBarrierAuto) perfBtnBarrierAuto.classList.toggle("active", mode === "auto");
    if (perfBtnBarrierManual) perfBtnBarrierManual.classList.toggle("active", mode === "manual");
    if (perfBtnBarrierUp) {
      perfBtnBarrierUp.hidden = mode !== "manual";
      perfBtnBarrierUp.classList.toggle("active", !!(s && s.barrier_manual === false));
    }
    if (perfBtnBarrierDown) {
      perfBtnBarrierDown.hidden = mode !== "manual";
      perfBtnBarrierDown.classList.toggle("active", !!(s && s.barrier_manual === true));
    }
  }

  function renderRule(r) {
    if (!r) return;
    if (perfRuleEnabled && document.activeElement !== perfRuleEnabled) {
      perfRuleEnabled.checked = !!r.enabled;
    }
    if (perfRuleWindow && document.activeElement !== perfRuleWindow) {
      perfRuleWindow.value = r.window_min ?? "";
    }
    if (perfRuleMinBig && document.activeElement !== perfRuleMinBig) {
      perfRuleMinBig.value = r.min_big ?? "";
    }
    if (!perfRuleNote) return;
    let text, cls = "rule-note";
    if (!r.enabled) {
      text = "Aturan nonaktif - palang memakai logika lama (deteksi kendaraan besar).";
      cls += " wait";
    } else {
      const big = Number(r.window_big || 0);
      const need = Number(r.min_big || 0);
      const state = r.open ? "PALANG TERBUKA (kuota tercapai)" : "menunggu kuota";
      cls += r.open ? " open" : " wait";
      const remain = Number(r.remaining_s || 0);
      text = big + "/" + need + " besar - " + state
        + (remain > 0 ? " - reset dalam " + fmtCountdown(remain) : "");
      const le = r.last_eval;
      if (le) {
        text += " - jendela lalu: " + (le.big ?? 0) + " besar ("
          + (le.opened ? "buka" : "tutup") + ")";
      }
    }
    if (text !== ruleNoteText) {
      perfRuleNote.textContent = text;
      ruleNoteText = text;
    }
    perfRuleNote.className = cls;
  }

  function renderEsp(e) {
    if (!perfEspNote || !e) return;
    const savedIp = e.ip || "";
    const ip = e.tested_ip || savedIp;
    const unsaved = !!(e.tested_ip && e.tested_ip !== savedIp);
    let text, cls = "esp-note";
    if (!ip) {
      text = "Belum diatur - masukkan IP ESP32 dari OLED";
      cls += " wait";
    } else if (!e.enabled) {
      text = "Kontrol nonaktif - IP " + ip;
      cls += " wait";
    } else if (e.reachable === true) {
      text = "Terhubung" + (e.state ? " - " + e.state : "") + " (" + ip + ")"
        + (unsaved ? " - belum disimpan" : "");
      cls += " ok";
    } else if (e.reachable === false) {
      text = "Tidak terhubung" + (e.last_error ? ": " + e.last_error : "") + " (" + ip + ")";
      cls += " err";
    } else {
      text = "Memeriksa " + ip + "...";
      cls += " wait";
    }
    if (text !== espNoteText) {
      perfEspNote.textContent = text;
      espNoteText = text;
    }
    perfEspNote.className = cls;
    perfEspNote.title = e.last_cmd
      ? ("Perintah terakhir: " + e.last_cmd + (e.last_cmd_ok === false ? " (gagal)" : ""))
      : "";
  }

  function renderSystem(st, s) {
    st = st || {};
    const has = hasVideo(s);
    const online = has
      ? (s.status !== "error")
      : (!!st.online && !st.error);

    if (perfSysBuild && st.build && st.build.id) {
      if (perfSysBuild.textContent !== st.build.id) {
        perfSysBuild.textContent = st.build.id;
        perfSysBuild.title = "File terbaru: " + (st.build.file || "-");
      }
      perfSysBuild.className = "badge badge-on";
    }

    const modelLabel = st.model_label || st.model_file || "—";
    if (perfSysModel) {
      perfSysModel.textContent = modelLabel;
      perfSysModel.title = st.model_file
        ? (st.model_label ? `${st.model_label} (${st.model_file})` : st.model_file)
        : "";
    }

    if (perfSysYolo) {
      perfSysYolo.className = "badge badge-" + (online ? "on" : "off");
      perfSysYolo.textContent = online ? "Aktif" : "Offline";
      if (st.error) perfSysYolo.title = st.error;
      else perfSysYolo.removeAttribute("title");
    }
    if (perfSysTrack) {
      let trackLabel;
      if (has) trackLabel = s.use_bytetrack ? "ByteTrack" : "Aktif";
      else trackLabel = (st.use_bytetrack || st.mode === "auto" || st.mode === "single") ? "ByteTrack" : "Aktif";
      perfSysTrack.className = "badge badge-" + (online ? "on" : "off");
      perfSysTrack.textContent = online ? trackLabel : "Offline";
    }
    if (perfSysDevice) {
      const onGpu = st.cuda_available && String(st.device) !== "cpu";
      perfSysDevice.className = "badge badge-" + (onGpu ? "on" : "off");
      perfSysDevice.textContent = onGpu ? ("GPU · " + (st.gpu_name || "CUDA")) : "CPU";
      perfSysDevice.title = (st.torch_version || "") + (st.torch_cuda ? (" / CUDA " + st.torch_cuda) : "");
    }
    if (perfSysFps) {
      const pf = Number(has ? (s.proc_fps || 0) : (st.proc_fps || 0));
      perfSysFps.className = "badge badge-" + (pf >= 5 ? "on" : (online ? "wait" : "off"));
      perfSysFps.textContent = pf ? (pf.toFixed(1) + " fps") : "—";
      perfSysFps.title = "Laju frame AI yang benar-benar diproses (update bbox)";
    }
    if (perfSysDensity) {
      perfSysDensity.className = "badge badge-" + (online ? "on" : "off");
      perfSysDensity.textContent = online ? "Aktif" : "Offline";
    }
    if (perfSysBarrier) {
      const closed = has ? !!s.barrier : !!st.barrier;
      const manual = has ? s.barrier_manual : st.barrier_manual;
      perfSysBarrier.className = "badge badge-" + (closed ? "off" : "on");
      perfSysBarrier.textContent = manual === true ? "Tutup"
        : manual === false ? "Buka"
          : closed ? "Alert" : "Aktif";
    }
  }

  // ---------------- sesi rekaman ----------------
  function applySession(s) {
    if (!s) return;
    session = s;

    const playing = s.status === "playing";
    if (playing !== perfLiveHeld) {
      perfLiveHeld = playing;
      if (typeof window.__stgmPerfPause === "function") window.__stgmPerfPause(playing);
    }

    if (!roiEdit) {
      roiPoints = ((s.roi || {}).points || []).map((p) => [Number(p[0]), Number(p[1])]);
    }
    if (!lineEdit) {
      linePoints = ((s.line || {}).points || [])
        .map((p) => [Number(p[0]), Number(p[1])]).slice(0, 2);
      lineFlip = !!(s.line || {}).flip;
    }

    if (hasVideo(s)) {
      if (streamVideoId !== s.video.id) streamReady = false;
      ensureStream();
    } else {
      streamVideoId = null;
      streamReady = false;
      if (perfStream) perfStream.removeAttribute("src");
    }

    syncVideoSelect();
    renderStats(s);
    renderBarrier(s);
    // saat idle, tampilkan aturan live (hitungan waktu nyata); saat rekaman
    // dimuat, tampilkan aturan sesi yang memakai waktu video.
    if (hasVideo(s)) {
      renderRule(s.barrier_rule);
    } else {
      renderRule((lastLive && lastLive.barrier_rule) || s.barrier_rule);
    }
    renderSystem(lastLive, s);
    renderStage();
    syncButtons();
  }

  function openSession(videoId, autoplay) {
    if (!videoId || opening) return Promise.resolve(null);
    opening = true;
    syncButtons();
    return api("/api/perf/session/play", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ video_id: videoId, autoplay: !!autoplay }),
    })
      .then((data) => {
        if (data && data.session) {
          applySession(data.session);
          if (data.session.status === "playing") startSessionPoll();
        }
        return data;
      })
      .catch((err) => {
        showStatus("Gagal membuka rekaman: " + err.message, true);
        return null;
      })
      .then((res) => {
        opening = false;
        syncButtons();
        return res;
      });
  }

  function sessionCmd(action, body) {
    return api("/api/perf/session/" + action, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    })
      .then((data) => {
        if (data && data.session) {
          applySession(data.session);
          if (data.session.status === "playing") startSessionPoll();
          else stopSessionPoll();
        }
        return data;
      })
      .catch((err) => {
        showStatus("Perintah gagal: " + err.message, true);
        return null;
      });
  }

  function refreshSession() {
    return api("/api/perf/session")
      .then((data) => {
        if (data && data.session) applySession(data.session);
        return data;
      })
      .catch(() => null);
  }

  function startSessionPoll() {
    if (sessionPoll) return;
    const tick = () => {
      sessionPoll = null;
      if (activeView !== "perf" || document.hidden) return;
      api("/api/perf/session")
        .then((data) => {
          if (data && data.session) {
            applySession(data.session);
            if (data.session.status === "playing") {
              sessionPoll = setTimeout(tick, 800);
            }
          }
        })
        .catch(() => {
          sessionPoll = setTimeout(tick, 1600);
        });
    };
    sessionPoll = setTimeout(tick, 300);
  }

  function stopSessionPoll() {
    if (sessionPoll) {
      clearTimeout(sessionPoll);
      sessionPoll = null;
    }
  }

  function startMetaPoll() {
    if (metaPoll) return;
    const tick = () => {
      metaPoll = null;
      if (activeView !== "perf" || document.hidden) return;
      refreshMeta();
      metaPoll = setTimeout(tick, 2500);
    };
    metaPoll = setTimeout(tick, 200);
  }

  function stopMetaPoll() {
    if (metaPoll) {
      clearTimeout(metaPoll);
      metaPoll = null;
    }
  }

  // ---------------- info server ----------------
  function refreshInfo() {
    return api("/api/perf")
      .then((info) => {
        if (info.limits) {
          maxUpload = Number(info.limits.max_upload) || maxUpload;
          if (Array.isArray(info.limits.extensions) && info.limits.extensions.length) {
            allowedExt = info.limits.extensions;
          }
          if (perfFile) perfFile.setAttribute("accept", allowedExt.join(","));
        }
        renderVideos(info.videos || []);
        if (info.session) applySession(info.session);
        if (session && session.status === "playing") startSessionPoll();
        return info;
      })
      .catch((err) => {
        showStatus("Server belum merespons: " + err.message, true);
        return null;
      });
  }

  function refreshMeta() {
    return api("/api/ai/status")
      .then((st) => {
        lastLive = st;
        renderSystem(st, session);
        if (st.esp) renderEsp(st.esp);
        if (!hasVideo(session) && st.barrier_rule) renderRule(st.barrier_rule);
        return st;
      })
      .catch(() => null);
  }

  // ---------------- model switcher ----------------
  function loadModels() {
    if (!perfModelSelect) return Promise.resolve();
    return api("/api/ai/models")
      .then((j) => {
        const models = j.models || [];
        const activeMode = (j.active && j.active.mode) || j.mode || "single";
        const activeId = (j.active && j.active.id) || (lastLive && lastLive.model_id) || "";
        perfModelSelect.textContent = "";

        if ((j.ensemble_defaults || []).length >= 2) {
          const optA = document.createElement("option");
          optA.value = "__auto__";
          optA.textContent = "Auto Day/Night (ByteTrack)";
          if (activeMode === "auto") optA.selected = true;
          perfModelSelect.appendChild(optA);
          const optE = document.createElement("option");
          optE.value = "__ensemble__";
          optE.textContent = "Ensemble: Day + Night (gabung)";
          if (activeMode === "ensemble") optE.selected = true;
          perfModelSelect.appendChild(optE);
        }

        models.forEach((m) => {
          const opt = document.createElement("option");
          opt.value = m.id;
          opt.textContent = m.label || m.rel || m.id;
          if (activeMode === "single" && m.id === activeId) opt.selected = true;
          perfModelSelect.appendChild(opt);
        });
        if (!models.length && !(j.ensemble_defaults || []).length) {
          const opt = document.createElement("option");
          opt.value = "";
          opt.textContent = "(tidak ada model .pt di folder models)";
          perfModelSelect.appendChild(opt);
        }
        if (j.active && j.active.label && perfSysModel) {
          perfSysModel.textContent = j.active.label;
          perfSysModel.title = j.active.file || "";
        }
        syncButtons();
      })
      .catch(() => setPerfModelNote("Gagal memuat daftar model", "err"));
  }

  function applyModel() {
    if (!perfModelSelect || !perfModelSelect.value) return;
    if (session && session.status === "playing") {
      setPerfModelNote("Jeda rekaman untuk mengganti model.", "err");
      return;
    }
    const id = perfModelSelect.value;
    setPerfModelNote("Memuat model...", "");
    if (perfBtnApplyModel) {
      perfBtnApplyModel.disabled = true;
      perfBtnApplyModel.textContent = "Memuat...";
    }
    let body = { id };
    if (id === "__auto__") body = { mode: "auto" };
    else if (id === "__ensemble__") body = { mode: "ensemble" };

    api("/api/ai/model", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then((j) => {
        const label = (j.active && j.active.label) || id;
        setPerfModelNote("Model aktif: " + label, "ok");
        if (perfSysModel) {
          perfSysModel.textContent = label;
          perfSysModel.title = (j.active && j.active.file) || "";
        }
        return loadModels();
      })
      .then(() => refreshMeta())
      .catch((err) => {
        setPerfModelNote("Gagal ganti model: " + err.message, "err");
      })
      .then(() => {
        if (perfBtnApplyModel) {
          perfBtnApplyModel.disabled = false;
          perfBtnApplyModel.textContent = "Terapkan";
        }
        syncButtons();
      });
  }

  // ---------------- ESP32 ----------------
  function saveEsp() {
    const ip = (perfEspIp && perfEspIp.value ? perfEspIp.value : "").trim();
    const enabled = !!(perfEspEnabled && perfEspEnabled.checked);
    api("/api/esp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ip, enabled }),
    })
      .then((j) => {
        if (perfEspIp) perfEspIp.value = j.ip || "";
        renderEsp(j);
        flashBtn(perfBtnEspSave, "Tersimpan", "Simpan");
      })
      .catch((err) => {
        if (perfEspNote) {
          perfEspNote.textContent = "Gagal: " + err.message;
          perfEspNote.className = "esp-note err";
          espNoteText = perfEspNote.textContent;
        }
      });
  }

  function testEsp() {
    const ip = (perfEspIp && perfEspIp.value ? perfEspIp.value : "").trim();
    if (perfBtnEspTest) perfBtnEspTest.textContent = "Cek...";
    api("/api/esp/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ip }),
    })
      .then((j) => {
        renderEsp(j);
        if (perfBtnEspTest) perfBtnEspTest.textContent = j.reachable ? "OK" : "Gagal";
      })
      .catch((err) => {
        if (perfEspNote) {
          perfEspNote.textContent = "Gagal tes: " + err.message;
          perfEspNote.className = "esp-note err";
          espNoteText = perfEspNote.textContent;
        }
        if (perfBtnEspTest) perfBtnEspTest.textContent = "Gagal";
      })
      .then(() => {
        setTimeout(() => { if (perfBtnEspTest) perfBtnEspTest.textContent = "Tes"; }, 1600);
      });
  }

  // ---------------- aturan kuota ----------------
  function saveRule() {
    const body = {
      enabled: perfRuleEnabled ? !!perfRuleEnabled.checked : true,
      window_min: perfRuleWindow ? Number(perfRuleWindow.value) : undefined,
      min_big: perfRuleMinBig ? Number(perfRuleMinBig.value) : undefined,
    };
    if (!(body.window_min > 0) || !(body.min_big >= 1)) {
      if (perfRuleNote) {
        perfRuleNote.textContent = "Isi jendela waktu (> 0 menit) dan minimal kendaraan besar (>= 1).";
        perfRuleNote.className = "rule-note err";
        ruleNoteText = perfRuleNote.textContent;
      }
      return;
    }
    api("/api/barrier/rule", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then((st) => {
        lastLive = st;
        renderSystem(st, session);
        if (st.esp) renderEsp(st.esp);
        flashBtn(perfBtnRuleSave, "Tersimpan", "Simpan");
        return refreshSession();
      })
      .then((data) => {
        if (data && data.session) renderRule(data.session.barrier_rule);
      })
      .catch((err) => {
        if (perfRuleNote) {
          perfRuleNote.textContent = "Gagal simpan: " + err.message;
          perfRuleNote.className = "rule-note err";
          ruleNoteText = perfRuleNote.textContent;
        }
        flashBtn(perfBtnRuleSave, "Gagal", "Simpan");
      });
  }

  // ---------------- palang ----------------
  function setBarrierMode(mode) {
    if (!hasVideo(session)) return;
    api("/api/perf/barrier/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    })
      .then((data) => {
        if (data && data.session) applySession(data.session);
        flashBtn(mode === "auto" ? perfBtnBarrierAuto : perfBtnBarrierManual,
          "OK", mode === "auto" ? "Otomatis" : "Manual", 900);
      })
      .catch((err) => showStatus("Gagal ubah mode palang: " + err.message, true));
  }

  function barrierCmd(action) {
    if (!hasVideo(session)) return;
    api("/api/perf/barrier/" + action, { method: "POST" })
      .then((data) => {
        if (data && data.session) applySession(data.session);
        if (action === "up") flashBtn(perfBtnBarrierUp, "Naik", "Palang Naik");
        else flashBtn(perfBtnBarrierDown, "Turun", "Palang Turun");
      })
      .catch((err) => showStatus("Gagal kontrol palang: " + err.message, true));
  }

  // ---------------- ROI & garis hitung ----------------
  function toggleRoiEdit() {
    if (!hasVideo(session)) return;
    if (!roiEdit && lineEdit) toggleLineEdit();
    roiEdit = !roiEdit;
    if (roiEdit) {
      roiPoints = (((session || {}).roi || {}).points || [])
        .map((p) => [Number(p[0]), Number(p[1])])
        .filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
    }
    if (perfBtnRoi) perfBtnRoi.classList.toggle("active", roiEdit);
    if (perfCanvas) perfCanvas.classList.toggle("roi-edit", roiEdit);
    syncButtons();
    drawStageOverlay();
  }

  function saveRoi(keepEdit) {
    const vid = session && session.video && session.video.id;
    if (!vid) return;
    const points = roiPoints.map((p) => [p[0], p[1]]);
    api("/api/perf/roi/" + encodeURIComponent(vid), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ points, enabled: points.length >= 3 }),
    })
      .then((data) => {
        if (session) session.roi = { points: data.points || [], enabled: !!data.enabled };
        if (!keepEdit) {
          roiEdit = false;
          if (perfBtnRoi) perfBtnRoi.classList.remove("active");
          if (perfCanvas) perfCanvas.classList.remove("roi-edit");
        }
        showStatus("ROI rekaman tersimpan.");
        syncButtons();
        drawStageOverlay();
      })
      .catch((err) => showStatus("Gagal menyimpan ROI: " + err.message, true));
  }

  function clearRoi() {
    roiPoints = [];
    saveRoi(true);
  }

  function toggleLineEdit() {
    if (!hasVideo(session)) return;
    if (!lineEdit && roiEdit) toggleRoiEdit();
    lineEdit = !lineEdit;
    if (lineEdit) {
      const ln = (session || {}).line || {};
      linePoints = (ln.points || [])
        .map((p) => [Number(p[0]), Number(p[1])])
        .filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]))
        .slice(0, 2);
      lineFlip = !!ln.flip;
    }
    if (perfBtnLine) perfBtnLine.classList.toggle("active", lineEdit);
    if (perfBtnLineFlip) perfBtnLineFlip.classList.toggle("active", lineFlip);
    if (perfCanvas) perfCanvas.classList.toggle("line-edit", lineEdit);
    syncButtons();
    drawStageOverlay();
  }

  function toggleLineFlip() {
    if (!lineEdit) return;
    lineFlip = !lineFlip;
    if (perfBtnLineFlip) perfBtnLineFlip.classList.toggle("active", lineFlip);
    drawStageOverlay();
  }

  function saveLine(keepEdit) {
    const vid = session && session.video && session.video.id;
    if (!vid) return;
    const points = linePoints.map((p) => [p[0], p[1]]);
    api("/api/perf/countline/" + encodeURIComponent(vid), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ points, enabled: points.length === 2, flip: lineFlip }),
    })
      .then((data) => {
        if (session) {
          session.line = { points: data.points || [], enabled: !!data.enabled, flip: !!data.flip };
        }
        if (!keepEdit) {
          lineEdit = false;
          if (perfBtnLine) perfBtnLine.classList.remove("active");
          if (perfBtnLineFlip) perfBtnLineFlip.classList.remove("active");
          if (perfCanvas) perfCanvas.classList.remove("line-edit");
        }
        showStatus("Garis hitung rekaman tersimpan.");
        syncButtons();
        drawStageOverlay();
      })
      .catch((err) => showStatus("Gagal menyimpan garis hitung: " + err.message, true));
  }

  function clearLine() {
    linePoints = [];
    saveLine(true);
  }

  // ---------------- unggah ----------------
  function chooseFile() {
    if (uploading || !perfFile) return;
    perfFile.value = "";
    perfFile.click();
  }

  function handleFile(file) {
    if (!file || uploading) return;
    const ext = extOf(file.name);
    if (allowedExt.indexOf(ext) < 0) {
      showStatus("Format " + (ext || "file") + " tidak didukung.", true);
      return;
    }
    if (file.size > maxUpload) {
      showStatus("Ukuran video " + fmtBytes(file.size) + " melebihi batas " + fmtBytes(maxUpload) + ".", true);
      return;
    }
    if (file.size <= 0) {
      showStatus("File video kosong.", true);
      return;
    }

    uploading = true;
    uploadPct = 0;
    syncButtons();
    renderStatusText();
    setPlaceholder("Mengunggah " + file.name + "...");
    renderStage();

    const fd = new FormData();
    fd.append("file", file, file.name);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/perf/upload");
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      uploadPct = Math.min(100, Math.round((e.loaded / e.total) * 100));
      renderStatusText();
      setPlaceholder("Mengunggah " + uploadPct + "% · " + file.name);
    };
    xhr.onload = () => {
      uploading = false;
      let data = null;
      try { data = JSON.parse(xhr.responseText || "{}"); } catch (e) { data = null; }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.video) {
        showStatus("Video tersimpan. Memuat rekaman...");
        setPlaceholder("Memuat rekaman...");
        refreshInfo().then(() => openSession(data.video.id, true));
      } else {
        const msg = (data && (data.detail || data.message)) || ("Unggah gagal (HTTP " + xhr.status + ")");
        showStatus(typeof msg === "string" ? msg : "Unggah gagal.", true);
        setPlaceholder("Tarik video ke sini atau klik Unggah Video.");
      }
      syncButtons();
      renderStage();
    };
    xhr.onerror = () => {
      uploading = false;
      showStatus("Koneksi terputus saat mengunggah.", true);
      setPlaceholder("Tarik video ke sini atau klik Unggah Video.");
      syncButtons();
      renderStage();
    };
    xhr.send(fd);
  }

  // ---------------- tab ----------------
  function setView(view) {
    activeView = view === "perf" ? "perf" : "monitor";
    const perf = activeView === "perf";
    if (viewMonitor) viewMonitor.hidden = perf;
    if (viewPerf) viewPerf.hidden = !perf;
    if (navMonitor) {
      navMonitor.classList.toggle("active", !perf);
      navMonitor.setAttribute("aria-selected", String(!perf));
    }
    if (navPerf) {
      navPerf.classList.toggle("active", perf);
      navPerf.setAttribute("aria-selected", String(perf));
    }
    if (perf) {
      refreshInfo();
      refreshMeta();
      loadModels();
      startMetaPoll();
      if (hasVideo(session)) {
        ensureStream();
        if (session.status === "playing") startSessionPoll();
      }
      requestAnimationFrame(drawStageOverlay);
    } else {
      stopSessionPoll();
      stopMetaPoll();
      if (session && session.status === "playing") {
        sessionCmd("pause");
      }
    }
  }

  navMonitor && navMonitor.addEventListener("click", () => setView("monitor"));
  navPerf && navPerf.addEventListener("click", () => setView("perf"));

  // ---------------- event stage ----------------
  perfStream && perfStream.addEventListener("load", () => {
    streamReady = true;
    if (!uploading && perfPlaceholder) perfPlaceholder.hidden = true;
    drawStageOverlay();
  });

  perfStream && perfStream.addEventListener("error", () => {
    if (!hasVideo(session)) return;
    streamReady = false;
    if (!uploading) {
      if (perfPlaceholder) perfPlaceholder.hidden = false;
      setPlaceholder("Menunggu frame rekaman...");
    }
    if (streamRetry) clearTimeout(streamRetry);
    streamRetry = setTimeout(() => {
      if (activeView === "perf" && hasVideo(session)) {
        streamToken = Date.now();
        perfStream.src = "/api/perf/live.mjpg?t=" + streamToken;
      }
    }, 1800);
  });

  perfBtnUpload && perfBtnUpload.addEventListener("click", chooseFile);
  perfFile && perfFile.addEventListener("change", () => {
    if (perfFile.files && perfFile.files.length) handleFile(perfFile.files[0]);
  });
  perfVideoSelect && perfVideoSelect.addEventListener("change", () => {
    const vid = perfVideoSelect.value;
    if (!vid) return;
    if (session && session.video && session.video.id === vid && session.status !== "idle") return;
    openSession(vid, true);
  });

  if (perfStageCard) {
    ["dragenter", "dragover"].forEach((evt) => {
      perfStageCard.addEventListener(evt, (e) => {
        e.preventDefault();
        e.stopPropagation();
        perfStageCard.classList.add("dragover");
      });
    });
    ["dragleave", "dragend"].forEach((evt) => {
      perfStageCard.addEventListener(evt, (e) => {
        e.preventDefault();
        e.stopPropagation();
        perfStageCard.classList.remove("dragover");
      });
    });
    perfStageCard.addEventListener("drop", (e) => {
      e.preventDefault();
      e.stopPropagation();
      perfStageCard.classList.remove("dragover");
      const files = e.dataTransfer && e.dataTransfer.files;
      if (files && files.length) handleFile(files[0]);
    });
  }

  // ---------------- event playback ----------------
  perfBtnPlay && perfBtnPlay.addEventListener("click", () => {
    const vid = session && session.video && session.video.id;
    if (!vid) { chooseFile(); return; }
    if (!session || session.video.id !== vid || session.status === "idle") {
      openSession(vid, true);
      return;
    }
    if (session.status === "playing") return;
    sessionCmd("play");
  });

  perfBtnPause && perfBtnPause.addEventListener("click", () => sessionCmd("pause"));
  perfBtnRestart && perfBtnRestart.addEventListener("click", () => {
    if (!hasVideo(session)) return;
    sessionCmd("restart", { play: true });
  });
  perfBtnResetStats && perfBtnResetStats.addEventListener("click", () => {
    if (!hasVideo(session)) return;
    if (!window.confirm("Reset semua hitungan statistik rekaman?\n(total, garis hitung)")) return;
    sessionCmd("reset");
  });

  // ---------------- event palang ----------------
  perfBtnBarrierAuto && perfBtnBarrierAuto.addEventListener("click", () => setBarrierMode("auto"));
  perfBtnBarrierManual && perfBtnBarrierManual.addEventListener("click", () => setBarrierMode("manual"));
  perfBtnBarrierUp && perfBtnBarrierUp.addEventListener("click", () => barrierCmd("up"));
  perfBtnBarrierDown && perfBtnBarrierDown.addEventListener("click", () => barrierCmd("down"));

  // ---------------- event analisis ----------------
  perfBtnRoi && perfBtnRoi.addEventListener("click", toggleRoiEdit);
  perfBtnRoiSave && perfBtnRoiSave.addEventListener("click", () => saveRoi(false));
  perfBtnRoiClear && perfBtnRoiClear.addEventListener("click", clearRoi);
  perfBtnLine && perfBtnLine.addEventListener("click", toggleLineEdit);
  perfBtnLineFlip && perfBtnLineFlip.addEventListener("click", toggleLineFlip);
  perfBtnLineSave && perfBtnLineSave.addEventListener("click", () => saveLine(false));
  perfBtnLineClear && perfBtnLineClear.addEventListener("click", clearLine);

  perfCanvas && perfCanvas.addEventListener("click", (e) => {
    if (roiEdit) {
      roiPoints.push(stageCoordsFromEvent(e));
      drawStageOverlay();
    } else if (lineEdit) {
      if (linePoints.length >= 2) linePoints = [];
      linePoints.push(stageCoordsFromEvent(e));
      drawStageOverlay();
    }
  });

  // ---------------- event ESP & aturan ----------------
  perfBtnEspSave && perfBtnEspSave.addEventListener("click", saveEsp);
  perfBtnEspTest && perfBtnEspTest.addEventListener("click", testEsp);
  perfEspIp && perfEspIp.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saveEsp(); }
  });

  perfBtnRuleSave && perfBtnRuleSave.addEventListener("click", saveRule);
  [perfRuleWindow, perfRuleMinBig].forEach((el) => {
    if (el) el.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); saveRule(); }
    });
  });
  perfRuleEnabled && perfRuleEnabled.addEventListener("change", saveRule);

  // ---------------- event model ----------------
  perfBtnApplyModel && perfBtnApplyModel.addEventListener("click", applyModel);

  // ---------------- resize ----------------
  window.addEventListener("resize", debounce(() => {
    drawStageOverlay();
  }, 180));

  // ---------------- init ----------------
  function init() {
    renderStage();
    renderStatusText();
    const startPerf = window.location.hash === "#uji-performa";
    if (startPerf) {
      setView("perf");
    } else {
      setView("monitor");
      refreshInfo().then(() => {
        if (session && session.status === "playing") sessionCmd("pause");
      });
      refreshMeta();
      loadModels();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
