import { Suspense, lazy, useCallback, useMemo, useState, type CSSProperties, type ReactNode } from "react";
import { Check, Copy } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { SyntaxHighlighterProps } from "react-syntax-highlighter";
import createHighlightElement from "react-syntax-highlighter/dist/esm/create-element";

import { useThemeValue } from "@/hooks/useTheme";
import { hasAnsi, parseAnsiSegments, stripAnsi } from "@/lib/ansi";
import { copyTextToClipboard } from "@/lib/clipboard";
import { normalizeCodeLanguage } from "@/lib/code-language";
import { cn } from "@/lib/utils";

interface CodeBlockProps {
  language?: string;
  code: string;
  className?: string;
  chrome?: "default" | "none";
  highlight?: boolean;
  showLineNumbers?: boolean;
  wrapLongLines?: boolean;
  /**
   * Allow line numbers AND wrapping at once by rendering the rows ourselves.
   *
   * Without this the two are mutually exclusive (see `numberLines` below): RSH gives every
   * line `display: flex` when both are on, so each Prism token becomes a flex item and a line
   * of prose renders as columns of tokens. Chat call sites keep the old behaviour; the file
   * preview opts in (#64).
   */
  numberLinesWhenWrapped?: boolean;
}

interface HighlightedCodeProps {
  language?: string;
  code: string;
  isDark: boolean;
  chrome: "default" | "none";
  showLineNumbers: boolean;
  wrapLongLines: boolean;
  numberedWrapped: boolean;
}

const CODE_FONT_STACK = [
  '"JetBrains Mono"',
  '"SFMono-Regular"',
  '"SF Mono"',
  '"Fira Code"',
  '"Cascadia Code"',
  '"Source Code Pro"',
  "Menlo",
  "Consolas",
  "monospace",
].join(", ");

const ANSI_LANGUAGES = new Set(["ansi", "ansi-output"]);

/** One row: a fixed gutter cell, then ONE inline content cell (#64).
 *
 *  The content is a single child of the flex row, so the token spans Prism built stay inline
 *  text inside it and wrap as text. That is the difference from RSH's own line rendering,
 *  which puts `display: flex` on the line and makes every token a flex item. It is also why
 *  the gutter still aligns to a wrapped line: the two cells are siblings in one row, not a
 *  float beside the text. Measured at 390 px by the harness in
 *  `memory/work/2026-12-06-64-ui-harness-entry.tsx`.
 */
const WRAPPED_LINE_STYLE: CSSProperties = { display: "flex", alignItems: "flex-start" };
const WRAPPED_TEXT_STYLE: CSSProperties = {
  flex: "1 1 auto",
  minWidth: 0,
  whiteSpace: "pre-wrap",
  overflowWrap: "anywhere",
};

/** The node shape `create-element` accepts, taken from its own signature so a change in the
 *  package's types breaks here rather than drifting. The library's `rendererProps` says
 *  `rows: rendererNode[]` while `processLines` actually returns one LINE element per row,
 *  with its tokens under `.children`; that disagreement is handled where it is used. */
type CreateElementProps = Parameters<typeof createHighlightElement>[0];
export type HighlightRowNode = CreateElementProps["node"];

type RendererProps = Parameters<NonNullable<SyntaxHighlighterProps["renderer"]>>[0];

export function wrappedGutterStyle(isDark: boolean): CSSProperties {
  return {
    flex: "0 0 auto",
    minWidth: "2.6em",
    paddingRight: "1.15rem",
    textAlign: "right",
    color: isDark ? "rgba(212, 212, 216, 0.45)" : "rgba(63, 63, 70, 0.68)",
    fontFamily: CODE_FONT_STACK,
    userSelect: "none",
  };
}

/** The `renderer` RSH calls instead of its own line renderer. `rows` is one entry per source
 *  line; numbering is ours, so the highlighter is asked for NO line numbers.
 *
 *  Typed as the library's own `rendererProps` on purpose. Its declaration says
 *  `rows: rendererNode[]` (flat) while `processLines` returns one line ELEMENT per row with
 *  the tokens under `.children`, so the type and the runtime disagree; matching the declared
 *  type keeps the call site honest and the cast below is where the disagreement lives.
 */
export function wrappedNumberedRenderer({ isDark }: { isDark: boolean }) {
  const gutter = wrappedGutterStyle(isDark);
  return function renderWrappedNumberedRows({
    rows,
    stylesheet,
    useInlineStyles,
  }: RendererProps): ReactNode {
    const lines = rows as unknown as (HighlightRowNode | HighlightRowNode[])[];
    return lines.map((row, lineIndex) => {
      const tokens = Array.isArray(row) ? row : (row.children ?? []);
      return (
        <span key={`line-${lineIndex}`} data-code-line="" style={WRAPPED_LINE_STYLE}>
          <span data-code-gutter="" style={gutter}>
            {lineIndex + 1}
          </span>
          <span data-code-text="" style={WRAPPED_TEXT_STYLE}>
            {tokens.map((node, nodeIndex) =>
              createHighlightElement({
                node,
                stylesheet,
                useInlineStyles,
                key: `line-${lineIndex}-node-${nodeIndex}`,
              }) as ReactNode,
            )}
          </span>
        </span>
      );
    });
  };
}

const LazyHighlightedCode = lazy(async () => {
  const [
    { default: SyntaxHighlighter },
    { default: oneDark },
    { default: oneLight },
  ] = await Promise.all([
    import("react-syntax-highlighter/dist/esm/prism-async-light"),
    import("react-syntax-highlighter/dist/esm/styles/prism/one-dark"),
    import("react-syntax-highlighter/dist/esm/styles/prism/one-light"),
  ]);

  return {
    default({
      language,
      code,
      isDark,
      chrome,
      showLineNumbers,
      wrapLongLines,
      numberedWrapped,
    }: HighlightedCodeProps) {
      const theme = isDark ? oneDark : oneLight;
      const transparentTheme = chrome === "none" ? {
        ...theme,
        'pre[class*="language-"]': {
          ...theme['pre[class*="language-"]'],
          background: "transparent",
        },
        'code[class*="language-"]': {
          ...theme['code[class*="language-"]'],
          background: "transparent",
        },
      } : theme;

      return (
        <SyntaxHighlighter
          language={language || "text"}
          style={transparentTheme}
          customStyle={{
            background: "transparent",
            margin: 0,
            padding: chrome === "none" ? "0.75rem 1rem" : "1rem 3.5rem 1rem 1.25rem",
            fontFamily: CODE_FONT_STACK,
            fontSize: "13px",
            lineHeight: chrome === "none" ? 1.55 : 1.6,
            tabSize: 2,
          }}
          codeTagProps={{
            style: {
              background: "transparent",
              fontFamily: CODE_FONT_STACK,
            },
          }}
          lineNumberStyle={{
            minWidth: "2.6em",
            paddingRight: "1.15rem",
            color: isDark ? "rgba(212, 212, 216, 0.45)" : "rgba(63, 63, 70, 0.68)",
            fontFamily: CODE_FONT_STACK,
            userSelect: "none",
          }}
          PreTag="pre"
          showLineNumbers={numberedWrapped ? false : showLineNumbers}
          wrapLongLines={wrapLongLines}
          {...(numberedWrapped ? { renderer: wrappedNumberedRenderer({ isDark }) } : {})}
        >
          {code}
        </SyntaxHighlighter>
      );
    },
  };
});

function renderPlainText(value: string): ReactNode {
  return value;
}

function renderAnsiText(value: string): ReactNode {
  return parseAnsiSegments(value).map((segment, index) => (
    <span key={index} style={segment.style}>
      {segment.text}
    </span>
  ));
}

function CodeTextBlock({
  code,
  chrome,
  showLineNumbers,
  wrap = false,
  testId,
  className,
  renderText = renderPlainText,
}: {
  code: string;
  chrome: "default" | "none";
  showLineNumbers: boolean;
  /** Numbered AND wrapping: each row keeps its own gutter and the text wraps beside it. */
  wrap?: boolean;
  testId: string;
  className?: string;
  renderText?: (value: string) => ReactNode;
}) {
  const lines = showLineNumbers ? code.split("\n") : [];
  return (
    <pre
      className={cn(
        "m-0 bg-transparent font-mono text-[13px] text-foreground/90",
        wrap ? "overflow-x-hidden" : "overflow-x-auto",
        showLineNumbers && !wrap ? "whitespace-pre" : "whitespace-pre-wrap",
        chrome === "default"
          ? "py-4 pl-5 pr-14 leading-[1.6]"
          : "p-3 leading-[1.55]",
        className,
      )}
      data-testid={testId}
    >
      <code className="text-inherit">
        {showLineNumbers ? (
          lines.map((line, index) => (
            <span
              key={index}
              className={cn("flex", wrap ? "items-start" : "min-w-max")}
              {...(wrap ? { "data-code-line": "" } : {})}
            >
              <span
                className="w-10 shrink-0 select-none pr-4 text-right text-muted-foreground/60"
                {...(wrap ? { "data-code-gutter": "" } : {})}
              >
                {index + 1}
              </span>
              <span
                className={
                  wrap
                    ? "min-w-0 flex-1 whitespace-pre-wrap [overflow-wrap:anywhere]"
                    : "whitespace-pre"
                }
                {...(wrap ? { "data-code-text": "" } : {})}
              >
                {renderText(line || " ")}
              </span>
              {index < lines.length - 1 ? "\n" : null}
            </span>
          ))
        ) : renderText(code)}
      </code>
    </pre>
  );
}

function shouldRenderAnsi(language: string | undefined, code: string): boolean {
  const normalized = language?.trim().toLowerCase();
  return Boolean((normalized && ANSI_LANGUAGES.has(normalized)) || hasAnsi(code));
}

export function CodeBlock({
  language,
  code,
  className,
  chrome = "default",
  highlight = true,
  showLineNumbers = false,
  wrapLongLines = true,
  numberLinesWhenWrapped = false,
}: CodeBlockProps) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const renderAnsi = useMemo(() => shouldRenderAnsi(language, code), [language, code]);
  const plainCode = useMemo(() => renderAnsi ? stripAnsi(code) : code, [renderAnsi, code]);
  const isDark = useThemeValue() === "dark";
  const hasChrome = chrome === "default";
  const syntaxLanguage = normalizeCodeLanguage(language);
  const copyLabel = copied ? t("code.copied") : t("code.copyAria");

  // A block either wraps or it is numbered — never both.
  //
  // react-syntax-highlighter special-cases that combination by giving every line element
  // `display: flex` (dist/esm/highlight.js:99, `if (wrapLongLines & showLineNumbers)`). Prism has
  // already split the line into one <span> per token, so each token becomes a flex item and each
  // token's text wraps *inside its own box*: a line of prose stops being a line and becomes a row
  // of narrow token columns. It reads like broken word-wrap and it is not wrap at all.
  //
  // The invariant lives here, once, because two call sites used to pass both props by accident —
  // the mobile file preview (#39 passed wrapLongLines={narrow} next to showLineNumbers) and every
  // multi-line code fence in chat (showLineNumbers with wrapLongLines defaulting to true).
  const numberLines = showLineNumbers && (numberLinesWhenWrapped || !wrapLongLines);
  // Numbers and wrapping together, only when the caller asked: then the rows are ours.
  const numberedWrapped = numberLines && wrapLongLines;

  const onCopy = useCallback(() => {
    void copyTextToClipboard(plainCode).then((ok) => {
      if (!ok) return;
      setCopied(true);
      setTimeout(() => setCopied(false), 1_500);
    });
  }, [plainCode]);

  return (
    <div
      className={cn(
        "not-prose relative overflow-hidden",
        hasChrome && "rounded-floating bg-secondary/70",
        className,
      )}
      data-language={language || t("code.fallbackLanguage")}
    >
      {renderAnsi ? (
        <CodeTextBlock
          code={code}
          chrome={chrome}
          showLineNumbers={numberLines}
          wrap={numberedWrapped}
          testId="ansi-code"
          renderText={renderAnsiText}
        />
      ) : highlight ? (
        <Suspense
          fallback={
            <CodeTextBlock
              code={code}
              chrome={chrome}
              showLineNumbers={numberLines}
              wrap={numberedWrapped}
              testId="plain-code-fallback"
            />
          }
        >
          <LazyHighlightedCode
            language={syntaxLanguage}
            code={code}
            isDark={isDark}
            chrome={chrome}
            showLineNumbers={numberLines}
            wrapLongLines={wrapLongLines}
            numberedWrapped={numberedWrapped}
          />
        </Suspense>
      ) : (
        <CodeTextBlock
          code={code}
          chrome={chrome}
          showLineNumbers={numberLines}
          wrap={numberedWrapped}
          testId="plain-code-fallback"
        />
      )}
      {hasChrome ? (
        <button
          type="button"
          onClick={onCopy}
          className={cn(
            "absolute right-2.5 top-2.5 z-10 inline-flex h-8 w-8 items-center justify-center rounded-full",
            "text-muted-foreground/75 transition-colors hover:bg-background/70 hover:text-foreground",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60",
          )}
          aria-label={copyLabel}
          title={copyLabel}
        >
          {copied ? (
            <Check className="h-4 w-4" aria-hidden />
          ) : (
            <Copy className="h-4 w-4" aria-hidden />
          )}
        </button>
      ) : null}
    </div>
  );
}
