import { describe, expect, it } from "vitest";
import type { DelegatedPlugin } from "@/lib/api/delegatedConnectors";
import { connectorDraft, connectorPayload, missingConnectorFields, validInstallUrl } from "./delegatedPresentation";

const plugin: DelegatedPlugin = {
  manifest: { id: "fixture", name: "Fixture", auto_reply: true, fields: [
    { id: "peer", label: "Peer", required: true, secret: false },
    { id: "hint", label: "Hint", required: false, secret: false },
    { id: "token", label: "Token", required: true, secret: true },
    { id: "extra", label: "Extra", required: false, secret: true },
  ] },
  url: "https://example.org/test/repo", commit: "sample", revision: 3,
  mode: "review", status: "offline", instance_id: null,
  values: { peer: "fixture-peer" }, secret_fields_set: ["token", "extra"],
};

describe("delegated connector form payload", () => {
  it("submits all public fields, omits saved credentials and pins the revision", () => {
    const draft = connectorDraft(plugin);
    expect(missingConnectorFields(plugin, draft)).toEqual([]);
    expect(connectorPayload(plugin, draft)).toEqual({
      revision: 3, mode: "review", values: { peer: "fixture-peer", hint: "" }, secrets: {},
    });
  });

  it("sends new secrets separately and explicitly clears only the selected optional credential", () => {
    const draft = {
      mode: "auto" as const, inputs: { peer: "new-peer", token: "fixture-replacement", extra: "ignored" },
      cleared: ["extra"],
    };
    expect(connectorPayload(plugin, draft)).toEqual({
      revision: 3, mode: "auto", values: { peer: "new-peer", hint: "" },
      secrets: { token: "fixture-replacement", extra: null },
    });
  });

  it("reports whitespace-only required fields, including replacements for saved credentials", () => {
    const draft = { ...connectorDraft(plugin), inputs: { peer: " ", token: "  " } };
    expect(missingConnectorFields(plugin, draft)).toEqual(["peer", "token"]);
  });
});

it("accepts a complete HTTPS Git source and rejects inline credentials and fragments", () => {
  expect(validInstallUrl("https://git.example.org/team/nested/repo.git")).toBe(true);
  expect(validInstallUrl("https://token@git.example.org/team/repo.git")).toBe(false);
  expect(validInstallUrl("https://git.example.org/team/repo.git#dev")).toBe(false);
  expect(validInstallUrl("http://git.example.org/team/repo.git")).toBe(false);
  expect(validInstallUrl("https://git.example.org/repo")).toBe(false);
});
