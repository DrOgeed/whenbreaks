// Upcoming failures as an iCalendar feed.

const bytes = new TextEncoder();
/** @param {string} s */
const esc = (s) => s.replace(/\\/g, "\\\\").replace(/;/g, "\\;").replace(/,/g, "\\,").replace(/\r?\n|\r/g, "\\n");
/** @param {string} iso */
const stamp = (iso) => iso.replace(/[-:]/g, "");

/** Lines may be at most 75 bytes long. @param {string} line */
function fold(line) {
  const out = [];
  let part = "", size = 0;
  for (const ch of line) {
    const n = bytes.encode(ch).length;
    if (size + n > 73) {
      out.push(part);
      part = " ";
      size = 1;
    }
    part += ch;
    size += n;
  }
  return [...out, part].join("\r\n");
}

/** Failures that share a moment and a cause are one problem. */
export function groups(failures) {
  const by = new Map();
  for (const f of failures) {
    const k = JSON.stringify([f.starts, f.cause?.site ?? "", f.pattern]);
    by.set(k, [...(by.get(k) ?? []), f]);
  }
  return [...by.values()].sort((a, b) => (a[0].starts < b[0].starts ? -1 : 1));
}

/** @param {{ project: string, scan: any }[]} projects */
export async function calendar(projects) {
  const lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//whenbreaks//EN", "X-WR-CALNAME:Tests that will break"];
  for (const { project, scan } of projects) {
    for (const g of groups(scan.failures)) {
      const f = g[0];
      const hash = await crypto.subtle.digest("SHA-256", bytes.encode(project + f.starts + f.test));
      const uid = [...new Uint8Array(hash).slice(0, 12)].map((b) => b.toString(16).padStart(2, "0")).join("");
      const more = g.length > 20 ? `\n... and ${g.length - 20} more` : "";
      const cause = f.cause ? `\n\nDecided by: ${f.cause.text}\n${f.cause.site}` : "";
      lines.push("BEGIN:VEVENT", `UID:${uid}@whenbreaks`, "DTSTAMP:" + stamp(scan.scanned_at), "DTSTART:" + stamp(f.starts),
        "SUMMARY:" + esc(`${project}: ${g.length} test${g.length > 1 ? "s" : ""} will start failing`),
        "DESCRIPTION:" + esc(g.slice(0, 20).map((x) => x.test).join("\n") + more + cause),
        "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-P30D", "DESCRIPTION:" + esc(project + ": tests break in 30 days"), "END:VALARM", "END:VEVENT");
    }
  }
  return [...lines, "END:VCALENDAR"].map(fold).join("\r\n") + "\r\n";
}
