/* Renders the Soma results page from data/results.json.
   To add a result (for example CERMEP), edit data/results.json only. */
(function () {
  "use strict";

  var REPO = "https://github.com/nivupai/Soma/blob/main/";
  var NS = "http://www.w3.org/2000/svg";
  var EVIDENCE_LABEL = {
    sealed: "Sealed test",
    development: "Development",
    inconclusive: "Inconclusive",
    pending: "Pending"
  };

  function $(id) { return document.getElementById(id); }
  function fmt(v, d) { return v == null ? "–" : Number(v).toFixed(d == null ? 2 : d); }
  function signed(v, d) { return (v > 0 ? "+" : v < 0 ? "−" : "") + fmt(Math.abs(v), d == null ? 3 : d); }
  function href(src) { return /^https?:/.test(src) ? src : REPO + src; }
  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  function el(tag, attrs, text) {
    var n = document.createElementNS(NS, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (text != null) n.textContent = text;
    return n;
  }
  function chip(level) {
    return '<span class="chip ' + esc(level) + '">' + esc(EVIDENCE_LABEL[level] || level) + "</span>";
  }

  /* Tooltip shared by all charts */
  var tip = $("tip");
  function bindTip(node, html) {
    function show(e) {
      tip.innerHTML = html;
      tip.hidden = false;
      var x = Math.min(e.clientX + 14, window.innerWidth - tip.offsetWidth - 12);
      var y = e.clientY + 14;
      if (y + tip.offsetHeight > window.innerHeight - 8) y = e.clientY - tip.offsetHeight - 10;
      tip.style.left = x + "px";
      tip.style.top = y + "px";
    }
    node.addEventListener("mousemove", show);
    node.addEventListener("mouseleave", function () { tip.hidden = true; });
  }

  function renderTiles(data) {
    var html = data.headline.map(function (h) {
      var ci = h.ci95_mm ? "95% CI " + fmt(h.ci95_mm[0]) + "–" + fmt(h.ci95_mm[1]) + " mm" : "No interval reported for the mean";
      return '<article class="tile" data-id="' + esc(h.id) + '">' +
        '<div class="tile-top"><h3>' + esc(h.label) + "</h3>" + chip(h.evidence) + "</div>" +
        '<div class="tile-num">' + fmt(h.value_mm) + "<small>mm</small></div>" +
        '<div class="tile-ci">' + ci + " · bar " + fmt(h.bar_mm, 0) + " mm</div>" +
        '<svg class="gauge" viewBox="0 0 300 34" role="img" aria-label="' + esc(h.label) + " " + fmt(h.value_mm) + " mm against a " + fmt(h.bar_mm, 0) + ' mm bar"></svg>' +
        "<p>" + esc(h.detail) + ' <a href="' + esc(href(h.source)) + '">Source</a></p>' +
        "</article>";
    }).join("");
    $("tiles").innerHTML = html;

    data.headline.forEach(function (h) {
      var svg = document.querySelector('.tile[data-id="' + h.id + '"] svg');
      var max = 3.5, x = function (v) { return 4 + (v / max) * 292; };
      svg.appendChild(el("rect", { x: 4, y: 12, width: 292, height: 4, rx: 2, class: "track" }));
      if (h.ci95_mm) {
        svg.appendChild(el("line", { x1: x(h.ci95_mm[0]), x2: x(h.ci95_mm[1]), y1: 14, y2: 14, class: "ci " + (h.evidence === "sealed" ? "ci-pass" : "ci-dev") }));
      }
      svg.appendChild(el("line", { x1: x(h.bar_mm), x2: x(h.bar_mm), y1: 3, y2: 25, class: "barline" }));
      svg.appendChild(el("circle", { cx: x(h.value_mm), cy: 14, r: 6, class: h.evidence === "sealed" ? "mk-pass" : "mk-dev" }));
      [0, 1, 2, 3].forEach(function (t) {
        svg.appendChild(el("text", { x: x(t), y: 33, class: "tick", "text-anchor": "middle" }, t));
      });
    });

    var used = {};
    data.headline.forEach(function (h) { used[h.evidence] = true; });
    data.studies.forEach(function (s) { used[s.evidence] = true; });
    $("evidence-legend").innerHTML = Object.keys(data.evidence_levels).filter(function (k) { return used[k]; }).map(function (k) {
      return "<div>" + chip(k) + "<span>" + esc(data.evidence_levels[k]) + "</span></div>";
    }).join("");
  }

  /* Horizontal dot-and-interval chart */
  function dotChart(target, rows, opt) {
    var W = 520, rowH = 60, top = 14, left = opt.left || 120, right = 16;
    var H = top + rows.length * rowH + 30;
    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": opt.label });
    var x = function (v) { return left + ((v - opt.min) / (opt.max - opt.min)) * (W - left - right); };

    opt.ticks.forEach(function (t) {
      svg.appendChild(el("line", { x1: x(t), x2: x(t), y1: top, y2: H - 24, class: "grid" }));
      svg.appendChild(el("text", { x: x(t), y: H - 8, class: "tick", "text-anchor": "middle" }, opt.tickFmt ? opt.tickFmt(t) : t));
    });
    if (opt.zero) svg.appendChild(el("line", { x1: x(0), x2: x(0), y1: top, y2: H - 24, class: "zero" }));

    rows.forEach(function (r, i) {
      var cy = top + i * rowH + rowH / 2;
      svg.appendChild(el("text", { x: 0, y: cy + 4, class: "rowlbl" }, r.label));
      if (r.bar != null) {
        svg.appendChild(el("line", { x1: x(r.bar), x2: x(r.bar), y1: cy - 8, y2: cy + 14, class: "barline" }));
        svg.appendChild(el("text", { x: x(r.bar), y: cy + 25, class: "barlbl", "text-anchor": "middle" }, "bar " + r.bar + " mm"));
      }
      if (r.ci) svg.appendChild(el("line", { x1: x(r.ci[0]), x2: x(r.ci[1]), y1: cy, y2: cy, class: "ci " + r.ciClass }));
      svg.appendChild(el("circle", { cx: x(r.value), cy: cy, r: 6, class: r.mkClass }));
      svg.appendChild(el("text", { x: x(r.value), y: cy - 11, class: "vlbl", "text-anchor": "middle" }, r.valueText));
      var hit = el("rect", { x: 0, y: cy - rowH / 2, width: W, height: rowH, class: "hit" });
      bindTip(hit, r.tip);
      svg.appendChild(hit);
    });
    $(target).appendChild(svg);
  }

  function renderSealed(data) {
    var t = data.sealed_test;
    $("sealed-sub").innerHTML = esc(t.dataset) + ". " + t.evaluable + " of " + t.requested +
      " cases were evaluable. The protocol was signed before any case was scored. Label: <strong>" + esc(t.readiness) + "</strong>. " + esc(t.readiness_reason);

    dotChart("chart-bars", t.boundaries.map(function (b) {
      var cls = b.passes ? "pass" : "miss";
      return {
        label: b.label, value: b.mean_abs_mm, ci: b.ci95_mm, bar: b.bar_mm,
        mkClass: "mk-" + cls, ciClass: "ci-" + cls,
        valueText: fmt(b.mean_abs_mm) + (b.passes ? " ✓" : " ✗ misses"),
        tip: "<strong>" + esc(b.label) + "</strong><br>" + fmt(b.mean_abs_mm) + " mm (95% CI " + fmt(b.ci95_mm[0]) + "–" + fmt(b.ci95_mm[1]) +
          ")<br>Bar " + b.bar_mm + " mm · HD95 " + fmt(b.hd95_mm) + " mm (bar " + b.hd95_bar_mm + ")<br>" + (b.passes ? "Meets the bar" : "Misses the bar")
      };
    }), { min: 0, max: 3.5, ticks: [0, 1, 2, 3], label: "Mean surface error per boundary against its bar", tickFmt: function (v) { return v + " mm"; } });

    var c = t.by_centre, bars = {};
    t.boundaries.forEach(function (b) { bars[b.id] = b; });
    var head = "<thead><tr><th>Surface</th>" + c.centres.map(function (k, i) { return "<th>Centre " + esc(k) + " <span>(" + c.n[i] + ")</span></th>"; }).join("") + "</tr></thead>";
    var body = "<tbody>" + t.boundaries.map(function (b) {
      return "<tr><td>" + esc(b.label) + "</td>" + c[b.id].map(function (v) {
        var miss = v > b.bar_mm;
        return '<td class="' + (miss ? "miss" : "") + '">' + fmt(v) + (miss ? " ✗" : "") + "</td>";
      }).join("") + "</tr>";
    }).join("") + "</tbody>";
    $("table-centre").innerHTML = head + body;
    $("sealed-note").innerHTML = "✗ marks a centre above its bar. Skull thickness error " + signed(t.thickness_error_mm, 2) +
      " mm (95% CI " + signed(t.thickness_ci95_mm[0], 2) + " to " + signed(t.thickness_ci95_mm[1], 2) + "), so thickness is unbiased. " +
      '<a href="' + esc(href(t.source)) + '">Aggregate data</a>';
  }

  function renderInner(data) {
    var m = data.inner_skull_models;
    var chosen = m.models.filter(function (x) { return x.chosen; })[0];
    $("inner-sub").innerHTML = "The learned correction is the newest part of the method. These are " + chip(m.evidence) +
      " results: " + esc(m.dataset) + ". The independent test of the chosen model is still to come.";

    dotChart("chart-delta", m.models.filter(function (x) { return x.delta_mm != null; }).map(function (x) {
      return {
        label: x.label.replace(" (average)", ""), value: x.delta_mm, ci: x.delta_ci95_mm,
        mkClass: "mk-dev", ciClass: "ci-dev",
        valueText: signed(x.delta_mm) + (x.chosen ? " chosen" : ""),
        tip: "<strong>" + esc(x.label) + "</strong><br>" + fmt(x.mean_abs_mm) + " mm mean<br>Change " + signed(x.delta_mm) +
          " mm (95% CI " + signed(x.delta_ci95_mm[0]) + " to " + signed(x.delta_ci95_mm[1]) + ")" + (x.note ? "<br>" + esc(x.note) : "")
      };
    }), { min: -0.16, max: 0.08, ticks: [-0.15, -0.1, -0.05, 0, 0.05], zero: true, left: 150, label: "Change in inner-skull error against v3.2", tickFmt: function (v) { return v === 0 ? "0" : signed(v, 2); } });

    var rows = m.models.map(function (x) {
      return '<tr class="' + (x.chosen ? "chosen" : "") + '"><td>' + esc(x.label) + "</td><td>" + fmt(x.mean_abs_mm) + "</td><td>" + fmt(x.median_mm) +
        "</td><td>" + fmt(x.hd95_mm) + "</td></tr>";
    }).concat(m.followups.map(function (f) {
      return "<tr><td>" + esc(f.label) + "</td><td>" + fmt(f.mean_abs_mm) + "</td><td>–</td><td>–</td></tr>";
    }));
    $("table-models").innerHTML = "<thead><tr><th>Model</th><th>Mean</th><th>Median</th><th>HD95</th></tr></thead><tbody>" + rows.join("") + "</tbody>";
    $("inner-note").innerHTML = "The hybrid scores lowest, but its gain over the chosen model comes almost entirely from one centre, where the interval crosses zero, so the simpler " +
      esc(chosen.label.toLowerCase()) + " model is carried forward. " + esc(m.worst_cases_note) + ' <a href="' + esc(href(m.source)) + '">Write-up</a>';
  }

  function renderRecord(data) {
    $("record-list").innerHTML = data.studies.map(function (s) {
      return '<li class="' + (s.evidence === "pending" ? "is-pending" : "") + '">' +
        '<div class="rec-meta">' + chip(s.evidence) + '<span class="rec-out">' + esc(s.outcome) + "</span></div>" +
        '<div class="rec-body"><h3>' + esc(s.title) + '</h3><div class="ds">' + esc(s.dataset) + "</div><p>" + esc(s.summary) +
        ' <a href="' + esc(href(s.source)) + '">Details</a></p></div></li>';
    }).join("");
  }

  function render(data) {
    $("status-note").textContent = data.status_note;
    $("updated").textContent = data.updated;
    $("license").textContent = data.license ? "License: " + data.license : "License to be decided";
    renderTiles(data);
    renderSealed(data);
    renderInner(data);
    renderRecord(data);
    $("scope-list").innerHTML = data.scope.map(function (s) { return "<li>" + esc(s) + "</li>"; }).join("");
  }

  function fail(msg) {
    $("status-note").textContent = "Results could not be loaded (" + msg + "). Serve this folder over HTTP, for example: python -m http.server -d site";
  }

  if (window.SOMA_RESULTS) {
    render(window.SOMA_RESULTS);
  } else {
    fetch("data/results.json", { cache: "no-cache" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(render)
      .catch(function (e) { fail(e.message); });
  }
})();
