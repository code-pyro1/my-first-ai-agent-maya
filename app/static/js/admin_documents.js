/* Admin "Teach the assistant" page.
 *
 * Plain-English, numbered workflow:
 *   1 pick a file -> 2 press Upload -> 3 robot reads & learns (auto-polls)
 *   -> 4 check the words (auto-preview when ready) -> 5 Show to visitors.
 * Every action gives feedback right where the button was pressed.
 */
(function () {
  "use strict";

  var pollTimer = null;
  var preview = { versionId: null, page: 1, pageSize: 10, totalPages: 0 };
  var seenReady = {}; // version_id -> true: auto-show the preview once per version
  var WORKING = ["queued", "extracting", "embedding"];

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function showError(message) {
    var banner = document.querySelector("[data-doc-error]");
    if (!banner) return;
    banner.textContent = message || "";
    banner.hidden = !message;
    if (message) banner.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function showSuccess(message, showLink) {
    var banner = document.querySelector("[data-doc-success]");
    if (!banner) return;
    banner.querySelector("[data-doc-success-text]").textContent = message || "";
    var link = banner.querySelector("[data-doc-success-link]");
    if (link) link.hidden = !showLink;
    banner.hidden = !message;
    if (message) banner.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function showFormError(message) {
    var banner = document.querySelector("[data-form-error]");
    if (!banner) return;
    banner.textContent = message || "";
    banner.hidden = !message;
  }

  /* ---------------------------------------------------------- upload status */
  var STEP_LABELS = {
    send: "Sending your file into the app",
    read: "Step 3a: the robot reads the words out of your file",
    learn: "Step 3b: the robot learns the words, so it can find them when a visitor asks",
    saved: "Saved safely in the knowledge box. Nobody can see it yet — that is Step 5",
  };

  function setStep(name, state) {
    // state: "todo" | "active" | "done" | "failed"
    var item = document.querySelector('[data-step="' + name + '"]');
    if (!item) return;
    var mark = item.querySelector(".upload-status__mark");
    item.classList.remove("is-active", "is-done", "is-failed");
    if (state === "active") {
      item.classList.add("is-active");
      mark.textContent = "⏳";
    } else if (state === "done") {
      item.classList.add("is-done");
      mark.textContent = "✔";
    } else if (state === "failed") {
      item.classList.add("is-failed");
      mark.textContent = "✘";
    } else {
      mark.textContent = "•";
    }
  }

  function resetUploadStatus() {
    var box = document.querySelector("[data-upload-status]");
    if (!box) return;
    box.hidden = false;
    ["send", "read", "learn", "saved"].forEach(function (name) {
      setStep(name, "todo");
    });
    var done = document.querySelector("[data-upload-done]");
    if (done) done.hidden = true;
  }

  function markUploadLearned() {
    ["send", "read", "learn", "saved"].forEach(function (name) {
      setStep(name, "done");
    });
    var done = document.querySelector("[data-upload-done]");
    if (done) done.hidden = false;
  }

  /* --------------------------------------------------------------- helpers */
  function prettyTitle(filename) {
    var base = (filename || "").replace(/\.[^.]+$/, "");
    base = base.replace(/[-_]+/g, " ").replace(/\s+/g, " ").trim();
    if (base) base = base.charAt(0).toUpperCase() + base.slice(1);
    return base.slice(0, 120);
  }

  function humanSize(bytes) {
    if (bytes < 1024) return bytes + " bytes";
    if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function stateWords(state) {
    return {
      queued: "waiting its turn",
      extracting: "reading the words",
      embedding: "learning the words",
      ready: "ready — the robot has learned this file",
      failed: "could not finish",
      revoked: "removed",
      purged: "replaced by a newer file",
    }[state] || state;
  }

  function isWorking(version) {
    return version && WORKING.indexOf(version.processing_state) !== -1;
  }

  /* ------------------------------------------------------------ mutations */
  async function mutate(run, successMessage, successLink) {
    showError("");
    showSuccess("");
    try {
      var result = await run();
      if (successMessage) showSuccess(successMessage, successLink);
      await loadDocuments();
      return result;
    } catch (error) {
      if (error.code === "STALE_RECORD") {
        showError("This document changed in another tab. The list has been refreshed — look at the current state, then try again.");
        await loadDocuments();
      } else {
        showError(error.message || "That action could not be completed. Please try again.");
      }
      return null;
    }
  }

  function jsonMutation(method, url, body) {
    return function () {
      return SG.request(method, url, body);
    };
  }

  /* -------------------------------------------------------------- actions */
  function renderActions(container, doc) {
    var actions = doc.permitted_actions || [];
    var rowVersion = doc.row_version;

    ["active_version", "review_version", "pending_version"].forEach(function (key) {
      var version = doc[key];
      if (!version) return;
      var button = el(
        "button", "button button--secondary button--small",
        "👀 Look at the words (version " + version.version_number + ")"
      );
      button.type = "button";
      button.addEventListener("click", function () {
        loadPreview(version.id, 1);
      });
      container.appendChild(button);
    });

    function publishButton(version, label) {
      var wrap = el("span", "inline publish-box");
      var checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.id = "ack-" + version.id;
      var ackLabel = el(
        "label", "small",
        "Tick this box to say: yes, visitors may read short parts of this file"
      );
      ackLabel.htmlFor = checkbox.id;
      var button = el("button", "button button--small publish-button", label);
      button.type = "button";
      button.disabled = true;
      checkbox.addEventListener("change", function () {
        button.disabled = !checkbox.checked;
      });
      button.addEventListener("click", function () {
        mutate(jsonMutation("POST", "/api/admin/documents/" + doc.id + "/publish", {
          version_id: version.id,
          expected_row_version: rowVersion,
          acknowledged_publication: true,
        }), "🎉 Done — Step 5 complete! Visitors can now ask the assistant about this document.", true);
      });
      wrap.appendChild(checkbox);
      wrap.appendChild(ackLabel);
      wrap.appendChild(button);
      container.appendChild(wrap);
    }

    if (actions.indexOf("publish_pending") !== -1 && doc.pending_version) {
      publishButton(doc.pending_version, "✅ Step 5: Show to visitors");
    }
    if (actions.indexOf("publish_review") !== -1 && doc.review_version) {
      publishButton(doc.review_version, "✅ Show to visitors again");
    }
    if (actions.indexOf("retry_pending") !== -1 && doc.pending_version) {
      var retry = el("button", "button button--secondary button--small", "↻ Try again — robot, learn this file");
      retry.type = "button";
      retry.addEventListener("click", function () {
        mutate(jsonMutation("POST", "/api/admin/versions/" + doc.pending_version.id + "/retry", {
          expected_row_version: rowVersion,
        }), "✔ Queued again. The robot will try to learn the file now — watch this card.");
      });
      container.appendChild(retry);
    }
    if (actions.indexOf("discard_pending") !== -1) {
      var discard = el("button", "button button--quiet button--small", "Throw away this draft");
      discard.type = "button";
      discard.addEventListener("click", function () {
        if (!window.confirm("Throw away the unpublished draft? The version visitors can see stays unchanged.")) return;
        mutate(function () {
          return SG.request("DELETE", "/api/admin/documents/" + doc.id + "/pending?expected_row_version=" + rowVersion);
        }, "Draft thrown away.");
      });
      container.appendChild(discard);
    }
    if (actions.indexOf("unpublish") !== -1) {
      var unpublish = el("button", "button button--secondary button--small", "Hide from visitors");
      unpublish.type = "button";
      unpublish.addEventListener("click", function () {
        if (!window.confirm("Hide this document? The assistant will stop using it straight away. You can show it again later.")) return;
        mutate(jsonMutation("POST", "/api/admin/documents/" + doc.id + "/unpublish", {
          expected_row_version: rowVersion,
        }), "Hidden. The assistant will no longer use this document.");
      });
      container.appendChild(unpublish);
    }
    if (actions.indexOf("upload_replacement") !== -1) {
      var replaceWrap = el("span", "inline replacement-box");
      var replaceLabel = el("label", "small", "Got a newer version of this file? ");
      var fileInput = document.createElement("input");
      fileInput.type = "file";
      fileInput.accept = ".pdf,.docx,.txt";
      fileInput.setAttribute("aria-label", "Newer file for " + doc.title);
      replaceLabel.appendChild(fileInput);
      var replaceButton = el("button", "button button--secondary button--small", "Upload newer version");
      replaceButton.type = "button";
      replaceButton.addEventListener("click", async function () {
        if (!fileInput.files || !fileInput.files[0]) {
          showError("First choose the newer file (the “Choose file” box on this card), then press Upload newer version.");
          return;
        }
        await mutate(function () {
          var formData = new FormData();
          formData.append("file", fileInput.files[0]);
          formData.append("expected_row_version", String(rowVersion));
          return SG.requestMultipart("POST", "/api/admin/documents/" + doc.id + "/versions", formData);
        }, "✔ Newer version sent. The robot is learning it now as a private draft — check the words, then Step 5 to show it.");
      });
      replaceWrap.appendChild(replaceLabel);
      replaceWrap.appendChild(replaceButton);
      container.appendChild(replaceWrap);
    }
    if (actions.indexOf("delete") !== -1) {
      var remove = el("button", "button button--danger button--small", "Delete forever");
      remove.type = "button";
      remove.addEventListener("click", function () {
        if (!window.confirm("Delete this document and everything the robot learned from it? This cannot be undone.")) return;
        mutate(function () {
          return SG.request("DELETE", "/api/admin/documents/" + doc.id + "?expected_row_version=" + rowVersion);
        }, "Deleted forever.");
      });
      container.appendChild(remove);
    }
  }

  /* --------------------------------------------------------------- cards */
  function versionStatusLine(key, version) {
    // Returns a friendly status box for one version, or null.
    if (!version) return null;
    var box = el("div", "doc-status");
    var state = version.processing_state;
    var label = key === "active_version"
      ? "Visitors can ask about this version now"
      : key === "review_version"
        ? "Saved version that is hidden right now"
        : "Newest upload";
    var title = el("p", "doc-status__title", "");
    title.appendChild(el("strong", null, label + " "));
    title.appendChild(el("span", "small muted", "(version " + version.version_number + ", " + (version.original_filename || "file") + ")"));
    box.appendChild(title);

    if (isWorking(version)) {
      box.classList.add("doc-status--working");
      var doneParts = version.completed_chunks || 0;
      var totalParts = version.total_chunks || 0;
      var where = state === "queued"
        ? "⏳ Step 3: waiting its turn — the robot will start in a moment."
        : state === "extracting"
          ? "⏳ Step 3a: the robot is reading the words…"
          : "⏳ Step 3b: the robot is learning the words…";
      box.appendChild(el("p", null, where));
      if (totalParts > 0) {
        var bar = document.createElement("progress");
        bar.max = totalParts;
        bar.value = doneParts;
        bar.setAttribute("aria-label", "Learning progress");
        box.appendChild(bar);
        box.appendChild(el("p", "small muted", "Learning: " + doneParts + " of " + totalParts + " parts done. Keep this page open."));
      }
    } else if (state === "ready") {
      box.classList.add(key === "pending_version" ? "doc-status--ready" : "doc-status--live");
      box.appendChild(el("p", null,
        key === "pending_version"
          ? "✅ Step 4 is next: look at the words, then press the green Step 5 button."
          : "✅ The robot has learned this file."));
    } else if (state === "failed") {
      box.classList.add("doc-status--error");
      box.appendChild(el("p", null,
        "❌ The robot could not finish this file. " +
        (version.error_message || "Please press Try again, or upload a different file.")));
    } else {
      box.appendChild(el("p", "small muted", stateWords(state)));
    }
    return box;
  }

  function renderDocuments(data) {
    var list = document.querySelector("[data-documents-list]");
    var count = document.querySelector("[data-doc-count]");
    list.textContent = "";
    var items = data.items || [];
    var revision = data.knowledge_revision;
    count.textContent = items.length
      ? items.length + " document" + (items.length === 1 ? "" : "s") +
        (revision === null || revision === undefined ? "" : " · Knowledge box version " + revision)
      : "No documents yet. Start with Step 1 above: pick a file, then press the big Upload button.";

    var inProgress = false;
    var firstJustReady = null;

    items.forEach(function (doc) {
      var card = el("article", "card document-card");
      var head = el("div", "inline document-card__head");
      head.appendChild(el("h3", null, doc.title));
      var badgeText = doc.publication_state === "published"
        ? "✅ Visitors can see this"
        : doc.publication_state === "unpublished"
          ? "Hidden from visitors"
          : "🔒 Only you can see this (draft)";
      var badge = el("span", "badge", badgeText);
      badge.classList.add(doc.publication_state === "published" ? "badge--handled" : "badge--in_progress");
      head.appendChild(badge);
      card.appendChild(head);

      ["active_version", "review_version", "pending_version"].forEach(function (key) {
        var version = doc[key];
        if (isWorking(version)) inProgress = true;
        var line = versionStatusLine(key, version);
        if (line) card.appendChild(line);
        if (
          key === "pending_version" && version &&
          version.processing_state === "ready" && !seenReady[version.id]
        ) {
          seenReady[version.id] = true;
          card.classList.add("document-card--ready");
          if (!firstJustReady) firstJustReady = { versionId: version.id, card: card };
        }
      });
      if (!doc.active_version && !doc.pending_version && !doc.review_version) {
        card.appendChild(el("p", "small muted", "No file learned yet."));
      }

      var actions = el("div", "form-actions document-card__actions");
      renderActions(actions, doc);
      card.appendChild(actions);
      list.appendChild(card);
    });

    if (pollTimer) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (inProgress) {
      pollTimer = window.setTimeout(loadDocuments, 2000);
    }

    if (firstJustReady) {
      markUploadLearned();
      loadPreview(firstJustReady.versionId, 1);
    }
  }

  async function loadDocuments() {
    try {
      var data = await SG.request("GET", "/api/admin/documents?page=1&page_size=20");
      try {
        var health = await SG.request("GET", "/api/admin/health");
        data.knowledge_revision = health.knowledge && health.knowledge.revision;
      } catch (ignored) { /* the count line still works without it */ }
      renderDocuments(data);
    } catch (error) {
      showError("Your documents could not be loaded. Reload the page to try again.");
    }
  }

  /* -------------------------------------------------------------- preview */
  async function loadPreview(versionId, page) {
    preview.versionId = versionId;
    preview.page = page;
    var section = document.querySelector("[data-preview-section]");
    var body = document.querySelector("[data-preview-body]");
    var meta = document.querySelector("[data-preview-meta]");
    var nav = document.querySelector("[data-preview-nav]");
    section.hidden = false;
    body.textContent = "";
    meta.textContent = "Loading the words…";
    try {
      var data = await SG.request(
        "GET",
        "/api/admin/versions/" + encodeURIComponent(versionId) +
          "/preview?page=" + page + "&page_size=" + preview.pageSize
      );
      preview.totalPages = data.total_pages || 0;
      meta.textContent =
        "Robot state: " + stateWords(data.processing_state) +
        " · " + (data.total_chunks || 0) + " parts of words" +
        (data.warnings && data.warnings.length ? " · Warnings: " + data.warnings.join(" ") : "");
      if (data.error_message) {
        meta.appendChild(el("span", "field-error", data.error_message));
      }
      (data.items || []).forEach(function (item) {
        var chunk = el("div", "preview-chunk card");
        chunk.appendChild(el("p", "small muted", item.location_label || ""));
        chunk.appendChild(el("p", null, item.text));
        body.appendChild(chunk);
      });
      if (!(data.items || []).length) {
        body.appendChild(el("p", "muted", "No words yet. The robot may still be reading — this preview updates when you press “Look at the words” again."));
      }
      nav.hidden = preview.totalPages <= 1;
      document.querySelector("[data-preview-page]").textContent =
        "Parts page " + data.page + " of " + (data.total_pages || 1);
      document.querySelector("[data-preview-prev]").disabled = page <= 1;
      document.querySelector("[data-preview-next]").disabled = page >= (data.total_pages || 1);
      section.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (error) {
      meta.textContent = error.message || "The words could not be loaded.";
    }
  }

  function initPreviewNav() {
    var prev = document.querySelector("[data-preview-prev]");
    var next = document.querySelector("[data-preview-next]");
    if (prev) prev.addEventListener("click", function () {
      if (preview.versionId && preview.page > 1) loadPreview(preview.versionId, preview.page - 1);
    });
    if (next) next.addEventListener("click", function () {
      if (preview.versionId && preview.page < preview.totalPages) loadPreview(preview.versionId, preview.page + 1);
    });
  }

  /* --------------------------------------------------------------- upload */
  function initUpload() {
    var form = document.querySelector("[data-upload-form]");
    if (!form) return;
    var titleInput = form.elements.title;
    var fileInput = form.elements.file;
    var chosen = document.querySelector("[data-chosen-file]");
    var lastAutoTitle = "";

    fileInput.addEventListener("change", function () {
      var file = fileInput.files && fileInput.files[0];
      if (!file) {
        chosen.hidden = true;
        return;
      }
      chosen.querySelector("[data-chosen-name]").textContent = file.name;
      chosen.querySelector("[data-chosen-size]").textContent = humanSize(file.size);
      chosen.hidden = false;
      showFormError("");
      // Fill the name for the user; only overwrite our own previous guess.
      var current = titleInput.value.trim();
      if (!current || current === lastAutoTitle) {
        lastAutoTitle = prettyTitle(file.name);
        titleInput.value = lastAutoTitle;
      }
    });

    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      showFormError("");
      var file = fileInput.files && fileInput.files[0];
      if (!file) {
        showFormError("👆 Step 1 first: choose a file above, then press the big Upload button.");
        fileInput.focus();
        return;
      }
      var title = titleInput.value.trim() || prettyTitle(file.name);
      if (!title) {
        showFormError("Give this document a name (Step 2) — for example the file name is fine.");
        titleInput.focus();
        return;
      }

      var button = form.querySelector("[data-upload-submit]");
      SG.setBusy(button, true, "Sending your file…");
      showError("");
      showSuccess("");
      resetUploadStatus();
      setStep("send", "active");

      try {
        var formData = new FormData();
        formData.append("title", title);
        formData.append("file", file);
        await SG.requestMultipart("POST", "/api/admin/documents", formData);
        setStep("send", "done");
        setStep("read", "active");
        form.reset();
        chosen.hidden = true;
        titleInput.focus();
        await loadDocuments();
        var heading = document.getElementById("documents-title");
        if (heading) heading.scrollIntoView({ behavior: "smooth", block: "start" });
      } catch (error) {
        setStep("send", "failed");
        var box = document.querySelector("[data-upload-status]");
        showFormError(
          "❌ Upload failed: " + (error.message || "please try again.") +
          " Your file is still chosen above — fix the problem and press Upload again."
        );
        if (box) box.scrollIntoView({ behavior: "smooth", block: "center" });
      } finally {
        SG.setBusy(button, false, null, "Upload and teach the assistant →");
      }
    });
  }

  async function init() {
    var session = await window.SGAdmin.ensureAdmin();
    if (!session) return;
    initUpload();
    initPreviewNav();
    await loadDocuments();
  }

  init();
})();
