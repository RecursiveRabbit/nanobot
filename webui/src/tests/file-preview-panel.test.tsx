import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FilePreviewPanel } from "@/components/FilePreviewPanel";
import { setAppLanguage } from "@/i18n";
import { fetchFilePreview } from "@/lib/api";

vi.mock("@/components/CodeBlock", () => ({
  CodeBlock: ({
    code,
    language,
    highlight,
    wrapLongLines,
  }: {
    code: string;
    language?: string;
    highlight?: boolean;
    wrapLongLines?: boolean;
  }) => (
    <pre
      data-testid="mock-code-block"
      data-language={language}
      data-highlight={String(highlight)}
      data-wrap={String(wrapLongLines)}
    >
      {code}
    </pre>
  ),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchFilePreview: vi.fn(),
  };
});

describe("FilePreviewPanel", () => {
  beforeEach(async () => {
    await setAppLanguage("en");
    vi.mocked(fetchFilePreview).mockReset();
  });

  it("shows a compact breadcrumb with one file name and a visible close action", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    vi.mocked(fetchFilePreview).mockResolvedValue({
      path: "/Users/hr/workspace/quicksort.py",
      display_path: "quicksort.py",
      language: "python",
      content: "print('ok')",
      truncated: false,
    });

    render(
      <FilePreviewPanel
        sessionKey="websocket:chat-1"
        path="quicksort.py"
        token="tok"
        onClose={onClose}
      />,
    );

    const codeBlock = await screen.findByTestId("mock-code-block");
    expect(codeBlock).toHaveTextContent("print('ok')");
    expect(codeBlock).toHaveAttribute("data-language", "python");
    expect(codeBlock).toHaveAttribute("data-highlight", "true");
    expect(screen.getByTestId("file-preview-breadcrumb")).toHaveTextContent("...");
    expect(screen.getByTestId("file-preview-breadcrumb")).toHaveTextContent("workspace");
    expect(screen.getByTestId("file-preview-title")).toHaveTextContent("quicksort.py");
    expect(screen.getAllByText("quicksort.py")).toHaveLength(1);

    const closeButton = screen.getByRole("button", { name: "Close file preview" });
    expect(closeButton).toBeVisible();

    await user.click(closeButton);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("updates translated chrome without refetching the open file", async () => {
    vi.mocked(fetchFilePreview).mockResolvedValue({
      path: "/workspace/notes.md",
      display_path: "notes.md",
      language: "markdown",
      content: "# Notes",
      truncated: false,
    });

    render(
      <FilePreviewPanel
        sessionKey="websocket:chat-1"
        path="notes.md"
        token="tok"
        onClose={() => {}}
      />,
    );

    await screen.findByTestId("mock-code-block");
    expect(fetchFilePreview).toHaveBeenCalledTimes(1);

    await act(async () => {
      await setAppLanguage("zh-CN");
    });

    expect(fetchFilePreview).toHaveBeenCalledTimes(1);
  });

  // Ticket #39. A phone could not read a file: the preview held a fixed 544px split beside the
  // chat, and the source was rendered with wrapping off, so a narrow viewport got a sliver of
  // horizontally-scrolling source next to a squeezed chat. The contract that fixes it is two
  // states, and the panel now says which one it is in, because a surface that cannot say which
  // of its states it is in is the fault this ticket is about.
  describe("layout by viewport (#39)", () => {
    const stubMatchMedia = (narrow: boolean) => {
      vi.stubGlobal(
        "matchMedia",
        (query: string) => ({
          matches: narrow && /max-width:\s*1023px/.test(query),
          media: query,
          onchange: null,
          addEventListener: () => {},
          removeEventListener: () => {},
          addListener: () => {},
          removeListener: () => {},
          dispatchEvent: () => false,
        }),
      );
    };

    const renderPanel = async () => {
      vi.mocked(fetchFilePreview).mockResolvedValue({
        path: "/Users/hr/vault/system-state/z620-census-2026-12-01.md",
        display_path: "z620-census-2026-12-01.md",
        language: "markdown",
        content: "# census\n\n| host | role |\n",
        truncated: false,
      });
      render(
        <FilePreviewPanel
          sessionKey="websocket:chat-1"
          path="z620-census-2026-12-01.md"
          token="tok"
          onClose={() => {}}
        />,
      );
      return await screen.findByTestId("mock-code-block");
    };

    beforeEach(() => {
      vi.unstubAllGlobals();
    });

    it("takes the whole screen on a narrow viewport and wraps the source", async () => {
      stubMatchMedia(true);
      const codeBlock = await renderPanel();
      expect(screen.getByTestId("file-preview-panel")).toHaveAttribute(
        "data-file-preview-layout",
        "fullscreen",
      );
      expect(codeBlock).toHaveAttribute("data-wrap", "true");
    });

    it("keeps the split on a wide viewport and leaves the source unwrapped", async () => {
      stubMatchMedia(false);
      const codeBlock = await renderPanel();
      expect(screen.getByTestId("file-preview-panel")).toHaveAttribute(
        "data-file-preview-layout",
        "split",
      );
      expect(codeBlock).toHaveAttribute("data-wrap", "false");
    });
  });
});
