import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ChatComposer } from "@/components/chat/chat-composer";
import { countCodePoints, MAX_CHAT_MESSAGE_CHARS } from "@/lib/limits";

describe("P3-22: ChatComposer Unicode code-point limit and CharacterCounter", () => {
  it("formats counter, keeps aria-live off below 90%, polite at >=90%, and alert/assertive above 100%", () => {
    const { rerender } = render(
      <ChatComposer
        value={"a".repeat(100)}
        onChange={vi.fn()}
        onSend={vi.fn()}
        isStreaming={false}
        isBusy={false}
        isOffline={false}
      />
    );

    const lowCounter = screen.getByText("100 / 4,000");
    expect(lowCounter).toHaveAttribute("aria-live", "off");
    expect(lowCounter).not.toHaveAttribute("role", "alert");

    rerender(
      <ChatComposer
        value={"a".repeat(3600)}
        onChange={vi.fn()}
        onSend={vi.fn()}
        isStreaming={false}
        isBusy={false}
        isOffline={false}
      />
    );
    const warnCounter = screen.getByText("3,600 / 4,000");
    expect(warnCounter).toHaveAttribute("aria-live", "polite");
    expect(warnCounter).not.toHaveAttribute("role", "alert");

    rerender(
      <ChatComposer
        value={"a".repeat(5000)}
        onChange={vi.fn()}
        onSend={vi.fn()}
        isStreaming={false}
        isBusy={false}
        isOffline={false}
      />
    );
    const overCounter = screen.getByText("5,000 / 4,000");
    expect(overCounter).toHaveAttribute("aria-live", "assertive");
    expect(overCounter).toHaveAttribute("role", "alert");

    const textarea = screen.getByLabelText("Ask Policy Brain a question");
    expect(textarea).toHaveAttribute("aria-invalid", "true");
    expect(textarea).not.toHaveAttribute("maxlength");
    expect(screen.getByRole("button", { name: /^Send$/i })).toBeDisabled();
  });

  it("never truncates pasted text over 4,000 chars and allows sending exact 4,000 code points including emoji & Urdu", () => {
    const onSend = vi.fn();

    function Harness() {
      const [val, setVal] = useState("");
      return (
        <ChatComposer
          value={val}
          onChange={setVal}
          onSend={onSend}
          isStreaming={false}
          isBusy={false}
          isOffline={false}
        />
      );
    }

    render(<Harness />);
    const textarea = screen.getByLabelText("Ask Policy Brain a question") as HTMLTextAreaElement;

    // 2,000 emojis (surrogate pairs = 4,000 UTF-16 code units, 2,000 code points) + 2,000 Urdu chars = 4,000 code points
    const exactUnicode = "😀".repeat(2000) + "ع".repeat(2000);
    expect(countCodePoints(exactUnicode)).toBe(MAX_CHAT_MESSAGE_CHARS);
    expect(exactUnicode.length).toBe(6000);

    fireEvent.change(textarea, { target: { value: exactUnicode } });
    expect(screen.getByText("4,000 / 4,000")).toBeInTheDocument();
    expect(textarea).not.toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: /^Send$/i })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(onSend).toHaveBeenCalledTimes(1);

    // Pasting 4,500 chars keeps full text without truncation and blocks Send
    const pastedOver = "ب".repeat(4500);
    fireEvent.change(textarea, { target: { value: pastedOver } });
    expect(textarea.value.length).toBe(4500);
    expect(screen.getByText("4,500 / 4,000")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Send$/i })).toBeDisabled();

    // IME composing Enter does not send
    fireEvent.change(textarea, { target: { value: "Hello" } });
    fireEvent.keyDown(textarea, { key: "Enter", isComposing: true });
    expect(onSend).toHaveBeenCalledTimes(1);
  });
});
