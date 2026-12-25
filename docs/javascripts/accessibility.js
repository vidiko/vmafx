/* Copyright 2026 Lusoris; SPDX-License-Identifier: EUPL-1.2 */
/* Give overflowing tables and code blocks a tab stop. Material does this for
 * code only where the device reports hover. */
(function () {
  var observer;

  function markScrollable() {
    var regions = document.querySelectorAll(
      ".md-typeset pre > code, .md-typeset__scrollwrap"
    );
    for (var i = 0; i < regions.length; i += 1) {
      var region = regions[i];
      var managed = region.hasAttribute("data-vx-scroll-focus");
      if (region.scrollWidth > region.clientWidth) {
        if (!region.hasAttribute("tabindex")) {
          region.setAttribute("tabindex", "0");
          region.setAttribute("data-vx-scroll-focus", "");
        }
      } else if (managed) {
        region.removeAttribute("tabindex");
        region.removeAttribute("data-vx-scroll-focus");
      }
      if (observer) {
        observer.observe(region);
      }
    }
  }

  if (typeof ResizeObserver !== "undefined") {
    observer = new ResizeObserver(markScrollable);
  }
  if (window.document$ && typeof window.document$.subscribe === "function") {
    window.document$.subscribe(function () {
      if (observer) {
        observer.disconnect();
      }
      markScrollable();
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", markScrollable);
  } else {
    markScrollable();
  }
  window.addEventListener("load", markScrollable);
  window.addEventListener("resize", markScrollable);
})();
