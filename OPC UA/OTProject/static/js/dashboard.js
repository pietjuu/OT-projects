(() => {
  "use strict";

  const POLL_INTERVAL_MS = 500;
  const EVENTS_INTERVAL_MS = 1000;
  const HISTORY_INTERVAL_MS = 5000;

  // Tankgeometrie (moet overeenkomen met de SVG in dashboard.html)
  const TANK_TOP_Y = 103;
  const TANK_HEIGHT = 214;

  const $ = (id) => document.getElementById(id);
  const els = {
    stateBadge: $("stateBadge"),
    connIndicator: $("connIndicator"),
    connLabel: $("connLabel"),
    clock: $("clock"),
    estopBanner: $("estopBanner"),
    estopReset: $("estopReset"),
    toast: $("toast"),
    tankFluid: $("tankFluid"),
    tankReadout: $("tankReadout"),
    fillLine: $("fillLine"),
    fillLabel: $("fillLabel"),
    drainLine: $("drainLine"),
    drainLabel: $("drainLabel"),
    inletSymbol: $("inletSymbol"),
    outletSymbol: $("outletSymbol"),
    mixerSymbol: $("mixerSymbol"),
    pumpSymbol: $("pumpSymbol"),
    pipesIn: ["pipeIn1", "pipeIn2", "pipeIn3"].map($),
    pipesOut: ["pipeOut1", "pipeOut2", "pipeOut3", "pipeOut4"].map($),
    steps: $("steps"),
    stepTime: $("stepTime"),
    batchProgress: $("batchProgress"),
    batchTotal: $("batchTotal"),
    batchCount: $("batchCount"),
    batchStart: $("batchStart"),
    batchStop: $("batchStop"),
    pumpToggle: $("pumpToggle"),
    pumpSub: $("pumpSub"),
    mixerToggle: $("mixerToggle"),
    mixerSub: $("mixerSub"),
    alarmHigh: $("alarmHigh"),
    alarmLow: $("alarmLow"),
    alarmEstop: $("alarmEstop"),
    ilInlet: $("ilInlet"),
    ilPump: $("ilPump"),
    ioButton: $("ioButton"),
    ioButtonCount: $("ioButtonCount"),
    ioLight: $("ioLight"),
    ioLightPattern: $("ioLightPattern"),
    ioScan: $("ioScan"),
    ioScanCount: $("ioScanCount"),
    settingsForm: $("settingsForm"),
    eventList: $("eventList"),
    hardwareBadge: $("hardwareBadge"),
    plcEndpoint: $("plcEndpoint"),
    lastUpdate: $("lastUpdate"),
  };

  const valveBlocks = {};
  document.querySelectorAll("[data-valve-block]").forEach((block) => {
    valveBlocks[block.dataset.valveBlock] = {
      slider: block.querySelector("[data-role=slider]"),
      sp: block.querySelector("[data-role=sp]"),
      pos: block.querySelector("[data-role=pos]"),
      buttons: block.querySelectorAll("[data-angle]"),
      dragging: false,
    };
  });

  let lastStatus = null;
  let settingsDirty = false;
  let chart = null;

  // ---------- Klok ----------
  function updateClock() {
    els.clock.textContent = new Date().toLocaleTimeString("nl-BE", { hour12: false });
  }
  setInterval(updateClock, 1000);
  updateClock();

  // ---------- Meldingen ----------
  let toastTimer = null;
  function toast(message, kind = "info") {
    els.toast.textContent = message;
    els.toast.dataset.kind = kind;
    els.toast.classList.add("visible");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.remove("visible"), 4000);
  }

  // ---------- Verbindingsstatus ----------
  function setConnState(state) {
    els.connIndicator.dataset.state = state;
    els.connLabel.textContent =
      state === "online" ? "PLC verbonden" : state === "offline" ? "PLC niet bereikbaar" : "verbinden…";
    if (state !== "online") {
      setManualEnabled(false);
      setBatchEnabled(false, false);
      els.stateBadge.dataset.state = "UNKNOWN";
      els.stateBadge.textContent = "—";
    }
  }

  function setManualEnabled(enabled) {
    Object.values(valveBlocks).forEach((v) => {
      v.slider.disabled = !enabled;
      v.buttons.forEach((b) => (b.disabled = !enabled));
    });
    els.pumpToggle.disabled = !enabled;
    els.mixerToggle.disabled = !enabled;
  }

  function setBatchEnabled(canStart, canStop) {
    els.batchStart.disabled = !canStart;
    els.batchCount.disabled = !canStart;
    els.batchStop.disabled = !canStop;
  }

  // ---------- Commando's ----------
  async function sendCommand(url, body = {}) {
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        toast(data.fout || `HTTP ${res.status}`, "error");
      } else if (data.resultaat) {
        toast(`PLC: ${data.resultaat}`, "ok");
      }
      pollStatus();
      setTimeout(pollEvents, 300);
      return res.ok;
    } catch (err) {
      toast("Kon commando niet versturen", "error");
      console.error(err);
      return false;
    }
  }

  // ---------- UI bijwerken ----------
  const levelToY = (pct) => TANK_TOP_Y + TANK_HEIGHT * (1 - Math.max(0, Math.min(100, pct)) / 100);
  const deg = (v) => `${Math.round(v)}°`;

  function placeLevelLine(line, label, pct) {
    const y = levelToY(pct).toFixed(1);
    line.setAttribute("y1", y);
    line.setAttribute("y2", y);
    label.setAttribute("y", (Number(y) + 3).toFixed(1));
    label.textContent = `${label.id === "fillLabel" ? "vul" : "leeg"} ${Math.round(pct)}%`;
  }

  function onOff(command, running, blocked) {
    if (command && running) return "commando AAN · draait";
    if (command && blocked) return "commando AAN · geblokkeerd!";
    if (command) return "commando AAN · start…";
    if (running) return "commando UIT · stopt…";
    return "commando UIT · stil";
  }

  function applyStatus(s) {
    lastStatus = s;
    const manual = s.toestand === "MANUAL";
    const auto = ["FILLING", "MIXING", "DRAINING"].includes(s.toestand);
    const estop = s.toestand === "EMERGENCY_STOP";

    // Toestand
    els.stateBadge.dataset.state = s.toestand;
    els.stateBadge.textContent = s.toestand.replace("_", " ");
    els.estopBanner.classList.toggle("active", estop);
    els.estopReset.disabled = s.knop_ingedrukt;
    setManualEnabled(manual);
    setBatchEnabled(manual, auto);

    // Tank
    const fluidY = levelToY(s.niveau);
    els.tankFluid.setAttribute("y", fluidY.toFixed(1));
    els.tankFluid.setAttribute("height", (TANK_TOP_Y + TANK_HEIGHT - fluidY).toFixed(1));
    els.tankReadout.textContent = `${s.niveau.toFixed(1)}%`;
    placeLevelLine(els.fillLine, els.fillLabel, s.vul_niveau);
    placeLevelLine(els.drainLine, els.drainLabel, s.leeg_niveau);

    // Kleppen
    for (const [name, v] of Object.entries(valveBlocks)) {
      const sp = s[`${name}_setpoint`];
      const pos = s[`${name}_positie`];
      if (!v.dragging) {
        v.slider.value = sp;
        v.sp.textContent = deg(sp);
      }
      v.pos.textContent = deg(pos);
    }
    const inletFlow = s.toevoer_positie > 5;
    const outletFlow = s.afvoer_positie > 5;
    els.inletSymbol.classList.toggle("open", inletFlow);
    els.inletSymbol.classList.toggle("blocked", s.toevoer_geblokkeerd);
    els.outletSymbol.classList.toggle("open", outletFlow);
    els.pipesIn.forEach((p) => p.classList.toggle("flowing", inletFlow));
    els.pipesOut.forEach((p) => p.classList.toggle("flowing", outletFlow));
    els.pipesOut.forEach((p) => p.classList.toggle("fast", outletFlow && s.pomp_aan));

    // Pomp + menger: commando vs terugmelding
    els.pumpToggle.dataset.state = s.pomp_commando ? "on" : "off";
    els.pumpToggle.classList.toggle("mismatch", s.pomp_commando !== s.pomp_aan);
    els.pumpSub.textContent = onOff(s.pomp_commando, s.pomp_aan, s.pomp_geblokkeerd);
    els.pumpSymbol.classList.toggle("running", s.pomp_aan);
    els.mixerToggle.dataset.state = s.menger_commando ? "on" : "off";
    els.mixerSub.textContent = onOff(s.menger_commando, s.menger_aan, false);
    els.mixerSymbol.classList.toggle("running", s.menger_aan);

    // Batch
    els.steps.querySelectorAll("li").forEach((li) => {
      li.dataset.active = String(li.dataset.step === s.toestand);
    });
    els.stepTime.textContent = `${s.stap_tijd.toFixed(1)} s (${s.toestand})`;
    els.batchProgress.textContent = `${s.batch_klaar} / ${s.batch_doel === 0 ? "∞" : s.batch_doel}`;
    els.batchTotal.textContent = s.batch_totaal;

    // Alarmen + interlocks
    els.alarmHigh.dataset.active = String(s.alarm_hoog);
    els.alarmLow.dataset.active = String(s.alarm_laag);
    els.alarmEstop.dataset.active = String(s.noodstop);
    els.ilInlet.dataset.active = String(s.toevoer_geblokkeerd);
    els.ilPump.dataset.active = String(s.pomp_geblokkeerd && s.pomp_commando);

    // Fysieke I/O
    els.ioButton.classList.toggle("on", s.knop_ingedrukt);
    els.ioButtonCount.textContent = `(${s.knop_teller}×)`;
    els.ioLight.classList.toggle("on", s.lamp_aan);
    els.ioLightPattern.textContent = s.lamp_patroon;
    els.ioScan.classList.toggle("on", s.scan_teller % 2 === 0);
    els.ioScanCount.textContent = `#${s.scan_teller}`;

    // Instellingen (niet overschrijven terwijl de gebruiker typt)
    if (!settingsDirty) {
      for (const input of els.settingsForm.querySelectorAll("input")) {
        input.value = s[input.name];
      }
    }

    // Voettekst
    els.hardwareBadge.textContent = `hardware: ${s.hardware ? "Raspberry Pi" : "simulatie"}`;
    els.plcEndpoint.textContent = s.plc;
    els.lastUpdate.textContent = new Date(s.tijdstip * 1000).toLocaleTimeString("nl-BE");
  }

  // ---------- Pollen ----------
  let polling = false;
  async function pollStatus() {
    if (polling) return;
    polling = true;
    try {
      const res = await fetch("api/status/");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      applyStatus(await res.json());
      setConnState("online");
    } catch (err) {
      setConnState("offline");
    } finally {
      polling = false;
    }
  }

  let lastEventKey = "";
  async function pollEvents() {
    try {
      const res = await fetch("api/events/");
      if (!res.ok) return;
      const { events } = await res.json();
      const key = events.length ? `${events.length}-${events[events.length - 1].tijdstip}` : "";
      if (key === lastEventKey) return;
      lastEventKey = key;
      els.eventList.replaceChildren(
        ...events
          .slice(-40)
          .reverse()
          .map((e) => {
            const li = document.createElement("li");
            li.dataset.severity = e.ernst >= 700 ? "alarm" : e.ernst >= 400 ? "warning" : "info";
            const time = document.createElement("time");
            time.textContent = new Date(e.tijdstip * 1000).toLocaleTimeString("nl-BE", { hour12: false });
            const src = document.createElement("span");
            src.className = "event-source";
            src.textContent = e.bron;
            const msg = document.createElement("span");
            msg.textContent = e.bericht;
            li.append(time, src, msg);
            return li;
          })
      );
      if (!events.length) {
        const li = document.createElement("li");
        li.className = "event-empty";
        li.textContent = "Nog geen events ontvangen.";
        els.eventList.append(li);
      }
    } catch (err) {
      /* volgende poging */
    }
  }

  // ---------- Bediening: kleppen ----------
  for (const [name, v] of Object.entries(valveBlocks)) {
    const send = (hoek) => sendCommand("api/valve/", { klep: name, hoek: Number(hoek) });
    v.slider.addEventListener("input", () => {
      v.dragging = true;
      v.sp.textContent = deg(v.slider.value);
    });
    v.slider.addEventListener("change", async () => {
      await send(v.slider.value);
      v.dragging = false;
    });
    v.buttons.forEach((btn) =>
      btn.addEventListener("click", () => {
        v.slider.value = btn.dataset.angle;
        v.sp.textContent = deg(btn.dataset.angle);
        send(btn.dataset.angle);
      })
    );
  }

  // ---------- Bediening: pomp, menger ----------
  els.pumpToggle.addEventListener("click", () =>
    sendCommand("api/pump/", { aan: els.pumpToggle.dataset.state !== "on" })
  );
  els.mixerToggle.addEventListener("click", () =>
    sendCommand("api/mixer/", { aan: els.mixerToggle.dataset.state !== "on" })
  );

  // ---------- Batch + noodstop ----------
  els.batchStart.addEventListener("click", () => {
    const aantal = Math.max(0, Math.floor(Number(els.batchCount.value) || 0));
    sendCommand("api/batch/start/", { aantal });
  });
  els.batchStop.addEventListener("click", () => sendCommand("api/batch/stop/"));
  els.estopReset.addEventListener("click", () => sendCommand("api/estop/reset/"));

  // ---------- Instellingen ----------
  els.settingsForm.addEventListener("input", () => (settingsDirty = true));
  els.settingsForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = {};
    for (const input of els.settingsForm.querySelectorAll("input")) {
      if (input.value !== "" && lastStatus && Number(input.value) !== lastStatus[input.name]) {
        body[input.name] = Number(input.value);
      }
    }
    settingsDirty = false;
    if (Object.keys(body).length === 0) {
      toast("Geen wijzigingen", "info");
      return;
    }
    if (await sendCommand("api/settings/", body)) {
      toast("Instellingen verstuurd — de PLC valideert ze (zie gebeurtenissen)", "ok");
    }
  });

  // ---------- Trendgrafiek ----------
  function initChart() {
    if (typeof Chart === "undefined") {
      $("chartMissing").hidden = false;
      $("trendChart").hidden = true;
      return;
    }
    chart = new Chart($("trendChart").getContext("2d"), {
      type: "line",
      data: {
        labels: [],
        datasets: [
          {
            label: "Niveau (%)",
            data: [],
            borderColor: "#4fd1ff",
            backgroundColor: "rgba(79, 209, 255, 0.08)",
            borderWidth: 2,
            pointRadius: 0,
            tension: 0.25,
            fill: true,
          },
        ],
      },
      options: {
        responsive: true,
        animation: false,
        scales: {
          x: { ticks: { color: "#7c8894", maxTicksLimit: 6 }, grid: { color: "#1e262f" } },
          y: { min: 0, max: 100, ticks: { color: "#7c8894" }, grid: { color: "#1e262f" } },
        },
        plugins: { legend: { display: false } },
      },
    });
  }

  async function pollHistory() {
    if (!chart) return;
    try {
      const res = await fetch("api/history/");
      if (!res.ok) return;
      const { geschiedenis } = await res.json();
      chart.data.labels = geschiedenis.map((s) =>
        new Date(s.tijdstip * 1000).toLocaleTimeString("nl-BE", { hour12: false })
      );
      chart.data.datasets[0].data = geschiedenis.map((s) => s.niveau);
      chart.update();
    } catch (err) {
      /* volgende poging */
    }
  }

  // ---------- Start ----------
  setConnState("connecting");
  initChart();
  pollStatus();
  pollEvents();
  pollHistory();
  setInterval(pollStatus, POLL_INTERVAL_MS);
  setInterval(pollEvents, EVENTS_INTERVAL_MS);
  setInterval(pollHistory, HISTORY_INTERVAL_MS);
})();
