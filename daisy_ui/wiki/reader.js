// DOM helpers shared by the reader and review panels. Only the server renders Markdown.
export const $ = (id) => document.getElementById(id);
export const escape = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch],
  );
const icons = {
  sidebar: "M3 4h18v16H3zM9 4v16",
  right: "m9 5 7 7-7 7",
  down: "m5 9 7 7 7-7",
  arrow: "M3 12h17m-7-7 7 7-7 7",
  close: "m5 5 14 14M5 19 19 5",
  plus: "M4 12h16M12 4v16",
  fold: "m6 8 6-5 6 5M6 16l6 5 6-5",
  shrink: "m6 4 6 5 6-5M6 20l6-5 6 5",
  page: "M5 3h9l5 5v13H5zM14 3v6h5M9 13h6m-6 4h4",
  chat: "M3 4h18v13H9l-6 4zM8 9h8m-8 4h5",
  list: "M4 5h1m4 0h11M4 12h1m4 0h11M4 19h1m4 0h11",
  link: "m9 15 6-6M8 10l-3 3a4.25 4.25 0 0 0 6 6l3-3M10 8l3-3a4.25 4.25 0 0 1 6 6l-3 3",
  edit: "M15 5 19 9M4 16 17 3l4 4L8 20H4zM13 20h8",
  more: "M4 12h.2m7.7 0h.2m7.7 0h.2",
  check: "m4 12 5 5L20 6",
  external: "M7 17 18 6M7 6h11v11",
};
export function icon(name) {
  const shape =
    name === "brand"
      ? Array.from(
          { length: 10 },
          (_, i) => '<path d="M12 0v10.25" transform="rotate(' + i * 36 + ' 12 12)"/>',
        ).join("")
      : name === "search"
        ? '<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>'
        : '<path d="' + icons[name] + '"/>';
  return '<svg viewBox="0 0 24 24" aria-hidden="true">' + shape + "</svg>";
}

export const stamp = (at) =>
  new Date(at * 1000).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
export function pickText(root) {
  const selection = getSelection();
  if (!selection?.rangeCount || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  if (!root.contains(range.commonAncestorContainer)) return;
  const prefix = document.createRange();
  prefix.selectNodeContents(root);
  prefix.setEnd(range.startContainer, range.startOffset);
  const raw = range.toString(),
    quote = raw.trim();
  if (!quote || quote.length > 2000) return;
  return {
    quote,
    start: Array.from(prefix.toString() + raw.slice(0, raw.indexOf(quote))).length,
    rect: range.getBoundingClientRect(),
  };
}

export function rangeAt(root, start, quote) {
  if (start == null || !quote) return null;
  const chars = Array.from(root.textContent);
  const from = chars.slice(0, start).join("").length,
    to = from + quote.length;
  if (!root.textContent.startsWith(quote, from)) return null;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let node,
    offset = 0,
    range = null;
  while ((node = walker.nextNode())) {
    const end = offset + node.length;
    if (!range && from < end) {
      range = document.createRange();
      range.setStart(node, from - offset);
    }
    if (range && to <= end) {
      range.setEnd(node, to - offset);
      return range;
    }
    offset = end;
  }
  return null;
}

export function initDivider() {
  const board = $("board"),
    grip = $("divide");
  const change = (width) => {
    const max = Math.min(innerWidth * 0.46, 650),
      min = Math.min(275, max);
    const value = Math.round(Math.max(min, Math.min(max, width)));
    board.style.setProperty("--width", value + "px");
    for (const [k, v] of Object.entries({ min, max, now: value }))
      grip.setAttribute("aria-value" + k, Math.round(v));
    localStorage.setItem("wiki-width", value);
  };
  const initial = () => change(Math.min(440, innerWidth * 0.29));
  const restore = () =>
    Number(localStorage.getItem("wiki-width"))
      ? change(Number(localStorage.getItem("wiki-width")))
      : initial();
  if (innerWidth > 840) restore();
  window.addEventListener("resize", () => {
    if (innerWidth > 840) restore();
  });
  grip.onpointerdown = (e) => {
    grip.setPointerCapture(e.pointerId);
  };
  grip.onpointermove = (e) => {
    if (grip.hasPointerCapture(e.pointerId))
      change(e.clientX - board.getBoundingClientRect().left - 9);
  };
  grip.ondblclick = initial;
  grip.onkeydown = (e) => {
    if (e.key === "Enter") initial();
    else if (["ArrowLeft", "ArrowRight"].includes(e.key))
      change($("catalog").offsetWidth + (e.key === "ArrowLeft" ? -20 : 20));
  };
}
