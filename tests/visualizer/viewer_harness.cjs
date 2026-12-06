const { readFileSync } = require("node:fs");
const { runInNewContext } = require("node:vm");

function matchesSelector(el, selector) {
  if (!el || !selector) return false;
  let rest = selector.trim();
  const attrMatches = [];
  rest = rest.replace(/\[([^\]=]+)=["']?([^\]"']*)["']?\]/g, (_, name, val) => {
    attrMatches.push([name, val]);
    return "";
  });

  const idMatch = rest.match(/#([A-Za-z0-9_:-]+)/);
  if (idMatch && el.id !== idMatch[1]) return false;
  rest = rest.replace(/#([A-Za-z0-9_:-]+)/g, "");

  const classMatches = rest.match(/\.([A-Za-z0-9_-]+)/g) || [];
  for (const cls of classMatches) {
    if (!el.classList.contains(cls.slice(1))) return false;
  }
  rest = rest.replace(/\.([A-Za-z0-9_-]+)/g, "");

  if (rest && el.tagName.toLowerCase() !== rest.toLowerCase()) return false;

  for (const [name, expected] of attrMatches) {
    if (name.startsWith("data-")) {
      const camel = name.slice(5).replace(/-([a-z])/g, (__, c) => c.toUpperCase());
      const actual = el.dataset[camel] !== undefined ? el.dataset[camel] : el.attributes[name];
      if (String(actual) !== expected) return false;
    } else if (String(el.attributes[name]) !== expected) {
      return false;
    }
  }
  return true;
}

function createHarness(options = {}) {
  const cardHeights = options.cardHeights || {};
  const winW = options.width || 1280;
  const winH = options.height || 800;
  const cancelledFrames = [];
  let nextRafId = 1;
  const listeners = new Map();

  class Element {
    constructor(tagName = "div") {
      this.tagName = tagName.toUpperCase();
      this.id = "";
      this.parentNode = null;
      this.children = [];
      this.style = {};
      this.dataset = {};
      this.attributes = {};
      this.title = "";
      this.textContent = "";
      this.value = "";
      this._innerHTML = "";
      this._classes = new Set();
      this._listeners = new Map();
      this._offsetHeight = 260;
      this.offsetWidth = 140;
      this.offsetLeft = 0;
      this.offsetTop = 0;
      this.clientWidth = 0;
      this.clientHeight = 0;

      const self = this;
      this.classList = {
        add(...names) {
          for (const n of names) {
            if (n) self._classes.add(n);
          }
        },
        remove(...names) {
          for (const n of names) {
            self._classes.delete(n);
          }
        },
        contains(name) {
          return self._classes.has(name);
        },
        toggle(name, force) {
          if (force === undefined) {
            if (self._classes.has(name)) {
              self._classes.delete(name);
              return false;
            }
            self._classes.add(name);
            return true;
          }
          if (force) {
            self._classes.add(name);
            return true;
          }
          self._classes.delete(name);
          return false;
        },
      };
    }

    get className() {
      return Array.from(this._classes).join(" ");
    }

    set className(val) {
      this._classes = new Set(String(val || "").split(/\s+/).filter(Boolean));
    }

    get innerHTML() {
      if (this._innerHTML) return this._innerHTML;
      return this.children.map((c) => c._toHtml()).join("");
    }

    set innerHTML(val) {
      this._innerHTML = String(val || "");
      if (this._innerHTML === "") {
        this.children = [];
      }
    }

    _toHtml() {
      const attrs = [];
      if (this.id) attrs.push(`id="${this.id}"`);
      const cls = this.className;
      if (cls) attrs.push(`class="${cls}"`);
      const attrStr = attrs.length ? " " + attrs.join(" ") : "";
      const inner = this._innerHTML || this.children.map((c) => c._toHtml()).join("") || this.textContent;
      const tag = this.tagName.toLowerCase();
      return `<${tag}${attrStr}>${inner}</${tag}>`;
    }

    get offsetParent() {
      return this.parentNode;
    }

    get offsetHeight() {
      if (this.id && Object.prototype.hasOwnProperty.call(cardHeights, this.id)) {
        return cardHeights[this.id];
      }
      return this._offsetHeight;
    }

    set offsetHeight(v) {
      this._offsetHeight = v;
    }

    appendChild(child) {
      if (child.parentNode && child.parentNode !== this) {
        child.parentNode.removeChild(child);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    }

    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) {
        this.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }

    remove() {
      if (this.parentNode) {
        this.parentNode.removeChild(this);
      }
    }

    setAttribute(name, value) {
      const strVal = String(value);
      if (name === "class") {
        this.className = strVal;
      } else if (name === "id") {
        this.id = strVal;
      } else {
        this.attributes[name] = strVal;
      }
    }

    getAttribute(name) {
      if (name === "class") return this.className;
      if (name === "id") return this.id;
      return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    getBoundingClientRect() {
      return { left: 0, top: 0, width: this.clientWidth || winW, height: this.clientHeight || winH };
    }

    addEventListener(type, fn) {
      if (!this._listeners.has(type)) this._listeners.set(type, []);
      this._listeners.get(type).push(fn);
    }

    removeEventListener(type, fn) {
      const list = this._listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    }

    dispatchEvent(type, ev = {}) {
      const event = Object.assign(
        {
          type,
          button: 0,
          clientX: 0,
          clientY: 0,
          deltaY: 0,
          target: this,
          stopPropagation() {},
          preventDefault() {},
        },
        ev
      );
      if (!event.target) event.target = this;
      const list = (this._listeners.get(type) || []).slice();
      for (const fn of list) {
        fn.call(this, event);
      }
      return event;
    }

    closest(selector) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, selector)) return cur;
        cur = cur.parentNode;
      }
      return null;
    }

    querySelectorAll(selector) {
      const result = [];
      const walk = (node) => {
        for (const child of node.children) {
          if (matchesSelector(child, selector)) result.push(child);
          walk(child);
        }
      };
      walk(this);
      return result;
    }

    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    }
  }

  const root = new Element("body");
  const elementsById = new Map();

  function registerElement(id, tag = "div", parent = root) {
    const el = new Element(tag);
    el.id = id;
    elementsById.set(id, el);
    if (parent) parent.appendChild(el);
    return el;
  }

  const viewport = registerElement("viewport", "div", root);
  viewport.clientWidth = winW;
  viewport.clientHeight = winH;
  const world = registerElement("canvas-world", "div", viewport);
  const svgLayer = registerElement("svg-layer", "svg", world);
  registerElement("edges-group", "g", svgLayer);
  registerElement("edge-labels-container", "div", world);
  registerElement("nodes-container", "div", world);

  const filters = registerElement("type-filters", "div", root);
  for (const t of ["all", "command", "message", "callback", "popup"]) {
    const chip = new Element("button");
    chip.className = t === "all" ? "filter-chip active" : "filter-chip";
    chip.dataset.type = t;
    filters.appendChild(chip);
    registerElement(`count-${t}`, "span", chip);
  }

  for (const id of ["search-input", "btn-zoom-in", "btn-zoom-out", "btn-reset", "btn-fit", "btn-labels", "btn-back-edges", "btn-orphans"]) {
    const el = registerElement(id, id === "search-input" ? "input" : "button", root);
    if (id === "btn-labels" || id === "btn-orphans") el.classList.add("active");
  }

  const documentObj = {
    getElementById(id) {
      if (elementsById.has(id)) return elementsById.get(id);
      const found = root.querySelector(`#${id}`);
      if (found) return found;
      return registerElement(id, "div", root);
    },
    createElement: (tag) => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    querySelector: (sel) => root.querySelector(sel),
    querySelectorAll: (sel) => root.querySelectorAll(sel),
  };

  function requestAnimationFrameFn() {
    const id = nextRafId++;
    return id;
  }

  function cancelAnimationFrameFn(id) {
    cancelledFrames.push(id);
  }

  const windowObj = {
    innerWidth: winW,
    innerHeight: winH,
    location: { hash: options.hash || "" },
    requestAnimationFrame: requestAnimationFrameFn,
    cancelAnimationFrame: cancelAnimationFrameFn,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx !== -1) list.splice(idx, 1);
    },
    dispatchEvent(type, ev = {}) {
      const event = Object.assign({ type, button: 0, clientX: 0, clientY: 0, stopPropagation() {}, preventDefault() {} }, ev);
      const list = (listeners.get(type) || []).slice();
      for (const fn of list) {
        fn.call(windowObj, event);
      }
      return event;
    },
    getComputedStyle(el) {
      if (el && el.style && el.style.display) return { display: el.style.display };
      if (world.classList.contains("hide-orphans") && el && el.classList.contains("is-orphan-card")) {
        return { display: "none" };
      }
      return { display: "flex" };
    },
  };

  const context = {
    document: documentObj,
    window: windowObj,
    requestAnimationFrame: requestAnimationFrameFn,
    cancelAnimationFrame: cancelAnimationFrameFn,
    performance: { now: () => 0 },
    setTimeout: () => 1,
    clearTimeout: () => {},
    CSS: { escape: (s) => String(s).replace(/([^\w-])/g, "\\$1") },
    __cancelledFrames: cancelledFrames,
    __windowListeners: listeners,
    __Element: Element,
    __registerElement: registerElement,
  };
  return context;
}

function main() {
  const htmlPath = process.argv[2];
  const cfgPath = process.argv[3];
  const options = cfgPath ? JSON.parse(readFileSync(cfgPath, "utf8")) : {};
  const html = readFileSync(htmlPath, "utf8");
  const context = createHarness(options);

  if (options.dast) {
    const dataMatch = html.match(/<script id="graph-data" type="application\/json">([\s\S]*?)<\/script>/);
    if (!dataMatch) throw new Error("Missing #graph-data script in DAST map");
    const graphDataEl = context.__registerElement("graph-data", "script");
    graphDataEl.textContent = dataMatch[1];
    for (const id of ["canvas-container", "transform-group", "nodes-group", "inspector"]) {
      context.document.getElementById(id);
    }
    const scripts = Array.from(html.matchAll(/<script>([\s\S]*?)<\/script>/g));
    const script = scripts[scripts.length - 1][1];
    runInNewContext(script, context, { timeout: 3000 });
  } else {
    const match = html.match(/<script>([\s\S]+)<\/script>/);
    if (!match) throw new Error("Missing <script> in viewer HTML");
    runInNewContext(match[1], context, { timeout: 3000 });
  }

  if (options.probe) {
    const output = runInNewContext(`(function() {\n${options.probe}\n})()`, context, { timeout: 3000 });
    process.stdout.write(JSON.stringify(output === undefined ? null : output));
  }
}

main();
