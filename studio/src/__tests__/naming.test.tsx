// The AI names a new Vibe (titleState "ai"), the studio mirrors that name to Miira once,
// and the owner moves the app to an address made from the new name only on request.
import { cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import { MOCK_DESIGN } from "../api/mockDesign";
import type { Project } from "../api/types";
import { SettingsPanel } from "../editor/SettingsPanel";
import { LocaleProvider } from "../lib/i18n";
import { initialProjectState, projectReducer } from "../lib/projectState";
import { ShellProvider, standaloneShell, type Shell } from "../lib/shell";
import { useMirrorAiTitle } from "../lib/useAiTitle";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
beforeEach(() => {
  vi.spyOn(api, "design").mockResolvedValue(MOCK_DESIGN);
});

const project = (over: Partial<Project> = {}): Project => ({
  id: "p1",
  title: "Brøkquiz",
  titleState: "set",
  slugMatchesTitle: true,
  kind: "webapp",
  slug: "ny-vibe-1a2b3c",
  ownerSub: "s-t",
  myRole: "owner",
  status: "ready",
  previewUrl: "/",
  appUrl: null,
  publishedSha: null,
  public: false,
  access: "members",
  description: "",
  style: "miira",
  palette: "hav",
  createdAt: "",
  updatedAt: "",
  ...over,
});

const embedded = (): Shell & { titleChanged: ReturnType<typeof vi.fn> } => ({
  ...standaloneShell(() => {}),
  embedded: true,
  titleChanged: vi.fn(),
});

describe("project.updated", () => {
  it("hands the changed fields to the editor, a new object each time", () => {
    const a = projectReducer(initialProjectState, { event: "project.updated", data: { title: "Brøkquiz", titleState: "ai" } });
    expect(a.projectUpdate).toEqual({ title: "Brøkquiz", titleState: "ai" });
    const b = projectReducer(a, { event: "project.updated", data: { title: "Brøkquiz", titleState: "ai" } });
    expect(b.projectUpdate).not.toBe(a.projectUpdate);
  });
});

describe("a name the AI gave", () => {
  it("goes to Miira's file name, then is saved as the teacher's", async () => {
    const saved = project({ titleState: "set" });
    const rename = vi.spyOn(api, "renameProject").mockResolvedValue(saved);
    const shell = embedded();
    const onSaved = vi.fn();
    renderHook(() => useMirrorAiTitle(project({ titleState: "ai" }), true, shell, onSaved));
    expect(shell.titleChanged).toHaveBeenCalledWith("p1", "Brøkquiz");
    expect(rename).toHaveBeenCalledWith("p1", "Brøkquiz");
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(saved));
  });

  it("waits for Miira when standalone, and is left alone by viewers and for a teacher's title", () => {
    const rename = vi.spyOn(api, "renameProject");
    const shell = embedded();
    renderHook(() => useMirrorAiTitle(project({ titleState: "ai" }), true, { ...shell, embedded: false }, vi.fn()));
    renderHook(() => useMirrorAiTitle(project({ titleState: "ai" }), false, shell, vi.fn()));
    renderHook(() => useMirrorAiTitle(project({ titleState: "set" }), true, shell, vi.fn()));
    renderHook(() => useMirrorAiTitle(project({ titleState: "default" }), true, shell, vi.fn()));
    expect(rename).not.toHaveBeenCalled();
    expect(shell.titleChanged).not.toHaveBeenCalled();
  });
});

describe("the app's address in Indstillinger", () => {
  const renderSettings = (p: Project) => {
    const onChange = vi.fn();
    render(
      <LocaleProvider locale="da">
        <ShellProvider shell={standaloneShell(() => {})}>
          <SettingsPanel project={p} onChange={onChange} onAskAi={vi.fn()} onUnpublish={vi.fn()} />
        </ShellProvider>
      </LocaleProvider>,
    );
    return onChange;
  };
  const published = { publishedSha: "abc", appUrl: "https://ny-vibe-1a2b3c.apps.miira.dk/" };

  it("is not offered while it matches the name, nor to an editor", async () => {
    renderSettings(project({ ...published }));
    await screen.findByText("Appen er udgivet på", { exact: false });
    expect(screen.queryByRole("button", { name: /Brug navnet i adressen/ })).toBeNull();
    cleanup();
    renderSettings(project({ ...published, slugMatchesTitle: false, myRole: "editor" }));
    await screen.findByText("Appen er udgivet på", { exact: false });
    expect(screen.queryByRole("button", { name: /Brug navnet i adressen/ })).toBeNull();
  });

  it("moves a published app only after saying the old link stops working", async () => {
    const moved = project({ ...published, slug: "broekquiz-9f8e7d", appUrl: "https://broekquiz-9f8e7d.apps.miira.dk/" });
    const update = vi.spyOn(api, "updateSlug").mockResolvedValue(moved);
    const onChange = renderSettings(project({ ...published, slugMatchesTitle: false }));
    expect(screen.getByText(/lavet ud fra et tidligere navn/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Brug navnet i adressen/ }));
    expect(update).not.toHaveBeenCalled();
    expect(screen.getByText(/„Brøkquiz“\. Det gamle link holder op med at virke med det samme/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Skift adresse" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(moved));
    expect(update).toHaveBeenCalledWith("p1");
    expect(screen.queryByRole("button", { name: "Skift adresse" })).toBeNull();
  });

  it("tells an unpublished Vibe that no link breaks, and cancelling changes nothing", async () => {
    const update = vi.spyOn(api, "updateSlug");
    renderSettings(project({ slugMatchesTitle: false }));
    fireEvent.click(screen.getByRole("button", { name: /Brug navnet i adressen/ }));
    expect(screen.getByText(/ikke udgivet endnu, så ingen links holder op med at virke/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Annuller" }));
    expect(update).not.toHaveBeenCalled();
  });
});
