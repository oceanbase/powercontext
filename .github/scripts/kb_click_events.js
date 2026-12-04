// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

(() => {
  const mode = "__PC_KB_CLICK_MODE__";
  const prefix = "PC_KB_CLICK_EVENT ";
  const messageType = "pc-kb-click-diagnostic-geometry";
  const isTop = window === window.top;
  const nodeIds = new WeakMap();
  let nextNodeId = 1;

  function describe(node) {
    if (!(node instanceof Element)) return { tag: node === window ? "window" : "document" };
    if (!nodeIds.has(node)) nodeIds.set(node, nextNodeId++);
    return {
      nodeId: nodeIds.get(node),
      tag: node.tagName,
      class: typeof node.className === "string" ? node.className : "",
      type: node.getAttribute("type"),
    };
  }

  function rect(node) {
    if (!(node instanceof Element)) return null;
    const { x, y, width, height, top, right, bottom, left } = node.getBoundingClientRect();
    return { x, y, width, height, top, right, bottom, left };
  }

  function checkboxes() {
    return [...document.querySelectorAll('[role="dialog"] input[type="checkbox"]')].map((node) => ({
      ...describe(node),
      checked: node.checked,
      connected: node.isConnected,
      rect: rect(node),
    }));
  }

  function geometry() {
    const viewport = window.visualViewport;
    return {
      scrollX: window.scrollX,
      scrollY: window.scrollY,
      rootScrollTop: document.scrollingElement?.scrollTop ?? null,
      viewport: viewport ? {
        offsetLeft: viewport.offsetLeft,
        offsetTop: viewport.offsetTop,
        pageLeft: viewport.pageLeft,
        pageTop: viewport.pageTop,
        width: viewport.width,
        height: viewport.height,
        scale: viewport.scale,
      } : null,
      active: describe(document.activeElement),
      frames: isTop ? [...document.querySelectorAll("iframe")].map((node, index) => ({
        index, rect: rect(node), clientLeft: node.clientLeft, clientTop: node.clientTop,
      })) : [],
      dialogs: [...document.querySelectorAll('[role="dialog"]')].map((node) => ({
        ...describe(node),
        rect: rect(node),
        transform: getComputedStyle(node).transform,
      })),
      checkboxes: checkboxes(),
    };
  }

  function emit(kind, fields = {}, includeGeometry = true) {
    // Diagnostics must not interrupt the event or change application state.
    try {
      const sample = {
        kind,
        mode,
        frame: isTop ? "top" : "child",
        time: performance.now(),
        wallTime: performance.timeOrigin + performance.now(),
        ...(includeGeometry ? geometry() : {}),
        ...fields,
      };
      console.debug(prefix + JSON.stringify(sample));
      if (!isTop && includeGeometry) window.parent.postMessage({ type: messageType, sample }, "*");
    } catch (_) {
      // A sandboxed frame may not expose its parent or a node may be detached.
    }
  }

  function observeEvent(event) {
    const coordinates = typeof event.clientX === "number"
      ? { clientX: event.clientX, clientY: event.clientY, pageX: event.pageX, pageY: event.pageY }
      : {};
    emit(event.type, {
      target: describe(event.target),
      targetRect: rect(event.target),
      targetChecked: event.target instanceof HTMLInputElement ? event.target.checked : null,
      targetConnected: event.target instanceof Node ? event.target.isConnected : null,
      trusted: event.isTrusted,
      defaultPrevented: event.defaultPrevented,
      hit: typeof event.clientX === "number" ? describe(document.elementFromPoint(event.clientX, event.clientY)) : null,
      ...coordinates,
    });
    if (event.target instanceof HTMLInputElement && event.target.type === "checkbox"
        && ["click", "input", "change"].includes(event.type)) {
      const node = event.target;
      const sample = (stage) => emit("checkbox-after-event", {
        after: event.type,
        stage,
        target: describe(node),
        targetChecked: node.checked,
        targetConnected: node.isConnected,
        labelClass: node.closest("label")?.className ?? null,
        defaultPrevented: event.defaultPrevented,
      }, false);
      queueMicrotask(() => sample("microtask"));
      requestAnimationFrame(() => {
        sample("animation-frame-1");
        requestAnimationFrame(() => sample("animation-frame-2"));
      });
    }
  }

  for (const type of [
    "scroll", "scrollend", "focus", "blur", "focusin", "focusout", "pointerdown", "mousedown",
    "pointerup", "mouseup", "click", "input", "change", "animationstart", "animationend", "animationcancel",
  ]) {
    window.addEventListener(type, observeEvent, { capture: true, passive: true });
  }
  for (const type of ["scroll", "resize", "scrollend"]) {
    window.visualViewport?.addEventListener(type, () => emit("visualViewport." + type), { passive: true });
  }

  if (isTop) {
    window.addEventListener("message", (event) => {
      if (!event.data || event.data.type !== messageType) return;
      const frames = [...document.querySelectorAll("iframe")];
      const index = frames.findIndex((frame) => frame.contentWindow === event.source);
      if (index < 0) return;
      emit("child-event-received", {
        child: event.data.sample,
        sourceFrame: {
          index, rect: rect(frames[index]), clientLeft: frames[index].clientLeft, clientTop: frames[index].clientTop,
        },
      });
    });
  }

  function ready() {
    if (isTop && mode === "parent-auto-scroll") {
      document.documentElement.style.setProperty("scroll-behavior", "auto", "important");
    }
    emit("document-ready");
    new MutationObserver((records) => {
      const relevant = [];
      for (const record of records) {
        for (const [operation, nodes] of [["added", record.addedNodes], ["removed", record.removedNodes]]) {
          for (const node of nodes) {
            if (!(node instanceof Element)) continue;
            const selector = '[role="dialog"], input[type="checkbox"]';
            const matches = node.matches(selector) ? [node] : [...node.querySelectorAll(selector)];
            for (const match of matches) relevant.push({ operation, ...describe(match), connected: match.isConnected });
          }
        }
      }
      if (relevant.length) emit("nodes-changed", { nodes: relevant });
    }).observe(document.documentElement, { childList: true, subtree: true });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready, { once: true });
  else ready();
})();
