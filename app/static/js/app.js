/* STGM - Smart Toll Gate Monitoring (single camera mode) */
(function () {
  "use strict";

  // ==== KAMERA AKTIF ====
  // Dua pilihan CCTV: Manyaran (default) dan ATP KM 67+200 B. Kamera aktif
  // ditentukan server (tersimpan di data/active_camera.json) supaya pilihan
  // tetap sama walau dashboard dibuka dari perangkat lain.
  let activeGid = 1113;

  // Dashboard hanya memakai stream MJPEG dari engine AI: frame + bbox + ROI +
  // garis hitung sudah menyatu (satu decoder, satu jam), jadi tidak ada player
  // HLS terpisah lagi.
  function aiStreamUrl() {
    return `/video/${activeGid}.ai.mjpg`;
  }

  const aiStreamEl = document.getElementById("aiStream");
  const placeholder = document.getElementById("videoPlaceholder");
  const statusPill = document.getElementById("statusPill");
  const modalInfo = document.getElementById("modalInfo");
  const infoBody = document.getElementById("infoBody");
  const aiCanvas = document.getElementById("aiCanvas");
  const aiCanvasCtx = aiCanvas.getContext("2d");
  const btnRoi = document.getElementById("btnRoi");
  const btnRoiSave = document.getElementById("btnRoiSave");
  const btnRoiClear = document.getElementById("btnRoiClear");
  const btnLine = document.getElementById("btnLine");
  const btnLineFlip = document.getElementById("btnLineFlip");
  const btnLineSave = document.getElementById("btnLineSave");
  const btnLineClear = document.getElementById("btnLineClear");
  const btnResetStats = document.getElementById("btnResetStats");
  const btnBarrierUp = document.getElementById("btnBarrierUp");
  const btnBarrierDown = document.getElementById("btnBarrierDown");
  const btnBarrierAuto = document.getElementById("btnBarrierAuto");
  const btnBarrierManual = document.getElementById("btnBarrierManual");

  let ws = null;
  let wsRetry = null;

  let aiStreamGotFrame = false;
  let aiRetryTimer = null;
  let aiWatchTimer = null;
  let aiProbe = null;
  let aiProbeCtx = null;
  let aiSig = "";
  let aiSigSince = 0;
  let streamSize = { w: 640, h: 480 };

  function videoSize() {
    const w = aiStreamEl.naturalWidth, h = aiStreamEl.naturalHeight;
    if (w && h) streamSize = { w, h };
    return streamSize;
  }

  // ROI (area jalan) - poligon ternormalisasi 0..1
  let roiPoints = [];
  let roiEnabled = false;
  let roiEdit = false;
  let lastSnap = null;

  // Garis hitung (counting line) - 2 titik ternormalisasi 0..1
  let linePoints = [];
  let lineEnabled = false;
  let lineEdit = false;
  let lineFlip = false;

  // ---------- Status helpers ----------
  function setStatus(state, text) {
    if (window.__stgmPerfActive) {
      state = "";
      text = "LIVE dijeda";
    }
    statusPill.className = "status-pill " + (state || "");
    statusPill.innerHTML = `<span class="dot"></span> ${text}`;
    statusPill.title = window.__stgmPerfActive
      ? "Monitoring live dijeda selama rekaman diputar" : "";
    const st = document.getElementById("camStatusText");
    if (st) st.textContent = text;
  }

  // Dipanggil dashboard rekaman: selama sesi berjalan, live memang sengaja
  // dijeda supaya tidak ada dua pipeline inferensi yang berebut GPU.
  window.__stgmPerfPause = function (active) {
    window.__stgmPerfActive = !!active;
    if (active) {
      setStatus("", "LIVE dijeda");
      statusPill.title = "Monitoring live dijeda selama rekaman diputar";
    } else if (aiStreamEl) {
      setStatus("", "Menghubungkan (AI)...");
      aiStreamEl.src = `${aiStreamUrl()}?t=${Date.now()}`;
    }
  };

  function showPlaceholder(msg) {
    placeholder.style.display = "flex";
    placeholder.innerHTML = `<span>${msg}</span>`;
  }

  function markBuffering() {
    setStatus("", "Buffering...");
  }

  // MJPEG tidak memicu event saat server berhenti mengirim frame (gambar
  // terakhir "beku"). Cek sidik piksel: jam di HUD berubah tiap detik, jadi
  // kalau 9 dtk tidak berubah berarti stream macet -> sambung ulang.
  function aiFrameSig() {
    try {
      if (!aiProbe) {
        aiProbe = document.createElement("canvas");
        aiProbe.width = 320;
        aiProbe.height = 20;
        aiProbeCtx = aiProbe.getContext("2d", { willReadFrequently: true });
      }
      const vw = aiStreamEl.naturalWidth, vh = aiStreamEl.naturalHeight;
      if (!vw || !vh) return null;
      // strip bawah = banner timestamp; digitnya berubah tiap detik
      const sy = Math.floor(vh * 0.90), sh = vh - sy;
      aiProbeCtx.drawImage(aiStreamEl, 0, sy, vw, sh, 0, 0, 320, 20);
      const d = aiProbeCtx.getImageData(0, 0, 320, 20).data;
      let hv = 0;
      for (let i = 0; i < d.length; i += 4) hv = (hv * 31 + d[i] + d[i + 1] * 3 + d[i + 2] * 7) | 0;
      return hv;
    } catch (e) {
      return null;
    }
  }

  function stopAiWatch() {
    if (aiWatchTimer) { clearInterval(aiWatchTimer); aiWatchTimer = null; }
  }

  function startAiWatch() {
    stopAiWatch();
    aiSig = "";
    aiSigSince = Date.now();
    window.__stgmAiWatch = { ticks: 0, sig: null, since: aiSigSince, reloads: 0 };
    aiWatchTimer = setInterval(() => {
      const sig = aiFrameSig();
      if (sig === null) return;
      window.__stgmAiWatch.ticks++;
      window.__stgmAiWatch.sig = sig;
      const now = Date.now();
      if (aiSig === "" || sig !== aiSig) {
        aiSig = sig;
        aiSigSince = now;
        return;
      }
      if (now - aiSigSince > 9000) {
        aiSigSince = now;
        window.__stgmAiWatch.reloads++;
        markBuffering();
        aiStreamEl.src = `${aiStreamUrl()}?t=${now}`;
      }
    }, 3000);
  }

  // Satu-satunya sumber gambar: MJPEG hasil AI. Kalau belum ada frame,
  // coba sambung ulang tiap 8 dtk (tidak ada fallback HLS lagi).
  function startAiStream() {
    aiStreamGotFrame = false;
    setStatus("", "Menghubungkan (AI)...");
    showPlaceholder("Menghubungkan stream AI...");
    aiStreamEl.src = `${aiStreamUrl()}?t=${Date.now()}`;
    startAiWatch();
    if (aiRetryTimer) { clearInterval(aiRetryTimer); aiRetryTimer = null; }
    aiRetryTimer = setInterval(() => {
      if (aiStreamGotFrame) { clearInterval(aiRetryTimer); aiRetryTimer = null; return; }
      aiStreamEl.src = `${aiStreamUrl()}?t=${Date.now()}`;
    }, 8000);
  }

  function attachStreamHandlers() {
    // MJPEG: event `load` terpicu saat frame pertama datang
    aiStreamEl.addEventListener("load", () => {
      aiStreamGotFrame = true;
      aiSig = "";
      aiSigSince = Date.now();
      if (aiRetryTimer) { clearInterval(aiRetryTimer); aiRetryTimer = null; }
      placeholder.style.display = "none";
      setStatus("online", "LIVE · AI");
      if (roiEdit || lineEdit) drawOverlay(lastSnap || {});
    });
    aiStreamEl.addEventListener("error", () => {
      markBuffering();
      setTimeout(() => {
        aiStreamEl.src = `${aiStreamUrl()}?t=${Date.now()}`;
      }, 3000);
    });
  }

  async function loadCamInfo() {
    try {
      const res = await fetch(`/api/cameras/${activeGid}`);
      const cam = await res.json();
      const nameEl = document.getElementById("camNameText");
      if (nameEl) nameEl.textContent = cam.label;
      setBrandSub(cam.label, cam.ruas);
    } catch (e) { /* non fatal */ }
  }

  // Subjudul header mengikuti kamera yang sedang dipilih.
  function setBrandSub(label, ruas) {
    const el = document.getElementById("brandSub");
    if (!el) return;
    el.textContent = [label, ruas].filter(Boolean).join(" · ") || "Sumber CCTV";
  }

  // ---------- Pilihan CCTV (Manyaran / ATP Tanjung Priok) ----------
  let camSwitchAt = 0;
  const camMeta = {}; // gid -> {label, ruas} untuk subjudul saat kamera diganti dari tab lain

  function updateCamButtons() {
    document.querySelectorAll("#camChoices .cam-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.gid) === activeGid);
    });
  }

  function resetEdits() {
    // Mode edit ROI/garis milik kamera lama -> tutup saat berganti kamera.
    roiEdit = false;
    lineEdit = false;
    if (aiCanvas) aiCanvas.classList.remove("roi-edit", "line-edit");
    if (btnRoi) btnRoi.classList.remove("active");
    if (btnLine) btnLine.classList.remove("active");
    if (btnRoiSave) btnRoiSave.hidden = true;
    if (btnRoiClear) btnRoiClear.hidden = true;
    if (btnLineSave) btnLineSave.hidden = true;
    if (btnLineClear) btnLineClear.hidden = true;
    if (btnLineFlip) { btnLineFlip.hidden = true; btnLineFlip.classList.remove("active"); }
  }

  async function loadCamChoices() {
    const box = elId("camChoices");
    if (!box) return;
    try {
      const j = await (await fetch("/api/cameras/choices")).json();
      if (j.active != null) activeGid = Number(j.active);
      box.innerHTML = "";
      const lbl = document.createElement("span");
      lbl.className = "cam-choices-label";
      lbl.textContent = "Sumber CCTV";
      box.appendChild(lbl);
      (j.choices || []).forEach((c) => {
        camMeta[c.id] = { label: c.label, ruas: c.ruas };
        const b = document.createElement("button");
        b.type = "button";
        b.className = "cam-btn";
        b.dataset.gid = String(c.id);
        b.textContent = c.label;
        b.title = c.ruas ? "Ruas: " + c.ruas : "";
        b.addEventListener("click", () => selectCamera(Number(c.id)));
        box.appendChild(b);
      });
      updateCamButtons();
      const act = camMeta[activeGid];
      if (act) setBrandSub(act.label, act.ruas);
    } catch (e) { /* non fatal */ }
  }

  async function selectCamera(gid) {
    if (!gid || gid === activeGid) return;
    camSwitchAt = Date.now();
    document.querySelectorAll("#camChoices .cam-btn").forEach((b) => { b.disabled = true; });
    setStatus("", "Mengganti CCTV...");
    try {
      const s = await postAction("/api/camera/active", { gid });
      activeGid = Number((s.camera && s.camera.id) || gid);
      resetEdits();
      updateCamButtons();
      await loadCamInfo();
      await loadRoi();
      await loadLine();
      applySnapshot(s);
      startAiStream();
      camSwitchAt = Date.now();
    } catch (e) {
      setModelNote("Gagal ganti CCTV: " + e.message, "err");
    } finally {
      document.querySelectorAll("#camChoices .cam-btn").forEach((b) => { b.disabled = false; });
    }
  }

  // ---------- AI (YOLOv8) ----------
  const elId = (id) => document.getElementById(id);

  function setBadge(id, state, text) {
    const el = elId(id);
    if (!el) return;
    el.className = "badge badge-" + state;
    el.textContent = text;
  }

  function setModelNote(msg, kind) {
    const n = elId("modelNote");
    if (!n) return;
    n.textContent = msg || "";
    n.className = "model-note" + (kind ? " " + kind : "");
  }

  function applySnapshot(s) {
    if (!s) return;
    lastSnap = s;
    const online = !!s.online && !s.error;

    const modelLabel = s.model_label || s.model_file || "—";
    const mEl = elId("sysModel");
    if (mEl) {
      mEl.textContent = modelLabel;
      mEl.title = s.model_file ? (s.model_label ? `${s.model_label} (${s.model_file})` : s.model_file) : "";
    }

    // Stempel versi kode yang sedang dilayani server. Kalau setelah update
    // angka ini tidak berubah, berarti browser/proses masih memakai versi lama.
    const buildEl = elId("sysBuild");
    if (buildEl && s.build && s.build.id) {
      if (buildEl.textContent !== s.build.id) {
        buildEl.textContent = s.build.id;
        buildEl.title = "File terbaru: " + (s.build.file || "-");
      }
      buildEl.className = "badge badge-on";
    }

    elId("statTotalDay").textContent = s.total ?? "—";
    elId("statActive").textContent = s.active ?? "—";
    elId("statTowardGate").textContent = s.gate_count ?? s.toward_gate ?? "—";
    const gateTotal = Number(s.gate_count || 0);
    const gateBig = Number(s.gate_big_count || 0);
    elId("statGateSmall").textContent =
      s.gate_small_count ?? Math.max(0, gateTotal - gateBig);
    elId("statGateBig").textContent = s.gate_big_count ?? "—";

    const barrierEl = elId("statBarrier");
    if (s.barrier) {
      barrierEl.textContent = "HALANG";
      barrierEl.className = "stat-val stat-barrier-alert";
    } else {
      barrierEl.textContent = "Terbuka";
      barrierEl.className = "stat-val stat-barrier-ok";
    }
    const overlay = elId("barrierOverlay");
    if (overlay) {
      // Banner hanya untuk penutupan manual. Palang otomatis (kendaraan besar)
      // tetap berfungsi, tapi tidak lagi menampilkan keterangan di player.
      const manualDown = s.barrier_manual === true;
      overlay.hidden = !manualDown;
      if (manualDown) {
        const txt = elId("barrierText");
        if (txt) txt.textContent = "PALANG DITUTUP (MANUAL)";
      }
    }
    if (btnBarrierUp) btnBarrierUp.classList.toggle("active", s.barrier_manual === false);
    if (btnBarrierDown) btnBarrierDown.classList.toggle("active", s.barrier_manual === true);

    // Mode palang: otomatis -> tombol naik/turun disembunyikan;
    // manual -> tombol naik/turun tampil untuk kontrol operator.
    const mode = (s.barrier_manual === null || s.barrier_manual === undefined) ? "auto" : "manual";
    if (btnBarrierAuto) btnBarrierAuto.classList.toggle("active", mode === "auto");
    if (btnBarrierManual) btnBarrierManual.classList.toggle("active", mode === "manual");
    if (btnBarrierUp) btnBarrierUp.hidden = mode !== "manual";
    if (btnBarrierDown) btnBarrierDown.hidden = mode !== "manual";
    if (s.esp) renderEsp(s.esp);
    if (s.barrier_rule) renderRule(s.barrier_rule);

    setBadge("sysYolo", online ? "on" : "off", online ? "Aktif" : "Offline");
    const trackLabel = online ? ((s.use_bytetrack || s.mode === "auto" || s.mode === "single") ? "ByteTrack" : "Aktif") : "Offline";
    setBadge("sysTrack", online ? "on" : "off", trackLabel);
    const devEl = elId("sysDevice");
    if (devEl) {
      const onGpu = s.cuda_available && String(s.device) !== "cpu";
      devEl.className = "badge badge-" + (onGpu ? "on" : "off");
      devEl.textContent = onGpu ? ("GPU · " + (s.gpu_name || "CUDA")) : "CPU";
      devEl.title = (s.torch_version || "") + (s.torch_cuda ? (" / CUDA " + s.torch_cuda) : "");
    }
    const fpsEl = elId("sysFps");
    if (fpsEl) {
      const pf = Number(s.proc_fps || 0);
      fpsEl.className = "badge badge-" + (pf >= 5 ? "on" : (online ? "wait" : "off"));
      fpsEl.textContent = pf ? (pf.toFixed(1) + " fps") : "—";
      fpsEl.title = "Laju frame AI yang benar-benar diproses (update bbox)";
    }
    setBadge("sysDensity", online ? "on" : "off", online ? "Aktif" : "Offline");
    setBadge("sysBarrier", s.barrier ? "off" : "on",
      s.barrier_manual === true ? "Tutup" :
      s.barrier_manual === false ? "Buka" :
      s.barrier ? "Alert" : "Aktif");

    // info auto day/night (waktu/kecerahan) tanpa menimpa pesan error manual
    const note = elId("modelNote");
    if (s.mode === "auto") {
      const info = s.auto_reason ? `Auto: ${s.auto_reason}` : "Auto day/night aktif";
      if (note && !note.classList.contains("err")) { note.textContent = info; note.className = "model-note"; }
      const mEl = elId("sysModel");
      if (mEl && s.auto_reason) mEl.title = (s.model_label || "") + " · " + s.auto_reason;
    }

    // Saat mengedit ROI/garis, kanvas menampilkan titik-titik yang sedang
    // digambar. Saat idle, overlay sudah dibakar di stream AI.
    if (roiEdit || lineEdit) drawOverlay(s);

    if (s.error) {
      elId("sysYolo").title = s.error;
    } else {
      elId("sysYolo").removeAttribute("title");
    }

    // Kamera bisa diganti dari tab/perangkat lain -> ikuti otomatis. Jeda 3 dtk
    // mencegah snapshot lama (yang dikirim sebelum pergantian) membalik pilihan.
    if (s.camera && s.camera.id != null) {
      const gidNow = Number(s.camera.id);
      const meta = camMeta[gidNow] || {};
      const lblNow = s.camera.label || meta.label;
      if (lblNow) {
        const n = elId("camNameText");
        if (n) n.textContent = lblNow;
      }
      setBrandSub(lblNow, meta.ruas);
      if (gidNow && gidNow !== activeGid && Date.now() - camSwitchAt > 3000) {
        activeGid = gidNow;
        camSwitchAt = Date.now();
        resetEdits();
        updateCamButtons();
        loadRoi();
        loadLine();
        startAiStream();
      }
    }
  }

  function drawOverlay(s) {
    if (!aiCanvas) return;
    s = s || {};
    const cw = aiStreamEl.clientWidth, ch = aiStreamEl.clientHeight;
    if (!cw || !ch) return;
    const { w: vw, h: vh } = videoSize();
    const scale = Math.min(cw / vw, ch / vh);
    const ox = (cw - vw * scale) / 2, oy = (ch - vh * scale) / 2;

    aiCanvas.width = cw;
    aiCanvas.height = ch;
    const ctx = aiCanvasCtx;
    ctx.clearRect(0, 0, cw, ch);
    ctx.font = "12px Inter, system-ui, sans-serif";
    // Idle: ROI, garis, dan bbox sudah dibakar di stream AI. Kanvas hanya
    // dipakai untuk menampilkan titik-titik saat mengedit.
    if (!roiEdit && !lineEdit) return;

    // ---- ROI (area jalan) ----
    const live = s.roi || {};
    const roiPts = roiEdit ? roiPoints : (live.points || roiPoints);
    const roiOn = roiEdit || (live.enabled != null ? live.enabled : roiEnabled);
    if (roiOn && roiPts && roiPts.length >= 2) {
      const pts = roiPts.map((p) => [ox + p[0] * vw * scale, oy + p[1] * vh * scale]);
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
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
      if (roiEdit) {
        for (const [px, py] of pts) {
          ctx.beginPath();
          ctx.arc(px, py, 4, 0, Math.PI * 2);
          ctx.fillStyle = "#2dd4bf";
          ctx.fill();
          ctx.strokeStyle = "#06222b";
          ctx.lineWidth = 1;
          ctx.stroke();
        }
      }
      ctx.restore();
    }

    // ---- Garis hitung (counting line) ----
    const liveLine = s.line || {};
    const lnPts = lineEdit ? linePoints : (liveLine.points || linePoints);
    const lnOn = lineEdit || (liveLine.enabled != null ? liveLine.enabled : lineEnabled);
    const lnFlip = lineEdit ? lineFlip : (liveLine.flip != null ? liveLine.flip : lineFlip);
    if (lnOn && lnPts && lnPts.length >= 1) {
      const ptxy = (p) => [ox + p[0] * vw * scale, oy + p[1] * vh * scale];
      if (lnPts.length === 2) {
        const a = ptxy(lnPts[0]), b = ptxy(lnPts[1]);
        ctx.save();
        ctx.strokeStyle = "#f59e0b";
        ctx.lineWidth = 2;
        ctx.setLineDash([10, 5]);
        ctx.beginPath();
        ctx.moveTo(a[0], a[1]);
        ctx.lineTo(b[0], b[1]);
        ctx.stroke();
        ctx.setLineDash([]);
        // panah arah menuju gerbang (normal menunjuk ke sisi gerbang; flip = ke atas)
        const dx = b[0] - a[0], dy = b[1] - a[1];
        let nx = -dy, ny = dx;
        if (lnFlip ? ny > 0 : ny < 0) { nx = -nx; ny = -ny; }
        const nl = Math.hypot(nx, ny) || 1;
        nx /= nl; ny /= nl;
        const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2;
        const ax = mx + nx * 26, ay = my + ny * 26;
        ctx.strokeStyle = "#f59e0b";
        ctx.fillStyle = "#f59e0b";
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.moveTo(mx, my);
        ctx.lineTo(ax, ay);
        ctx.stroke();
        const ang = Math.atan2(ny, nx);
        ctx.beginPath();
        ctx.moveTo(ax, ay);
        ctx.lineTo(ax - 9 * Math.cos(ang - 0.4), ay - 9 * Math.sin(ang - 0.4));
        ctx.lineTo(ax - 9 * Math.cos(ang + 0.4), ay - 9 * Math.sin(ang + 0.4));
        ctx.closePath();
        ctx.fill();
        ctx.fillStyle = "#fde68a";
        ctx.fillText("GARIS HITUNG → GERBANG", a[0], a[1] - 6);
        ctx.restore();
      }
      if (lineEdit) {
        for (const p of lnPts) {
          const [px, py] = ptxy(p);
          ctx.beginPath();
          ctx.arc(px, py, 4, 0, Math.PI * 2);
          ctx.fillStyle = "#f59e0b";
          ctx.fill();
          ctx.strokeStyle = "#3a2503";
          ctx.lineWidth = 1;
          ctx.stroke();
        }
      }
    }

  }

  // ---------- ROI (area jalan) ----------
  function videoCoordsFromEvent(e) {
    const rect = aiCanvas.getBoundingClientRect();
    const px = e.clientX - rect.left, py = e.clientY - rect.top;
    const cw = aiCanvas.width || rect.width, ch = aiCanvas.height || rect.height;
    const { w: vw, h: vh } = videoSize();
    const scale = Math.min(cw / vw, ch / vh);
    const ox = (cw - vw * scale) / 2, oy = (ch - vh * scale) / 2;
    let vx = (px * (cw / rect.width) - ox) / scale;
    let vy = (py * (ch / rect.height) - oy) / scale;
    vx = Math.max(0, Math.min(vw, vx));
    vy = Math.max(0, Math.min(vh, vy));
    return [vx / vw, vy / vh];
  }

  function toggleRoiEdit() {
    if (!roiEdit && lineEdit) toggleLineEdit(); // mode edit saling eksklusif
    roiEdit = !roiEdit;
    btnRoi.classList.toggle("active", roiEdit);
    btnRoiSave.hidden = !roiEdit;
    btnRoiClear.hidden = !roiEdit;
    aiCanvas.classList.toggle("roi-edit", roiEdit);
    drawOverlay(lastSnap || {});
  }

  async function saveRoi() {
    try {
      const r = await fetch(`/api/roi/${activeGid}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ points: roiPoints, enabled: roiPoints.length >= 3 }),
      });
      const j = await r.json();
      roiPoints = j.points || roiPoints;
      roiEnabled = !!j.enabled;
      roiEdit = false;
      btnRoi.classList.remove("active");
      btnRoiSave.hidden = true;
      btnRoiClear.hidden = true;
      aiCanvas.classList.remove("roi-edit");
      btnRoiSave.textContent = "Simpan ROI";
      drawOverlay(lastSnap || {});
    } catch (e) {
      btnRoiSave.textContent = "Gagal";
      setTimeout(() => (btnRoiSave.textContent = "Simpan ROI"), 1500);
    }
  }

  function clearRoi() {
    roiPoints = [];
    roiEnabled = true;
    drawOverlay(lastSnap || {});
  }

  async function loadRoi() {
    try {
      const j = await (await fetch(`/api/roi/${activeGid}`)).json();
      roiPoints = j.points || [];
      roiEnabled = !!j.enabled;
    } catch (e) { /* ignore */ }
  }

  // ---------- Garis hitung (counting line) ----------
  function toggleLineEdit() {
    if (!lineEdit && roiEdit) toggleRoiEdit(); // mode edit saling eksklusif
    lineEdit = !lineEdit;
    btnLine.classList.toggle("active", lineEdit);
    btnLineFlip.hidden = !lineEdit;
    btnLineSave.hidden = !lineEdit;
    btnLineClear.hidden = !lineEdit;
    aiCanvas.classList.toggle("line-edit", lineEdit);
    drawOverlay(lastSnap || {});
  }

  function toggleLineFlip() {
    lineFlip = !lineFlip;
    btnLineFlip.classList.toggle("active", lineFlip);
    drawOverlay(lastSnap || {});
  }

  async function saveLine() {
    try {
      const r = await fetch(`/api/countline/${activeGid}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ points: linePoints, enabled: linePoints.length === 2, flip: lineFlip }),
      });
      const j = await r.json();
      linePoints = j.points || linePoints;
      lineEnabled = !!j.enabled;
      lineFlip = !!j.flip;
      lineEdit = false;
      btnLine.classList.remove("active");
      btnLineFlip.hidden = true;
      btnLineFlip.classList.remove("active");
      btnLineSave.hidden = true;
      btnLineClear.hidden = true;
      aiCanvas.classList.remove("line-edit");
      btnLineSave.textContent = "Simpan Garis";
      drawOverlay(lastSnap || {});
    } catch (e) {
      btnLineSave.textContent = "Gagal";
      setTimeout(() => (btnLineSave.textContent = "Simpan Garis"), 1500);
    }
  }

  function clearLine() {
    linePoints = [];
    lineEnabled = true;
    drawOverlay(lastSnap || {});
  }

  async function loadLine() {
    try {
      const j = await (await fetch(`/api/countline/${activeGid}`)).json();
      linePoints = j.points || [];
      lineEnabled = !!j.enabled;
      lineFlip = !!j.flip;
      btnLineFlip.classList.toggle("active", lineFlip);
    } catch (e) { /* ignore */ }
  }

  // ---------- Model / dataset switcher ----------
  async function loadModels() {
    const sel = elId("modelSelect");
    if (!sel) return;
    try {
      const j = await (await fetch("/api/ai/models")).json();
      const models = j.models || [];
      const activeMode = (j.active && j.active.mode) || j.mode || "single";
      const activeId = (j.active && j.active.id) || (lastSnap && lastSnap.model_id) || "";
      sel.innerHTML = "";

      // opsi auto day/night (1 model + ByteTrack)
      if ((j.ensemble_defaults || []).length >= 2) {
        const optA = document.createElement("option");
        optA.value = "__auto__";
        optA.textContent = "Auto Day/Night (ByteTrack)";
        if (activeMode === "auto") optA.selected = true;
        sel.appendChild(optA);
        const optE = document.createElement("option");
        optE.value = "__ensemble__";
        optE.textContent = "Ensemble: Day + Night (gabung)";
        if (activeMode === "ensemble") optE.selected = true;
        sel.appendChild(optE);
      }

      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label || m.rel || m.id;
        if (activeMode === "single" && m.id === activeId) opt.selected = true;
        sel.appendChild(opt);
      }
      if (!models.length && !(j.ensemble_defaults || []).length) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "(tidak ada model .pt di folder models)";
        sel.appendChild(opt);
      }
      if (j.active && j.active.label) {
        const mEl = elId("sysModel");
        if (mEl) { mEl.textContent = j.active.label; mEl.title = j.active.file || ""; }
      }
    } catch (e) {
      setModelNote("Gagal memuat daftar model", "err");
    }
  }

  async function applyModel() {
    const sel = elId("modelSelect");
    const btn = elId("btnApplyModel");
    if (!sel || !sel.value) return;
    const id = sel.value;
    setModelNote("Memuat model...", "");
    if (btn) { btn.disabled = true; btn.textContent = "Memuat..."; }
    try {
      let body = { id };
      if (id === "__auto__") body = { mode: "auto" };
      else if (id === "__ensemble__") body = { mode: "ensemble" };
      const r = await fetch("/api/ai/model", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const j = await r.json();
      if (!r.ok || j.error) throw new Error(j.error || j.detail || `HTTP ${r.status}`);
      const label = (j.active && j.active.label) || id;
      setModelNote(`Model aktif: ${label}`, "ok");
      const mEl = elId("sysModel");
      if (mEl) { mEl.textContent = label; mEl.title = (j.active && j.active.file) || ""; }
      await loadModels();
      // snapshot akan ikut update via WS/polling
      try { const st = await (await fetch("/api/ai/status")).json(); applySnapshot(st); } catch (e) {}
    } catch (e) {
      setModelNote("Gagal ganti model: " + e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Terapkan"; }
    }
  }

  // ---------- Reset hitungan & kontrol palang manual ----------
  function flashBtn(btn, text, restore, ms) {
    if (!btn) return;
    btn.textContent = text;
    clearTimeout(btn._flashTimer);
    btn._flashTimer = setTimeout(() => { btn.textContent = restore; }, ms || 1400);
  }

  async function postAction(url, body) {
    const opt = { method: "POST" };
    if (body !== undefined) {
      opt.headers = { "Content-Type": "application/json" };
      opt.body = JSON.stringify(body);
    }
    const r = await fetch(url, opt);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || j.error || ("HTTP " + r.status));
    return j;
  }

  async function resetStats() {
    if (!window.confirm("Reset semua hitungan statistik?\n(total, garis hitung)")) return;
    try {
      applySnapshot(await postAction("/api/ai/reset"));
      flashBtn(btnResetStats, "Direset", "Reset Hitung");
    } catch (e) {
      flashBtn(btnResetStats, "Gagal", "Reset Hitung");
      setModelNote("Gagal reset hitungan: " + e.message, "err");
    }
  }

  async function barrierUp() {
    try {
      applySnapshot(await postAction("/api/barrier/up"));
      flashBtn(btnBarrierUp, "Naik", "Palang Naik");
    } catch (e) {
      flashBtn(btnBarrierUp, "Gagal", "Palang Naik");
    }
  }

  async function barrierDown() {
    try {
      applySnapshot(await postAction("/api/barrier/down"));
      flashBtn(btnBarrierDown, "Turun", "Palang Turun");
    } catch (e) {
      flashBtn(btnBarrierDown, "Gagal", "Palang Turun");
    }
  }

  async function setBarrierMode(mode) {
    const btn = mode === "auto" ? btnBarrierAuto : btnBarrierManual;
    const restore = mode === "auto" ? "Palang Otomatis" : "Palang Manual";
    try {
      applySnapshot(await postAction("/api/barrier/mode", { mode }));
      if (btn) flashBtn(btn, mode === "auto" ? "Otomatis" : "Manual", restore, 900);
    } catch (e) {
      setModelNote("Gagal ubah mode palang: " + e.message, "err");
    }
  }

  // ---------- Palang fisik ESP32 ----------
  let espNoteText = "";

  function renderEsp(e) {
    const note = elId("espNote");
    if (!note || !e) return;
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
      note.textContent = text;
      espNoteText = text;
    }
    note.className = cls;
    note.title = e.last_cmd
      ? ("Perintah terakhir: " + e.last_cmd + (e.last_cmd_ok === false ? " (gagal)" : ""))
      : "";
  }

  async function loadEsp() {
    try {
      const j = await (await fetch("/api/esp")).json();
      const ipEl = elId("espIp");
      if (ipEl) ipEl.value = j.ip || "";
      const enEl = elId("espEnabled");
      if (enEl) enEl.checked = !!j.enabled;
      renderEsp(j);
    } catch (e) { /* non fatal */ }
  }

  async function saveEsp() {
    const ipEl = elId("espIp");
    const enEl = elId("espEnabled");
    const ip = (ipEl && ipEl.value ? ipEl.value : "").trim();
    const enabled = !!(enEl && enEl.checked);
    try {
      const j = await postAction("/api/esp", { ip, enabled });
      if (ipEl) ipEl.value = j.ip || "";
      renderEsp(j);
      flashBtn(elId("btnEspSave"), "Tersimpan", "Simpan");
    } catch (e) {
      const note = elId("espNote");
      if (note) {
        note.textContent = "Gagal: " + e.message;
        note.className = "esp-note err";
        espNoteText = note.textContent;
      }
    }
  }

  async function testEsp() {
    const ipEl = elId("espIp");
    const btn = elId("btnEspTest");
    const ip = (ipEl && ipEl.value ? ipEl.value : "").trim();
    if (btn) btn.textContent = "Cek...";
    try {
      const j = await postAction("/api/esp/test", { ip: ip });
      renderEsp(j);
      if (btn) btn.textContent = j.reachable ? "OK" : "Gagal";
    } catch (e) {
      const note = elId("espNote");
      if (note) {
        note.textContent = "Gagal tes: " + e.message;
        note.className = "esp-note err";
        espNoteText = note.textContent;
      }
      if (btn) btn.textContent = "Gagal";
    }
    setTimeout(() => { if (btn) btn.textContent = "Tes"; }, 1600);
  }

  // ---------- Aturan palang otomatis (kuota kendaraan besar) ----------
  let ruleNoteText = "";

  function fmtCountdown(sec) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m + ":" + String(s).padStart(2, "0");
  }

  function renderRule(r) {
    if (!r) return;
    const enEl = elId("ruleEnabled");
    const winEl = elId("ruleWindow");
    const minEl = elId("ruleMinBig");
    if (enEl && document.activeElement !== enEl) enEl.checked = !!r.enabled;
    if (winEl && document.activeElement !== winEl) winEl.value = r.window_min ?? "";
    if (minEl && document.activeElement !== minEl) minEl.value = r.min_big ?? "";

    const note = elId("ruleNote");
    if (!note) return;
    let text, cls = "rule-note";
    if (!r.enabled) {
      text = "Aturan nonaktif - palang memakai logika lama (deteksi kendaraan besar).";
      cls += " wait";
    } else {
      const big = Number(r.window_big || 0);
      const need = Number(r.min_big || 0);
      const state = r.open ? "PALANG TERBUKA (kuota tercapai)" : "menunggu kuota";
      cls += r.open ? " open" : " wait";
      text = big + "/" + need + " besar - " + state
        + " - reset dalam " + fmtCountdown(r.remaining_s);
      const le = r.last_eval;
      if (le) {
        text += " - jendela lalu: " + (le.big ?? 0) + " besar ("
          + (le.opened ? "buka" : "tutup") + ")";
      }
    }
    if (text !== ruleNoteText) {
      note.textContent = text;
      ruleNoteText = text;
    }
    note.className = cls;
  }

  async function loadRule() {
    try {
      const j = await (await fetch("/api/barrier/rule")).json();
      const cfg = j.config || {};
      const winEl = elId("ruleWindow");
      const minEl = elId("ruleMinBig");
      const enEl = elId("ruleEnabled");
      if (winEl) winEl.value = cfg.window_min ?? "";
      if (minEl) minEl.value = cfg.min_big ?? "";
      if (enEl) enEl.checked = !!cfg.enabled;
      if (j.status) renderRule(j.status);
    } catch (e) { /* non fatal */ }
  }

  async function saveRule() {
    const winEl = elId("ruleWindow");
    const minEl = elId("ruleMinBig");
    const enEl = elId("ruleEnabled");
    const btn = elId("btnRuleSave");
    const body = {
      enabled: enEl ? !!enEl.checked : true,
      window_min: winEl ? Number(winEl.value) : undefined,
      min_big: minEl ? Number(minEl.value) : undefined,
    };
    if (!(body.window_min > 0) || !(body.min_big >= 1)) {
      const note = elId("ruleNote");
      if (note) {
        note.textContent = "Isi jendela waktu (> 0 menit) dan minimal kendaraan besar (>= 1).";
        note.className = "rule-note err";
        ruleNoteText = note.textContent;
      }
      return;
    }
    try {
      const s = await postAction("/api/barrier/rule", body);
      applySnapshot(s);
      if (s.barrier_rule) renderRule(s.barrier_rule);
      flashBtn(btn, "Tersimpan", "Simpan");
    } catch (e) {
      const note = elId("ruleNote");
      if (note) {
        note.textContent = "Gagal simpan: " + e.message;
        note.className = "rule-note err";
        ruleNoteText = note.textContent;
      }
      flashBtn(btn, "Gagal", "Simpan");
    }
  }

  function connectAi() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    try { ws = new WebSocket(`${proto}://${location.host}/ws/ai`); } catch (e) { scheduleWsRetry(); return; }
    ws.onmessage = (evt) => {
      try {
        const s = JSON.parse(evt.data);
        applySnapshot(s);
      } catch (e) { /* ignore */ }
    };
    ws.onclose = () => { ws = null; scheduleWsRetry(); };
    ws.onerror = () => { try { ws.close(); } catch (e) {} };
  }

  function scheduleWsRetry() {
    if (wsRetry) return;
    wsRetry = setTimeout(() => {
      wsRetry = null;
      connectAi();
    }, 3000);
  }

  // ---------- Init ----------
  async function init() {
    attachStreamHandlers();
    await loadCamChoices();
    await loadCamInfo();
    await loadRoi();
    await loadLine();
    await loadEsp();
    await loadRule();
    await loadModels();
    startAiStream();
    connectAi();
  }

  document.getElementById("btnReload").addEventListener("click", () => {
    startAiStream();
  });

  btnRoi.addEventListener("click", toggleRoiEdit);
  btnRoiSave.addEventListener("click", saveRoi);
  btnRoiClear.addEventListener("click", clearRoi);

  btnLine.addEventListener("click", toggleLineEdit);
  btnLineFlip.addEventListener("click", toggleLineFlip);
  btnLineSave.addEventListener("click", saveLine);
  btnLineClear.addEventListener("click", clearLine);

  if (btnResetStats) btnResetStats.addEventListener("click", resetStats);
  if (btnBarrierUp) btnBarrierUp.addEventListener("click", barrierUp);
  if (btnBarrierDown) btnBarrierDown.addEventListener("click", barrierDown);
  if (btnBarrierAuto) btnBarrierAuto.addEventListener("click", () => setBarrierMode("auto"));
  if (btnBarrierManual) btnBarrierManual.addEventListener("click", () => setBarrierMode("manual"));

  const btnEspSave = elId("btnEspSave");
  const btnEspTest = elId("btnEspTest");
  const espIpEl = elId("espIp");
  if (btnEspSave) btnEspSave.addEventListener("click", saveEsp);
  if (btnEspTest) btnEspTest.addEventListener("click", testEsp);
  if (espIpEl) espIpEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saveEsp(); }
  });

  const btnRuleSave = elId("btnRuleSave");
  if (btnRuleSave) btnRuleSave.addEventListener("click", saveRule);
  ["ruleWindow", "ruleMinBig"].forEach((id) => {
    const el = elId(id);
    if (el) el.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); saveRule(); }
    });
  });
  const ruleEnabledEl = elId("ruleEnabled");
  if (ruleEnabledEl) ruleEnabledEl.addEventListener("change", saveRule);

  const btnApplyModel = elId("btnApplyModel");
  if (btnApplyModel) btnApplyModel.addEventListener("click", applyModel);

  aiCanvas.addEventListener("click", (e) => {
    if (roiEdit) {
      roiPoints.push(videoCoordsFromEvent(e));
      drawOverlay(lastSnap || {});
    } else if (lineEdit) {
      if (linePoints.length >= 2) linePoints = [];
      linePoints.push(videoCoordsFromEvent(e));
      drawOverlay(lastSnap || {});
    }
  });

  // ---------- LAN info ----------
  function openInfo() {
    infoBody.innerHTML = "<p>Memuat info akses...</p>";
    modalInfo.classList.add("show");
    fetch("/api/info")
      .then((r) => r.json())
      .then((data) => {
        const lanUrl = data.urls.lan;
        infoBody.innerHTML = `
          <div class="row"><span class="lbl">Nama komputer</span><span class="val">${data.hostname}</span></div>
          <div class="row"><span class="lbl">IP LAN server</span><span class="val">${data.lan_ip}</span></div>
          <div class="row"><span class="lbl">Port</span><span class="val">${data.port}</span></div>
          <div class="hint">
            Perangkat lain di jaringan yang sama dapat membuka dashboard melalui:<br>
            <b style="color:var(--accent-2)">${lanUrl}</b><br><br>
            Pastikan firewall mengizinkan port ${data.port}.
          </div>
          <button class="copy-btn" id="copyLan">Salin URL LAN</button>
        `;
        const copyBtn = document.getElementById("copyLan");
        if (copyBtn) copyBtn.addEventListener("click", () => {
          if (navigator.clipboard) {
            navigator.clipboard.writeText(lanUrl).then(() => {
              copyBtn.textContent = "Tersalin!";
              setTimeout(() => (copyBtn.textContent = "Salin URL LAN"), 1500);
            });
          }
        });
      })
      .catch((e) => {
        infoBody.innerHTML = `<p style="color:var(--red)">Gagal mengambil info: ${e.message}</p>`;
      });
  }
  function closeInfo() { modalInfo.classList.remove("show"); }

  document.getElementById("btnInfo").addEventListener("click", openInfo);
  document.getElementById("btnCloseInfo").addEventListener("click", closeInfo);
  modalInfo.addEventListener("click", (e) => { if (e.target === modalInfo) closeInfo(); });
  document.addEventListener("keyup", (e) => { if (e.key === "Escape") closeInfo(); });

  init();
})();