/* Enquiry inbox: filters, counts, newest-first paging. */
(function () {
  "use strict";

  var PAGE_SIZE = 20;
  var list = document.querySelector("[data-inbox-list]");
  if (!list) return;

  var loading = document.querySelector("[data-inbox-loading]");
  var empty = document.querySelector("[data-inbox-empty]");
  var emptyTitle = document.querySelector("[data-empty-title]");
  var emptyBody = document.querySelector("[data-empty-body]");
  var emptyAction = document.querySelector("[data-empty-action]");
  var errorBox = document.querySelector("[data-inbox-error]");
  var retryButton = document.querySelector("[data-inbox-retry]");
  var pagination = document.querySelector("[data-pagination]");
  var pageSummary = document.querySelector("[data-page-summary]");
  var prev = document.querySelector("[data-page-prev]");
  var next = document.querySelector("[data-page-next]");
  var flash = document.querySelector("[data-inbox-flash]");
  var heading = document.getElementById("inbox-heading");

  var STATUS_LABELS = {
    new: "New",
    in_progress: "In progress",
    handled: "Handled",
  };

  function params() {
    var search = new URLSearchParams(window.location.search);
    var status = search.get("status");
    if (["new", "in_progress", "handled"].indexOf(status) === -1) status = null;
    var page = parseInt(search.get("page") || "1", 10);
    if (!page || page < 1) page = 1;
    return { status: status, page: page };
  }

  function setUrl(status, page) {
    var search = new URLSearchParams();
    if (status) search.set("status", status);
    if (page > 1) search.set("page", String(page));
    var query = search.toString();
    window.history.replaceState(null, "", "/admin/enquiries" + (query ? "?" + query : ""));
  }

  function setFilters(status) {
    Array.prototype.forEach.call(
      document.querySelectorAll("[data-filter]"),
      function (link) {
        var value = link.getAttribute("data-filter");
        var active = (value === "all" && !status) || value === status;
        if (active) {
          link.setAttribute("aria-current", "true");
        } else {
          link.removeAttribute("aria-current");
        }
      }
    );
  }

  function setCounts(counts) {
    ["all", "new", "in_progress", "handled"].forEach(function (key) {
      var node = document.querySelector('[data-count="' + key + '"]');
      if (node) node.textContent = String(counts[key] || 0);
    });
  }

  function item(row) {
    var li = document.createElement("li");
    li.className = "inbox-item";

    var head = document.createElement("div");
    head.className = "inbox-item__head";

    var link = document.createElement("a");
    link.className = "inbox-item__name";
    link.href = "/admin/enquiries/" + encodeURIComponent(row.id);
    link.textContent = row.name;

    var badge = document.createElement("span");
    badge.className = "badge badge--" + row.status;
    badge.textContent = STATUS_LABELS[row.status] || row.status;

    head.appendChild(link);
    head.appendChild(badge);

    var preview = document.createElement("p");
    preview.className = "preview";
    preview.textContent = row.preview;

    var meta = document.createElement("p");
    meta.className = "small muted";
    meta.textContent =
      row.email + " · received " + SG.formatDate(row.created_at);

    var reference = document.createElement("p");
    reference.className = "small muted inbox-item__ref";
    reference.textContent = "Reference: " + row.id;

    var open = document.createElement("a");
    open.className = "button button--secondary button--small";
    open.href = "/admin/enquiries/" + encodeURIComponent(row.id);
    open.textContent = "Open enquiry";

    li.appendChild(head);
    li.appendChild(preview);
    li.appendChild(meta);
    li.appendChild(reference);
    li.appendChild(open);
    return li;
  }

  function render(data, requested) {
    setCounts(data.counts);
    setFilters(requested.status);

    var lastPage = Math.max(1, Math.ceil(data.total / data.page_size));
    if (requested.page > lastPage) {
      load({ status: requested.status, page: lastPage });
      return;
    }

    list.textContent = "";
    SG.show(loading, false);
    SG.show(errorBox, false);

    if (data.items.length === 0) {
      SG.show(list, false);
      SG.show(pagination, false);
      SG.show(empty, true);
      if (requested.status) {
        emptyTitle.textContent = "No " + STATUS_LABELS[requested.status].toLowerCase() + " enquiries.";
        emptyBody.textContent =
          "No enquiries currently have this status. Other statuses may still contain enquiries.";
        emptyAction.textContent = "Show all enquiries";
        emptyAction.href = "/admin/enquiries";
        emptyAction.hidden = false;
      } else {
        emptyTitle.textContent = "No enquiries yet.";
        emptyBody.textContent =
          "When a visitor submits the enquiry form, the saved record appears here newest first.";
        emptyAction.hidden = true;
      }
      return;
    }

    SG.show(empty, false);
    data.items.forEach(function (row) {
      list.appendChild(item(row));
    });
    SG.show(list, true);
    SG.show(pagination, true);

    pageSummary.textContent =
      "Page " + data.page + " of " + lastPage + " · " + data.total + " enquir" + (data.total === 1 ? "y" : "ies");

    var query = function (page) {
      var search = new URLSearchParams();
      if (requested.status) search.set("status", requested.status);
      if (page > 1) search.set("page", String(page));
      var suffix = search.toString();
      return "/admin/enquiries" + (suffix ? "?" + suffix : "");
    };

    if (data.page > 1) {
      prev.href = query(data.page - 1);
      prev.hidden = false;
    } else {
      prev.hidden = true;
    }
    if (data.has_more) {
      next.href = query(data.page + 1);
      next.hidden = false;
    } else {
      next.hidden = true;
    }
  }

  async function load(state) {
    SG.show(loading, true);
    SG.show(errorBox, false);
    SG.show(empty, false);
    list.setAttribute("aria-busy", "true");
    var search = new URLSearchParams();
    if (state.status) search.set("status", state.status);
    search.set("page", String(state.page));
    search.set("page_size", String(PAGE_SIZE));
    try {
      var data = await SG.request("GET", "/api/admin/enquiries?" + search.toString());
      list.removeAttribute("aria-busy");
      render(data, state);
      setUrl(state.status, data.page);
      if (heading) heading.focus();
    } catch (error) {
      list.removeAttribute("aria-busy");
      SG.show(loading, false);
      SG.show(list, false);
      SG.show(pagination, false);
      SG.show(empty, false);
      SG.show(errorBox, true);
      errorBox.textContent =
        error.status === 401
          ? "Your session ended. Sign in again."
          : "The inbox could not be loaded. Nothing has changed. " + error.message;
      if (retryButton) retryButton.hidden = false;
    }
  }

  function init() {
    var initial = params();
    setFilters(initial.status);

    if (flash) {
      var search = new URLSearchParams(window.location.search);
      if (search.get("deleted") === "1") {
        flash.textContent = "The enquiry was deleted and its personal details were removed.";
        flash.hidden = false;
        search.delete("deleted");
        var rest = search.toString();
        window.history.replaceState(
          null,
          "",
          "/admin/enquiries" + (rest ? "?" + rest : "")
        );
      }
    }

    if (retryButton) {
      retryButton.addEventListener("click", function () {
        retryButton.hidden = true;
        load(params());
      });
    }

    SGAdmin.ensureAdmin().then(function (session) {
      if (session) load(initial);
    });
  }

  init();
})();
