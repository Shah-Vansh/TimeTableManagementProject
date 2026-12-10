import { useEffect, useState } from "react";
import api from "./api";

// Fallback used until the backend answers (matches the backend default)
export const DEFAULT_TIMETABLE_SETTINGS = {
  slots_per_day: 5,
  slot_times: [
    "9:00 - 10:00",
    "10:00 - 11:00",
    "11:45 - 12:45",
    "12:45 - 01:45",
    "02:00 - 03:00",
  ],
  class_slots: {},
};

/** Key used by the backend for one branch + semester, e.g. "CSE(AIML)|3". */
export const classSlotsKey = (branch, sem) => `${String(branch).trim()}|${parseInt(sem, 10)}`;

/**
 * Number of periods a branch + semester uses. Without branch/sem (or when no
 * value is set for it) this is the college slots_per_day.
 */
export const getClassSlots = (settings, branch, sem) => {
  const total = settings?.slots_per_day || DEFAULT_TIMETABLE_SETTINGS.slots_per_day;
  if (!branch || !sem) return total;
  const value = settings?.class_slots?.[classSlotsKey(branch, sem)];
  return value ? Math.min(value, total) : total;
};

let cachedSettings = null;
let pendingRequest = null;

/** Fetch GET /api/settings/timetable once and share the result. */
export const fetchTimetableSettings = async (force = false) => {
  if (cachedSettings && !force) return cachedSettings;
  if (pendingRequest && !force) return pendingRequest;

  const token = localStorage.getItem("token");
  pendingRequest = api
    .get("/api/settings/timetable", {
      headers: { Authorization: `Bearer ${token}` },
    })
    .then((res) => {
      cachedSettings = res.data?.settings || DEFAULT_TIMETABLE_SETTINGS;
      return cachedSettings;
    })
    .catch(() => DEFAULT_TIMETABLE_SETTINGS)
    .finally(() => {
      pendingRequest = null;
    });
  return pendingRequest;
};

/** Save new settings (admin only). Returns the saved settings. */
export const updateTimetableSettings = async (settings) => {
  const token = localStorage.getItem("token");
  const res = await api.put("/api/settings/timetable", settings, {
    headers: { Authorization: `Bearer ${token}` },
  });
  cachedSettings = res.data?.settings || cachedSettings;
  return cachedSettings;
};

/**
 * Build the slot list used by every timetable view.
 * value: "Time Slot N" (matches lecture strings), index: 0-based,
 * label: "Lecture N", time: configured time text ("" when not set).
 * With branch + sem, only the periods that class uses are returned.
 */
export const buildTimeSlots = (settings, branch, sem) => {
  const count = getClassSlots(settings, branch, sem);
  const times = settings?.slot_times || [];
  return Array.from({ length: count }, (_, i) => ({
    index: i,
    value: `Time Slot ${i + 1}`,
    label: `Lecture ${i + 1}`,
    time: times[i] || "",
  }));
};

/**
 * React hook: { settings, timeSlots, slotsPerDay, totalSlots, loading, reload }
 * Pass branch + sem to get only the periods that class uses; leave them out
 * (e.g. faculty pages) to get every period of the college day.
 */
export const useTimetableSettings = (branch, sem) => {
  const [settings, setSettings] = useState(cachedSettings || DEFAULT_TIMETABLE_SETTINGS);
  const [loading, setLoading] = useState(!cachedSettings);

  const reload = async (force = true) => {
    setLoading(true);
    const data = await fetchTimetableSettings(force);
    setSettings(data);
    setLoading(false);
    return data;
  };

  useEffect(() => {
    let active = true;
    fetchTimetableSettings().then((data) => {
      if (active) {
        setSettings(data);
        setLoading(false);
      }
    });
    return () => {
      active = false;
    };
  }, []);

  return {
    settings,
    timeSlots: buildTimeSlots(settings, branch, sem),
    slotsPerDay: getClassSlots(settings, branch, sem),
    totalSlots: settings.slots_per_day,
    loading,
    reload,
  };
};
