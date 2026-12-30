/* Applies the saved theme before first paint (no flash). Classic script, no deps. */
(function () {
  try {
    var t = localStorage.getItem("bs-theme");
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
  } catch (e) {}
})();
