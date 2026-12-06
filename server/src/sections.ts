// CommonMark-aligned section and list parser (matches sync/fleet_sync.py).
// Supports unordered (-, *, +) and ordered (1., 1)) items, indented lists, and nested continuation lines.
export function parseSections(markdown: string): Map<string, string[]> {
  const sections = new Map<string, string[]>();
  let items: string[] | undefined;
  let baseIndent: number | undefined;
  let item = '';
  let fence = '';

  const finish = () => {
    if (item && item.trim().toLowerCase() !== 'none') items?.push(item.trimEnd());
    item = '';
  };

  for (const line of markdown.split(/\r?\n/)) {
    if (fence) {
      const close = /^ {0,3}(`{3,}|~{3,})[ \t]*$/.exec(line);
      if (close && close[1][0] === fence[0] && close[1].length >= fence.length) fence = '';
      continue;
    }
    const opened = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    if (opened) { fence = opened[1]; continue; }

    if (line.startsWith('## ')) {
      finish();
      items = [];
      baseIndent = undefined;
      sections.set(line.slice(3).trim(), items);
      continue;
    }
    if (!items) continue;

    const listMatch = /^( *)(?:[-*+]|\d+[.)])\s+(.+)$/.exec(line);
    if (listMatch) {
      const indent = listMatch[1].length;
      if (baseIndent === undefined) baseIndent = indent;
      if (indent <= baseIndent) {
        finish();
        item = listMatch[2].trim();
        continue;
      }
    }
    if (item && /^\s+\S/.test(line)) {
      item += '\n' + line.trimEnd();
    } else if (line.trim()) {
      finish();
    }
  }
  finish();
  return sections;
}
