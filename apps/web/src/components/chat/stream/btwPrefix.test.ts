import { describe, expect, it } from "vitest";
import { editBtwDraft } from "./btwPrefix";

describe("/btw", () => {
  it.each([" /btw", "\n/btw", "x /btw q", "/btwhatever", "/btw2", "/btw-x", "/BTW"])('保留 %j', text => {
    expect(editBtwDraft(text, false, true)).toEqual({ text, mode: false });
  });
  it.each(["/btw", "/btw question"])('禁用或已进入时保留 %j', text => {
    expect(editBtwDraft(text, false, false)).toEqual({ text, mode: false });
    expect(editBtwDraft(text, true, true)).toEqual({ text, mode: true });
  });
  it("保留正文换行、尾部空格和嵌套命令", () => {
    expect(editBtwDraft("/btw\t /btw q\nr ", false, true)).toEqual({ text: "/btw q\nr ", mode: true });
    expect(editBtwDraft("/btw为什么", false, true)).toEqual({ text: "为什么", mode: true });
  });
  it.each(["hatever", ".txt", "/path", "问题", "?", " question"])("逐字和粘贴边界一致 %j", tail => {
    expect(editBtwDraft(tail, "prefix", true)).toEqual(editBtwDraft(`/btw${tail}`, false, true));
  });
  it("逐字键入时可继续更长的命令", () => {
    expect(editBtwDraft("/btw", false, true)).toEqual({ text: "", mode: "prefix" });
    expect(editBtwDraft("h", "prefix", true)).toEqual({ text: "/btwh", mode: false });
    expect(editBtwDraft(" ", "prefix", true)).toEqual({ text: "", mode: true });
  });
});
