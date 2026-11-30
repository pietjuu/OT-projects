(() => {
  "use strict";

  const POLL_INTERVAL_MS = 1000;
  const HISTORY_INTERVAL_MS = 5000;

  const els = {
    connIndicator: document.getElementById("connIndicator"),
    connLabel: document.getElementById("connLabel"),
    clock: document.getElementById("clock"),
    estopBanner: document.getElementById("estopBanner"),
    tankFluid: document.getElementById("tankFluid"),
    tankReadout: document.getElementById("tankReadout"),
    valveSlider: document.getElementById("valveSlider"),
    valveReadout: document.getElementById("valveReadout"),
    valveSymbol: document.getElementById("valveSymbol"),
    pumpToggle: document.getElementById("pumpToggle"),
    pumpToggleLabel: document.getElementById("pumpToggleLabel"),
    pumpReadout: document.getElementById("pumpReadout"),
    pumpSymbol: document.getElementById("pumpSymbol"),
    pipeIn: document.getElementById("pipeIn"),
    pipeInAfterValve: document.getElementById("pipeInAfterValve"),
    pipeDown: document.getElementById("pipeDown"),
    pipeOut: document.getElementById("pipeOut"),
    pipeOutAfterPump: document.getElementById("pipeOutAfterPump"),
    alarmHigh: document.getElementById("alarmHigh"),
    alarmLow: document.getElementById("alarmLow"),
    alarmEstop: document.getElementById("alarmEstop"),
    hardwareBadge: document.getElementById("hardwareBadge"),
    plcEndpoint: document.getElementById("plcEndpoint"),
    lastUpdate: document.getElementById("lastUpdate"),
  };

  // Tankgeometrie (moet overeenkomen met de SVG in dashboard.html)
  const TANK_TOP_Y = 103;
  const TANK_HEIGHT = 214;

  let sliderBeingDragged = false;
  let chart = null;

  // ---------- Klok ----------
  function updateClock() {
    const now = new Date();
    els.clock.textContent = now.toLocaleTimeString("nl-BE", { hour12: false });
  }
  setInterval(updateClock, 1000);
  updateClock();

  // ---------- Verbindingsstatus ----------
  function setConnState(state) {
    els.connIndicator.dataset.state = state;
    els.connLabel.textContent =
      state === "online" ? "PLC verbonden" : state === "offline" ? "PLC niet bereikbaar" : "verbinden…";
    if (state !== "online") setControlsEnabled(false);
  }

  // Bediening uitschakelen als de PLC weg is of de noodstop actief is
  function setControlsEnabled(enabled) {
    els.valveSlider.disabled = !enabled;
    els.pumpToggle.disabled = !enabled;
    document.querySelectorAll("[data-valve]").forEach((btn) => (btn.disabled = !enabled));
  }

  // Commando naar de HMI-API sturen en meteen de status verversen
  async function sendCommand(url, body) {
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        console.warn(`Commando geweigerd (HTTP ${res.status}):`, data.fout || res.statusText);
      }
    } catch (err) {
      console.error("Kon commando niet versturen:", err);
    }
    pollStatus();
  }

  // ---------- UI bijwerken op basis van statusdata ----------
  function applyStatus(status) {
    // Tankniveau (SVG-vloeistof)
    const niveau = Math.max(0, Math.min(100, status.niveau));
    const fluidHeight = (niveau / 100) * TANK_HEIGHT;
    const fluidY = TANK_TOP_Y + (TANK_HEIGHT - fluidHeight);
    els.tankFluid.setAttribute("y", fluidY.toFixed(1));
    els.tankFluid.setAttribute("height", fluidHeight.toFixed(1));
    els.tankReadout.textContent = `${niveau.toFixed(1)}%`;

    // Klep
    if (!sliderBeingDragged) {
      els.valveSlider.value = status.klep_hoek;
    }
    els.valveReadout.textContent = `${status.klep_hoek.toFixed(0)}°`;
    const valveOpenFraction = status.klep_hoek / 180;
    els.valveSymbol.classList.toggle("open", status.klep_hoek > 10);
    const flowing = status.klep_hoek > 10;
    [els.pipeIn, els.pipeInAfterValve, els.pipeDown].forEach((p) =>
      p.classList.toggle("flowing", flowing)
    );

    // Pomp
    els.pumpToggle.dataset.state = status.pomp_aan ? "on" : "off";
    els.pumpToggleLabel.textContent = status.pomp_aan ? "Pomp uitschakelen" : "Pomp inschakelen";
    els.pumpReadout.textContent = status.pomp_aan ? "AAN" : "UIT";
    els.pumpSymbol.classList.toggle("running", status.pomp_aan);
    [els.pipeOut, els.pipeOutAfterPump].forEach((p) =>
      p.classList.toggle("flowing", status.pomp_aan)
    );

    // Alarmen
    els.alarmHigh.dataset.active = String(status.alarm_hoog);
    els.alarmLow.dataset.active = String(status.alarm_laag);
    els.alarmEstop.dataset.active = String(status.noodstop);
    els.estopBanner.classList.toggle("active", status.noodstop);
    setControlsEnabled(!status.noodstop);

    // Voettekst
    els.hardwareBadge.textContent = `hardware: ${status.hardware ? "actief" : "simulatie (geen Pi gedetecteerd)"}`;
    els.plcEndpoint.textContent = status.plc;
    els.lastUpdate.textContent = new Date(status.tijdstip * 1000).toLocaleTimeString("nl-BE");
  }

  // ---------- Status pollen ----------
  async function pollStatus() {
    try {
      const res = await fetch("api/status/");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const status = await res.json();
      applyStatus(status);
      setConnState("online");
    } catch (err) {
      setConnState("offline");
      console.error("Kon status niet ophalen:", err);
    }
  }

  // ---------- Bediening: klep ----------
  function sendValve(hoek) {
    return sendCommand("api/valve/", { hoek: Number(hoek) });
  }

  els.valveSlider.addEventListener("input", () => {
    sliderBeingDragged = true;
    els.valveReadout.textContent = `${els.valveSlider.value}°`;
  });
  els.valveSlider.addEventListener("change", () => {
    sendValve(els.valveSlider.value);
    sliderBeingDragged = false;
  });

  document.querySelectorAll("[data-valve]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const hoek = btn.dataset.valve;
      els.valveSlider.value = hoek;
      els.valveReadout.textContent = `${hoek}°`;
      sendValve(hoek);
    });
  });

  // ---------- Bediening: pomp ----------
  els.pumpToggle.addEventListener("click", () => {
    const nieuweStaat = els.pumpToggle.dataset.state !== "on";
    sendCommand("api/pump/", { aan: nieuweStaat });
  });

  // ---------- Trendgrafiek ----------
  function initChart() {
    const ctx = document.getElementById("trendChart").getContext("2d");
    chart = new Chart(ctx, {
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
          y: {
            min: 0,
            max: 100,
            ticks: { color: "#7c8894" },
            grid: { color: "#1e262f" },
          },
        },
        plugins: { legend: { display: false } },
      },
    });
  }

  async function pollHistory() {
    try {
      const res = await fetch("api/history/");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const { geschiedenis } = await res.json();
      const laatste = geschiedenis.slice(-600); // laatste ~10 min bij 1 sample/seconde
      chart.data.labels = laatste.map((s) =>
        new Date(s.tijdstip * 1000).toLocaleTimeString("nl-BE", { hour12: false })
      );
      chart.data.datasets[0].data = laatste.map((s) => s.niveau);
      chart.update();
    } catch (err) {
      console.error("Kon geschiedenis niet ophalen:", err);
    }
  }

  // ---------- Start ----------
  initChart();
  pollStatus();
  pollHistory();
  setInterval(pollStatus, POLL_INTERVAL_MS);
  setInterval(pollHistory, HISTORY_INTERVAL_MS);
})();