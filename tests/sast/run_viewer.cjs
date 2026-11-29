const { readFileSync } = require("node:fs");
const { runInNewContext } = require("node:vm");

class Element {
  constructor() {
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.classList = { add() {}, remove() {}, contains() { return false; } };
  }

  appendChild(child) { this.children.push(child); }
  addEventListener() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  setAttribute() {}
}

const elements = new Map();
const document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  },
  createElement: () => new Element(),
  createElementNS: () => new Element(),
  querySelector: () => null,
  querySelectorAll: () => [],
};
const window = {
  innerWidth: 1280,
  innerHeight: 800,
  location: { hash: "" },
  addEventListener() {},
};
const html = readFileSync(process.argv[2], "utf8");
const script = html.match(/<script>([\s\S]+)<\/script>/)[1];
const context = { document, window, setTimeout() {} };
runInNewContext(script + "\nrenderConnectors();", context, { timeout: 2000 });

const paths = document.getElementById("edges-group").children;
console.log(JSON.stringify(paths.map(path => [path.dataset.from, path.dataset.to, path.dataset.btn])));
