/* Biblion AI space: streamed answers with progressive Markdown, modes,
   attachments (files, camera photos, voice questions), dictation, read aloud,
   stop/retry/regenerate, feedback, sources and the conversation list.
   Camera and microphone only start after a click, and every feature hides or
   falls back cleanly when the browser lacks it or permission is refused.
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

  /* ---------- Progressive Markdown (while streaming) ----------
     A small, safe renderer: everything is escaped first, then a few block and
     inline forms are recognised. The server's sanitised HTML replaces it when
     the answer is complete. */
  function esc(value) {
    return String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function inlineMd(text) {
    var parts = esc(text).split(/(`[^`]+`)/);
    return parts.map(function (part) {
      if (/^`[^`]+`$/.test(part)) return "<code>" + part.slice(1, -1) + "</code>";
      return part
        .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
        .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>")
        .replace(/\[(P?\d{1,2})\]/g, '<span class="ai-cite">$1</span>');
    }).join("");
  }
  function tableRow(line, cell) {
    return "<tr>" + line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(function (c) {
      return "<" + cell + ">" + inlineMd(c.trim()) + "</" + cell + ">";
    }).join("") + "</tr>";
  }
  function renderMarkdownLite(md) {
    var lines = String(md || "").replace(/\r/g, "").split("\n");
    var out = [], para = [], i = 0, match;
    function flush() {
      if (para.length) { out.push("<p>" + para.map(inlineMd).join("<br>") + "</p>"); para = []; }
    }
    while (i < lines.length) {
      var line = lines[i];
      if ((match = line.match(/^\s*```\s*([\w+#.-]*)/))) {
        flush();
        var code = []; i += 1;
        while (i < lines.length && !/^\s*```/.test(lines[i])) { code.push(lines[i]); i += 1; }
        i += 1;
        out.push("<pre><code" + (match[1] ? ' class="language-' + esc(match[1]) + '"' : "") + ">" + esc(code.join("\n")) + "</code></pre>");
        continue;
      }
      if ((match = line.match(/^(#{1,4})\s+(.*)$/))) {
        flush(); out.push("<h" + match[1].length + ">" + inlineMd(match[2]) + "</h" + match[1].length + ">"); i += 1; continue;
      }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
        flush();
        var rows = [tableRow(line, "th")]; i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { rows.push(tableRow(lines[i], "td")); i += 1; }
        out.push('<div class="ai-table"><table><thead>' + rows[0] + "</thead><tbody>" + rows.slice(1).join("") + "</tbody></table></div>");
        continue;
      }
      if (/^\s*(?:[-*•]|\d+[.)])\s+/.test(line)) {
        flush();
        var ordered = /^\s*\d/.test(line), items = [];
        while (i < lines.length && /^\s*(?:[-*•]|\d+[.)])\s+/.test(lines[i])) {
          items.push("<li>" + inlineMd(lines[i].replace(/^\s*(?:[-*•]|\d+[.)])\s+/, "")) + "</li>"); i += 1;
        }
        out.push((ordered ? "<ol>" : "<ul>") + items.join("") + (ordered ? "</ol>" : "</ul>"));
        continue;
      }
      if (/^\s*>/.test(line)) { flush(); out.push("<blockquote><p>" + inlineMd(line.replace(/^\s*>\s?/, "")) + "</p></blockquote>"); i += 1; continue; }
      if (/^\s*(?:-{3,}|\*{3,}|---ANSWERS---)\s*$/.test(line)) { flush(); out.push("<hr>"); i += 1; continue; }
      if (!line.trim()) { flush(); i += 1; continue; }
      para.push(line); i += 1;
    }
    flush();
    return out.join("");
  }

  /* ---------- Helpers for media ---------- */
  function blobToBase64(blob) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () { resolve(String(reader.result).split(",")[1] || ""); };
      reader.onerror = function () { reject(new Error("That file could not be read.")); };
      reader.readAsDataURL(blob);
    });
  }
  // Re-encode a photo as JPEG no wider than 2000 px (handles HEIC from phones and huge images).
  function imageToJpeg(source, width, height) {
    var scale = Math.min(1, 2000 / Math.max(width, height));
    var canvas = document.createElement("canvas");
    canvas.width = Math.round(width * scale); canvas.height = Math.round(height * scale);
    canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
    return new Promise(function (resolve, reject) {
      canvas.toBlob(function (blob) { if (blob) resolve(blob); else reject(new Error("The photo could not be processed.")); }, "image/jpeg", 0.85);
    });
  }
  function fileToJpeg(file) {
    return new Promise(function (resolve, reject) {
      var url = URL.createObjectURL(file);
      var img = new Image();
      img.onload = function () { imageToJpeg(img, img.naturalWidth, img.naturalHeight).then(resolve, reject).finally(function () { URL.revokeObjectURL(url); }); };
      img.onerror = function () { URL.revokeObjectURL(url); reject(new Error("That image type can't be read here. Use a JPEG or PNG.")); };
      img.src = url;
    });
  }
  function swahiliLikely(text) {
    var words = (text.toLowerCase().match(/[a-z']+/g) || []);
    if (words.length < 4) return false;
    var hits = words.filter(function (w) { return /^(ni|na|ya|wa|kwa|za|katika|hii|hiyo|kama|lakini|sana|pia|kuwa|kwamba|hivyo|jinsi|moja|mbili|sheria|jibu|swali)$/.test(w); }).length;
    return hits / words.length > 0.12;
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
      setupReadAloud(turn);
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
    function attachBlob(blob, name) {
      if (blob.size > MAX_ATTACHMENT) { toast("Attachments must be 8 MB or smaller.", "warning"); clearAttachment(); return; }
      blobToBase64(blob)
        .then(function (data) { showAttachment({ name: name, mime: blob.type, data: data }); if (input) input.focus(); })
        .catch(function (error) { toast(error.message, "error"); clearAttachment(); });
    }
    function chooseAttachment(file) {
      if (!file) return;
      var isImage = /^image\//.test(file.type || "") || /\.(heic|heif)$/i.test(file.name || "");
      // Photos in other formats (e.g. HEIC) or over the limit are converted to a smaller JPEG.
      if (isImage && (ATTACHMENT_TYPES.indexOf(file.type) === -1 || file.size > MAX_ATTACHMENT)) {
        fileToJpeg(file)
          .then(function (blob) { attachBlob(blob, (file.name || "photo").replace(/\.[^.]+$/, "") + ".jpg"); })
          .catch(function (error) { toast(error.message, "warning"); clearAttachment(); });
        return;
      }
      if (ATTACHMENT_TYPES.indexOf(file.type) === -1) { toast("Attach a PNG, JPEG or WebP image, or a PDF.", "warning"); clearAttachment(); return; }
      attachBlob(file, file.name);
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

    /* ---------- Asking (streamed, with a JSON fallback) ---------- */
    var canStream = !!(window.ReadableStream && window.TextDecoder && window.fetch && root.dataset.streamUrl);

    function nearBottom() { return !chat || chat.scrollHeight - chat.scrollTop - chat.clientHeight < 120; }

    function streamingBody(turn) {
      var body = turn.querySelector(".ai-msg__body");
      body.innerHTML = "";
      var doc = el("article", "ai-answer-document is-streaming");
      var head = el("header", "ai-answer-document__header"); head.appendChild(el("span", "", "Writing…"));
      var content = el("div", "ai-answer-document__content");
      doc.appendChild(head); doc.appendChild(content);
      var wrap = el("div", "ai-msg__content chat-bubble--assistant"); wrap.appendChild(doc);
      body.appendChild(wrap);
      return content;
    }

    // POST to the stream endpoint and call onDelta(text) per chunk. Resolves with
    // {ok, status, data} like postJSON, where data is the final "done" payload.
    function postStream(body, controller, onDelta) {
      var timedOut = false;
      var timer = controller ? window.setTimeout(function () { timedOut = true; controller.abort(); }, 120000) : null;
      return fetch(root.dataset.streamUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/x-ndjson, application/json", "X-CSRFToken": csrfToken() },
        body: JSON.stringify(body), credentials: "same-origin", signal: controller ? controller.signal : undefined
      }).then(function (response) {
        var type = response.headers.get("Content-Type") || "";
        if (type.indexOf("application/x-ndjson") === -1) {
          if (response.redirected || type.indexOf("application/json") === -1) {
            var expired = new Error(response.status >= 500 ? "Something went wrong on the server. Please try again." : "Your session has expired. Refresh the page and sign in again.");
            expired.kind = "session"; throw expired;
          }
          return response.json().then(function (data) { return { ok: false, status: response.status, data: data }; });
        }
        var reader = response.body.getReader();
        var decoder = new TextDecoder();
        var buffer = "", final = null;
        function handle(line) {
          if (!line.trim()) return;
          var event; try { event = JSON.parse(line); } catch (e) { return; }
          if (event.type === "delta") onDelta(event.text || "");
          else final = event;
        }
        function pump() {
          return reader.read().then(function (chunk) {
            if (chunk.done) {
              handle(buffer);
              if (!final) final = { type: "error", error: "The connection closed before the answer finished. Please try again." };
              return { ok: final.type === "done", status: final.type === "done" ? 200 : 503, data: final };
            }
            buffer += decoder.decode(chunk.value, { stream: true });
            var lines = buffer.split("\n"); buffer = lines.pop();
            lines.forEach(handle);
            return pump();
          });
        }
        return pump();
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

    // Runs one request (ask or regenerate) into `turn`. Streams when the browser can.
    function run(body, turn, handlers) {
      handlers = handlers || {};
      state.controller = window.AbortController ? new AbortController() : null;
      setBusy(true);
      var raw = "", content = null, frame = 0;
      function paint() {
        frame = 0;
        if (!content) content = streamingBody(turn);
        var stick = nearBottom();
        content.innerHTML = renderMarkdownLite(raw);
        if (stick && chat) chat.scrollTop = chat.scrollHeight;
      }
      var request = canStream
        ? postStream(body, state.controller, function (text) {
            raw += text;
            if (!frame) frame = window.requestAnimationFrame ? window.requestAnimationFrame(paint) : (paint(), 0);
          })
        : postJSON(body.regenerate ? root.dataset.regenerateUrl : root.dataset.askUrl, body, { controller: state.controller, timeout: 90000 });
      return request
        .then(function (result) {
          if (frame && window.cancelAnimationFrame) window.cancelAnimationFrame(frame);
          if (!result.ok) {
            var message = (result.data && result.data.error) || "Biblion AI couldn't answer just now.";
            if (handlers.onFailure && handlers.onFailure(message, raw)) return;
            if (raw) keepPartial(turn, raw, message);
            else failAnswer(turn, message, result.status >= 500 || result.status === 0);
            return;
          }
          fillAnswer(turn, result.data);
          setFollowups(result.data.followups);
          if (handlers.onSuccess) handlers.onSuccess(result.data);
          if (!canStream) scrollToTurn(turn);
        })
        .catch(function (error) {
          if (frame && window.cancelAnimationFrame) window.cancelAnimationFrame(frame);
          if (handlers.onFailure && handlers.onFailure(error.message, raw, error.kind)) return;
          if (raw) keepPartial(turn, raw, error.kind === "stopped" ? "Stopped. This answer was not saved." : error.message);
          else failAnswer(turn, error.message, error.kind !== "session");
        })
        .finally(function () { state.controller = null; setBusy(false); if (input && window.matchMedia("(pointer: fine)").matches) input.focus(); });
    }

    // A stopped or broken stream keeps what was written, with a note and a retry.
    function keepPartial(turn, raw, message) {
      turn.classList.remove("ai-msg--pending");
      var body = turn.querySelector(".ai-msg__body");
      body.innerHTML = "";
      var wrap = el("div", "ai-msg__content chat-bubble--assistant");
      var doc = el("article", "ai-answer-document");
      var content = el("div", "ai-answer-document__content"); content.innerHTML = renderMarkdownLite(raw);
      doc.appendChild(content); wrap.appendChild(doc); body.appendChild(wrap);
      var box = el("div", "ai-error ai-error--soft");
      box.appendChild(el("p", "", message));
      var retryButton = el("button", "btn btn-ghost btn-sm", "Try again"); retryButton.type = "button"; retryButton.dataset.retry = "";
      box.appendChild(retryButton);
      body.appendChild(box);
      decorateCodeBlocks(turn);
    }

    function onNewConversation(data) {
      var isNew = !state.conversationId;
      state.conversationId = data.conversation_id;
      if (isNew) {
        addConversation(data.conversation_id, data.conversation_title);
        if (title) title.textContent = data.conversation_title;
        if (window.history && window.history.replaceState) window.history.replaceState(null, "", conversationUrl(data.conversation_id));
      }
    }

    function ask(message, attachment, label) {
      if (!available || state.controller) return;
      if (!message && !attachment) return;
      var request = {
        message: message, attachment: attachment, mode: state.mode, module_id: state.moduleId || null,
        resource_id: state.resourceId || null, conversation_id: state.conversationId, response_style: state.responseStyle
      };
      state.lastRequest = request;
      hideEmpty(); setFollowups([]);
      var isVoice = attachment && /^audio\//.test(attachment.mime);
      var shown = label || ((message || "Explain this attachment.") + (attachment ? "\n\n[Attached: " + attachment.name + "]" : ""));
      var bubble = userTurn(shown).querySelector(".ai-msg__bubble");
      if (canStream && chat) chat.scrollTop = chat.scrollHeight;
      run(request, pendingTurn(), {
        onSuccess: function (data) {
          onNewConversation(data);
          if (data.user_text && (isVoice || attachment)) bubble.textContent = data.user_text;
        },
        onFailure: function () {
          // Give the unsent question back so nothing is lost.
          if (input && !input.value && message) { input.value = message; resizeInput(); }
          if (attachment && !isVoice && !state.attachment && attachChip) showAttachment(attachment);
          return false;
        }
      });
      if (input) { input.value = ""; resizeInput(); }
      if (!isVoice) clearAttachment();
    }

    function retry(turn) {
      if (!state.lastRequest || state.controller) return;
      var request = Object.assign({}, state.lastRequest, { conversation_id: state.conversationId });
      if (input && input.value === request.message) { input.value = ""; resizeInput(); }
      clearAttachment();
      turn.classList.add("ai-msg--pending");
      turn.querySelector(".ai-msg__body").innerHTML = '<div class="ai-typing" role="status"><span></span><span></span><span></span><em>Thinking…</em></div>';
      run(request, turn, { onSuccess: onNewConversation });
    }

    function regenerate(turn) {
      if (!state.conversationId || state.controller) return;
      stopSpeaking();
      var previous = turn.querySelector(".ai-msg__body").innerHTML;
      turn.classList.add("ai-msg--pending");
      turn.querySelector(".ai-msg__body").innerHTML = '<div class="ai-typing" role="status"><span></span><span></span><span></span><em>Regenerating…</em></div>';
      run({ regenerate: true, conversation_id: state.conversationId, response_style: state.responseStyle }, turn, {
        onFailure: function (message, raw, kind) {
          turn.classList.remove("ai-msg--pending", "ai-msg--error");
          turn.querySelector(".ai-msg__body").innerHTML = previous;
          decorateCodeBlocks(turn); setupReadAloud(turn);
          if (kind !== "stopped") toast(message, "error");
          return true;
        }
      });
    }

    /* ---------- Read aloud ---------- */
    var speech = window.speechSynthesis && window.SpeechSynthesisUtterance ? window.speechSynthesis : null;
    var speakingTurn = null;
    function setupReadAloud(scope) {
      if (!speech) return;
      scope.querySelectorAll("[data-read-aloud]").forEach(function (b) { b.hidden = false; });
    }
    function setReadButton(turn, on) {
      var button = turn && turn.querySelector("[data-read-aloud]");
      if (!button) return;
      button.setAttribute("aria-pressed", on ? "true" : "false");
      button.classList.toggle("is-selected", on);
      var label = button.querySelector("[data-read-label]"); if (label) label.textContent = on ? "Stop reading" : "Read aloud";
    }
    function stopSpeaking() {
      if (!speech) return;
      speech.cancel();
      if (speakingTurn) setReadButton(speakingTurn, false);
      speakingTurn = null;
    }
    function readAloud(turn) {
      if (!speech) return;
      if (speakingTurn === turn) { stopSpeaking(); return; }
      stopSpeaking();
      var source = turn.querySelector(".ai-answer-document__content, .ai-msg__content");
      if (!source) return;
      var copy = source.cloneNode(true);
      copy.querySelectorAll("pre, .code-copy, .code-language, .ai-cite, .study-flashcard__hint").forEach(function (n) { n.remove(); });
      var text = (copy.innerText || copy.textContent || "").replace(/\s+/g, " ").trim();
      if (!text) return;
      var lang = swahiliLikely(text) ? "sw" : "en";
      var voices = speech.getVoices ? speech.getVoices() : [];
      var voice = voices.filter(function (v) { return (v.lang || "").toLowerCase().indexOf(lang) === 0; })[0];
      // Long answers are spoken sentence by sentence (some engines stop after ~15 s of one utterance).
      var parts = text.match(/[^.!?]+[.!?]*\s*/g) || [text];
      speakingTurn = turn; setReadButton(turn, true);
      parts.forEach(function (part, index) {
        var utterance = new SpeechSynthesisUtterance(part);
        utterance.lang = voice ? voice.lang : (lang === "sw" ? "sw-TZ" : (document.documentElement.lang || "en"));
        if (voice) utterance.voice = voice;
        if (index === parts.length - 1) utterance.onend = function () { if (speakingTurn === turn) { setReadButton(turn, false); speakingTurn = null; } };
        utterance.onerror = function () { if (speakingTurn === turn) { setReadButton(turn, false); speakingTurn = null; } };
        speech.speak(utterance);
      });
    }

    /* ---------- Camera ---------- */
    var camera = root.querySelector("[data-camera]");
    var cameraVideo = root.querySelector("[data-camera-video]");
    var cameraInput = root.querySelector("[data-camera-input]");
    var cameraMessage = root.querySelector("[data-camera-message]");
    var cameraOpener = root.querySelector("[data-camera-open]");
    var cameraStream = null, cameraFacing = "environment";
    // The viewfinder covers the whole screen, so it lives outside the page's stacking contexts.
    if (camera) document.body.appendChild(camera);
    var hasLiveCamera = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.isSecureContext !== false);

    function stopCamera() {
      if (cameraStream) cameraStream.getTracks().forEach(function (track) { track.stop(); });
      cameraStream = null;
      if (cameraVideo) cameraVideo.srcObject = null;
    }
    function closeCamera() {
      stopCamera();
      if (camera) camera.hidden = true;
      document.removeEventListener("keydown", cameraKeys);
      if (cameraOpener) cameraOpener.focus();
    }
    function cameraKeys(event) { if (event.key === "Escape") { event.preventDefault(); closeCamera(); } }
    function cameraProblem(message) {
      stopCamera();
      cameraMessage.textContent = message; cameraMessage.hidden = false;
      camera.querySelector("[data-camera-capture]").hidden = true;
      camera.querySelector("[data-camera-switch]").hidden = true;
      camera.querySelector("[data-camera-file]").hidden = false;
    }
    function startCamera() {
      stopCamera();
      return navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: cameraFacing }, width: { ideal: 1920 }, height: { ideal: 1080 } }, audio: false })
        .then(function (stream) {
          if (camera.hidden) { stream.getTracks().forEach(function (t) { t.stop(); }); return; }
          cameraStream = stream; cameraVideo.srcObject = stream;
          var playing = cameraVideo.play(); if (playing && playing.catch) playing.catch(function () {});
          if (navigator.mediaDevices.enumerateDevices) navigator.mediaDevices.enumerateDevices().then(function (devices) {
            var cams = devices.filter(function (d) { return d.kind === "videoinput"; });
            camera.querySelector("[data-camera-switch]").hidden = cams.length < 2;
          }).catch(function () {});
        })
        .catch(function (error) {
          var name = error && error.name;
          cameraProblem(name === "NotAllowedError" || name === "SecurityError"
            ? "Camera access was blocked. Allow it in your browser settings, or choose a photo instead."
            : name === "NotFoundError" || name === "OverconstrainedError" ? "No camera was found. Choose a photo instead."
            : "The camera couldn't start. Choose a photo instead.");
        });
    }
    function openCamera() {
      if (!hasLiveCamera || !camera) { if (cameraInput) cameraInput.click(); return; }
      cameraMessage.hidden = true;
      camera.querySelector("[data-camera-capture]").hidden = false;
      camera.querySelector("[data-camera-file]").hidden = true;
      camera.hidden = false;
      document.addEventListener("keydown", cameraKeys);
      camera.querySelector("[data-camera-close]").focus();
      startCamera();
    }
    function capturePhoto() {
      if (!cameraStream || !cameraVideo.videoWidth) return;
      imageToJpeg(cameraVideo, cameraVideo.videoWidth, cameraVideo.videoHeight)
        .then(function (blob) {
          var stamp = new Date();
          attachBlob(blob, "Photo " + stamp.toTimeString().slice(0, 5) + ".jpg");
          closeCamera();
        })
        .catch(function (error) { toast(error.message, "error"); });
    }

    /* ---------- Dictation (Web Speech API) ---------- */
    var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    var dictateButton = root.querySelector("[data-dictate]");
    var recognition = null, dictationBase = "";
    function setDictating(on) {
      if (!dictateButton) return;
      dictateButton.setAttribute("aria-pressed", on ? "true" : "false");
      dictateButton.classList.toggle("is-recording", on);
      dictateButton.title = on ? "Stop dictation" : "Dictate into the message box";
    }
    function toggleDictation() {
      if (recognition) { recognition.stop(); return; }
      try { recognition = new Recognition(); } catch (e) { recognition = null; toast("Dictation isn't available in this browser.", "warning"); return; }
      var lang = (navigator.language || "en-US");
      recognition.lang = /^sw/i.test(lang) ? "sw-TZ" : lang;
      recognition.interimResults = true; recognition.continuous = true;
      dictationBase = input.value ? input.value.replace(/\s*$/, " ") : "";
      recognition.onresult = function (event) {
        var finalText = "", interim = "";
        for (var i = 0; i < event.results.length; i += 1) {
          if (event.results[i].isFinal) finalText += event.results[i][0].transcript;
          else interim += event.results[i][0].transcript;
        }
        input.value = dictationBase + finalText + interim; resizeInput();
      };
      recognition.onerror = function (event) {
        var messages = {
          "not-allowed": "Microphone access was blocked. Allow it in your browser settings.",
          "service-not-allowed": "Dictation isn't allowed in this browser.",
          "no-speech": "No speech was heard. Try again.",
          "audio-capture": "No microphone was found.",
          "network": "Dictation needs an internet connection."
        };
        if (event.error !== "aborted") toast(messages[event.error] || "Dictation stopped.", "warning");
      };
      recognition.onend = function () { recognition = null; setDictating(false); if (input) input.focus(); };
      try { recognition.start(); setDictating(true); }
      catch (e) { recognition = null; setDictating(false); toast("Dictation couldn't start.", "warning"); }
    }

    /* ---------- Voice questions (MediaRecorder -> Gemini audio) ---------- */
    var voiceButton = root.querySelector("[data-voice-question]");
    var recorderBar = root.querySelector("[data-recorder]");
    var recorderTime = root.querySelector("[data-recorder-time]");
    var recorder = null, recorderChunks = [], recorderTimer = null, recorderStarted = 0, recorderSend = false;
    var MAX_VOICE_SECONDS = 120;
    var canRecord = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder && window.isSecureContext !== false);
    function recordingType() {
      var types = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
      if (!MediaRecorder.isTypeSupported) return "";
      for (var i = 0; i < types.length; i += 1) if (MediaRecorder.isTypeSupported(types[i])) return types[i];
      return "";
    }
    function elapsed() { return Math.floor((Date.now() - recorderStarted) / 1000); }
    function clock(seconds) { return Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0"); }
    function stopRecording(send) {
      if (!recorder) return;
      recorderSend = send;
      if (recorder.state !== "inactive") recorder.stop();
    }
    function startRecording() {
      if (recorder || state.controller) return;
      if (recognition) recognition.stop();
      navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
        .then(function (stream) {
          var type = recordingType();
          try { recorder = type ? new MediaRecorder(stream, { mimeType: type, audioBitsPerSecond: 32000 }) : new MediaRecorder(stream); }
          catch (e) { stream.getTracks().forEach(function (t) { t.stop(); }); toast("Recording isn't supported in this browser.", "warning"); return; }
          recorderChunks = []; recorderSend = false;
          recorder.ondataavailable = function (event) { if (event.data && event.data.size) recorderChunks.push(event.data); };
          recorder.onstop = function () {
            stream.getTracks().forEach(function (t) { t.stop(); });
            window.clearInterval(recorderTimer);
            var seconds = elapsed();
            var mime = (recorder.mimeType || type || "audio/webm").split(";")[0];
            recorder = null;
            recorderBar.hidden = true; root.classList.remove("is-recording");
            if (voiceButton) voiceButton.focus();
            if (!recorderSend) return;
            var blob = new Blob(recorderChunks, { type: mime });
            recorderChunks = [];
            if (seconds < 1 || blob.size < 800) { toast("That recording was too short.", "warning"); return; }
            if (blob.size > MAX_ATTACHMENT) { toast("Voice questions must be 8 MB or smaller (about 2 minutes).", "warning"); return; }
            blobToBase64(blob).then(function (data) {
              var typed = (input.value || "").trim();
              ask(typed, { name: "Voice question", mime: mime, data: data }, (typed ? typed + "\n\n" : "") + "Voice question (" + clock(seconds) + ")");
            }).catch(function (error) { toast(error.message, "error"); });
          };
          recorder.start(1000);
          recorderStarted = Date.now();
          recorderTime.textContent = "0:00";
          recorderBar.hidden = false; root.classList.add("is-recording");
          root.querySelector("[data-recorder-send]").focus();
          recorderTimer = window.setInterval(function () {
            var seconds = elapsed();
            recorderTime.textContent = clock(seconds);
            if (seconds >= MAX_VOICE_SECONDS) stopRecording(true);
          }, 500);
        })
        .catch(function (error) {
          var name = error && error.name;
          toast(name === "NotAllowedError" || name === "SecurityError" ? "Microphone access was blocked. Allow it in your browser settings."
            : name === "NotFoundError" ? "No microphone was found." : "The microphone couldn't start.", "warning");
        });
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
      if ((hit = t.closest("[data-prefill]"))) {
        if (hit.dataset.suggestMode) selectMode(hit.dataset.suggestMode);
        if (input) { input.value = hit.dataset.prefill; resizeInput(); input.focus(); input.setSelectionRange(input.value.length, input.value.length); }
        return;
      }
      if ((hit = t.closest("[data-read-aloud]"))) { readAloud(hit.closest("[data-assistant-turn]")); return; }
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
      if (recorder) { stopRecording(true); return; }
      if (state.controller) { state.controller.abort(); return; }
      if (recognition) recognition.stop();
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

    /* ---------- Camera, dictation, voice: shown only where they can work ---------- */
    if (cameraOpener && available) {
      cameraOpener.addEventListener("click", openCamera);
      camera.querySelector("[data-camera-close]").addEventListener("click", closeCamera);
      camera.querySelector("[data-camera-capture]").addEventListener("click", capturePhoto);
      camera.querySelector("[data-camera-switch]").addEventListener("click", function () {
        cameraFacing = cameraFacing === "environment" ? "user" : "environment"; startCamera();
      });
      camera.querySelector("[data-camera-file]").addEventListener("click", function () { closeCamera(); if (cameraInput) cameraInput.click(); });
      if (cameraInput) cameraInput.addEventListener("change", function () { chooseAttachment(cameraInput.files && cameraInput.files[0]); cameraInput.value = ""; });
    }
    if (dictateButton && Recognition) { dictateButton.hidden = false; dictateButton.addEventListener("click", toggleDictation); }
    if (voiceButton && canRecord) {
      voiceButton.hidden = false;
      voiceButton.addEventListener("click", startRecording);
      root.querySelector("[data-recorder-cancel]").addEventListener("click", function () { stopRecording(false); });
      root.querySelector("[data-recorder-send]").addEventListener("click", function () { stopRecording(true); });
    }
    window.addEventListener("pagehide", function () { stopCamera(); stopRecording(false); stopSpeaking(); if (recognition) recognition.abort(); });

    setupReadAloud(root);
    root.querySelectorAll("[data-assistant-turn]").forEach(decorateCodeBlocks);
    if (!root.querySelector("[data-ai-empty-state]")) scrollToBottom();
  }

  document.addEventListener("DOMContentLoaded", initAIAssistant);
})();
