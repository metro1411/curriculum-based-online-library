/* Lecturer workspace: tabs, module search, in-place forms and uploads with
   progress. Every feature is an enhancement: without JavaScript the same
   forms post normally and the server redirects back with a message. */
(function () {
  "use strict";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  function toast(message, type) {
    if (window.showToast) window.showToast(message, type);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function jsonHeaders() {
    return { "X-CSRFToken": csrfToken(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" };
  }

  // A JSON answer, or a clear error for an expired session / network failure.
  function readJSON(response) {
    var type = response.headers.get("Content-Type") || "";
    if (type.indexOf("application/json") === -1) {
      throw new Error(response.redirected ? "Your session has expired. Refresh the page and sign in again."
        : "Something went wrong. Please try again.");
    }
    return response.json().then(function (data) { data.httpOk = response.ok; return data; });
  }

  function networkMessage() {
    return navigator.onLine === false ? "You're offline. Reconnect and try again." : "The connection failed. Please try again.";
  }

  /* ---------------- Tabs (module workspace) ---------------- */
  function initTabs() {
    var nav = document.querySelector("[data-tabs]");
    if (!nav) return;
    var tabs = Array.prototype.slice.call(nav.querySelectorAll("[data-tab]"));
    var panels = tabs.map(function (tab) { return document.getElementById(tab.dataset.tab); });
    nav.setAttribute("role", "tablist");
    tabs.forEach(function (tab, index) {
      tab.setAttribute("role", "tab");
      tab.id = "tab-" + tab.dataset.tab;
      if (panels[index]) {
        panels[index].setAttribute("role", "tabpanel");
        panels[index].setAttribute("aria-labelledby", tab.id);
      }
    });
    document.documentElement.classList.add("lw-tabs-ready");

    function show(name, focus) {
      var found = tabs.some(function (tab) { return tab.dataset.tab === name; });
      if (!found) name = tabs[0].dataset.tab;
      tabs.forEach(function (tab, index) {
        var active = tab.dataset.tab === name;
        tab.classList.toggle("is-active", active);
        tab.setAttribute("aria-selected", active ? "true" : "false");
        tab.setAttribute("tabindex", active ? "0" : "-1");
        if (panels[index]) panels[index].hidden = !active;
        if (active && focus) tab.focus();
        if (active && (tab.offsetLeft < nav.scrollLeft || tab.offsetLeft + tab.offsetWidth > nav.scrollLeft + nav.clientWidth)) {
          nav.scrollLeft = tab.offsetLeft - 8;
        }
      });
    }

    function select(name) {
      show(name);
      if (window.history && window.history.replaceState) window.history.replaceState(null, "", "#" + name);
    }

    tabs.forEach(function (tab, index) {
      tab.addEventListener("click", function (event) { event.preventDefault(); select(tab.dataset.tab); });
      tab.addEventListener("keydown", function (event) {
        var step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
        if (!step) return;
        event.preventDefault();
        var next = tabs[(index + step + tabs.length) % tabs.length];
        select(next.dataset.tab);
        next.focus();
      });
    });
    document.querySelectorAll("[data-tab-link]").forEach(function (link) {
      link.addEventListener("click", function (event) {
        event.preventDefault();
        select(link.dataset.tabLink);
        nav.scrollIntoView({ block: "nearest" });
      });
    });
    window.addEventListener("hashchange", function () { show(window.location.hash.slice(1)); });
    var initial = window.location.hash.slice(1);
    show(initial);
    // A #tab in the address opens that tab; keep the module header in view.
    if (initial && tabs.some(function (tab) { return tab.dataset.tab === initial; })) {
      window.addEventListener("load", function () { window.scrollTo(0, 0); });
      window.scrollTo(0, 0);
    }
  }

  /* ---------------- Client-side list filter ---------------- */
  function initListFilters() {
    document.querySelectorAll("[data-filter-list]").forEach(function (input) {
      var list = document.querySelector(input.dataset.filterList);
      if (!list) return;
      var empty = el("p", "lw-muted lw-filter-empty", "No matches.");
      empty.hidden = true;
      list.insertAdjacentElement("afterend", empty);
      input.addEventListener("input", function () {
        var words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
        var shown = 0;
        list.querySelectorAll("[data-row]").forEach(function (row) {
          var text = row.dataset.filterText || "";
          var match = words.every(function (word) { return text.indexOf(word) !== -1; });
          row.hidden = !match;
          if (match) shown += 1;
        });
        empty.hidden = shown !== 0;
      });
    });
  }

  /* ---------------- Module claim search ---------------- */
  function initModuleSearch() {
    var form = document.querySelector("[data-module-search]");
    if (!form) return;
    var input = form.querySelector('input[name="q"]');
    var box = document.querySelector("[data-search-results]");
    var timer = null;
    var serial = 0;

    function claimForm(module) {
      var claim = el("form");
      claim.method = "POST";
      claim.action = form.dataset.claimAction;
      [["csrf_token", csrfToken()], ["action", "claim"], ["module_id", String(module.id)]].forEach(function (pair) {
        var hidden = el("input");
        hidden.type = "hidden"; hidden.name = pair[0]; hidden.value = pair[1];
        claim.appendChild(hidden);
      });
      var button = el("button", "btn btn-secondary btn-sm", module.claim === "rejected" ? "Claim again" : "Claim");
      button.type = "submit";
      claim.appendChild(button);
      return claim;
    }

    function render(data) {
      box.textContent = "";
      if (!data.modules.length) {
        box.appendChild(el("p", "lw-muted", data.query ? "No published modules match “" + data.query + "”." : "No published modules found."));
        return;
      }
      var list = el("ul", "lw-results");
      data.modules.forEach(function (module) {
        var item = el("li", "lw-result");
        var body = el("div", "lw-result__body");
        body.appendChild(el("strong", "", (module.code ? module.code + " · " : "") + module.name));
        body.appendChild(el("small", "", [module.programme, module.level, module.semester, module.year].filter(Boolean).join(" · ")));
        item.appendChild(body);
        if (module.claim === "approved" || module.claim === "pending") {
          item.appendChild(el("span", "badge " + (module.claim === "approved" ? "badge-teal" : "badge-warning"),
            module.claim === "approved" ? "Teaching" : "Pending"));
        } else {
          item.appendChild(claimForm(module));
        }
        list.appendChild(item);
      });
      box.appendChild(list);
    }

    function run() {
      var mine = ++serial;
      box.setAttribute("aria-busy", "true");
      fetch(form.dataset.endpoint + "?q=" + encodeURIComponent(input.value.trim()), {
        headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" },
        credentials: "same-origin"
      }).then(readJSON).then(function (data) {
        if (mine !== serial) return;
        if (!data.httpOk) throw new Error(data.error || data.message || "Search failed.");
        render(data);
      }).catch(function (error) {
        if (mine !== serial) return;
        box.textContent = "";
        box.appendChild(el("p", "lw-muted", error.message || networkMessage()));
      }).finally(function () { if (mine === serial) box.removeAttribute("aria-busy"); });
    }

    input.addEventListener("input", function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(run, 220);
    });
    input.addEventListener("focus", function () { if (!box.children.length) run(); }, { once: true });
    form.addEventListener("submit", function (event) { event.preventDefault(); window.clearTimeout(timer); run(); });
  }

  /* ---------------- In-place forms (publish/hide, answers) ---------------- */
  var handlers = {
    visibility: function (form, data) {
      var row = form.closest("[data-row]");
      var published = !!data.published;
      var label = row && row.querySelector("[data-visibility-label]");
      if (label) {
        label.textContent = published ? "Visible" : "Hidden";
        label.classList.toggle("status-chip--success", published);
        label.classList.toggle("status-chip--muted", !published);
      }
      if (row) row.classList.toggle("is-hidden", !published);
      form.querySelector('input[name="published"]').value = published ? "0" : "1";
      form.querySelector("button").textContent = published ? "Hide" : "Publish";
    },
    question: function (form, data) {
      var card = form.closest(".lw-question");
      var badge = card && card.querySelector("[data-question-status]");
      if (badge && data.status_key) {
        badge.className = "badge question-status question-status--" + data.status_key;
        badge.textContent = data.status_label;
      }
      var details = form.closest("details");
      if (details && (data.status_key === "answered" || data.status_key === "closed")) {
        details.open = false;
        var summary = details.querySelector("summary");
        if (summary) summary.textContent = "Edit answer";
      }
      var answer = form.querySelector('textarea[name="answer"]');
      if (answer && data.answer !== undefined) answer.value = data.answer;
    }
  };

  function initAjaxForms() {
    document.querySelectorAll("form[data-ajax]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (!window.fetch || !window.FormData) return;
        event.preventDefault();
        var buttons = form.querySelectorAll("button");
        buttons.forEach(function (button) { button.disabled = true; });
        fetch(form.action, { method: "POST", body: new FormData(form), headers: jsonHeaders(), credentials: "same-origin" })
          .then(readJSON)
          .then(function (data) {
            if (!data.httpOk || data.ok === false) throw new Error(data.message || data.error || "That did not work. Please try again.");
            var handler = handlers[form.dataset.ajax];
            if (handler) handler(form, data);
            toast(data.message || "Saved.", "success");
          })
          .catch(function (error) { toast(error.message || networkMessage(), "error"); })
          .finally(function () { buttons.forEach(function (button) { button.disabled = false; }); });
      });
    });
  }

  /* ---------------- Uploads with progress ---------------- */
  function initUploads() {
    document.querySelectorAll("form[data-upload]").forEach(function (form) {
      var fileInput = form.querySelector('input[type="file"]');
      var errorBox = form.querySelector("[data-form-error]");
      var progress = form.querySelector("[data-progress]");
      var bar = progress && progress.querySelector("progress");
      var progressText = progress && progress.querySelector("[data-progress-text]");
      var moduleSelect = form.querySelector("[data-module-select]");
      var topicSelect = form.querySelector("[data-topic-select]");
      var maxBytes = Number(form.dataset.maxBytes || 0);
      var extensions = (form.dataset.extensions || "").split(",").filter(Boolean);

      function clearError() {
        errorBox.hidden = true;
        errorBox.textContent = "";
        form.querySelectorAll("[aria-invalid]").forEach(function (field) { field.removeAttribute("aria-invalid"); });
      }

      function showError(message, fieldName) {
        errorBox.textContent = message;
        errorBox.hidden = false;
        var field = fieldName && form.querySelector('[name="' + fieldName + '"]');
        if (field) {
          field.setAttribute("aria-invalid", "true");
          if (field.type !== "file") field.focus();
        }
        errorBox.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }

      function sizeLabel(bytes) {
        return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " KB";
      }

      // Only the chosen module's topics are offered.
      function filterTopics() {
        if (!moduleSelect || !topicSelect) return;
        var moduleId = moduleSelect.value;
        topicSelect.querySelectorAll("optgroup").forEach(function (group) {
          var match = group.dataset.module === moduleId;
          group.hidden = !match;
          group.disabled = !match;
        });
        var chosen = topicSelect.selectedOptions[0];
        if (chosen && chosen.dataset.module && chosen.dataset.module !== moduleId) topicSelect.value = "";
      }
      // Preselect the module this lecturer uploaded to last.
      if (moduleSelect && !moduleSelect.value) {
        var last = null;
        try { last = window.localStorage.getItem("biblion.lastUploadModule"); } catch (error) { /* storage unavailable */ }
        if (last && moduleSelect.querySelector('option[value="' + last.replace(/\D/g, "") + '"]')) moduleSelect.value = last;
      }
      if (moduleSelect) {
        moduleSelect.addEventListener("change", function () {
          filterTopics();
          try { window.localStorage.setItem("biblion.lastUploadModule", moduleSelect.value); } catch (error) { /* ignore */ }
        });
        filterTopics();
      }

      // One button: "Publish" when students can see it now, otherwise "Save as draft".
      var visible = form.querySelector('input[name="verified"]');
      var submit = form.querySelector('button[type="submit"]');
      function labelSubmit() {
        if (!submit || !visible) return;
        var icon = submit.querySelector("svg");
        submit.textContent = "";
        if (icon) submit.appendChild(icon);
        submit.appendChild(document.createTextNode(visible.checked ? " Publish" : " Save as draft"));
      }
      if (visible) { visible.addEventListener("change", labelSubmit); labelSubmit(); }

      // Type from the file extension, unless the lecturer already picked one.
      var typeSelect = form.querySelector('select[name="resource_type"]');
      if (typeSelect) typeSelect.addEventListener("change", function () { typeSelect.dataset.touched = "1"; });
      function guessType(name) {
        if (!typeSelect || typeSelect.dataset.touched) return;
        var ext = (name.split(".").pop() || "").toLowerCase();
        var guess = { pptx: "presentation", mp4: "video", webm: "video" }[ext];
        if (guess && typeSelect.querySelector('option[value="' + guess + '"]')) typeSelect.value = guess;
      }

      if (fileInput) {
        fileInput.addEventListener("change", function () {
          clearError();
          var file = fileInput.files && fileInput.files[0];
          var label = form.querySelector("[data-filename]");
          // After main.js has written its own label.
          window.setTimeout(function () {
            if (file && label) { label.textContent = file.name + " · " + sizeLabel(file.size); label.hidden = false; }
          }, 0);
          var title = form.querySelector('input[name="title"]');
          if (file && title && (!title.value.trim() || title.dataset.autofilled === title.value)) {
            title.value = file.name.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ").trim();
            title.dataset.autofilled = title.value;
          }
          if (file) guessType(file.name);
        });
        // main.js copies dropped files into the input; announce them the same way.
        var drop = form.querySelector(".form-file-drop");
        if (drop) drop.addEventListener("drop", function () { window.setTimeout(function () { fileInput.dispatchEvent(new Event("change")); }, 0); });
      }

      function validate() {
        if (moduleSelect && !moduleSelect.value) return ["Choose a module.", "module_id"];
        var file = fileInput && fileInput.files && fileInput.files[0];
        var link = form.querySelector('input[name="external_url"]');
        var linkValue = link ? link.value.trim() : "";
        if (!file && !linkValue) return ["Choose a file or paste a link.", "file"];
        if (file) {
          var ext = (file.name.split(".").pop() || "").toLowerCase();
          if (file.name.indexOf(".") === -1 || extensions.indexOf(ext) === -1) {
            return ["Unsupported file type. Allowed: " + extensions.join(", ").toUpperCase() + ".", "file"];
          }
          if (maxBytes && file.size > maxBytes) return ["That file is " + sizeLabel(file.size) + ". The limit is " + sizeLabel(maxBytes) + ".", "file"];
          if (!file.size) return ["That file is empty.", "file"];
        } else if (!/^https?:\/\//i.test(linkValue)) {
          return ["Links must start with http:// or https://", "external_url"];
        }
        var title = form.querySelector('input[name="title"]');
        if (title && !title.value.trim()) return ["Give the resource a title.", "title"];
        return null;
      }

      form.addEventListener("submit", function (event) {
        clearError();
        var problem = validate();
        if (problem) { event.preventDefault(); showError(problem[0], problem[1]); return; }
        if (!window.XMLHttpRequest || !window.FormData) return; // plain post
        event.preventDefault();
        var submit = form.querySelector('button[type="submit"]');
        var request = new XMLHttpRequest();
        request.open("POST", form.action);
        var headers = jsonHeaders();
        Object.keys(headers).forEach(function (name) { request.setRequestHeader(name, headers[name]); });
        if (submit) submit.disabled = true;
        if (progress) { progress.hidden = false; bar.value = 0; progressText.textContent = "Uploading…"; }
        request.upload.addEventListener("progress", function (e) {
          if (!e.lengthComputable || !bar) return;
          var percent = Math.round((e.loaded / e.total) * 100);
          bar.value = percent;
          progressText.textContent = percent < 100 ? "Uploading… " + percent + "%" : "Processing…";
        });
        function fail(message, field) {
          if (submit) submit.disabled = false;
          if (progress) progress.hidden = true;
          showError(message, field);
        }
        request.addEventListener("load", function () {
          var data = null;
          try { data = JSON.parse(request.responseText); } catch (error) { data = null; }
          if (!data) {
            fail(request.responseURL && request.responseURL.indexOf("/login") !== -1
              ? "Your session has expired. Refresh the page and sign in again."
              : "The upload could not be completed. Please try again.");
            return;
          }
          if (request.status >= 400 || data.ok === false) { fail(data.error || data.message || "The upload failed.", data.field); return; }
          if (progressText) progressText.textContent = "Done";
          window.location.assign(data.redirect || window.location.href);
          if (data.redirect && data.redirect.split("#")[0] === window.location.pathname) window.location.reload();
        });
        request.addEventListener("error", function () { fail(networkMessage()); });
        request.addEventListener("timeout", function () { fail("The upload took too long. Please try again."); });
        request.send(new FormData(form));
      });
    });
  }

  function init() {
    initTabs();
    initListFilters();
    initModuleSearch();
    initAjaxForms();
    initUploads();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
