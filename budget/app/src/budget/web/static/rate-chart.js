// Odczyt wykresu stóp (M41 E5): pionowa linia, data i ostatnie notowania do tej daty.
// Nasłuchy na `document`, raz na okno — działają po podmianie htmx i po hx-boost.
(function () {
  if (window.__rateChart) return;
  window.__rateChart = true;

  function read(svg, x) {  // x w układzie viewBox; null = stan spoczynkowy (koniec zakresu)
    var d = JSON.parse(svg.dataset.rates), card = svg.closest("section");
    var part = x === null ? 1 : Math.min(Math.max((x - d.left) / (d.right - d.left), 0), 1);
    var day = Math.round(part * d.span);
    var iso = new Date(Date.parse(d.start) + day * 864e5).toISOString().slice(0, 10);
    card.querySelector(".rate-day").textContent = iso.split("-").reverse().join(".");
    card.querySelectorAll(".rate-value").forEach(function (el, i) {
      var found = "—";
      d.series[i].forEach(function (q) { if (q[0] <= day) found = q[1] + "%"; });
      el.textContent = found;
    });
    var line = svg.querySelector(".rate-cursor"), at = d.left + day / d.span * (d.right - d.left);
    line.setAttribute("x1", at);
    line.setAttribute("x2", at);
    line.setAttribute("visibility", x === null ? "hidden" : "visible");
  }

  function point(e) {
    var svg = e.target.closest && e.target.closest("svg.rate-svg");
    if (!svg) return;
    var box = svg.getBoundingClientRect();
    read(svg, (e.clientX - box.left) / box.width * svg.viewBox.baseVal.width);
  }
  document.addEventListener("pointermove", point);
  document.addEventListener("pointerdown", point);
  // tylko mysz: po dotknięciu odczyt zostaje na ekranie
  document.addEventListener("pointerout", function (e) {
    var svg = e.pointerType === "mouse" && e.target.closest && e.target.closest("svg.rate-svg");
    if (svg && !svg.contains(e.relatedTarget)) read(svg, null);
  });
})();
