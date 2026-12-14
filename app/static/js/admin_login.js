/* Administrator sign-in. */
(function () {
  "use strict";

  var form = document.querySelector("[data-login-form]");
  if (!form) return;

  var banner = form.querySelector("[data-login-error]");
  var submit = form.querySelector("[data-login-submit]");

  if (window.location.search.indexOf("expired=1") !== -1 && banner) {
    banner.textContent = "Your session ended. Sign in again to continue.";
    banner.hidden = false;
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    banner.hidden = true;
    banner.textContent = "";

    var username = form.elements.username.value.trim();
    var password = form.elements.password.value;
    if (!username || !password) {
      banner.textContent = "Enter your username and password.";
      banner.hidden = false;
      form.elements[!username ? "username" : "password"].focus();
      return;
    }

    SG.setBusy(submit, true, "Signing in…");
    try {
      await SG.request("POST", "/api/admin/login", {
        username: username,
        password: password,
      });
      window.location.replace("/admin/enquiries");
    } catch (error) {
      banner.hidden = false;
      if (error.code === "RATE_LIMITED") {
        banner.textContent =
          error.message + (error.retryAfter ? " Try again in about " + Math.ceil(error.retryAfter / 60) + " minute(s)." : "");
      } else if (error.status === 401) {
        banner.textContent = "Sign-in failed. Check your details and try again.";
      } else {
        banner.textContent = error.message;
      }
      form.elements.password.value = "";
      form.elements.password.focus();
    } finally {
      SG.setBusy(submit, false, null, "Sign in");
    }
  });
})();
