import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { Message, QueueItem, Thread, Upload } from "../api/types";
import { ChatPanel } from "../editor/ChatPanel";
import { QueuedMessages } from "../editor/QueuedMessages";
import { LocaleProvider } from "../lib/i18n";
import { initialProjectState } from "../lib/projectState";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const thread: Thread = { id: "t1", projectId: "p1", title: "Escape room", ownerSub: "s", createdAt: "", archived: false, status: "idle" };
const upload: Upload = {
  id: "abcdef012345", name: "Professor.zip", kind: "zip", dir: ".uploads/abcdef012345", bytes: 9, fileCount: 6, files: [],
};

function renderChat() {
  const state = { ...initialProjectState, threads: [thread], messages: { t1: [] } };
  render(
    <LocaleProvider locale="da">
      <ChatPanel
        projectId="p1"
        state={state}
        dispatch={() => {}}
        activeThreadId="t1"
        setActiveThreadId={() => {}}
        draft={null}
        clearDraft={() => {}}
        blocked={false}
        onBlocked={() => {}}
      />
    </LocaleProvider>,
  );
  return document.querySelector<HTMLInputElement>('input[type="file"]')!;
}

describe("attaching files in the chat", () => {
  it("uploads a zip, waits for it, and sends its id with the message", async () => {
    let finish!: (u: Upload) => void;
    const up = vi.spyOn(api, "upload").mockReturnValue(new Promise((r) => (finish = r)));
    const send = vi.spyOn(api, "send").mockResolvedValue({ turnId: "x", queued: false });
    const picker = renderChat();
    expect(picker.accept).toContain(".zip");
    const zip = new File(["PK"], "Professor.zip", { type: "application/zip" });
    fireEvent.change(picker, { target: { files: [zip] } });
    expect(up).toHaveBeenCalledWith("p1", zip);
    expect(await screen.findByText("Sender …")).toBeTruthy();

    fireEvent.change(screen.getByPlaceholderText(/Beskriv/), { target: { value: "Byg en app ud fra min zip" } });
    const sendBtn = screen.getByRole("button", { name: "Send" }) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(true);
    finish(upload);
    expect(await screen.findByText("6 filer")).toBeTruthy();
    expect(sendBtn.disabled).toBe(false);
    fireEvent.click(sendBtn);
    await waitFor(() => expect(send).toHaveBeenCalledWith("t1", "Byg en app ud fra min zip", undefined, ["abcdef012345"]));
    await waitFor(() => expect(screen.queryByText("Professor.zip")).toBeNull());
  });

  it("refuses a file over 25 MB and shows a failed upload's message", async () => {
    vi.spyOn(api, "upload").mockRejectedValue(new Error("Zip-filen kunne ikke åbnes. Prøv at pakke den igen."));
    const picker = renderChat();
    const big = new File(["x"], "stor.zip");
    Object.defineProperty(big, "size", { value: 26 * 1024 * 1024 });
    fireEvent.change(picker, { target: { files: [big] } });
    expect(await screen.findByText(/højst fylde 25 MB/)).toBeTruthy();
    expect(api.upload).not.toHaveBeenCalled();
    fireEvent.change(picker, { target: { files: [new File(["x"], "ødelagt.zip")] } });
    expect(await screen.findByText(/kunne ikke åbnes/)).toBeTruthy();
    expect(screen.queryByText("ødelagt.zip")).toBeNull();
  });

  it("takes a PDF up to 50 MB, shows that it is read and its page count", async () => {
    let finish!: (u: Upload) => void;
    const up = vi.spyOn(api, "upload").mockReturnValue(new Promise((r) => (finish = r)));
    const picker = renderChat();
    expect(picker.accept).toContain(".pdf");
    const tooBig = new File(["x"], "bog.pdf", { type: "application/pdf" });
    Object.defineProperty(tooBig, "size", { value: 51 * 1024 * 1024 });
    fireEvent.change(picker, { target: { files: [tooBig] } });
    expect(await screen.findByText("PDF-filen er for stor. Den må højst fylde 50 MB.")).toBeTruthy();
    expect(up).not.toHaveBeenCalled();
    const pdf = new File(["%PDF-"], "Grammatik.pdf", { type: "application/pdf" });
    Object.defineProperty(pdf, "size", { value: 40 * 1024 * 1024 });
    fireEvent.change(picker, { target: { files: [pdf] } });
    expect(up).toHaveBeenCalledWith("p1", pdf);
    expect(await screen.findByText("Læser PDF …")).toBeTruthy();
    finish({
      id: "abcabcabcabc", name: "Grammatik.pdf", kind: "file", dir: ".uploads/abcabcabcabc", bytes: 1, fileCount: 1,
      files: ["Grammatik.pdf"],
      pdf: { pages: 12, imagePages: 12, text: "Grammatik.txt", textChars: 900, images: [], scanned: false },
    });
    expect(await screen.findByText("PDF · 12 sider")).toBeTruthy();
  });

  it("uploads an image too, so sending it puts it in the app's library", async () => {
    let finish!: (u: Upload) => void;
    const up = vi.spyOn(api, "upload").mockReturnValue(new Promise((r) => (finish = r)));
    const send = vi.spyOn(api, "send").mockResolvedValue({ turnId: "x", queued: false });
    const picker = renderChat();
    const png = new File(["\x89PNG"], "Klassens billede.png", { type: "image/png" });
    fireEvent.change(picker, { target: { files: [png] } });
    await waitFor(() => expect(up).toHaveBeenCalledWith("p1", png));
    fireEvent.change(screen.getByPlaceholderText(/Beskriv/), { target: { value: "Vis billedet" } });
    const sendBtn = screen.getByRole("button", { name: "Send" }) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(true);
    finish({ ...upload, id: "0123456789ab", name: "Klassens billede.png", kind: "file", fileCount: 1 });
    await waitFor(() => expect(sendBtn.disabled).toBe(false));
    fireEvent.click(sendBtn);
    await waitFor(() =>
      expect(send).toHaveBeenCalledWith(
        "t1",
        "Vis billedet",
        [{ mime: "image/png", dataUrl: expect.stringMatching(/^data:image\/png;base64,/) }],
        ["0123456789ab"],
      ),
    );
  });

  it("still sends an image to the AI when its upload fails, and attaches an SVG as a file", async () => {
    const up = vi.spyOn(api, "upload").mockRejectedValue(new Error("Filen er for stor."));
    const send = vi.spyOn(api, "send").mockResolvedValue({ turnId: "x", queued: false });
    const picker = renderChat();
    fireEvent.change(picker, { target: { files: [new File(["x"], "a.png", { type: "image/png" })] } });
    expect(await screen.findByText("Filen er for stor.")).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText(/Beskriv/), { target: { value: "Se her" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(send).toHaveBeenCalledWith("t1", "Se her", [expect.objectContaining({ mime: "image/png" })], undefined));
    up.mockResolvedValue({ ...upload, id: "0123456789ab", name: "logo.svg", kind: "file", fileCount: 1 });
    fireEvent.change(picker, { target: { files: [new File(["<svg/>"], "logo.svg", { type: "image/svg+xml" })] } });
    expect(await screen.findByText("logo.svg")).toBeTruthy();
    expect(document.querySelectorAll(".composer__thumb")).toHaveLength(0);
  });

  it("marks a sent file that was added to the app", () => {
    const msg: Message = {
      id: "m1",
      threadId: "t1",
      role: "user",
      parts: [{ type: "upload", name: "Klassens billede.png", fileCount: 1, public: "web/public/Klassens-billede.png" }],
      createdAt: "",
    };
    const state = { ...initialProjectState, threads: [thread], messages: { t1: [msg] } };
    render(
      <LocaleProvider locale="da">
        <ChatPanel
          projectId="p1"
          state={state}
          dispatch={() => {}}
          activeThreadId="t1"
          setActiveThreadId={() => {}}
          draft={null}
          clearDraft={() => {}}
          blocked={false}
          onBlocked={() => {}}
        />
      </LocaleProvider>,
    );
    const chip = screen.getByText("Lagt i appen");
    expect(chip.getAttribute("title")).toContain("web/public/Klassens-billede.png");
  });

  it("shows attached files on a waiting message", () => {
    const m: QueueItem = { id: "q", threadId: "t1", text: "Brug zip'en", imageCount: 0, uploadNames: ["Professor.zip"], authorSub: "s", queuedAt: null };
    render(
      <LocaleProvider locale="da">
        <QueuedMessages messages={[m]} paused={false} busy={false} onSendNow={() => {}} onEdit={() => {}} onDelete={() => {}} />
      </LocaleProvider>,
    );
    expect(screen.getByText("Professor.zip")).toBeTruthy();
  });
});
