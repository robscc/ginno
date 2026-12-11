import { describe, expect, it, vi } from "vitest";

import type { ensureFileRegistered } from "./api/workspace";
import { registerFileForPreview } from "./fileRefOpen";

const register = vi.fn<typeof ensureFileRegistered>();

describe("registerFileForPreview", () => {
  it("shapes the registry entry for the preview modal", async () => {
    register.mockResolvedValue({
      ok: true,
      file: { id: "f1", name: "report.md", path: "/vault/report.md", kind: "document" },
    });
    expect(await registerFileForPreview("s1", "/vault/report.md", "report.md", register)).toEqual({
      ok: true,
      file: { id: "f1", name: "report.md", path: "/vault/report.md", kind: "document" },
    });
    expect(register).toHaveBeenCalledWith("s1", "/vault/report.md", "report.md");
  });

  it.each([
    [{ ok: false, code: "file_not_found" }, "fileMissing"],
    [{ ok: false, error: "File not found: /vault/report.md" }, "fileMissing"],
    [{ ok: false, code: "session_not_found" }, "sessionUnavailable"],
    [{ ok: false, error: "session not found: s1" }, "sessionUnavailable"],
    [{ ok: false, error: "disk unavailable" }, "openFailed"],
    [{ ok: true }, "openFailed"],
  ] as const)("reports %j as %s", async (reply, reason) => {
    register.mockResolvedValue(reply as never);
    expect(await registerFileForPreview("s1", "/vault/report.md", "report.md", register)).toEqual({
      ok: false,
      reason,
    });
  });

  it("treats a network failure separately from a runtime failure", async () => {
    register.mockRejectedValue(new TypeError("Failed to fetch"));
    expect(await registerFileForPreview("s1", "/vault/report.md", "report.md", register)).toEqual({
      ok: false,
      reason: "connectionFailed",
    });
    register.mockRejectedValue(new Error("boom"));
    expect(await registerFileForPreview("s1", "/vault/report.md", "report.md", register)).toEqual({
      ok: false,
      reason: "openFailed",
    });
  });
});
