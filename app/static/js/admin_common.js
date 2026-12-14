/* Administrator shell helpers: session recovery, navigation state, sign-out. */
(function () {
  "use strict";

  async function ensureAdmin() {
    try {
      var session = await SG.request("GET", "/api/admin/session");
      SG.setCsrf(session.csrf_token);
      var who = document.querySelectorAll("[data-admin-username]");
      Array.prototype.forEach.call(who, function (node) {
        node.textContent = session.username;
      });
      return session;
    } catch (error) {
      if (error.status === 401 || error.status === 403) {
        window.location.replace("/admin/login?expired=1");
        return null;
      }
      var banner = document.querySelector("[data-shell-error]");
      if (banner) {
        banner.textContent =
          "The administrator session could not be checked. Reload the page to try again.";
        banner.hidden = false;
      }
      return null;
    }
  }

  function initLogout() {
    Array.prototype.forEach.call(
      document.querySelectorAll("[data-admin-logout]"),
      function (button) {
        button.addEventListener("click", async function () {
          SG.setBusy(button, true, "Signing out…");
          try {
            await SG.request("POST", "/api/admin/logout");
          } catch (error) {
            /* The session may already be gone; the redirect is still correct. */
          }
          window.location.replace("/admin/login");
        });
      }
    );
  }

  initLogout();
  window.SGAdmin = { ensureAdmin: ensureAdmin };
})();
