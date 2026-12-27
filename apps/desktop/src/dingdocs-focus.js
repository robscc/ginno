// WKContentWorld.defaultClientWorld, main frame only. Return a boolean, never document data.
const previous = globalThis.ginnoNavigation ?? new Map();
globalThis.ginnoNavigation = previous;
function restore(element, [value, priority]) {
  if (element.style.display === 'none' && element.style.getPropertyPriority('display') === 'important') {
    element.style.setProperty('display', value, priority);
  }
  previous.delete(element);
}
const visible = element => element.getClientRects().length && getComputedStyle(element).visibility === 'visible';
const roots = document.querySelectorAll('main, [role="main"]');
const main = roots.length === 1 && roots[0];
const enabled = focusMode && location.pathname === path && main && visible(main)
  && [...main.querySelectorAll('article, [role="document"], [contenteditable="true"]')].some(visible)
  && ![...document.querySelectorAll('[role="dialog"], dialog[open], [role="alert"], input[type="password"]')].some(visible);
const candidates = enabled ? [...main.parentElement.children].filter(element =>
  element !== main && element.matches('nav, [role="navigation"]')
  && !element.querySelector('main, article, [role="document"], [contenteditable], [role="alert"], [role="dialog"]')) : [];
for (const [element, style] of previous) if (!candidates.includes(element)) restore(element, style);
for (const element of candidates) {
  if (previous.has(element) || !visible(element)) continue;
  previous.set(element, [element.style.display, element.style.getPropertyPriority('display')]);
  element.style.setProperty('display', 'none', 'important');
}
if (previous.size && (!visible(main) || [...previous.keys()].some(visible))) {
  for (const [element, style] of previous) restore(element, style);
}
return previous.size > 0;
