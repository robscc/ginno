/** Only preview the agent allowlist. Session, connector and server policy are independent. */
export function addToolRules(current: string[], input: string) {
  const rules = input.split(/[,，\s]+/).filter(Boolean);
  if (!rules.length) return current;
  if (rules.includes("*")) return ["*"];
  return [...new Set([...current.filter(rule => rule !== "*"), ...rules])];
}

// Runtime uses fnmatch on case-sensitive tool names. Never execute a user-supplied regex.
export function toolMatches(name: string, pattern: string) {
  let i = 0, j = 0, star = -1, retry = 0;
  while (i < name.length) {
    if (pattern[j] === "*") {
      star = ++j;
      retry = i;
      continue;
    }
    let matches = pattern[j] === "?" || pattern[j] === name[i];
    if (pattern[j] === "[") {
      const exclude = pattern[j + 1] === "!";
      const start = j + (exclude ? 2 : 1);
      const end = pattern.indexOf("]", start + 1);
      if (end !== -1) {
        let found = false;
        for (let k = start; k < end; k++) {
          if (pattern[k + 1] === "-" && k + 2 < end) {
            if (pattern[k] <= name[i] && name[i] <= pattern[k + 2]) found = true;
            k += 2;
          } else if (pattern[k] === name[i]) found = true;
        }
        matches = found !== exclude;
        j = end;
      }
    }
    if (matches) { i++; j++; }
    else if (star !== -1) { i = ++retry; j = star; }
    else return false;
  }
  while (pattern[j] === "*") j++;
  return j === pattern.length;
}

export function matchingRule(name: string, rules: string[]) {
  return rules.length ? rules.find(rule => toolMatches(name, rule)) : "*";
}
