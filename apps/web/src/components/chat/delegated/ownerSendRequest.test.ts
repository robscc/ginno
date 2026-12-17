import { expect, it } from "vitest";
import { ownerSendRequestId, type OwnerSendAttempt } from "./ownerSendRequest";

const first: OwnerSendAttempt = { command: "owner_send", text: "周五可以", id: "id-1" };

it("reuses the request id when the same message is retried", () => {
  expect(ownerSendRequestId("owner_send", "周五可以", first)).toBe("id-1");
});

it("issues a new id once the text is edited or the command changes", () => {
  const edited = ownerSendRequestId("owner_send", "周五可以，两点", first);
  const interject = ownerSendRequestId("owner_interject", "周五可以", first);
  expect(edited).not.toBe("id-1");
  expect(interject).not.toBe("id-1");
  expect(edited).not.toBe(interject);
});

it("issues a fresh id when nothing was sent yet", () => {
  expect(ownerSendRequestId("owner_send", "周五可以", null)).not.toBe("id-1");
});
