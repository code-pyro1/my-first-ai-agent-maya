/* Enquiry detail: read, change status with row version, delete with confirmation. */
(function () {
  "use strict";

  var root = document.querySelector("[data-enquiry-detail]");
  if (!root) return;

  var enquiryId = root.getAttribute("data-enquiry-id");
  var loading = document.querySelector("[data-detail-loading]");
  var content = document.querySelector("[data-detail-content]");
  var errorBox = document.querySelector("[data-detail-error]");
  var errorText = document.querySelector("[data-detail-error-text]");
  var reloadButton = document.querySelector("[data-detail-reload]");
  var retryButton = document.querySelector("[data-detail-retry]");
  var actions = document.querySelector("[data-status-actions]");
  var statusMessage = document.querySelector("[data-status-message]");
  var copyButton = document.querySelector("[data-copy-email]");
  var copyStatus = document.querySelector("[data-copy-status]");
  var deleteOpen = document.querySelector("[data-delete-open]");
  var deleteDialog = document.querySelector("[data-delete-dialog]");
  var deleteConfirm = document.querySelector("[data-delete-confirm]");
  var deleteCancel = document.querySelector("[data-delete-cancel]");
  var deleteError = document.querySelector("[data-delete-error]");

  var STATUS_LABELS = { new: "New", in_progress: "In progress", handled: "Handled" };
  var TRANSITIONS = {
    new: [
      { status: "in_progress", label: "Mark in progress", primary: true },
      { status: "handled", label: "Mark handled", primary: false },
    ],
    in_progress: [{ status: "handled", label: "Mark handled", primary: true }],
    handled: [{ status: "in_progress", label: "Reopen", primary: true }],
  };

  var enquiry = null;

  function setField(name, value) {
    var node = document.querySelector('[data-field="' + name + '"]');
    if (node) node.textContent = value || "—";
  }

  function renderActions() {
    actions.textContent = "";
    (TRANSITIONS[enquiry.status] || []).forEach(function (transition) {
      var button = document.createElement("button");
      button.type = "button";
      button.className =
        "button " + (transition.primary ? "" : "button--secondary");
      button.textContent = transition.label;
      button.addEventListener("click", function () {
        changeStatus(transition.status, button);
      });
      actions.appendChild(button);
    });
    if ((TRANSITIONS[enquiry.status] || []).length === 0) {
      var note = document.createElement("p");
      note.className = "muted small";
      note.textContent = "No status actions are available.";
      actions.appendChild(note);
    }
  }

  function render() {
    setField("name", enquiry.name);
    setField("email", enquiry.email);
    setField("enquiry", enquiry.enquiry);
    setField("id", enquiry.id);
    setField("notice_version", enquiry.notice_version);
    setField("created_at", SG.formatDate(enquiry.created_at));
    setField("updated_at", SG.formatDate(enquiry.updated_at));
    setField("expires_at", SG.formatDate(enquiry.expires_at));

    var badge = document.querySelector('[data-field="status"]');
    if (badge) {
      badge.className = "badge badge--" + enquiry.status;
      badge.textContent = STATUS_LABELS[enquiry.status] || enquiry.status;
    }
    var statusValue = document.querySelector('[data-field="status-text"]');
    if (statusValue) {
      statusValue.textContent = STATUS_LABELS[enquiry.status] || enquiry.status;
    }

    renderActions();
    document.title = "Enquiry " + enquiry.id.slice(0, 8) + " — StudioGuide";
    SG.show(loading, false);
    SG.show(content, true);
  }

  function banner(message) {
    if (!errorBox) return;
    if (errorText) errorText.textContent = message;
    errorBox.hidden = false;
    if (reloadButton) reloadButton.hidden = false;
  }

  function hideBanner() {
    if (errorBox) errorBox.hidden = true;
  }

  async function load() {
    SG.show(loading, true);
    SG.show(content, false);
    hideBanner();
    if (retryButton) retryButton.hidden = true;
    try {
      var data = await SG.request(
        "GET",
        "/api/admin/enquiries/" + encodeURIComponent(enquiryId)
      );
      enquiry = data.enquiry;
      render();
    } catch (error) {
      SG.show(loading, false);
      SG.show(content, false);
      if (error.status === 401) {
        window.location.replace("/admin/login?expired=1");
        return;
      }
      if (errorText) {
        errorText.textContent =
          error.status === 404
            ? "This enquiry is not available. It may have expired or been deleted. No personal details are shown."
            : "The enquiry could not be loaded. Nothing has changed. " + error.message;
      }
      if (errorBox) errorBox.hidden = false;
      if (reloadButton) reloadButton.hidden = true;
      if (retryButton) retryButton.hidden = false;
    }
  }

  async function changeStatus(status, button) {
    if (!enquiry) return;
    SG.setBusy(button, true, "Saving…");
    if (statusMessage) statusMessage.textContent = "";
    try {
      var data = await SG.request(
        "PATCH",
        "/api/admin/enquiries/" + encodeURIComponent(enquiry.id),
        { status: status, expected_row_version: enquiry.row_version }
      );
      enquiry = data.enquiry;
      render();
      if (statusMessage) {
        statusMessage.textContent =
          "Status updated to " + (STATUS_LABELS[enquiry.status] || enquiry.status) + ".";
        statusMessage.focus();
      }
      hideBanner();
    } catch (error) {
      if (error.code === "STALE_RECORD") {
        banner(
          "Another tab changed this enquiry. Reload the current state and review it before trying again. Your unsaved action was not applied."
        );
      } else if (error.code === "INVALID_TRANSITION") {
        banner(
          "That status change is no longer available. Reload the current state to see the permitted actions."
        );
      } else if (error.status === 401) {
        window.location.replace("/admin/login?expired=1");
        return;
      } else {
        banner("The status was not changed. " + error.message);
      }
    } finally {
      SG.setBusy(button, false);
    }
  }

  function initCopy() {
    if (!copyButton) return;
    copyButton.addEventListener("click", async function () {
      if (!enquiry) return;
      try {
        if (!navigator.clipboard || !navigator.clipboard.writeText) {
          throw new Error("Clipboard unavailable");
        }
        await navigator.clipboard.writeText(enquiry.email);
        if (copyStatus) copyStatus.textContent = "Email address copied.";
      } catch (error) {
        if (copyStatus) {
          copyStatus.textContent =
            "The browser blocked copying. Select the address and copy it manually.";
        }
      }
    });
  }

  function initDelete() {
    if (!deleteOpen || !deleteDialog) return;
    deleteOpen.addEventListener("click", function () {
      if (!enquiry) return;
      if (deleteError) {
        deleteError.textContent = "";
        deleteError.hidden = true;
      }
      var reference = deleteDialog.querySelector("[data-delete-reference]");
      if (reference) reference.textContent = enquiry.id;
      deleteDialog.showModal();
    });

    if (deleteCancel) {
      deleteCancel.addEventListener("click", function () {
        deleteDialog.close();
      });
    }

    deleteConfirm.addEventListener("click", async function () {
      SG.setBusy(deleteConfirm, true, "Deleting…");
      try {
        await SG.request(
          "DELETE",
          "/api/admin/enquiries/" +
            encodeURIComponent(enquiry.id) +
            "?expected_row_version=" +
            encodeURIComponent(enquiry.row_version)
        );
        window.location.replace("/admin/enquiries?deleted=1");
      } catch (error) {
        if (error.status === 401) {
          window.location.replace("/admin/login?expired=1");
          return;
        }
        if (deleteError) {
          deleteError.textContent =
            error.code === "STALE_RECORD"
              ? "Another tab changed this enquiry. Close this dialog, reload the current state and review it before deleting."
              : "The enquiry was not deleted. " + error.message;
          deleteError.hidden = false;
        }
        SG.setBusy(deleteConfirm, false, null, "Delete enquiry");
      }
    });

    deleteDialog.addEventListener("close", function () {
      SG.setBusy(deleteConfirm, false, null, "Delete enquiry");
    });
  }

  function init() {
    if (reloadButton) {
      reloadButton.addEventListener("click", load);
    }
    if (retryButton) {
      retryButton.addEventListener("click", load);
    }
    initCopy();
    initDelete();
    SGAdmin.ensureAdmin().then(function (session) {
      if (session) load();
    });
  }

  init();
})();
