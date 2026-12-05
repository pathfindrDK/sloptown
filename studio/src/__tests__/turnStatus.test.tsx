import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TurnActivity } from "../api/types";
import { LONG_WAIT_MS, TurnStatus } from "../editor/ChatPanel";
import { LocaleProvider } from "../lib/i18n";

const show = (activity: TurnActivity | null) =>
  render(
    <LocaleProvider locale="da">
      <TurnStatus activity={activity} />
    </LocaleProvider>,
  );
const act0 = (state: TurnActivity["state"], extra: Partial<TurnActivity> = {}): TurnActivity => ({ threadId: "t", turnId: "1", state, ...extra });

describe("TurnStatus", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("says what the agent does and how long it has been at it", () => {
    show(act0("thinking"));
    expect(screen.getByRole("status").textContent).toContain("Tænker over næste skridt");
    expect(screen.queryByText(/\d+ s$/)).toBeNull();
    act(() => vi.advanceTimersByTime(12_000));
    expect(screen.getByText("12 s")).toBeTruthy();
    expect(screen.queryByText(/Større ændringer/)).toBeNull();
    act(() => vi.advanceTimersByTime(LONG_WAIT_MS));
    expect(screen.getByText(/Større ændringer kan tage et par minutter/)).toBeTruthy();
    expect(screen.getByText("57 s")).toBeTruthy();
    act(() => vi.advanceTimersByTime(8_000));
    expect(screen.getByText("1:05 min")).toBeTruthy();
  });

  it("restarts the clock when the state changes", () => {
    const view = show(act0("thinking"));
    act(() => vi.advanceTimersByTime(20_000));
    view.rerender(
      <LocaleProvider locale="da">
        <TurnStatus activity={act0("tool")} />
      </LocaleProvider>,
    );
    expect(screen.getByRole("status").textContent).toBe("Arbejder …");
  });

  it("shows a retry with its attempt and countdown", () => {
    vi.setSystemTime(new Date("2026-11-25T10:00:00Z"));
    show(act0("retrying", { attempt: 3, message: "Rate limited", retryAt: "2026-11-25T10:00:08Z" }));
    expect(screen.getByRole("status").textContent).toContain("prøver igen (forsøg 3) om 8 s");
  });

  it("falls back to 'Arbejder' when it doesn't know (a reload mid-turn)", () => {
    show(null);
    expect(screen.getByRole("status").textContent).toBe("Arbejder …");
  });
});
