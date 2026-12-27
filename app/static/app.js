/* Live timers for the employee dashboard and admin dashboard.
   The server is the source of truth; the browser only ticks between refreshes. */
(function () {
  function pad(n) { return String(n).padStart(2, "0"); }
  function fmtHMS(totalSec) {
    totalSec = Math.max(0, Math.floor(totalSec));
    return pad(Math.floor(totalSec / 3600)) + ":" + pad(Math.floor((totalSec % 3600) / 60)) + ":" + pad(totalSec % 60);
  }
  function hm(min) { min = Math.max(0, Math.floor(min)); return Math.floor(min / 60) + "h " + pad(min % 60) + "m"; }

  var root = document.getElementById("live");
  if (!root) return;
  var endpoint = root.dataset.endpoint;
  var state = null, fetchedAt = 0;

  function secondsSince(hms, serverTime) {
    // both are "HH:MM:SS" on the same local day (server-provided)
    var a = hms.split(":").map(Number), b = serverTime.split(" ")[1].split(":").map(Number);
    return (b[0] * 3600 + b[1] * 60 + b[2]) - (a[0] * 3600 + a[1] * 60 + a[2]);
  }

  function render() {
    if (!state) return;
    var elapsed = (Date.now() - fetchedAt) / 1000;
    var workEl = document.getElementById("work-timer");
    var breakEl = document.getElementById("break-timer");
    var clockEl = document.getElementById("server-clock");
    if (clockEl) {
      var t = state.server_time.split(" ")[1].split(":").map(Number);
      clockEl.textContent = fmtHMS(t[0] * 3600 + t[1] * 60 + t[2] + elapsed);
    }
    if (workEl) {
      if (state.clock_in && !state.clock_out && state.is_workday && state.scheduled_start) {
        // Paid time = time inside the scheduled shift only. The server value is exact at server_time;
        // tick locally only while the clock is inside the shift window and not on break.
        var sinceStart = secondsSince(state.scheduled_start + ":00", state.server_time);
        var sinceEnd = secondsSince(state.scheduled_end + ":00", state.server_time);
        var tick = 0;
        if (!state.on_break) {
          var from = Math.max(0, -sinceStart);           // seconds until the shift starts (0 if started)
          var to = Math.max(0, -sinceEnd);               // seconds until the shift ends
          tick = Math.max(0, Math.min(elapsed, to) - from);
        }
        workEl.textContent = fmtHMS(state.paid_work_seconds + tick);
      } else if (state.clock_in && !state.clock_out) {
        var spanSec = secondsSince(state.clock_in, state.server_time) + elapsed;
        var breakSec = state.break.total * 60;
        if (state.on_break && state.open_break_started) {
          // open break: server already counted it up to server_time; add local elapsed
          breakSec += elapsed;
        }
        workEl.textContent = fmtHMS(spanSec - breakSec);
      } else if (state.clock_in && state.clock_out) {
        workEl.textContent = fmtHMS((state.is_workday ? state.paid_work_minutes : state.net_work_minutes) * 60);
      } else {
        workEl.textContent = "00:00:00";
      }
    }
    // Paid-hours breakdown (regular paid work + paid break = total paid, capped by what the day can still pay)
    var pReg = document.getElementById("p-regular");
    if (pReg && state.paid) {
      var P = state.paid, regSec, pbSec;
      if (P.open && state.is_workday && state.scheduled_start) {
        var sStart = secondsSince(state.scheduled_start + ":00", state.server_time);
        var sEnd = secondsSince(state.scheduled_end + ":00", state.server_time);
        var from = Math.max(0, -sStart), to = Math.max(0, -sEnd);
        var inShift = Math.max(0, Math.min(elapsed, to) - from);   // local seconds elapsed inside the shift window
        regSec = P.regular_seconds + (state.on_break ? 0 : inShift);
        pbSec = Math.min(P.paid_break_allowance_seconds, P.paid_break_seconds + (state.on_break ? inShift : 0));
        var totSec = Math.min(regSec + pbSec, P.cap_seconds);
        pbSec = Math.min(pbSec, totSec); regSec = totSec - pbSec;
        pReg.textContent = hm(regSec / 60);
        document.getElementById("p-break").textContent = hm(pbSec / 60);
        document.getElementById("p-total").textContent = hm(totSec / 60);
      } else {
        pReg.textContent = hm(P.regular_minutes);
        document.getElementById("p-break").textContent = hm(P.paid_break_minutes);
        document.getElementById("p-total").textContent = hm(P.total_minutes);
      }
    }
    if (breakEl) {
      var total = state.break.total * 60 + (state.on_break ? elapsed : 0);
      breakEl.textContent = fmtHMS(total);
      var totalMin = Math.floor(total / 60);
      var paidA = state.break.paid_allowance, allow = state.break.allowance;
      var paid = Math.min(totalMin, paidA), unpaid = Math.max(0, totalMin - paidA);
      var over = Math.max(0, totalMin - allow), remaining = Math.max(0, allow - totalMin);
      var set = function (id, v) { var e = document.getElementById(id); if (e) e.textContent = v; };
      set("b-total", hm(totalMin)); set("b-paid", hm(paid)); set("b-unpaid", hm(unpaid));
      set("b-over", hm(over)); set("b-remaining", hm(remaining));
      var bar = document.getElementById("b-bar");
      if (bar) {
        var pct = Math.min(100, totalMin / allow * 100);
        bar.style.width = pct + "%";
        bar.className = over > 0 ? "bad" : (unpaid > 0 ? "warn" : "");
      }
    }
  }

  var offline = false;
  function setOffline(flag) {
    var n = document.getElementById("offline-note");
    if (n) n.style.display = flag ? "" : "none";
    if (offline && !flag) { location.reload(); }   // server is back: reload so every figure is recomputed from stored data
    offline = flag;
  }
  function refresh() {
    fetch(endpoint, { credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) { if (r.status === 401) { location.href = "/login"; } if (!r.ok) throw new Error("bad"); return r.json(); })
      .then(function (data) {
        var prevStatus = state && state.status;
        setOffline(false);
        state = data; fetchedAt = Date.now();
        if (prevStatus && prevStatus !== data.status) { location.reload(); return; }
        render();
      }).catch(function () { setOffline(true); /* keep ticking from last known state; saved data is safe on the server */ });
  }

  refresh();
  setInterval(render, 1000);
  setInterval(refresh, 30000);
  setInterval(function () { if (offline) refresh(); }, 10000);   // retry faster while the server is unreachable
})();
