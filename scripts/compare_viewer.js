(() => {
  const ZMAX = 8;
  const state = new WeakMap();
  const all = (el, q) => [...el.querySelectorAll(q)];

  const radios = (group) => {
    const items = () => all(group, "[role=radio]");
    const sync = () => {
      const list = items();
      const on =
        list.find((b) => b.getAttribute("aria-checked") === "true") || list[0];
      list.forEach((b) => {
        b.tabIndex = b === on ? 0 : -1;
      });
    };
    group.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[
        e.key
      ];
      if (!step) return;
      e.preventDefault();
      const list = items();
      const next =
        list[
          (list.indexOf(document.activeElement) + step + list.length) %
            list.length
        ];
      next.focus();
      next.click();
    });
    group.addEventListener("click", () => setTimeout(sync));
    sync();
    return sync;
  };

  const size = (fig) => {
    const m = fig.querySelector(".cv-media");
    if (m.dataset.w) return [+m.dataset.w, +m.dataset.h];
    const img = m.querySelector("img");
    return img && img.naturalWidth
      ? [img.naturalWidth, img.naturalHeight]
      : null;
  };
  const caption = (fig) => fig.querySelector("figcaption").innerHTML;

  const layout = (root) => {
    const s = state.get(root);
    const sizes = s.figs.map(size);
    const known = sizes.filter(Boolean);
    if (!known.length) return;
    const W = Math.max(...known.map((d) => d[0]));
    const H = Math.max(...known.map((d) => d[1]));
    const pad = 2 * parseFloat(getComputedStyle(s.stage).paddingLeft);
    const gap =
      parseFloat(getComputedStyle(root).getPropertyValue("--cv-gap")) || 12;
    const avail = s.port.clientWidth - pad;
    const cols =
      s.mode === "both"
        ? Math.max(1, Math.min(s.figs.length, Math.floor((avail + gap) / 420)))
        : 1;
    const k = ((avail - gap * (cols - 1)) / cols / W) * s.zoom;
    s.stage.style.gridTemplateColumns =
      s.mode === "both" ? `repeat(${cols}, ${W * k}px)` : "";
    s.figs.forEach((f, i) => {
      const [w, h] = sizes[i] || [W, H];
      const m = f.querySelector(".cv-media");
      m.style.width = `${w * k}px`;
      m.style.height = `${h * k}px`;
    });
  };

  const render = (root) => {
    const s = state.get(root);
    const { mode, figs } = s;
    root.dataset.mode = mode === "both" || mode === "diff" ? mode : "one";
    all(root, ".cv-views [role=radio]").forEach((b) =>
      b.setAttribute("aria-checked", String(b.dataset.v === mode)),
    );
    if (s.syncRadios) s.syncRadios();
    const pair = diffPair(s);
    figs.forEach((f) => {
      const k = f.dataset.v;
      f.classList.toggle("on", mode === "diff" ? pair.includes(f) : k === mode);
      f.classList.toggle("blend", mode === "diff" && f === pair[1]);
    });
    let cap;
    let hint;
    if (mode === "both") {
      cap = "Side by side";
      hint =
        "Every view is drawn at one scale. Zoom with the buttons or Ctrl/⌘ + scroll.";
    } else if (mode === "diff") {
      cap = `Difference: ${caption(pair[0])} <span>vs</span> ${caption(pair[1])}`;
      hint =
        "Black means the two renders are identical there; anything bright differs.";
    } else {
      cap = caption(figs.find((f) => f.dataset.v === mode));
      hint =
        figs.length > 1
          ? "Click the map or press Space to show the next view. Zoom with the buttons or Ctrl/⌘ + scroll."
          : "Zoom with the buttons or Ctrl/⌘ + scroll.";
    }
    s.cap.innerHTML = cap;
    s.hint.textContent = hint;
    layout(root);
  };

  // The difference blends the first render against the last other one shown.
  const diffPair = (s) => {
    const drawn = s.figs.filter((f) => !f.querySelector(".cv-none"));
    const base = drawn[0];
    const other = drawn.find((f) => f.dataset.v === s.lastOther) || drawn[1];
    return [base, other];
  };

  const setView = (root, key) => {
    const s = state.get(root);
    if (
      !s ||
      !(
        key === "both" ||
        key === "diff" ||
        s.figs.some((f) => f.dataset.v === key)
      )
    )
      return;
    s.mode = key;
    const drawn = s.figs.filter((f) => !f.querySelector(".cv-none"));
    if (
      drawn.length &&
      key !== drawn[0].dataset.v &&
      drawn.some((f) => f.dataset.v === key)
    )
      s.lastOther = key;
    render(root);
  };

  const step = (root) => {
    const s = state.get(root);
    if (s.mode === "both" || s.mode === "diff" || s.figs.length < 2) return;
    const keys = s.figs.map((f) => f.dataset.v);
    setView(root, keys[(keys.indexOf(s.mode) + 1) % keys.length]);
  };

  const setZoom = (root, z, cx, cy) => {
    const s = state.get(root);
    z = Math.min(ZMAX, Math.max(1, z));
    const { port } = s;
    const x = cx ?? port.clientWidth / 2;
    const y = cy ?? port.clientHeight / 2;
    const r = z / s.zoom;
    const left = (port.scrollLeft + x) * r - x;
    const top = (port.scrollTop + y) * r - y;
    s.zoom = z;
    if (z > 1) root.dataset.zoomed = "";
    else delete root.dataset.zoomed;
    all(root, ".cv-zoom button").forEach((b) =>
      b.setAttribute("aria-pressed", String(Math.abs(+b.dataset.z - z) < 0.01)),
    );
    layout(root);
    port.scrollLeft = left;
    port.scrollTop = top;
  };

  const init = (root) => {
    const s = {
      port: root.querySelector(".cv-port"),
      stage: root.querySelector(".cv-stage"),
      cap: root.querySelector(".cv-cap"),
      hint: root.querySelector(".cv-hint"),
      figs: all(root, ".cv-fig"),
      zoom: 1,
      mode: null,
    };
    state.set(root, s);
    const group = root.querySelector(".cv-views");
    if (group) {
      all(group, "[role=radio]").forEach((b) =>
        b.addEventListener("click", () => setView(root, b.dataset.v)),
      );
      s.syncRadios = radios(group);
    }
    all(root, ".cv-zoom button").forEach((b) =>
      b.addEventListener("click", () => setZoom(root, +b.dataset.z)),
    );
    s.port.addEventListener("click", () => step(root));
    s.port.addEventListener("keydown", (e) => {
      if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        step(root);
      } else if (e.key === "+" || e.key === "=") setZoom(root, s.zoom * 2);
      else if (e.key === "-") setZoom(root, s.zoom / 2);
      else if (e.key === "0") setZoom(root, 1);
    });
    s.port.addEventListener(
      "wheel",
      (e) => {
        if (!e.ctrlKey && !e.metaKey) return;
        e.preventDefault();
        const box = s.port.getBoundingClientRect();
        setZoom(
          root,
          s.zoom * Math.exp(-e.deltaY * 0.01),
          e.clientX - box.left,
          e.clientY - box.top,
        );
      },
      { passive: false },
    );
    all(root, ".cv-media img").forEach((img) =>
      img.addEventListener("load", () => layout(root)),
    );
    new ResizeObserver(() => layout(root)).observe(s.port);
    setZoom(root, 1);
    setView(root, root.dataset.default);
    if (!s.mode) setView(root, s.figs[0].dataset.v);
  };

  document.querySelectorAll(".cv").forEach(init);
  window.CompareViewer = { setView, radios };
})();
