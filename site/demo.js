// Fictional week from the desktop demo. The "before" layout is illustrative.
const apps = {
  Gmail: ["#38adff,#0866ec", '<rect x="2" y="5" width="24" height="18" rx="4"/><path d="M3 7l11 9L25 7" fill="none" stroke="#2985f2" stroke-width="2"/>', 70],
  Messages: ["#77ed79,#15b74c", '<path d="M26 13c0 6-6 11-13 11l-4-.5-6 2 2-5C-3 12 3 3 14 3c6 0 12 4 12 10Z"/>', 21],
  Safari: ["#40cefa,#1558ed", '<circle cx="14" cy="14" r="11.2" fill="none" stroke="white" stroke-width="2"/><path d="M6 22l6-10 4 4Z"/><path d="m22 6-6 10-4-4Z" fill="#ff8469"/>', 63],
  Slack: ["#93528f,#471544", '<path d="M11 3 7 25M21 3l-4 22M4 10h21M3 18h21" stroke="white" stroke-width="3" stroke-linecap="round"/>', 56],
  Maps: ["#82d6ab,#1162d5", '<path d="m2 13 24-11-11 24-3-10Z"/>', 35],
  Music: ["#ff737b,#e8124c", '<path d="M9 6 24 2v17a4.3 3.4 0 1 1-2-3V9l-11 3v10a4.3 3.4 0 1 1-2-3Z"/>', 21],
  Camera: ["#b2bfc8,#455367", '<path d="M4 7h4l2-3h8l2 3h4q3 0 3 3v10q0 3-3 3H4q-3 0-3-3V10q0-3 3-3Z"/><circle cx="14" cy="15" r="5.5" fill="#495978"/>', 21],
  Notes: ["#ffd341,#ef9808", '<rect x="4" y="3" width="20" height="22" rx="4"/><path d="M7 9h14M7 14h14M7 19h9" stroke="#ef9e0d" stroke-width="2"/>', 14],
  Calendar: ["#ff8872,#ef463b", '<rect x="3" y="5" width="22" height="20" rx="4"/><path d="M3 11h22" stroke="#fa6958" stroke-width="2"/><path d="M9 2v5m10-5v5" stroke="white" stroke-width="3" stroke-linecap="round"/><path d="M8 15h12M8 20h12" stroke="#fa6958" stroke-width="3" stroke-dasharray="3 2"/>', 7],
  Weather: ["#66c9ff,#2256e9", '<circle cx="18" cy="10" r="7" fill="#ffdd4c"/><path d="M5 24a5 5 0 0 1 0-10 7.5 7.5 0 0 1 14 0 5 5 0 0 1 0 10Z"/>', 7],
  Reminders: ["#6bd7c4,#148a80", '<path d="M12 7h12m-12 7h12m-12 7h12M3 6l2 2 3-4m-5 9 2 2 3-4M3 20l2 2 3-4" stroke="white" stroke-width="2" fill="none" stroke-linecap="round"/>', 7],
  Clock: ["#32475d,#0d1223", '<circle cx="14" cy="14" r="11" stroke="white" stroke-width="2" fill="none"/><path d="M14 6v8l5 3" stroke="white" stroke-width="2.2" fill="none" stroke-linecap="round"/>', 7],
  "Food & Pay": ["#c8d6ce,#88b0ac", '<rect x="2" y="2" width="11" height="11" rx="3" fill="#254957"/><rect x="15" y="2" width="11" height="11" rx="3" fill="#1977cf"/><path d="M5 5v3a2 2 0 0 0 4 0V5m10 0 2 5 2-5" fill="none" stroke="white" stroke-width="1.3"/>', 14],
  "Uber Eats": ["#546567,#132627", '<path d="M7 6v10a7 7 0 0 0 14 0V6" fill="none" stroke="white" stroke-width="4"/>', 7],
  Venmo: ["#4cb0fe,#1977cf", '<path d="M6 5l7 18h3l7-18" fill="none" stroke="white" stroke-width="4"/>', 7],
  Reddit: ["#ff8c50,#ee4300", '<ellipse cx="14" cy="16" rx="12" ry="9"/><path d="m13 10 3-7h6" fill="none" stroke="white" stroke-width="2"/><circle cx="9" cy="15" r="2" fill="#ec4600"/><circle cx="19" cy="15" r="2" fill="#ec4600"/>', 42]
};
const layouts = {
  after: {page: ["Maps", "Music", "Camera", "Notes", "Calendar", "Weather", "Reminders", "Clock", "Food & Pay"],
          dock: ["Gmail", "Messages", "Safari", "Slack"]},
  before: {page: ["Uber Eats", "Reminders", "Gmail", "Clock", "Reddit", "Messages", "Venmo", "Weather", "Slack", "Calendar", "Safari"],
           dock: ["Camera", "Music", "Notes", "Maps"]}
};
const demo = document.querySelector("#demo");
const tip = demo.querySelector(".tip");
const switchers = demo.querySelectorAll("[data-mode]");
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const icons = new Map();
let mode = "after";
let selected = "Gmail";

function drawIcon(element, name) {
  const [colors, svg] = apps[name];
  element.style.background = `linear-gradient(${colors})`;
  element.innerHTML = `<svg viewBox="0 0 28 28" aria-hidden="true">${svg}</svg>`;
}

function explain(name) {
  selected = name;
  const count = apps[name][2];
  const destination = layouts.after.dock.includes(name) ? "Dock"
    : name === "Reddit" ? "App Library" : ["Venmo", "Uber Eats"].includes(name) ? "folder" : "Page 1";
  demo.querySelector(".arrow").style.visibility = name === "Gmail" && mode === "after" ? "visible" : "hidden";
  drawIcon(tip.querySelector(".tile"), name);
  tip.querySelector("strong").textContent = mode === "before" ? `${name} before` : `${name} in ${destination}`;
  if (name === "Food & Pay") tip.querySelector("strong").textContent = "Food & Pay folder";
  tip.querySelector("small").textContent = name === "Food & Pay" ? "Uber Eats + Venmo"
    : name === "Reddit" ? "Move to App Library"
    : mode === "before" ? `Suggest: ${destination}` : `${count} searches last week`;
}

function moveApps(container, names, oldPositions) {
  container.replaceChildren();
  for (const name of names) {
    if (!icons.has(name)) {
      const button = document.createElement("button");
      button.setAttribute("aria-label", `Explain ${name}`);
      button.innerHTML = '<span class="tile"></span>';
      drawIcon(button.firstChild, name);
      button.append(name);
      button.onclick = () => explain(name);
      icons.set(name, button);
    }
    const button = icons.get(name);
    container.append(button);
    if (reduceMotion.matches || !oldPositions.size) continue;
    const old = oldPositions.get(name);
    const next = button.getBoundingClientRect();
    button.animate([old ? {transform:`translate(${old.x - next.x}px,${old.y - next.y}px)`} : {opacity:0,transform:"scale(.6)"},
                    {transform:"none",opacity:1}], {duration:520,easing:"cubic-bezier(.25,.87,.35,1)"});
  }
}

function display(value) {
  const oldPositions = new Map();
  for (const [name, button] of icons) {
    if (button.isConnected) oldPositions.set(name, button.getBoundingClientRect());
  }
  mode = value;
  demo.classList.toggle("before", mode === "before");
  switchers.forEach(button => button.setAttribute("aria-pressed", button.dataset.mode === mode));
  const {page, dock} = layouts[mode];
  moveApps(demo.querySelector(".grid"), page, oldPositions);
  moveApps(demo.querySelector(".dock"), dock, oldPositions);
  explain(page.includes(selected) || dock.includes(selected) ? selected : "Gmail");
}

switchers.forEach(button => button.onclick = () => display(button.dataset.mode));
document.querySelector("#try").onclick = () => {
  display(mode === "before" ? "after" : "before");
  demo.scrollIntoView({block:"center", behavior:reduceMotion.matches ? "instant" : "smooth"});
  demo.querySelector('[aria-pressed="false"]').focus({preventScroll:true});
};
display("after");
