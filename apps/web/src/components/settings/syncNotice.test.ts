import { describe, expect, it } from "vitest";
import { errorKey, importNotice, sendNotice } from "./syncNotice";

const result = (over: Partial<Parameters<typeof importNotice>[0]> = {}) =>
  ({ session_id: "s", messages: 3, updated: false, ...over }) as NonNullable<
    Parameters<typeof importNotice>[0]
  >;

describe("importNotice", () => {
  it("says how many messages a new copy brought", () => {
    expect(importNotice(result())).toEqual({ key: "imported", count: 3 });
  });

  it("reports a follow as an update, not a new copy, whatever the model field says", () => {
    expect(importNotice(result({ updated: true, messages: 2, model: { matched: null } }))).toEqual({
      key: "updated",
      count: 2,
    });
  });

  it("never hides a model fallback", () => {
    expect(
      importNotice(
        result({
          model: {
            matched: false,
            source: { provider: "exec", model: "glm-5.4" },
            local_default: { provider: "custom", model: "claude", enabled: true },
          },
        }),
      ),
    ).toEqual({ key: "fallback", source: "exec/glm-5.4", local: "custom/claude" });
  });

  it("adds the stronger warning when the local default connection is not even enabled", () => {
    expect(
      importNotice(
        result({
          model: {
            matched: false,
            source: { provider: "exec", model: "glm-5.4" },
            local_default: { provider: "custom", model: "", enabled: false },
          },
        }),
      ),
    ).toEqual({ key: "fallbackDisabled", source: "exec/glm-5.4", local: "custom" });
  });

  it("a kept model is just a plain import, and no result is no notice", () => {
    expect(importNotice(result({ model: { matched: true, via: "origin" } }))).toEqual({
      key: "imported",
      count: 3,
    });
    expect(importNotice(null)).toEqual({ key: "none" });
    expect(importNotice(undefined)).toEqual({ key: "none" });
  });
});

describe("sendNotice", () => {
  it("distinguishes delivered / waiting for the other side / updated an existing copy", () => {
    expect(sendNotice({ ok: true, offer_id: "o", state: "pending" })).toEqual({ key: "pending" });
    expect(
      sendNotice({
        ok: true,
        offer_id: "o",
        state: "accepted",
        result: { session_id: "s", messages: 4, updated: false },
      }),
    ).toEqual({ key: "imported", count: 4 });
    expect(
      sendNotice({
        ok: true,
        offer_id: "o",
        state: "accepted",
        result: { session_id: "s", messages: 2, updated: true },
      }),
    ).toEqual({ key: "updated", count: 2 });
    // accepted but no result, or rejected: nothing to claim.
    expect(sendNotice({ ok: true, offer_id: "o", state: "rejected" })).toEqual({ key: "none" });
  });
});

describe("errorKey", () => {
  it("maps known codes and folds the rest into the generic hint", () => {
    expect(errorKey("NO_TAILSCALE")).toBe("noTailscale");
    expect(errorKey("BUSY")).toBe("busy");
    expect(errorKey("UNKNOWN_PEER")).toBe("unpaired");
    expect(errorKey("UNPAIRED")).toBe("unpaired");
    expect(errorKey("SOMETHING_NEW")).toBe("generic");
    expect(errorKey(undefined)).toBe("generic");
  });
});
