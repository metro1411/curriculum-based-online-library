/* Biblion AI space: chat, modes, attachments, stop/retry, feedback, sources,
   and the conversation list (search, rename, delete, mobile drawer).
   Flashcard flipping is handled globally by main.js. */
(function () {
  "use strict";

  var MAX_ATTACHMENT = 8 * 1024 * 1024;
  var ATTACHMENT_TYPES = ["image/png", "image/jpeg", "image/webp", "application/pdf"];

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  function toast(message, type) {
    if (window.showToast) window.showToast(message, type);
  }

  function copyText(value) {
    if (navigator.clipboard && navigator.clipboard.writeText) return navigator.clipboard.writeText(value);
    var area = document.createElement("textarea");
    area.value = value; document.body.appendChild(area); area.select();
    document.execCommand("copy"); area.remove(); return Promise.resolve();
  }

  // JSON POST with a timeout and an optional external AbortController (Stop).
  function postJSON(url, body, options) {
    options = options || {};
    var controller = options.controller || (window.AbortController ? new AbortController() : null);
    var timedOut = false;
    var timer = controller ? window.setTimeout(function () { timedOut = true; controller.abort(); }, options.timeout || 45000) : null;
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json", "X-CSRFToken": csrfToken() },
      body: JSON.stringify(body || {}),
      credentials: "same-origin",
      signal: controller ? controller.signal : undefined
    }).then(function (response) {
      var type = response.headers.get("Content-Type") || "";
      if (response.redirected || type.indexOf("application/json") === -1) {
        var expired = new Error(response.status >= 500 ? "Something went wrong on the server. Please try again." : "Your session has expired. Refresh the page and sign in again.");
        expired.kind = "session";
        throw expired;
      }
      return response.json().then(function (data) { return { ok: response.ok && data.ok !== false, status: response.status, data: data }; });
    }).catch(function (error) {
      if (error.kind) throw error;
      var failure;
      if (error.name === "AbortError" && !timedOut) { failure = new Error("Stopped."); failure.kind = "stopped"; }
      else {
        failure = new Error(navigator.onLine === false ? "You're offline. Reconnect and try again."
          : timedOut ? "That took too long. Please try again." : "The connection failed. Please try again.");
        failure.kind = "network";
      }
      throw failure;
    }).finally(function () { if (timer) window.clearTimeout(timer); });
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function initAIAssistant() {
    var root = document.querySelector("[data-ai-root]");
    if (!root) return;
    var available = root.dataset.available === "true";
    var chat = root.querySelector("[data-chat-window]");
    var inner = root.querySelector("[data-chat-inner]");
    var form = root.querySelector("[data-chat-form]");
    var input = root.querySelector("[data-chat-input]");
    var send = root.querySelector("[data-chat-send]");
    var moduleSelect = root.querySelector("[data-module-select]");
    var styleSelect = root.querySelector("[data-response-style]");
    var followups = root.querySelector("[data-followups]");
    var followupList = root.querySelector("[data-followup-list]");
    var title = root.querySelector("[data-chat-title]");
    var attachInput = root.querySelector("[data-chat-attach]");
    var attachChip = root.querySelector("[data-chat-attachment]");
    var historyPanel = root.querySelector("[data-ai-history]");
    var historyOpen = root.querySelector("[data-history-open]");
    var list = root.querySelector("[data-conversation-list]");

    var state = {
      conversationId: root.dataset.conversationId ? Number(root.dataset.conversationId) : null,
      moduleId: moduleSelect ? moduleSelect.value || null : null,
      resourceId: root.dataset.resourceId ? Number(root.dataset.resourceId) : null,
      mode: root.dataset.selectedMode || "explain",
      responseStyle: styleSelect ? styleSelect.value || "guided" : "guided",
      attachment: null,
      controller: null,
      lastRequest: null
    };

    function template(name) {
      var tpl = root.querySelector("[data-tpl-" + name + "]");
      return tpl ? tpl.content.cloneNode(true) : document.createDocumentFragment();
    }

    /* ---------- History drawer (mobile) ---------- */
    function setHistory(open) {
      root.classList.toggle("history-open", open);
      if (historyOpen) historyOpen.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) { var search = root.querySelector("[data-conversation-search]"); if (search) search.focus(); }
    }
    if (historyOpen) historyOpen.addEventListener("click", function () { setHistory(true); });
    root.querySelectorAll("[data-history-close]").forEach(function (b) { b.addEventListener("click", function () { setHistory(false); }); });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && root.classList.contains("history-open")) { setHistory(false); if (historyOpen) historyOpen.focus(); }
    });

    /* ---------- Rendering ---------- */
    function scrollToBottom() { if (chat) chat.scrollTop = chat.scrollHeight; }
    // Long answers are read from the top: bring the new answer's start into view.
    function scrollToTurn(turn) {
      if (!chat) return;
      var previous = turn.previousElementSibling;
      var target = (previous && previous.classList.contains("ai-msg--user")) ? previous : turn;
      chat.scrollTop = Math.max(0, target.offsetTop - 16);
    }
    function hideEmpty() { var empty = root.querySelector("[data-ai-empty-state]"); if (empty) empty.remove(); }
    function resizeInput() { if (input) { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 200) + "px"; } }

    function decorateCodeBlocks(scope) {
      scope.querySelectorAll("pre").forEach(function (pre) {
        if (pre.querySelector("[data-copy-code]")) return;
        var code = pre.querySelector("code");
        var language = "Code";
        if (code) Array.from(code.classList).some(function (name) {
          if (name.indexOf("language-") === 0) { language = name.slice(9).toUpperCase(); return true; }
          return false;
        });
        pre.appendChild(el("span", "code-language", language));
        var button = el("button", "code-copy", "Copy");
        button.type = "button"; button.dataset.copyCode = "";
        pre.appendChild(button);
      });
    }

    function userTurn(text) {
      var turn = el("div", "ai-msg ai-msg--user");
      turn.appendChild(el("div", "ai-msg__bubble", text));
      inner.appendChild(turn); scrollToBottom();
      return turn;
    }

    function pendingTurn() {
      var turn = el("article", "ai-msg ai-msg--assistant ai-msg--pending");
      var avatar = el("span", "ai-msg__avatar"); avatar.appendChild(template("avatar"));
      var body = el("div", "ai-msg__body");
      body.innerHTML = '<div class="ai-typing" role="status"><span></span><span></span><span></span><em>Thinking…</em></div>';
      turn.appendChild(avatar); turn.appendChild(body);
      inner.appendChild(turn); scrollToBottom();
      return turn;
    }

    function sourceCard(kind, title, detail, href) {
      var card = el(href ? "a" : "span", "ai-source ai-source--" + kind);
      if (href) { card.href = href; card.target = "_blank"; card.rel = kind === "web" ? "noopener noreferrer" : "noopener"; }
      card.appendChild(template("icon-" + kind));
      var copy = el("span");
      copy.appendChild(el("strong", "", title));
      copy.appendChild(el("small", "", detail));
      card.appendChild(copy);
      return card;
    }

    function sourcesBlock(data) {
      var cards = [];
      (data.sources || []).forEach(function (s) { cards.push(sourceCard("resource", s.title, "Lecturer resource" + (s.type ? " · " + s.type : ""), s.url)); });
      (data.curriculum_sources || []).forEach(function (s) { cards.push(sourceCard("curriculum", (s.code ? s.code + " · " : "") + s.name, "Module record")); });
      (data.prospectus_sources || []).forEach(function (s) { cards.push(sourceCard("prospectus", s.title, "Prospectus")); });
      (data.web_sources || []).forEach(function (s) { if (/^https?:\/\//.test(s.url)) cards.push(sourceCard("web", s.title, "Web · supplementary", s.url)); });
      if (!cards.length) return null;
      var block = el("div", "ai-sources"); block.dataset.sources = "";
      block.appendChild(el("p", "ai-sources__title", "Sources"));
      var listNode = el("div", "ai-sources__list");
      cards.forEach(function (c) { listNode.appendChild(c); });
      block.appendChild(listNode);
      return block;
    }

    function fillAnswer(turn, data) {
      turn.classList.remove("ai-msg--pending", "ai-msg--error");
      turn.dataset.assistantTurn = "";
      turn.dataset.messageId = data.message_id || "";
      var body = turn.querySelector(".ai-msg__body");
      body.innerHTML = "";
      var content = el("div", "ai-msg__content chat-bubble--assistant");
      content.innerHTML = data.answer_html; // sanitised server-side
      body.appendChild(content);
      if (data.context_label && data.context_label_text) {
        var meta = el("div", "ai-msg__meta");
        var label = el("span", "context-label context-label--" + String(data.context_label).replace(/[^a-z_]/g, ""), data.context_label_text);
        label.dataset.contextLabel = "";
        meta.appendChild(label);
        body.appendChild(meta);
      }
      var sources = sourcesBlock(data); if (sources) body.appendChild(sources);
      body.appendChild(template("actions"));
      decorateCodeBlocks(turn);
    }

    function failAnswer(turn, message, canRetry) {
      turn.classList.remove("ai-msg--pending");
      turn.classList.add("ai-msg--error");
      var body = turn.querySelector(".ai-msg__body");
      body.innerHTML = "";
      var box = el("div", "ai-error");
      box.appendChild(el("p", "", message));
      if (canRetry) {
        var retry = el("button", "btn btn-ghost btn-sm", "Try again");
        retry.type = "button"; retry.dataset.retry = "";
        box.appendChild(retry);
      }
      body.appendChild(box);
      scrollToBottom();
    }

    function setFollowups(items) {
      if (!followups || !followupList) return;
      followupList.innerHTML = "";
      (items || []).slice(0, 3).forEach(function (item) {
        var b = el("button", "", item); b.type = "button"; b.dataset.followup = item; followupList.appendChild(b);
      });
      followups.hidden = !followupList.children.length;
    }

    /* ---------- Busy state, stop ---------- */
    function setBusy(busy) {
      root.classList.toggle("is-busy", busy);
      if (send) {
        send.setAttribute("aria-label", busy ? "Stop" : "Send");
        send.title = busy ? "Stop" : "Send";
      }
    }

    /* ---------- Attachments ---------- */
    function clearAttachment() {
      state.attachment = null;
      if (attachInput) attachInput.value = "";
      if (attachChip) attachChip.hidden = true;
    }
    function showAttachment(attachment) {
      state.attachment = attachment;
      attachChip.querySelector("[data-chat-attachment-name]").textContent = attachment.name;
      attachChip.hidden = false;
    }
    function chooseAttachment(file) {
      if (!file) return;
      if (ATTACHMENT_TYPES.indexOf(file.type) === -1) { toast("Attach a PNG, JPEG or WebP image, or a PDF.", "warning"); clearAttachment(); return; }
      if (file.size > MAX_ATTACHMENT) { toast("Attachments must be 8 MB or smaller.", "warning"); clearAttachment(); return; }
      var reader = new FileReader();
      reader.onload = function () { showAttachment({ name: file.name, mime: file.type, data: String(reader.result).split(",")[1] || "" }); };
      reader.onerror = function () { toast("That file could not be read.", "error"); clearAttachment(); };
      reader.readAsDataURL(file);
    }

    /* ---------- Conversations ---------- */
    function conversationUrl(id) { return root.dataset.baseUrl + "?conversation_id=" + id; }

    function addConversation(id, name) {
      if (!list) return;
      var empty = list.querySelector("[data-conversation-empty]"); if (empty) empty.hidden = true;
      list.querySelectorAll("[data-conversation-row]").forEach(function (row) { row.classList.remove("is-active"); });
      var row = el("div", "ai-conv is-active");
      row.dataset.conversationRow = ""; row.dataset.conversationId = id; row.dataset.conversationTitle = name.toLowerCase();
      var link = el("a", "ai-conv__link"); link.href = conversationUrl(id); link.setAttribute("aria-current", "page");
      var label = el("span", "ai-conv__title", name); label.dataset.conversationLabel = "";
      link.appendChild(label); link.appendChild(el("small", "ai-conv__meta", "Just now"));
      row.appendChild(link);
      var actions = template("conv-actions");
      actions.querySelector("[data-rename-conversation]").dataset.renameConversation = id;
      actions.querySelector("[data-delete-conversation]").dataset.deleteConversation = id;
      row.appendChild(actions);
      var anchor = list.querySelector("[data-conversation-row]");
      list.insertBefore(row, anchor || null);
    }

    function startRename(row) {
      var label = row.querySelector("[data-conversation-label]");
      if (!label || row.querySelector(".ai-conv__edit")) return;
      var current = label.textContent;
      var field = el("input", "ai-conv__edit"); field.type = "text"; field.value = current; field.maxLength = 100;
      field.setAttribute("aria-label", "Conversation title");
      label.hidden = true; label.parentNode.insertBefore(field, label);
      field.focus(); field.select();
      var done = false;
      function finish(save) {
        if (done) return; done = true;
        var next = field.value.trim().replace(/\s+/g, " ");
        field.remove(); label.hidden = false;
        if (!save || !next || next === current) return;
        if (next.length < 3) { toast("Use a title of at least 3 characters.", "warning"); return; }
        label.textContent = next;
        postJSON(root.dataset.renameUrl.replace("/0/", "/" + row.dataset.conversationId + "/"), { title: next })
          .then(function (result) {
            if (!result.ok) throw new Error(result.data.error || "Could not rename this chat.");
            label.textContent = result.data.title; row.dataset.conversationTitle = result.data.title.toLowerCase();
            if (title && String(state.conversationId) === String(row.dataset.conversationId)) title.textContent = result.data.title;
          })
          .catch(function (error) { label.textContent = current; toast(error.message, "error"); });
      }
      field.addEventListener("keydown", function (event) {
        if (event.key === "Enter") { event.preventDefault(); finish(true); }
        if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); finish(false); }
      });
      field.addEventListener("blur", function () { finish(true); });
    }

    function confirmDelete(onAccept) {
      var modal = document.querySelector("[data-confirm-modal]");
      if (!modal) { if (window.confirm("Delete this conversation?")) onAccept(); return; }
      modal.querySelector("[data-confirm-title]").textContent = "Delete conversation?";
      modal.querySelector("[data-confirm-body]").textContent = "This permanently deletes the conversation.";
      var accept = modal.querySelector("[data-confirm-accept]");
      function cleanup() { accept.removeEventListener("click", accepted); }
      function accepted() { cleanup(); onAccept(); }
      accept.addEventListener("click", accepted);
      modal.querySelectorAll("[data-confirm-cancel]").forEach(function (b) { b.addEventListener("click", cleanup, { once: true }); });
      modal.classList.add("open");
      accept.focus();
    }

    function deleteConversation(row) {
      var id = row.dataset.conversationId;
      confirmDelete(function () {
        postJSON(root.dataset.deleteUrl.replace("/0/", "/" + id + "/"), {})
          .then(function (result) {
            if (!result.ok) throw new Error((result.data && result.data.error) || "Could not delete this chat.");
            if (String(state.conversationId) === String(id)) { window.location.href = root.dataset.baseUrl; return; }
            row.remove();
            if (!list.querySelector("[data-conversation-row]")) { var empty = list.querySelector("[data-conversation-empty]"); if (empty) empty.hidden = false; }
            toast("Conversation deleted.", "info");
          })
          .catch(function (error) { toast(error.message, "error"); });
      });
    }

    /* ---------- Asking ---------- */
    function ask(message, attachment) {
      if (!available || state.controller) return;
      if (!message && !attachment) return;
      var request = {
        message: message, attachment: attachment, mode: state.mode, module_id: state.moduleId || null,
        resource_id: state.resourceId || null, conversation_id: state.conversationId, response_style: state.responseStyle
      };
      state.lastRequest = request;
      hideEmpty(); setFollowups([]);
      userTurn((message || "Explain this attachment.") + (attachment ? "\n\n[Attached: " + attachment.name + "]" : ""));
      run(root.dataset.askUrl, request, pendingTurn(), function (data) {
        var isNew = !state.conversationId;
        state.conversationId = data.conversation_id;
        if (isNew) {
          addConversation(data.conversation_id, data.conversation_title);
          if (title) title.textContent = data.conversation_title;
          if (window.history && window.history.replaceState) window.history.replaceState(null, "", conversationUrl(data.conversation_id));
        }
      }, function () {
        // Give the unsent question back so nothing is lost.
        if (input && !input.value) { input.value = message; resizeInput(); }
        if (attachment && !state.attachment && attachChip) showAttachment(attachment);
      });
      if (input) { input.value = ""; resizeInput(); }
      clearAttachment();
    }

    function run(url, body, turn, onSuccess, onFailure) {
      state.controller = window.AbortController ? new AbortController() : null;
      setBusy(true);
      postJSON(url, body, { controller: state.controller, timeout: 90000 })
        .then(function (result) {
          if (!result.ok) {
            failAnswer(turn, result.data.error || "Biblion AI couldn't answer just now.", result.status >= 500 || result.status === 0);
            if (onFailure) onFailure();
            return;
          }
          fillAnswer(turn, result.data);
          setFollowups(result.data.followups);
          if (onSuccess) onSuccess(result.data);
          scrollToTurn(turn);
        })
        .catch(function (error) {
          failAnswer(turn, error.message, error.kind !== "session");
          if (onFailure) onFailure();
        })
        .finally(function () { state.controller = null; setBusy(false); if (input && window.matchMedia("(pointer: fine)").matches) input.focus(); });
    }

    function retry(turn) {
      if (!state.lastRequest || state.controller) return;
      var request = Object.assign({}, state.lastRequest, { conversation_id: state.conversationId });
      if (input && input.value === request.message) { input.value = ""; resizeInput(); }
      clearAttachment();
      turn.classList.add("ai-msg--pending");
      turn.querySelector(".ai-msg__body").innerHTML = '<div class="ai-typing" role="status"><span></span><span></span><span></span><em>Thinking…</em></div>';
      run(root.dataset.askUrl, request, turn, function (data) {
        var isNew = !state.conversationId;
        state.conversationId = data.conversation_id;
        if (isNew) { addConversation(data.conversation_id, data.conversation_title); if (title) title.textContent = data.conversation_title; }
      });
    }

    function regenerate(turn) {
      if (!state.conversationId || state.controller) return;
      var previous = turn.querySelector(".ai-msg__body").innerHTML;
      turn.classList.add("ai-msg--pending");
      turn.querySelector(".ai-msg__body").innerHTML = '<div class="ai-typing" role="status"><span></span><span></span><span></span><em>Regenerating…</em></div>';
      state.controller = window.AbortController ? new AbortController() : null;
      setBusy(true);
      postJSON(root.dataset.regenerateUrl, { conversation_id: state.conversationId, response_style: state.responseStyle }, { controller: state.controller, timeout: 90000 })
        .then(function (result) {
          if (!result.ok) throw new Error(result.data.error || "Could not regenerate the answer.");
          fillAnswer(turn, result.data); setFollowups(result.data.followups);
        })
        .catch(function (error) {
          turn.classList.remove("ai-msg--pending");
          turn.querySelector(".ai-msg__body").innerHTML = previous;
          if (error.kind !== "stopped") toast(error.message, "error");
        })
        .finally(function () { state.controller = null; setBusy(false); });
    }

    /* ---------- Feedback ---------- */
    function sendFeedback(turn, rating, unclear, note) {
      var id = turn.dataset.messageId; if (!id) return;
      var payload = { message_id: id };
      if (rating) payload.rating = rating;
      if (unclear) { payload.is_unclear = true; payload.note = note; }
      var status = turn.querySelector("[data-feedback-status]");
      if (status) status.textContent = "Sending…";
      postJSON(root.dataset.feedbackUrl, payload)
        .then(function (result) {
          if (!result.ok) throw new Error(result.data.error || "Feedback could not be saved.");
          turn.querySelectorAll("[data-rating]").forEach(function (b) {
            var on = Number(b.dataset.rating) === rating;
            b.classList.toggle("is-selected", on); b.setAttribute("aria-pressed", on ? "true" : "false");
          });
          if (unclear) { var panel = turn.querySelector("[data-feedback-report]"); if (panel) panel.hidden = true; }
          if (status) status.textContent = result.data.message || "Thanks.";
        })
        .catch(function (error) { if (status) status.textContent = ""; toast(error.message, "error"); });
    }

    /* ---------- Events ---------- */
    root.addEventListener("click", function (event) {
      var t = event.target;
      var hit;
      if ((hit = t.closest("[data-suggest]"))) {
        if (hit.dataset.suggestMode) selectMode(hit.dataset.suggestMode);
        ask(hit.dataset.suggest, null); return;
      }
      if ((hit = t.closest("[data-followup]"))) { ask(hit.dataset.followup, null); return; }
      if ((hit = t.closest("[data-retry]"))) { retry(hit.closest(".ai-msg")); return; }
      if ((hit = t.closest("[data-assistant-turn] [data-rating]"))) { sendFeedback(hit.closest("[data-assistant-turn]"), Number(hit.dataset.rating), false, ""); return; }
      if ((hit = t.closest("[data-report-toggle]"))) {
        var panel = hit.closest("[data-assistant-turn]").querySelector("[data-feedback-report]");
        panel.hidden = !panel.hidden; if (!panel.hidden) panel.querySelector("textarea").focus(); return;
      }
      if ((hit = t.closest("[data-report-cancel]"))) { hit.closest("[data-feedback-report]").hidden = true; return; }
      if ((hit = t.closest("[data-report-submit]"))) {
        var turnNode = hit.closest("[data-assistant-turn]");
        var note = turnNode.querySelector("[data-feedback-note]").value.trim();
        if (note.length < 6) { toast("Briefly describe what is wrong.", "warning"); return; }
        sendFeedback(turnNode, 1, true, note); return;
      }
      if ((hit = t.closest("[data-copy-answer]"))) {
        var answer = hit.closest("[data-assistant-turn]").querySelector(".ai-answer-document__content, .ai-msg__content");
        copyText(answer.innerText).then(function () { toast("Answer copied.", "success"); }); return;
      }
      if ((hit = t.closest("[data-copy-code]"))) {
        var code = hit.closest("pre").querySelector("code");
        var button = hit;
        copyText(code ? code.textContent : "").then(function () { button.textContent = "Copied"; setTimeout(function () { button.textContent = "Copy"; }, 1400); }); return;
      }
      if ((hit = t.closest("[data-regenerate]"))) { regenerate(hit.closest("[data-assistant-turn]")); return; }
      if ((hit = t.closest("[data-rename-conversation]"))) { startRename(hit.closest("[data-conversation-row]")); return; }
      if ((hit = t.closest("[data-delete-conversation]"))) { deleteConversation(hit.closest("[data-conversation-row]")); return; }
    });

    function selectMode(mode) {
      var pill = root.querySelector('[data-mode-pill="' + mode + '"]');
      if (!pill) return;
      root.querySelectorAll("[data-mode-pill]").forEach(function (item) {
        var on = item === pill;
        item.classList.toggle("is-active", on); item.setAttribute("aria-checked", on ? "true" : "false");
      });
      state.mode = mode;
    }
    root.querySelectorAll("[data-mode-pill]").forEach(function (pill) {
      pill.addEventListener("click", function () { selectMode(pill.dataset.modePill); if (input) input.focus(); });
    });

    if (form) form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (state.controller) { state.controller.abort(); return; }
      ask((input.value || "").trim(), state.attachment);
    });
    if (input) {
      input.addEventListener("input", resizeInput);
      input.addEventListener("keydown", function (event) {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
          event.preventDefault();
          if (!state.controller) form.requestSubmit();
        }
      });
      resizeInput();
    }
    if (attachInput) {
      root.querySelector("[data-chat-attach-button]").addEventListener("click", function () { attachInput.click(); });
      attachInput.addEventListener("change", function () { chooseAttachment(attachInput.files && attachInput.files[0]); });
      root.querySelector("[data-chat-attachment-clear]").addEventListener("click", clearAttachment);
    }
    if (moduleSelect) moduleSelect.addEventListener("change", function () {
      state.moduleId = moduleSelect.value || null;
      if (state.resourceId) state.resourceId = null;
    });
    if (styleSelect) styleSelect.addEventListener("change", function () { state.responseStyle = styleSelect.value || "guided"; });

    var search = root.querySelector("[data-conversation-search]");
    if (search) search.addEventListener("input", function () {
      var value = search.value.trim().toLowerCase(); var shown = 0;
      root.querySelectorAll("[data-conversation-row]").forEach(function (row) {
        var match = !value || row.dataset.conversationTitle.indexOf(value) !== -1;
        row.hidden = !match; if (match) shown += 1;
      });
      var none = root.querySelector("[data-search-empty]");
      if (none) none.hidden = !(value && shown === 0 && root.querySelector("[data-conversation-row]"));
    });

    root.querySelectorAll("[data-assistant-turn]").forEach(decorateCodeBlocks);
    if (!root.querySelector("[data-ai-empty-state]")) scrollToBottom();
  }

  document.addEventListener("DOMContentLoaded", initAIAssistant);
})();
