import React, { useEffect, useState } from "react";
import { X, Download, Loader2, FileDown } from "lucide-react";
import api from "../configs/api";
import {
  exportTimetablePdf,
  DEFAULT_INSTITUTE,
  BRANCH_FULL_NAMES,
} from "../utils/exportTimetablePdf";

/* Details printed on the PDF that the database doesn't store.
   Saved per branch in localStorage so they are filled next time. */
const storageKey = (branch) => `pdfExportDetails:${branch}`;

const todayIso = () => new Date().toISOString().split("T")[0];

function loadDetails(branch) {
  try {
    return JSON.parse(localStorage.getItem(storageKey(branch))) || {};
  } catch {
    return {};
  }
}

function ExportPdfModal({ isOpen, onClose, branch, sem }) {
  const token = localStorage.getItem("token");

  const [data, setData] = useState(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState("");
  const [details, setDetails] = useState({});

  useEffect(() => {
    if (!isOpen) return;

    const saved = loadDetails(branch);
    setDetails({
      instituteName: saved.instituteName || DEFAULT_INSTITUTE,
      branchFullName: saved.branchFullName || BRANCH_FULL_NAMES[branch] || branch,
      branchCode: saved.branchCode || "",
      branchLabel: saved.branchLabel || branch,
      hodName: saved.hodName || "",
      coordinators: saved.coordinators || "",
      rollNos: saved.rollNos?.[sem] || {},
      wefDate: todayIso(),
    });

    const fetchData = async () => {
      setIsLoading(true);
      setError("");
      setData(null);
      try {
        const response = await api.get("/api/timetable/export-data", {
          params: { branch, sem },
          headers: { Authorization: `Bearer ${token}` },
        });
        setData(response.data);
      } catch (err) {
        setError(err.response?.data?.error || err.message || "Failed to load timetable");
      } finally {
        setIsLoading(false);
      }
    };
    fetchData();
  }, [isOpen, branch, sem, token]);

  if (!isOpen) return null;

  const setField = (field, value) => setDetails((prev) => ({ ...prev, [field]: value }));

  const setRollNo = (className, value) =>
    setDetails((prev) => ({ ...prev, rollNos: { ...prev.rollNos, [className]: value } }));

  const handleExport = () => {
    if (!data) return;

    const saved = loadDetails(branch);
    localStorage.setItem(
      storageKey(branch),
      JSON.stringify({
        instituteName: details.instituteName,
        branchFullName: details.branchFullName,
        branchCode: details.branchCode,
        branchLabel: details.branchLabel,
        hodName: details.hodName,
        coordinators: details.coordinators,
        rollNos: { ...(saved.rollNos || {}), [sem]: details.rollNos },
      })
    );

    exportTimetablePdf(data, details);
    onClose();
  };

  const inputClass =
    "w-full px-3 py-2 border border-indigo-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400";
  const labelClass = "block text-xs font-bold text-gray-700 mb-1";

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4">
      <div className="bg-white rounded-2xl shadow-xl w-full max-w-2xl max-h-[90vh] overflow-y-auto">
        <div className="flex items-center justify-between p-5 border-b border-indigo-100 bg-gradient-to-r from-indigo-50 to-violet-50">
          <div className="flex items-center gap-3">
            <div className="p-2 bg-white rounded-lg border border-indigo-200">
              <FileDown className="w-5 h-5 text-indigo-600" />
            </div>
            <div>
              <h2 className="text-lg font-bold text-indigo-900">Export Timetable PDF</h2>
              <p className="text-sm text-indigo-700">
                {branch} · Semester {sem} · all divisions
              </p>
            </div>
          </div>
          <button onClick={onClose} className="p-2 rounded-lg hover:bg-indigo-100">
            <X className="w-5 h-5 text-gray-600" />
          </button>
        </div>

        <div className="p-5 space-y-4">
          {isLoading && (
            <div className="flex items-center gap-2 text-indigo-700 text-sm">
              <Loader2 className="w-4 h-4 animate-spin" /> Loading timetable...
            </div>
          )}

          {error && (
            <div className="p-3 rounded-lg bg-rose-50 border border-rose-200 text-rose-700 text-sm">
              {error}
            </div>
          )}

          <div>
            <label className={labelClass}>Institute name</label>
            <input
              className={inputClass}
              value={details.instituteName || ""}
              onChange={(e) => setField("instituteName", e.target.value)}
            />
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div className="md:col-span-2">
              <label className={labelClass}>Branch full name</label>
              <input
                className={inputClass}
                value={details.branchFullName || ""}
                onChange={(e) => setField("branchFullName", e.target.value)}
              />
            </div>
            <div>
              <label className={labelClass}>Branch code</label>
              <input
                className={inputClass}
                value={details.branchCode || ""}
                onChange={(e) => setField("branchCode", e.target.value)}
                placeholder="e.g. 42"
              />
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className={labelClass}>Branch name in title</label>
              <input
                className={inputClass}
                value={details.branchLabel || ""}
                onChange={(e) => setField("branchLabel", e.target.value)}
                placeholder="e.g. CSE (AIML)"
              />
            </div>
            <div>
              <label className={labelClass}>W.E.F. date</label>
              <input
                type="date"
                className={inputClass}
                value={details.wefDate || ""}
                onChange={(e) => setField("wefDate", e.target.value)}
              />
            </div>
          </div>

          {data?.divisions?.length > 0 && (
            <div>
              <label className={labelClass}>Roll numbers per division</label>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                {data.divisions.map((div) => (
                  <div key={div.class} className="flex items-center gap-2">
                    <span className="text-sm font-bold text-indigo-900 w-14">{div.class}</span>
                    <input
                      className={inputClass}
                      value={details.rollNos?.[div.class] || ""}
                      onChange={(e) => setRollNo(div.class, e.target.value)}
                      placeholder="e.g. 01 to 34"
                    />
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className={labelClass}>HOD name</label>
              <input
                className={inputClass}
                value={details.hodName || ""}
                onChange={(e) => setField("hodName", e.target.value)}
              />
            </div>
            <div>
              <label className={labelClass}>Time table coordinators (one per line)</label>
              <textarea
                rows={2}
                className={inputClass}
                value={details.coordinators || ""}
                onChange={(e) => setField("coordinators", e.target.value)}
              />
            </div>
          </div>
        </div>

        <div className="flex justify-end gap-3 p-5 border-t border-indigo-100">
          <button
            onClick={onClose}
            className="px-5 py-2.5 rounded-lg border border-indigo-300 text-indigo-700 font-bold hover:bg-indigo-50"
          >
            Cancel
          </button>
          <button
            onClick={handleExport}
            disabled={!data || isLoading}
            className={`px-5 py-2.5 rounded-lg font-bold flex items-center gap-2 ${
              !data || isLoading
                ? "bg-gray-100 text-gray-400 cursor-not-allowed"
                : "bg-gradient-to-r from-indigo-600 to-violet-600 text-white hover:from-indigo-700 hover:to-violet-700"
            }`}
          >
            <Download className="w-4 h-4" />
            Download PDF
          </button>
        </div>
      </div>
    </div>
  );
}

export default ExportPdfModal;
