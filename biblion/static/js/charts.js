/* Hover and keyboard readout for server-rendered analytics columns.
   Without this file each column still has a native title and every chart
   has a "Show as table" twin, so nothing depends on it. */
(function () {
  "use strict";

  function setup(chart) {
    var cols = Array.prototype.slice.call(chart.querySelectorAll(".ax-col"));
    if (!cols.length) return;
    var tip = document.createElement("div");
    tip.className = "ax-tip";
    tip.hidden = true;
    tip.setAttribute("aria-hidden", "true");
    var value = document.createElement("strong");
    var label = document.createElement("span");
    tip.appendChild(value);
    tip.appendChild(label);
    chart.appendChild(tip);
    var live = document.createElement("span");
    live.className = "sr-only";
    live.setAttribute("aria-live", "polite");
    chart.appendChild(live);
    var current = -1;

    cols.forEach(function (col) {
      col.removeAttribute("title"); // the custom readout replaces the native one
    });

    function show(index, announce) {
      if (current >= 0 && cols[current]) cols[current].classList.remove("is-active");
      current = index;
      var col = cols[index];
      col.classList.add("is-active");
      value.textContent = col.getAttribute("data-tip-value") || "";
      label.textContent = col.getAttribute("data-tip-label") || "";
      tip.hidden = false;
      var box = chart.getBoundingClientRect();
      var rect = col.getBoundingClientRect();
      var x = rect.left - box.left + rect.width / 2;
      var half = tip.offsetWidth / 2 + 4;
      x = Math.max(half, Math.min(box.width - half, x));
      tip.style.left = x + "px";
      tip.style.top = "14px";
      if (announce) live.textContent = value.textContent + ", " + label.textContent;
    }

    function hide() {
      if (current >= 0 && cols[current]) cols[current].classList.remove("is-active");
      current = -1;
      tip.hidden = true;
    }

    chart.addEventListener("pointermove", function (event) {
      var col = event.target.closest(".ax-col");
      if (col) show(cols.indexOf(col), false);
    });
    chart.addEventListener("pointerleave", hide);
    chart.addEventListener("blur", hide);
    chart.addEventListener("keydown", function (event) {
      var next = current;
      if (event.key === "ArrowRight") next = current < 0 ? cols.length - 1 : Math.min(cols.length - 1, current + 1);
      else if (event.key === "ArrowLeft") next = current < 0 ? cols.length - 1 : Math.max(0, current - 1);
      else if (event.key === "Home") next = 0;
      else if (event.key === "End") next = cols.length - 1;
      else if (event.key === "Escape") { hide(); return; }
      else return;
      event.preventDefault();
      show(next, true);
    });
  }

  function init() {
    document.querySelectorAll("[data-ax-chart]").forEach(setup);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
