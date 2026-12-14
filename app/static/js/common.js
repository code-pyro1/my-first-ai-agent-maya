/* Shared browser helpers. No contact details are ever written to storage. */
(function () {
  "use strict";

  var csrfToken = null;

  function setCsrf(token) {
    csrfToken = token || null;
  }

  async function request(method, url, body, options) {
    options = options || {};
    var headers = { Accept: "application/json" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (csrfToken && options.csrf !== false) {
      headers["X-CSRF-Token"] = csrfToken;
    }
    var response;
    try {
      response = await fetch(url, {
        method: method,
        headers: headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: "same-origin",
        cache: "no-store",
      });
    } catch (networkError) {
      var offline = new Error(
        "The app could not be reached. Your details are still on this page. Check that StudioGuide is running, then try again."
      );
      offline.code = "NETWORK_ERROR";
      offline.status = 0;
      throw offline;
    }

    var payload = null;
    var contentType = response.headers.get("content-type") || "";
    if (response.status !== 204 && contentType.indexOf("application/json") !== -1) {
      try {
        payload = await response.json();
      } catch (parseError) {
        payload = null;
      }
    }

    if (!response.ok) {
      var envelope = (payload && payload.error) || {};
      var problem = new Error(envelope.message || "Something went wrong. Please try again.");
      problem.status = response.status;
      problem.code = envelope.code || "UNKNOWN";
      problem.fieldErrors = envelope.field_errors || null;
      problem.details = envelope.details || null;
      problem.requestId = payload && payload.request_id;
      var retryAfter = response.headers.get("retry-after");
      problem.retryAfter = retryAfter ? parseInt(retryAfter, 10) : null;
      throw problem;
    }
    return payload;
  }

  async function requestMultipart(method, url, formData, options) {
    options = options || {};
    var headers = { Accept: "application/json" };
    if (csrfToken && options.csrf !== false) {
      headers["X-CSRF-Token"] = csrfToken;
    }
    var response;
    try {
      response = await fetch(url, {
        method: method,
        headers: headers,
        body: formData,
        credentials: "same-origin",
        cache: "no-store",
      });
    } catch (networkError) {
      var offline = new Error(
        "The app could not be reached. Nothing was confirmed. Check that StudioGuide is running, then try again."
      );
      offline.code = "NETWORK_ERROR";
      offline.status = 0;
      throw offline;
    }
    var payload = null;
    var contentType = response.headers.get("content-type") || "";
    if (response.status !== 204 && contentType.indexOf("application/json") !== -1) {
      try {
        payload = await response.json();
      } catch (parseError) {
        payload = null;
      }
    }
    if (!response.ok) {
      var envelope = (payload && payload.error) || {};
      var problem = new Error(envelope.message || "Something went wrong. Please try again.");
      problem.status = response.status;
      problem.code = envelope.code || "UNKNOWN";
      problem.fieldErrors = envelope.field_errors || null;
      problem.details = envelope.details || null;
      problem.requestId = payload && payload.request_id;
      throw problem;
    }
    return payload;
  }

  function formatDate(iso) {
    if (!iso) return "";
    var date = new Date(iso);
    if (isNaN(date.getTime())) return iso;
    return date.toLocaleString("en-GB", {
      day: "numeric",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function show(element, visible) {
    if (element) element.hidden = !visible;
  }

  function setBusy(button, busy, busyLabel, idleLabel) {
    if (!button) return;
    if (busy) {
      button.dataset.idleLabel = button.textContent;
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      if (busyLabel) button.textContent = busyLabel;
    } else {
      button.disabled = false;
      button.removeAttribute("aria-busy");
      button.textContent = idleLabel || button.dataset.idleLabel || button.textContent;
    }
  }

  window.SG = {
    request: request,
    requestMultipart: requestMultipart,
    setCsrf: setCsrf,
    getCsrf: function () {
      return csrfToken;
    },
    formatDate: formatDate,
    show: show,
    setBusy: setBusy,
  };
})();
