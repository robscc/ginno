/** textarea.value 统一为 LF。沿用原文中未变的行尾，新行使用文件首个换行符。 */
export function restoreNewlines(raw: string, value: string): string {
  const endings = raw.match(/\r?\n/g);
  if (!endings?.includes("\r\n")) return value;
  const before = raw.split(/\r?\n/);
  const after = value.split("\n");
  let suffix = 0;
  while (suffix < Math.min(before.length, after.length) && before.at(-1 - suffix) === after.at(-1 - suffix)) suffix++;
  return after.map((line, i) => {
    if (i === after.length - 1) return line;
    const original = i >= after.length - suffix ? i + before.length - after.length : i;
    return line + (endings[original] ?? endings[0]);
  }).join("");
}
