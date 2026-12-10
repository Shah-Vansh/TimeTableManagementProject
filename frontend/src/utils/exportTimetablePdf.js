import { jsPDF } from "jspdf";
import autoTable from "jspdf-autotable";

/* ──────────────────────────────────────────────
   Class timetable PDF, same layout and colours as the
   college's official timetable sheets:
   title block, mirrored DAY / LEC NO. / TIME columns,
   divisions side by side, break rows, black bar
   between days, subject legend and signatures.
   ────────────────────────────────────────────── */

const COLORS = {
  black: [0, 0, 0],
  white: [255, 255, 255],
  dayHead: [235, 241, 222],   // DAY header
  khaki: [196, 189, 151],     // LEC NO. / DIVISION / TIME headers
  division: [255, 192, 0],    // DIV - n header
  subHead: [252, 213, 180],   // Subject / Faculty / Room headers
  lecNo: [183, 222, 232],     // lecture number cells
  classroom: [183, 222, 232], // lecture in a classroom
  lab: [235, 241, 170],       // lecture in a lab
  free: [255, 199, 206],      // FREE
  breakRow: [146, 230, 120],  // break
};

const DAYS = [
  { key: "mon", label: "MON" },
  { key: "tue", label: "TUES" },
  { key: "wed", label: "WED" },
  { key: "thu", label: "THUR" },
  { key: "fri", label: "FRI" },
  { key: "sat", label: "SAT" },
];

const MONTHS = [
  "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE",
  "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
];
const WEEKDAYS = ["SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"];

export const DEFAULT_INSTITUTE = "New L J Institute of Engineering and Technology, Ahmedabad";

export const BRANCH_FULL_NAMES = {
  CSE: "Computer Science and Engineering",
  "CSE(AIML)": "Computer Science and Engineering (AIML)",
  DS: "Computer Science and Engineering (Data Science)",
};

/* ---------- time helpers ---------- */

// "9:00" -> minutes from midnight, guessing am/pm for a college day (8 am - 7 pm)
function toMinutes(text) {
  const match = String(text || "").trim().match(/^(\d{1,2})[:.](\d{2})\s*(am|pm)?$/i);
  if (!match) return null;
  let hour = parseInt(match[1], 10);
  const minute = parseInt(match[2], 10);
  const suffix = match[3]?.toLowerCase();
  if (suffix === "pm" && hour < 12) hour += 12;
  else if (suffix === "am" && hour === 12) hour = 0;
  else if (!suffix && hour < 8) hour += 12;
  return hour * 60 + minute;
}

function formatMinutes(total) {
  const hour24 = Math.floor(total / 60);
  const minute = String(total % 60).padStart(2, "0");
  const suffix = hour24 >= 12 ? "pm" : "am";
  const hour12 = hour24 % 12 === 0 ? 12 : hour24 % 12;
  return `${String(hour12).padStart(2, "0")}:${minute} ${suffix}`;
}

// "9:00 - 10:00" -> { start, end, label: "09:00 am to 10:00 am" }
function parseSlotTime(text) {
  const parts = String(text || "").split(/\s*(?:-|to|–)\s*/i);
  if (parts.length !== 2) return { start: null, end: null, label: String(text || "") };
  const start = toMinutes(parts[0]);
  const end = toMinutes(parts[1]);
  if (start === null || end === null) return { start: null, end: null, label: String(text) };
  return { start, end, label: `${formatMinutes(start)} to ${formatMinutes(end)}` };
}

function ordinal(n) {
  const rest = n % 100;
  if (rest >= 11 && rest <= 13) return `${n}TH`;
  return `${n}${{ 1: "ST", 2: "ND", 3: "RD" }[n % 10] || "TH"}`;
}

// "2026-03-24" -> { text: "24TH MARCH 2026, TUESDAY", year: 2026 }
function formatWef(dateText) {
  const date = dateText ? new Date(`${dateText}T00:00:00`) : new Date();
  if (Number.isNaN(date.getTime())) return { text: String(dateText || ""), year: "" };
  return {
    text: `${ordinal(date.getDate())} ${MONTHS[date.getMonth()]} ${date.getFullYear()}, ${WEEKDAYS[date.getDay()]}`,
    year: date.getFullYear(),
  };
}

/* ---------- table building ---------- */

function cell(content, fillColor, extra = {}) {
  return { content, styles: { fillColor, ...extra.styles }, ...extra.span };
}

function lectureCells(lecture, withRoom) {
  if (!lecture) {
    const free = [cell("FREE", COLORS.free), cell("FREE", COLORS.free)];
    if (withRoom) free.push(cell("FREE", COLORS.free));
    return free;
  }
  const fill = lecture.is_lab ? COLORS.lab : COLORS.classroom;
  const out = [
    cell(lecture.subject_slug || "-", fill),
    cell((lecture.faculty_ids || []).join(",\n") || "-", fill),
  ];
  if (withRoom) {
    const floor = lecture.floor !== undefined && lecture.floor !== null && lecture.floor !== ""
      ? `,\nFloor-${lecture.floor}` : "";
    out.push(cell(lecture.room ? `${lecture.room}${floor}` : "-", fill));
  }
  return out;
}

function buildRows(data, options, withRoom, scale) {
  const divisions = data.divisions;
  const perDiv = withRoom ? 3 : 2;
  const totalCols = 3 + divisions.length * perDiv + 3;
  const wef = formatWef(options.wefDate);
  const branchLabel = options.branchLabel || data.branch;

  const titleStyle = { fontSize: 10 * scale, fillColor: COLORS.white, textColor: COLORS.black, cellPadding: 0.6 * scale };
  const head = [
    [{ content: options.instituteName || DEFAULT_INSTITUTE, colSpan: totalCols, styles: titleStyle }],
    [{
      content: `Branch: ${options.branchFullName || data.branch}${options.branchCode ? `, Branch Code: ${options.branchCode}` : ""}`,
      colSpan: totalCols,
      styles: titleStyle,
    }],
    [{
      content: `TIME TABLE FOR ${branchLabel} ENGINEERING STUDENTS SEM-${data.sem} ${wef.year} W.E.F. ${wef.text}`,
      colSpan: totalCols,
      styles: { fontSize: 10 * scale, fillColor: COLORS.black, textColor: COLORS.white, cellPadding: 0.8 * scale },
    }],
  ];

  const headRow1 = [
    { content: "DAY", rowSpan: 2, styles: { fillColor: COLORS.dayHead } },
    { content: "LEC NO.", rowSpan: 2, styles: { fillColor: COLORS.khaki } },
    cell("DIVISION", COLORS.khaki),
  ];
  const headRow2 = [cell("TIME", COLORS.khaki)];
  divisions.forEach((div, index) => {
    const roll = options.rollNos?.[div.class];
    headRow1.push({
      content: `DIV - ${div.class.replace(/^\D+/, "") || index + 1}${roll ? `\n(Roll Nos - ${roll})` : ""}`,
      colSpan: perDiv,
      styles: { fillColor: COLORS.division },
    });
    headRow2.push(cell("Subject", COLORS.subHead), cell("Faculty", COLORS.subHead));
    if (withRoom) headRow2.push(cell("Room No\nFloor no", COLORS.subHead, { styles: { fontSize: 5.5 * scale } }));
  });
  headRow1.push(
    cell("DIVISION", COLORS.khaki),
    { content: "LEC NO.", rowSpan: 2, styles: { fillColor: COLORS.khaki } },
    { content: "DAY", rowSpan: 2, styles: { fillColor: COLORS.khaki } },
  );
  headRow2.push(cell("TIME", COLORS.khaki));
  head.push(headRow1, headRow2);

  // slot times and the breaks between them
  const times = Array.from({ length: data.slots }, (_, i) => parseSlotTime(data.slot_times?.[i]));
  const breakAfter = times.map((t, i) => {
    const next = times[i + 1];
    if (!next || t.end === null || next.start === null || next.start <= t.end) return null;
    return `${formatMinutes(t.end)} to ${formatMinutes(next.start)}`;
  });
  const rowsPerDay = data.slots + breakAfter.filter(Boolean).length;

  const fontSize = 6.2 * scale;
  const lineMm = (fontSize * 1.15 * 25.4) / 72;
  const rowHeight = (withRoom ? 2 : 1) * lineMm + 2 * 0.6 * scale + 0.4;

  const body = [];
  DAYS.forEach((day, dayIndex) => {
    for (let i = 0; i < data.slots; i += 1) {
      const row = [];
      if (i === 0) row.push({ content: day.label, rowSpan: rowsPerDay, styles: { fillColor: COLORS.white } });
      row.push(cell(String(i + 1), COLORS.lecNo), cell(times[i].label, COLORS.white));
      divisions.forEach((div) => row.push(...lectureCells(div.timetable?.[day.key]?.[i], withRoom)));
      row.push(cell(times[i].label, COLORS.white), cell(String(i + 1), COLORS.lecNo));
      if (i === 0) row.push({ content: day.label, rowSpan: rowsPerDay, styles: { fillColor: COLORS.white } });
      row.forEach((c) => { if (!c.rowSpan) c.styles.minCellHeight = rowHeight; });
      body.push(row);

      if (breakAfter[i]) {
        const breakStyle = { fillColor: COLORS.breakRow, cellPadding: 0.2 * scale, fontSize: 5.6 * scale };
        body.push([
          { content: "", styles: breakStyle },
          { content: breakAfter[i], styles: breakStyle },
          { content: "", colSpan: divisions.length * perDiv, styles: breakStyle },
          { content: breakAfter[i], styles: breakStyle },
          { content: "", styles: breakStyle },
        ]);
      }
    }
    if (dayIndex < DAYS.length - 1) {
      body.push([{
        content: "",
        colSpan: totalCols,
        styles: { fillColor: COLORS.black, minCellHeight: 2.2 * scale, cellPadding: 0 },
      }]);
    }
  });
  body.push([{ content: "", colSpan: totalCols, styles: { fillColor: COLORS.black, minCellHeight: 2.2 * scale, cellPadding: 0 } }]);

  return { head, body, fontSize };
}

function columnStyles(divisionCount, perDiv, usableWidth) {
  const weights = [12, 11, 26];
  for (let d = 0; d < divisionCount; d += 1) weights.push(...(perDiv === 3 ? [14, 14, 19] : [20, 20]));
  weights.push(26, 11, 12);
  const sum = weights.reduce((a, b) => a + b, 0);
  const styles = {};
  weights.forEach((w, i) => { styles[i] = { cellWidth: (w / sum) * usableWidth }; });
  return styles;
}

/* ---------- main ---------- */

function renderPdf(data, options, scale) {
  const withRoom = data.divisions.some((div) =>
    DAYS.some((day) => (div.timetable?.[day.key] || []).some((lec) => lec && lec.room))
  );
  const perDiv = withRoom ? 3 : 2;
  const columns = 6 + data.divisions.length * perDiv;

  const orientation = columns > 12 ? "landscape" : "portrait";
  const format = columns > 21 ? "a3" : "a4";
  const doc = new jsPDF({ orientation, unit: "mm", format });
  doc.setFont("times", "bold");

  const margin = 8;
  const pageWidth = doc.internal.pageSize.getWidth();
  const usableWidth = pageWidth - margin * 2;
  const { head, body, fontSize } = buildRows(data, options, withRoom, scale);

  const grid = {
    font: "times",
    fontStyle: "bold",
    fontSize,
    textColor: COLORS.black,
    halign: "center",
    valign: "middle",
    lineColor: COLORS.black,
    lineWidth: 0.2,
    cellPadding: 0.6 * scale,
    overflow: "linebreak",
  };

  autoTable(doc, {
    head,
    body,
    startY: margin,
    margin: { left: margin, right: margin, top: margin, bottom: margin },
    theme: "grid",
    styles: grid,
    headStyles: { ...grid, fontSize: 6.8 * scale },
    columnStyles: columnStyles(data.divisions.length, perDiv, usableWidth),
    tableWidth: usableWidth,
    rowPageBreak: "avoid",
    showHead: "firstPage",
  });

  // subject legend
  const legendBody = (data.legend || []).map((row, index) => [
    String(index + 1),
    (row.faculty_names || []).join(",\n"),
    (row.faculty_ids || []).join(",\n"),
    row.subject_code || "-",
    row.subject_name || "-",
    row.subject_slug || "-",
  ]);
  const legendWidth = Math.min(usableWidth, 175);

  autoTable(doc, {
    head: [["Sr. No.", "Faculty Name", "Faculty Initials", "Subject code", "Subject Name", "Subject Initials"]],
    body: legendBody,
    startY: doc.lastAutoTable.finalY + 6 * scale,
    margin: { left: margin, right: margin },
    theme: "grid",
    tableWidth: legendWidth,
    styles: { ...grid, fontStyle: "normal", fontSize: 6.8 * scale, cellPadding: 1 * scale },
    headStyles: { ...grid, fontSize: 6.8 * scale, fillColor: COLORS.white, cellPadding: 1 * scale },
    columnStyles: {
      0: { cellWidth: legendWidth * 0.08 },
      1: { cellWidth: legendWidth * 0.24 },
      2: { cellWidth: legendWidth * 0.12 },
      3: { cellWidth: legendWidth * 0.11 },
      4: { cellWidth: legendWidth * 0.31 },
      5: { cellWidth: legendWidth * 0.14 },
    },
    rowPageBreak: "avoid",
  });

  // signatures
  const coordinators = String(options.coordinators || "")
    .split(/\n|,/)
    .map((name) => name.trim())
    .filter(Boolean);
  const blockHeight = 10 + coordinators.length * 4;
  let y = doc.lastAutoTable.finalY + 9 * scale;
  if (y + blockHeight > doc.internal.pageSize.getHeight() - margin) {
    doc.addPage();
    y = margin + 5;
  }

  const rightX = margin + usableWidth * 0.62;
  doc.setFont("times", "bold");
  doc.setFontSize(8 * scale);
  doc.text("Signature of HOD:", margin, y);
  doc.text(coordinators.length > 1 ? "Time Table Coordinators:" : "Time Table Coordinator:", rightX, y);
  if (options.hodName) doc.text(options.hodName, margin, y + 5);
  coordinators.forEach((name, i) => doc.text(name, rightX, y + 5 + i * 4));

  return doc;
}

// Largest scale that fits the whole sheet on one page (like the official sheets)
export function buildTimetablePdf(data, options = {}) {
  let doc = null;
  for (let scale = 1; scale >= 0.7; scale -= 0.05) {
    doc = renderPdf(data, options, scale);
    if (doc.getNumberOfPages() === 1) return doc;
  }
  return doc;
}

export function exportTimetablePdf(data, options = {}) {
  const doc = buildTimetablePdf(data, options);
  const fileName = `${data.branch} CLASS TIME TABLE SEM ${data.sem} WEF ${formatWef(options.wefDate).text.split(",")[0]}.pdf`;
  doc.save(fileName.replace(/[\\/:*?"<>|]/g, "_"));
}
