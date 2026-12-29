"use strict";
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../../../app/static/app_requests.js"), "utf8");
module.exports = context => {
  for (const [key, value] of Object.entries({ setInterval, clearInterval, AbortController, DOMException, document: {} })) {
    context[key] ??= value;
  }
  vm.runInContext(source, context);
  return context;
};
