import { memo, useMemo, type ReactNode } from 'react';
import { ChevronRight } from 'lucide-react';
import Markdown, { type Components } from 'react-markdown';
import remarkBreaks from 'remark-breaks';
import remarkGfm from 'remark-gfm';

function httpSourceUrl(value: string | null | undefined): string | undefined {
  if (typeof value !== 'string' || !/^https?:\/\//i.test(value) || /[\s\\\u0000-\u001f\u007f]/.test(value)) {
    return;
  }
  try {
    const url = new URL(value);
    if (url.hostname && !url.username && !url.password) return url.href;
  } catch {
    return;
  }
}

export function SourceLink({ href, children }: { href?: string | null; children: ReactNode }) {
  const url = httpSourceUrl(href);
  return url ? (
    <a className="bot-source-link" href={url} target="_blank" rel="noopener noreferrer">{children}</a>
  ) : <>{children}</>;
}

const components: Components = {
  a: ({ href, children, node }) => {
    const position = node?.position;
    const labelPosition = node?.children[0]?.position;
    const isBareLink = position && labelPosition && position.start.offset === labelPosition.start.offset
      && position.end.offset === labelPosition.end.offset;
    // GFM treats full-width sentence punctuation as part of a bare URL.
    const punctuation = isBareLink && typeof children === 'string' && children.match(/[。！？、，；：）】》」』]+$/u)?.[0];
    if (punctuation && typeof children === 'string') {
      const encoded = encodeURIComponent(punctuation);
      if (href?.endsWith(encoded)) {
        return <><SourceLink href={href.slice(0, -encoded.length)}>{children.slice(0, -punctuation.length)}</SourceLink>{punctuation}</>;
      }
    }
    return <SourceLink href={href}>{children}</SourceLink>;
  },
  img: ({ alt }) => alt || null,
  table: ({ children }) => (
    <div className="bot-markdown-table" tabIndex={0}>
      <table>{children}</table>
    </div>
  ),
};

export const BotMarkdown = memo(function BotMarkdown({ text, topicIds, openTopic }: {
  text: string;
  topicIds?: ReadonlySet<string>;
  openTopic?: (id: string) => void;
}) {
  // Earlier bot replies used a robot glyph as a sender marker.
  const displayText = text.replace(/^([\u200b]*(?:[ \t]*\r?\n)* {0,3}(?:#{1,6}[ \t]+)?)(?:\*\*🤖[\uFE0E\uFE0F]?\*\*[ \t]*|(\*\*)?🤖[\uFE0E\uFE0F]?[ \t]*)/,
    (_, prefix: string, emphasis?: string) => prefix + (emphasis ?? ''));
  const renderers = useMemo<Components>(() => {
    if (!topicIds?.size || !openTopic) return components;
    return {
      ...components,
      strong: ({ children }) => {
        const id = typeof children === 'string' ? children.match(/^#([1-9][0-9]{0,18})$/)?.[1] : undefined;
        if (!id || !topicIds.has(id)) return <strong>{children}</strong>;
        return (
          <button type="button" className="bot-topic-link" aria-label={`查看议题 #${id}`} onClick={() => openTopic(id)}>
            {children}<ChevronRight aria-hidden />
          </button>
        );
      },
    };
  }, [topicIds, openTopic]);
  return (
    <div className="bot-markdown">
      <Markdown components={renderers} remarkPlugins={[remarkGfm, remarkBreaks]} skipHtml>
        {displayText}
      </Markdown>
    </div>
  );
});
