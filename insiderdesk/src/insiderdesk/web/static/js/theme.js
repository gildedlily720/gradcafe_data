// Applies the reader's remembered theme before the first paint (loaded as a classic script in <head>).
// Without a stored choice the page follows the system setting through prefers-color-scheme.
(function () {
  try {
    var stored = window.localStorage.getItem("insiderdesk.theme");
    if (stored === "light" || stored === "dark") {
      document.documentElement.setAttribute("data-theme", stored);
    }
  } catch (err) {
    // Storage can be unavailable (private mode, blocked cookies): the system setting applies.
  }
})();
