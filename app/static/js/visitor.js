/* Visitor page: enquiry form and the assistant panel shell.
   Contact fields live in memory only; nothing is written to localStorage. */
(function () {
  "use strict";

  var csrfReady = null;
  var panel = document.getElementById("assistant-panel");
  var lastLauncher = null;
  var chatConversationId = null;
  var chatPending = false;
  var chatPendingMessage = null; // {message_id, question} reusable on retry
  var chatStarted = false;

  function anySubmissionPending() {
    if (chatPending) return true;
    return Array.prototype.some.call(
      document.querySelectorAll("[data-enquiry-form]"),
      function (form) {
        return form.dataset.pending === "1";
      }
    );
  }

  function newKey() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    var bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    var hex = Array.prototype.map
      .call(bytes, function (b) {
        return b.toString(16).padStart(2, "0");
      })
      .join("");
    return (
      hex.slice(0, 8) + "-" + hex.slice(8, 12) + "-" + hex.slice(12, 16) +
      "-" + hex.slice(16, 20) + "-" + hex.slice(20)
    );
  }

  async function ensureSession() {
    if (csrfReady) return csrfReady;
    csrfReady = SG.request("POST", "/api/visitor/session", {})
      .then(function (data) {
        SG.setCsrf(data.csrf_token);
        return data;
      })
      .catch(function (error) {
        csrfReady = null;
        throw error;
      });
    return csrfReady;
  }

  function fieldError(form, field) {
    return form.querySelector('[data-error-for="' + field + '"]');
  }

  function setFieldError(form, field, message) {
    var node = fieldError(form, field);
    if (!node) return;
    node.textContent = message || "";
    node.hidden = !message;
    var input = form.querySelector('[name="' + field + '"]');
    if (input) {
      if (message) {
        input.setAttribute("aria-invalid", "true");
      } else {
        input.removeAttribute("aria-invalid");
      }
    }
  }

  function clearErrors(form) {
    ["name", "email", "enquiry", "acknowledged_notice"].forEach(function (field) {
      setFieldError(form, field, "");
    });
    var banner = form.querySelector("[data-form-error]");
    if (banner) {
      banner.hidden = true;
      banner.textContent = "";
    }
  }

  function showFormError(form, message) {
    var banner = form.querySelector("[data-form-error]");
    if (!banner) return;
    banner.textContent = message;
    banner.hidden = false;
  }

  function validate(form) {
    var name = form.elements.name.value.trim();
    var email = form.elements.email.value.trim();
    var enquiry = form.elements.enquiry.value.trim();
    var acknowledged = form.elements.acknowledged_notice.checked;
    var errors = {};
    var order = [];

    if (!name) {
      errors.name = "Enter your name.";
    } else if (name.length > 100) {
      errors.name = "Name must be 100 characters or fewer.";
    }

    if (!email) {
      errors.email = "Enter your email address.";
    } else if (email.length > 254) {
      errors.email = "Email must be 254 characters or fewer.";
    } else if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      errors.email = "Enter a valid email address. It is checked for format only.";
    }

    if (!enquiry) {
      errors.enquiry = "Enter your enquiry.";
    } else if (enquiry.length > 5000) {
      errors.enquiry = "Enquiry must be 5,000 characters or fewer.";
    }

    if (!acknowledged) {
      errors.acknowledged_notice = "Confirm that these details will be stored for review.";
    }

    ["name", "email", "enquiry", "acknowledged_notice"].forEach(function (field) {
      if (errors[field]) order.push(field);
      setFieldError(form, field, errors[field] || "");
    });

    return {
      errors: errors,
      first: order[0] || null,
      values: { name: name, email: email, enquiry: enquiry, acknowledged: acknowledged },
    };
  }

  function focusField(form, field) {
    var input = form.querySelector('[name="' + field + '"]');
    if (input) input.focus();
  }

  function showReceipt(form, reference, savedAt) {
    var receipt = form.querySelector("[data-receipt]");
    var fields = form.querySelector("[data-form-fields]");
    var submitRow = form.querySelector("[data-submit-row]");
    var title = form.querySelector("[data-form-title]");
    if (receipt) {
      form.querySelector("[data-receipt-reference]").textContent = reference;
      form.querySelector("[data-receipt-time]").textContent = SG.formatDate(savedAt);
      receipt.hidden = false;
      receipt.focus();
    }
    SG.show(fields, false);
    SG.show(submitRow, false);
    SG.show(title, false);
  }

  function resetForm(form) {
    form.reset();
    form.dataset.pending = "0";
    form.dataset.key = "";
    form.dataset.snapshot = "";
    clearErrors(form);
    SG.show(form.querySelector("[data-form-fields]"), true);
    SG.show(form.querySelector("[data-submit-row]"), true);
    SG.show(form.querySelector("[data-form-title]"), true);
    SG.show(form.querySelector("[data-receipt]"), false);
    var button = form.querySelector("[data-submit]");
    if (button) {
      button.disabled = false;
      button.textContent = "Submit enquiry";
    }
    var pending = form.querySelector("[data-pending]");
    SG.show(pending, false);
    focusField(form, "name");
  }

  function payloadSnapshot(values) {
    return JSON.stringify([
      values.name,
      values.email,
      values.enquiry,
      values.acknowledged,
    ]);
  }

  async function submit(form) {
    if (form.dataset.pending === "1") return;
    clearErrors(form);
    var checked = validate(form);
    if (checked.first) {
      showFormError(form, "Check the highlighted fields and try again.");
      focusField(form, checked.first);
      return;
    }

    var snapshot = payloadSnapshot(checked.values);
    if (!form.dataset.key || form.dataset.snapshot !== snapshot) {
      form.dataset.key = newKey();
      form.dataset.snapshot = snapshot;
    }

    form.dataset.pending = "1";
    var button = form.querySelector("[data-submit]");
    SG.setBusy(button, true, "Saving…");
    SG.show(form.querySelector("[data-pending]"), true);

    try {
      await ensureSession();
      var result = await SG.request("POST", "/api/enquiries", {
        name: checked.values.name,
        email: checked.values.email,
        enquiry: checked.values.enquiry,
        acknowledged_notice: true,
        idempotency_key: form.dataset.key,
      });
      form.dataset.pending = "0";
      showReceipt(form, result.reference, result.saved_at);
    } catch (error) {
      form.dataset.pending = "0";
      if (error.code === "VALIDATION_ERROR" && error.fieldErrors) {
        var firstField = null;
        Object.keys(error.fieldErrors).forEach(function (field) {
          setFieldError(form, field, error.fieldErrors[field]);
          if (!firstField) firstField = field;
        });
        showFormError(form, "Check the highlighted fields and try again.");
        if (firstField) focusField(form, firstField);
      } else if (error.status === 401) {
        csrfReady = null;
        showFormError(
          form,
          "Your visitor session has expired. Reload this page to start a new enquiry. If you already submitted, check the inbox before sending again."
        );
      } else if (error.code === "SUBMISSION_CONFLICT") {
        form.dataset.key = "";
        form.dataset.snapshot = "";
        showFormError(
          form,
          "This submission changed or was already used with different details. Check your entries, then submit again to start a new attempt."
        );
      } else if (error.code === "SUBMISSION_UNAVAILABLE") {
        form.dataset.key = "";
        form.dataset.snapshot = "";
        showFormError(
          form,
          "That earlier enquiry is no longer saved. Nothing has been recreated. Submit again only if you want to send a new enquiry."
        );
      } else if (error.code === "RATE_LIMITED") {
        var wait = error.retryAfter ? Math.ceil(error.retryAfter / 60) : 60;
        showFormError(
          form,
          "You have reached the enquiry limit for now. Your text is kept on this page. Try again in about " +
            wait +
            " minute" + (wait === 1 ? "" : "s") + "."
        );
      } else if (error.code === "NETWORK_ERROR") {
        showFormError(
          form,
          "We could not confirm whether your enquiry was saved. Your details and submission key are still on this page. Try again — a matching retry will not create a duplicate."
        );
      } else if (error.code === "STORAGE_BUSY") {
        showFormError(
          form,
          "Local storage is busy, so nothing was confirmed saved. Your text is kept. Try again in a moment."
        );
      } else {
        showFormError(
          form,
          error.message +
            (error.requestId ? " Reference: " + error.requestId + "." : "")
        );
      }
    } finally {
      SG.setBusy(button, false, null, "Submit enquiry");
      SG.show(form.querySelector("[data-pending]"), false);
      if (form.dataset.pending !== "1") button.disabled = false;
    }
  }

  // --------------------------------------------------------------------- chat
  function chatEl(selector) {
    return panel ? panel.querySelector(selector) : null;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function showChatError(message) {
    var banner = chatEl("[data-chat-error]");
    if (!banner) return;
    banner.textContent = message || "";
    banner.hidden = !message;
  }

  function scrollChat() {
    var transcript = chatEl("[data-chat-transcript]");
    if (transcript) transcript.scrollTop = transcript.scrollHeight;
  }

  function syncNewConversationButton() {
    var fresh = chatEl("[data-chat-new]");
    var chatBody = chatEl('[data-panel-view="chat"]');
    if (!fresh || !chatBody) return;
    fresh.hidden = chatBody.hidden || !chatBody.classList.contains("chat-started");
  }

  function syncSendButton() {
    var sendButton = chatEl("[data-chat-send]");
    var textarea = chatEl('[name="question"]');
    if (!sendButton) return;
    sendButton.disabled = chatPending || !(textarea && textarea.value.trim());
    if (chatPending) {
      sendButton.setAttribute("aria-busy", "true");
    } else {
      sendButton.removeAttribute("aria-busy");
    }
  }

  function autosizeChatInput() {
    var textarea = chatEl('[name="question"]');
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = Math.min(textarea.scrollHeight, 120) + "px";
  }

  function renderPair(pair) {
    var transcript = chatEl("[data-chat-transcript]");
    if (!transcript) return;
    var wrap = el("div", "chat-pair");

    wrap.appendChild(el("div", "chat-msg chat-msg--user", pair.question));

    var answerBox = el("div", "chat-msg chat-msg--assistant");
    // Answers are shown on their own — no source/excerpt panel in the chat.
    // (Citations still arrive in the payload for grounding checks, but the
    // visitor simply sees the answer, as requested.)
    answerBox.appendChild(el("p", "chat-msg__text", pair.text));
    if (pair.offer_enquiry) {
      var enquiryButton = el("button", "chat-inline-action", "Make an enquiry");
      enquiryButton.type = "button";
      enquiryButton.addEventListener("click", function () {
        setPanelView("enquiry");
      });
      answerBox.appendChild(enquiryButton);
    }
    wrap.appendChild(answerBox);
    transcript.appendChild(wrap);
    var chatBody = chatEl('[data-panel-view="chat"]');
    if (chatBody) chatBody.classList.add("chat-started");
    syncNewConversationButton();
    scrollChat();
  }

  async function ensureConversation(replaceExisting) {
    await ensureSession();
    var data = await SG.request("POST", "/api/chat/conversations", {
      replace_existing: !!replaceExisting,
    });
    chatConversationId = data.conversation_id;
    return data;
  }

  async function startChat() {
    if (chatStarted) return;
    chatStarted = true;
    try {
      await ensureConversation(false);
      var existing = await SG.request(
        "GET", "/api/chat/conversations/" + encodeURIComponent(chatConversationId)
      );
      (existing.messages || []).forEach(renderPair);
      if ((existing.messages || []).length === 0) {
        var transcript = chatEl("[data-chat-transcript]");
        if (transcript && !transcript.firstChild) {
          transcript.appendChild(el(
            "div", "chat-msg chat-msg--assistant",
            "Hi there! I'm Maya, the studio assistant. What's your name?"
          ));
        }
      }
    } catch (error) {
      if (error.status === 401) csrfReady = null;
      showChatError(
        "The assistant could not start just now. Please try again." +
        (error.requestId ? " Reference: " + error.requestId + "." : "")
      );
    }
  }

  async function sendChat(questionText) {
    var textarea = chatEl('[name="question"]');
    var question = (questionText || "").trim();
    if (!question) {
      showChatError("Type a message first.");
      if (textarea) textarea.focus();
      return;
    }
    if (question.length > 2000) {
      showChatError("Question must be 2,000 characters or fewer.");
      return;
    }
    if (chatPending) return;

    showChatError("");
    if (!chatPendingMessage || chatPendingMessage.question !== question) {
      chatPendingMessage = { message_id: newKey(), question: question };
    }

    var transcript = chatEl("[data-chat-transcript]");
    var wrap = el("div", "chat-pair");
    wrap.appendChild(el("div", "chat-msg chat-msg--user", question));
    var pendingBox = el("div", "chat-msg chat-msg--assistant");
    pendingBox.setAttribute("role", "status");
    pendingBox.setAttribute("aria-label", "Assistant is thinking");
    var pendingText = el("p", "chat-typing");
    pendingText.setAttribute("aria-hidden", "true");
    for (var i = 0; i < 3; i += 1) pendingText.appendChild(el("span"));
    pendingBox.appendChild(pendingText);
    wrap.appendChild(pendingBox);
    transcript.appendChild(wrap);
    scrollChat();

    chatPending = true;
    if (textarea) textarea.value = "";
    autosizeChatInput();
    syncSendButton();

    try {
      if (!chatConversationId) await ensureConversation(false);
      var result = await SG.request("POST", "/api/chat/messages", {
        conversation_id: chatConversationId,
        message_id: chatPendingMessage.message_id,
        question: question,
      });
      chatPendingMessage = null;
      // Replace the pending pair with the rendered final answer.
      wrap.remove();
      renderPair(Object.assign({}, result, { question: question }));
    } catch (error) {
      pendingBox.removeAttribute("role");
      pendingBox.removeAttribute("aria-label");
      pendingText.className = "chat-msg__text";
      pendingText.removeAttribute("aria-hidden");
      pendingText.textContent =
        error.message ||
        "The assistant could not answer just now. Your question is kept — please try again.";
      if (error.status === 401) {
        csrfReady = null;
        chatConversationId = null;
        chatStarted = false;
      }
      showChatError(
        "That question was not answered. Your message is kept above; sending it again will retry."
      );
      if (textarea && !textarea.value) textarea.value = question;
    } finally {
      chatPending = false;
      autosizeChatInput();
      syncSendButton();
    }
  }

  function initChat() {
    if (!panel) return;
    var form = chatEl("[data-chat-form]");
    if (form) {
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        var textarea = form.querySelector('[name="question"]');
        sendChat(textarea ? textarea.value : "");
      });
    }
    var textarea = chatEl('[name="question"]');
    if (textarea) {
      textarea.addEventListener("input", function () {
        autosizeChatInput();
        syncSendButton();
      });
      textarea.addEventListener("keydown", function (event) {
        if (event.key === "Enter" && !event.shiftKey) {
          event.preventDefault();
          if (!chatPending && textarea.value.trim()) sendChat(textarea.value);
        }
      });
    }
    var fresh = chatEl("[data-chat-new]");
    if (fresh) {
      fresh.addEventListener("click", async function () {
        if (chatPending) return;
        try {
          var transcript = chatEl("[data-chat-transcript]");
          if (transcript) transcript.textContent = "";
          var chatBody = chatEl('[data-panel-view="chat"]');
          if (chatBody) chatBody.classList.remove("chat-started");
          syncNewConversationButton();
          chatPendingMessage = null;
          showChatError("");
          await ensureConversation(true);
          transcript.appendChild(el(
            "div", "chat-msg chat-msg--assistant",
            "Hi there! I'm Maya, the studio assistant. What's your name?"
          ));
        } catch (error) {
          showChatError("A new conversation could not be started just now. Please try again.");
        }
      });
    }
    autosizeChatInput();
    syncSendButton();
    syncNewConversationButton();
    var chatView = panel.querySelector('[data-panel-view="chat"]');
    if (chatView) {
      var observer = new MutationObserver(function () {
        if (!chatView.hidden) startChat();
      });
      observer.observe(chatView, { attributes: true, attributeFilter: ["hidden"] });
    }
  }

  function setPanelView(view) {
    if (!panel) return;
    Array.prototype.forEach.call(panel.querySelectorAll("[data-panel-view]"), function (section) {
      section.hidden = section.getAttribute("data-panel-view") !== view;
    });
    var heading =
      view === "enquiry"
        ? panel.querySelector("#panel-enquiry-title")
        : panel.querySelector("#panel-title");
    if (heading) {
      heading.setAttribute("tabindex", "-1");
      heading.focus();
    }
    if (view === "enquiry") {
      var name = panel.querySelector('[data-enquiry-form] [name="name"]');
      if (name) name.focus();
    }
    syncNewConversationButton();
    if (view === "chat") startChat();
  }

  function openPanel(view) {
    if (!panel) return;
    setPanelView(view || "chat");
    if (typeof panel.showModal === "function" && !panel.open) {
      panel.showModal();
    } else {
      panel.setAttribute("open", "");
    }
    setPanelView(view || "chat");
  }

  function closePanel() {
    if (!panel) return;
    panel.close();
    if (lastLauncher) lastLauncher.focus();
  }

  function initPanel() {
    if (!panel) return;
    Array.prototype.forEach.call(
      document.querySelectorAll("[data-open-panel]"),
      function (launcher) {
        launcher.addEventListener("click", function (event) {
          event.preventDefault();
          lastLauncher = launcher;
          openPanel(launcher.getAttribute("data-open-panel") || "chat");
        });
      }
    );
    Array.prototype.forEach.call(
      panel.querySelectorAll("[data-panel-enquiry]"),
      function (button) {
        button.addEventListener("click", function () {
          setPanelView("enquiry");
        });
      }
    );
    Array.prototype.forEach.call(
      panel.querySelectorAll("[data-panel-back]"),
      function (button) {
        button.addEventListener("click", function () {
          setPanelView("chat");
        });
      }
    );
    Array.prototype.forEach.call(
      panel.querySelectorAll("[data-close-panel]"),
      function (button) {
        button.addEventListener("click", closePanel);
      }
    );
    panel.addEventListener("cancel", function (event) {
      if (anySubmissionPending()) {
        event.preventDefault();
      }
    });
    panel.addEventListener("click", function (event) {
      if (event.target === panel && !anySubmissionPending()) {
        closePanel();
      }
    });
  }

  function initForms() {
    Array.prototype.forEach.call(
      document.querySelectorAll("[data-enquiry-form]"),
      function (form) {
        form.addEventListener("submit", function (event) {
          event.preventDefault();
          submit(form);
        });
        var another = form.querySelector("[data-submit-another]");
        if (another) {
          another.addEventListener("click", function () {
            resetForm(form);
          });
        }
        var back = form.querySelector("[data-receipt-back]");
        if (back) {
          back.addEventListener("click", function () {
            if (form.closest("dialog")) {
              setPanelView("chat");
            } else {
              window.location.href = "/";
            }
          });
        }
      }
    );
  }

  initPanel();
  initForms();
  initChat();
})();
