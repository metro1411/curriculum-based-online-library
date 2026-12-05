/* Head of Department and Curriculum Administrator pages.
 *
 * Every feature here enhances a plain HTML form that already works without
 * JavaScript:
 *   form[data-gov-filter]   GET filters; results update as you type.
 *   [data-gov-region]       page parts refreshed in place (matched by id).
 *   a[data-gov-page]        links inside results (pages, tabs) load in place.
 *   form[data-gov-action]   POST actions answered as JSON, then regions refresh.
 *   [data-gov-confirm]      asks first, using the shared confirm dialog.
 *   form[data-gov-cascade]  programme -> level -> semester (and year) selects.
 *   form[data-gov-upload]   prospectus upload with progress.
 */
(function () {
  "use strict";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  function toast(message, type) {
    if (window.showToast) window.showToast(message, type || "info");
  }

  /* ---------------------------------------------------------------- confirm */

  var pendingConfirm = null;

  function askConfirm(element, onAccept) {
    var message = element.getAttribute("data-gov-confirm");
    if (!message) { onAccept(); return; }
    var backdrop = document.querySelector("[data-confirm-modal]");
    if (!backdrop) { if (window.confirm(message)) onAccept(); return; }
    backdrop.querySelector("[data-confirm-title]").textContent = element.getAttribute("data-gov-confirm-title") || "Are you sure?";
    backdrop.querySelector("[data-confirm-body]").textContent = message;
    pendingConfirm = onAccept;
    backdrop.classList.add("open");
    var accept = backdrop.querySelector("[data-confirm-accept]");
    if (accept) accept.focus();
  }

  function initConfirm() {
    var backdrop = document.querySelector("[data-confirm-modal]");
    if (!backdrop) return;
    var accept = backdrop.querySelector("[data-confirm-accept]");
    if (accept) {
      accept.addEventListener("click", function () {
        var run = pendingConfirm;
        pendingConfirm = null;
        backdrop.classList.remove("open");
        if (run) run();
      });
    }
    backdrop.querySelectorAll("[data-confirm-cancel]").forEach(function (button) {
      button.addEventListener("click", function () { pendingConfirm = null; });
    });
    backdrop.addEventListener("click", function (event) { if (event.target === backdrop) pendingConfirm = null; });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && backdrop.classList.contains("open")) {
        pendingConfirm = null;
        backdrop.classList.remove("open");
      }
    });
  }

  /* ------------------------------------------------------- region refresh */

  var loadToken = 0;

  function fetchPage(url) {
    return fetch(url, { credentials: "same-origin", headers: { Accept: "text/html" } }).then(function (response) {
      if (!response.ok) throw new Error("status " + response.status);
      if (response.redirected && response.url.indexOf("/login") !== -1) throw new Error("session");
      return response.text();
    });
  }

  function swapRegions(html) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    document.querySelectorAll("[data-gov-region][id]").forEach(function (region) {
      var fresh = doc.getElementById(region.id);
      if (fresh) region.innerHTML = fresh.innerHTML;
    });
  }

  function loadInto(url, options) {
    options = options || {};
    var token = ++loadToken;
    var results = document.querySelector("[data-gov-results]");
    if (results) results.classList.add("is-loading");
    return fetchPage(url).then(function (html) {
      if (token !== loadToken) return;
      swapRegions(html);
      if (options.push) window.history.replaceState(null, "", url);
      if (options.scroll && results) {
        var top = results.getBoundingClientRect().top;
        if (top < 0) results.scrollIntoView({ block: "start" });
      }
    }).catch(function (error) {
      if (token !== loadToken) return;
      if (error.message === "session") {
        toast("Your session has expired. Refresh the page and sign in again.", "warning");
      } else if (options.fallback) {
        window.location.href = url;
      } else {
        toast("Could not refresh the list. Check your connection.", "warning");
      }
    }).finally(function () {
      if (token === loadToken && results) results.classList.remove("is-loading");
    });
  }

  /* ---------------------------------------------------------------- filters */

  function filterUrl(form) {
    var params = new URLSearchParams();
    new FormData(form).forEach(function (value, key) {
      if (String(value).trim() !== "") params.append(key, value);
    });
    var query = params.toString();
    return form.getAttribute("action").split("?")[0] + (query ? "?" + query : "");
  }

  function initFilters() {
    document.querySelectorAll("form[data-gov-filter]").forEach(function (form) {
      var timer = null;
      function apply(delay) {
        window.clearTimeout(timer);
        timer = window.setTimeout(function () {
          loadInto(filterUrl(form), { push: true, fallback: true });
        }, delay);
      }
      form.addEventListener("submit", function (event) { event.preventDefault(); apply(0); });
      form.addEventListener("change", function (event) {
        if (event.target.matches("[data-gov-search]")) return;
        apply(0);
      });
      form.addEventListener("input", function (event) {
        if (event.target.matches("[data-gov-search]")) apply(320);
      });
    });

    // "/" jumps to the page's search box, like the rest of the app's lists.
    document.addEventListener("keydown", function (event) {
      if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
      var target = event.target;
      if (target.closest("input, textarea, select, [contenteditable]")) return;
      var search = document.querySelector("form[data-gov-filter] [data-gov-search]");
      if (search) { event.preventDefault(); search.focus(); search.select(); }
    });

    document.addEventListener("click", function (event) {
      var link = event.target.closest("a[data-gov-page]");
      if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
      if (!document.querySelector("[data-gov-results]")) return;
      event.preventDefault();
      var url = link.getAttribute("href");
      loadInto(url, { push: true, scroll: true, fallback: true }).then(syncFilterForm);
    });
  }

  // After a tab or chip link, show the same filters in the form.
  function syncFilterForm() {
    var form = document.querySelector("form[data-gov-filter]");
    if (!form) return;
    var params = new URLSearchParams(window.location.search);
    Array.prototype.forEach.call(form.elements, function (field) {
      if (!field.name || field.type === "submit") return;
      var value = params.get(field.name) || "";
      if (field.type === "checkbox") field.checked = value !== "";
      else if (field.tagName === "SELECT") {
        field.value = value;
        if (field.selectedIndex < 0) field.selectedIndex = 0;
      } else if (field !== document.activeElement) field.value = value;
    });
  }

  /* ---------------------------------------------------------------- actions */

  function setBusy(form, busy) {
    form.querySelectorAll("button").forEach(function (button) {
      button.disabled = busy;
      if (busy) button.setAttribute("aria-busy", "true");
      else button.removeAttribute("aria-busy");
    });
  }

  function sendAction(form) {
    var item = form.closest("[data-gov-item]");
    setBusy(form, true);
    if (item) item.classList.add("is-working");
    fetch(form.getAttribute("action"), {
      method: "POST",
      body: new FormData(form),
      credentials: "same-origin",
      headers: { Accept: "application/json", "X-CSRFToken": csrfToken() }
    }).then(function (response) {
      var type = response.headers.get("Content-Type") || "";
      if (type.indexOf("application/json") === -1) {
        if (response.status === 404) return { ok: false, message: "That item no longer exists.", category: "warning" };
        if (response.status === 403) return { ok: false, message: "You can't do that here.", category: "error" };
        throw new Error(response.redirected ? "session" : "server");
      }
      return response.json();
    }).then(function (data) {
      toast(data.message || (data.ok ? "Done." : "Nothing changed."), data.category || (data.ok ? "success" : "warning"));
      if (item && data.ok) item.classList.add("is-done");
      return loadInto(window.location.href);
    }).catch(function (error) {
      toast(error.message === "session"
        ? "Your session has expired. Refresh the page and sign in again."
        : navigator.onLine === false ? "You're offline. Reconnect and try again." : "The request failed. Please try again.",
        "error");
      setBusy(form, false);
      if (item) item.classList.remove("is-working");
    });
  }

  function initActions() {
    // Registered before main.js's own submit listeners, so this decides first.
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (form.matches("form[data-gov-upload]")) return;
      var isAction = form.matches("form[data-gov-action]");
      var needsConfirm = form.hasAttribute("data-gov-confirm") && form.dataset.govConfirmed !== "true";
      if (!isAction && !needsConfirm) return;
      if (navigator.onLine === false) {
        event.preventDefault();
        toast("You're offline. Your changes were not sent; reconnect and try again.", "warning");
        return;
      }
      if (isAction && !window.fetch) return;
      event.preventDefault();
      askConfirm(form, function () {
        if (isAction) { sendAction(form); return; }
        form.dataset.govConfirmed = "true";
        setBusy(form, true);
        form.submit();
      });
    });
  }

  /* ---------------------------------------------------------------- selects */

  function filterOptions(select, attribute, value, keep) {
    if (!select) return;
    Array.prototype.forEach.call(select.options, function (option, index) {
      if (index === 0) return;
      var visible = String(option.dataset[attribute] || "") === String(value || "");
      option.hidden = !visible;
      option.disabled = !visible;
    });
    var chosen = select.options[select.selectedIndex];
    if (!keep || (chosen && chosen.disabled)) select.value = "";
  }

  function initCascades() {
    document.querySelectorAll("form[data-gov-cascade]").forEach(function (form) {
      var programme = form.querySelector("[data-gov-programme]");
      var level = form.querySelector("[data-gov-level]");
      var semester = form.querySelector("[data-gov-semester]");
      var year = form.querySelector("[data-gov-year]");
      if (!programme || !level || !semester) return;
      function programmeChanged(keep) {
        filterOptions(level, "programmeId", programme.value, keep);
        filterOptions(semester, "levelId", level.value, keep);
        if (year && year.querySelector("option[data-department-id]")) {
          var chosen = programme.options[programme.selectedIndex];
          var department = chosen ? chosen.dataset.departmentId : "";
          if (department) {
            filterOptions(year, "departmentId", department, keep);
            if (!year.value) {
              var current = Array.prototype.find.call(year.options, function (option) {
                return !option.disabled && option.value && /current/.test(option.textContent);
              });
              if (current) year.value = current.value;
            }
          }
        }
      }
      programme.addEventListener("change", function () { programmeChanged(false); });
      level.addEventListener("change", function () { filterOptions(semester, "levelId", level.value, false); });
      programmeChanged(true);
    });
  }

  /* -------------------------------------------------------------- panels */

  function initPanels() {
    document.addEventListener("click", function (event) {
      var opener = event.target.closest("[data-gov-open]");
      if (!opener) return;
      var panel = document.getElementById(opener.getAttribute("data-gov-open"));
      if (!panel) return;
      event.preventDefault();
      panel.open = true;
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
      var field = panel.querySelector("input:not([type=hidden]), select");
      if (field) window.setTimeout(function () { field.focus({ preventScroll: true }); }, 250);
    });
  }

  /* -------------------------------------------------------------- upload */

  function initUpload() {
    document.querySelectorAll("form[data-gov-upload]").forEach(function (form) {
      var file = form.querySelector('input[type="file"]');
      var title = form.querySelector('input[name="title"]');
      var year = form.querySelector('input[name="academic_year_label"]');
      var box = form.querySelector("[data-gov-progress]");
      var bar = form.querySelector("[data-gov-progress-bar]");
      var text = form.querySelector("[data-gov-progress-text]");
      var button = form.querySelector("[data-gov-upload-button]");

      if (file) {
        file.addEventListener("change", function () {
          var picked = file.files && file.files[0];
          if (!picked) return;
          var match = picked.name.match(/(20\d\d)\D{0,3}(20\d\d)/);
          if (year && !year.value && match && +match[2] === +match[1] + 1) year.value = match[1] + "/" + match[2];
          if (title && !title.value) title.value = picked.name.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ").trim().slice(0, 250);
        });
      }

      function show(message, state, percent) {
        box.hidden = false;
        box.dataset.state = state || "";
        text.textContent = message;
        if (percent === null) bar.parentNode.classList.add("is-indeterminate");
        else { bar.parentNode.classList.remove("is-indeterminate"); bar.style.width = percent + "%"; }
      }

      function fail(message) {
        show(message, "error", 0);
        button.disabled = false;
        button.removeAttribute("aria-busy");
        toast(message, "error");
      }

      form.addEventListener("submit", function (event) {
        event.preventDefault();
        if (!file || !file.files || !file.files.length) { toast("Choose the prospectus file first.", "warning"); return; }
        if (!form.reportValidity()) return;
        if (navigator.onLine === false) { toast("You're offline. Reconnect and try again.", "warning"); return; }
        askConfirm(form, function () {
          var request = new XMLHttpRequest();
          request.open("POST", form.getAttribute("action"));
          request.setRequestHeader("Accept", "application/json");
          request.setRequestHeader("X-CSRFToken", csrfToken());
          request.timeout = 300000;
          button.disabled = true;
          button.setAttribute("aria-busy", "true");
          show("Uploading… 0%", "", 0);
          request.upload.addEventListener("progress", function (progress) {
            if (!progress.lengthComputable) return;
            var percent = Math.round(progress.loaded / progress.total * 100);
            if (percent < 100) show("Uploading… " + percent + "%", "", percent);
            else show("Reading and checking every department's modules. This can take a minute.", "", null);
          });
          request.addEventListener("load", function () {
            var data = null;
            try { data = JSON.parse(request.responseText); } catch (error) { data = null; }
            if (!data) {
              fail(request.status === 413 ? "The file is too large." : "The upload failed. Please try again.");
              return;
            }
            if (data.redirect) {
              show(data.ok ? "Published. Opening the report…" : "Stopped. Opening the problems…", data.ok ? "success" : "error", 100);
              window.location.href = data.redirect;
              return;
            }
            fail(data.message || "The upload failed. Please try again.");
          });
          request.addEventListener("error", function () { fail("The connection failed. Please try again."); });
          request.addEventListener("timeout", function () {
            fail("The server took too long. Check the upload history before trying again.");
          });
          request.send(new FormData(form));
        });
      });
    });
  }

  initActions();
  document.addEventListener("DOMContentLoaded", function () {
    initConfirm();
    initFilters();
    initCascades();
    initPanels();
    initUpload();
  });
})();
