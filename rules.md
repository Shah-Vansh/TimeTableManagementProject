# Timetable Generation Rules

These rules describe how the automatic timetable generator behaves
(`backend/app/controllers/create_timetable.py`, endpoint
`POST /api/timetable/auto-generate-branch`).

Words used below:

- **Division**: one class of a branch and semester, for example CE Sem 3 Division A.
- **Slot**: one lecture period on one day. A slot is identified by (day, slot number).
- **Lecture**: one hour of one subject, taught by one faculty, to one division, in one room, in one slot.
- **Block**: 2 back-to-back lectures of a paired subject.
- **Lab room**: a room whose name contains the word `lab` (any case). Every other room is a **classroom**.

---

## 1. Week structure

1. The week has 6 working days: Monday to Saturday.
2. **College slots per day** (1 to 12, default 5) is the number of periods in the college day. An admin sets it on the Dashboard. Every saved timetable has this many slots per day.
3. Each period has one time label (for example `9:00 - 10:00`). Slot N is the **same clock time for every branch and semester**, so faculty and room clashes are checked slot by slot.
4. **Slots per branch + semester**: each branch + semester can be set to use only its first N periods (N ≤ college slots per day). If it isn't set, the class uses every period. Class pages show only that class's N slots. Faculty pages show every period.
5. A slot count, college-wide or for one branch + semester, can only be reduced if no saved lecture sits in a slot that would be removed.
6. `lectures_per_day` (1 to that branch + semester's slots) is chosen for each generation. Only slots 1 to `lectures_per_day` get lectures. Later slots stay free and don't count as free lectures.
7. A division can have at most `6 × lectures_per_day` lectures in a week.

## 2. Faculty

1. One faculty can teach more than one subject.
2. One faculty can teach more than one division.
3. One faculty can teach in more than one branch and more than one semester.
4. One faculty can be in only one place at a time. A faculty is never given two lectures in the same slot, whether in this request or in any timetable already saved in the database.
5. Each subject of a division is taught by exactly one faculty, the one selected for it (`faculty_id`). The generator never changes it.
6. The faculty must exist in the database.
7. There's no per-day limit for a faculty.
8. A faculty can have a **weekly lecture limit** (`max_weekly_lectures`), set on their profile. Their saved lectures plus the new ones can never exceed it. Empty means no limit.

## 3. Rooms

1. One room (classroom or lab) can be used by only one division at a time. A room is never given two lectures in the same slot, whether in this request or in any timetable already saved in the database.
2. Room names are compared without case and surrounding spaces, so `LAB1` and `lab1 ` are the same room.
3. The rooms a division can use are the shared rooms plus that division's own rooms, if any.
4. **Lab hours** of a subject are held only in lab rooms.
5. **Class hours** of a subject are held only in classrooms.
6. The two lectures of a block are in the same room.
7. A subject doesn't have to use the same room every day.

## 4. Subjects

1. For each division, a subject has **total hours X = lab hours W + class hours Z**. W or Z can be 0, but X must be more than 0.
2. A subject name can appear only once per division (case-insensitive).
3. Every subject gets exactly W lab lectures and Z class lectures in the week. No more, no less.
4. Old requests with `weekly_hours` + `subject_type` are still accepted: practical hours count as W, and anything else as Z.

## 5. Subjects per day

1. A subject appears **at most once per day** in a division, counting its lab and class hours together.
2. **Unpaired (individual)** subject (`schedule_in_pairs = false`): at most 1 lecture per day. So X ≤ 6.
3. **Paired** subject (`schedule_in_pairs = true`): taught only as blocks of 2 back-to-back lectures, with at most 1 block per day. So X ≤ 12.
4. A block can only be in slots 1–2, 3–4, 5–6, and so on. It can never span slots 2–3 or 4–5. If `lectures_per_day` is odd, the last slot can't hold a block.
5. For a paired subject, W and Z must each be even. An odd value is rejected.
6. A block is all lab or all class. It's never half and half.

## 6. Divisions

1. A division can have only one lecture in a slot.
2. A division name can appear only once per request (case-insensitive).
3. A division can't have more than `lectures_per_day` lectures in one day.

## 7. Free lectures

1. A free lecture is a slot within `lectures_per_day` with no lecture. It's left free only because the division's hours don't fill the week.
2. **Max free lectures per day** (default 1, set on the generate page) applies to each division. So each division needs at least `lectures_per_day − max_free_per_day` lectures every day.
3. **Max free lectures per week** (optional, set on the generate page) applies to the chosen scope:
   - **Division**: each division on its own.
   - **Semester**: all divisions in the request together.
   - **Branch**: all divisions in the request plus the saved divisions of other semesters of the same branch.
4. Free slots are moved to the end of the day when that can be done without a clash. Otherwise they stay where they are.

## 8. Names

1. Branch, division, subject and room names end up inside lecture text separated by `-`, so division, subject and room names must not contain `-`.

## 9. Checks before generation (request rejected)

1. Body must be JSON. `branch`, `sem` (1–8) and a non-empty `divisions` list are required.
2. `lectures_per_day` is between 1 and the slots of that branch + semester. `max_free_per_day` is between 0 and `lectures_per_day`. `max_free_per_week`, if given, is 0 or more.
3. All numbers must be whole numbers. Text or negative values are rejected.
4. Each division has a `class_name` and at least one subject. Each subject has `subject_name`, `faculty_id` and hours.
5. A division with lab hours needs a lab room, and a division with class hours needs a classroom.
6. A division's total hours must be between `6 × (lectures_per_day − max_free_per_day)` and `6 × lectures_per_day`.
7. Rules 4.2, 5.2, 5.3, 5.5, 6.2, 7.3 and 8.1 are checked here.
8. If any requested division already has a saved timetable with lectures, the request is rejected (409). That timetable must be deleted first.
9. Each faculty must exist. Their new hours must fit in their free slots and in their weekly limit.
10. Lab hours must fit in the free lab slots, and class hours in the free classroom slots, after the saved timetables.

## 10. How a timetable is built

1. Only one generation runs at a time, across all server workers. A second request gets 409 and should try again. A lock left by a crashed run expires after 120 seconds.
2. All divisions in one request are scheduled together, so no division takes all the shared faculty or rooms first.
3. Blocks are placed first, then lectures of the busiest faculty.
4. Preferred spots: days below the minimum lecture count, a different slot number than the subject's other days, earlier slots, and days with fewer lectures.
5. Lectures that can't be placed are retried repeatedly while they're left and free slots exist. A retry can:
   - place the lecture anywhere valid,
   - move a blocking lecture of another division in this request,
   - swap with a lecture of the same division and move that one elsewhere,
   - move lectures between days to respect rule 7.2.
6. Lectures already saved in the database are never moved.
7. Up to 200 attempts are made, within 30 seconds. The best one is kept: fewest lectures left, then fewest free-lecture violations, then best quality.

## 11. Saving

1. The whole timetable is built in memory first. Nothing is written during generation.
2. Before saving, every lecture is checked again for faculty and room clashes against the database, block alignment, and once-per-day subjects.
3. The timetables are saved only if every division is complete, follows every rule and has no clash. The response is then 200.
4. Otherwise nothing is saved, and the response is 400 with `error`, `errors` and the partial result.
5. Saving is all or nothing. If a database write fails partway, every document already written is restored to how it was.
6. Saved data:
   - each division in `classwise_faculty` (ID `sem{sem}_{branch}_{division}`), with `timetable`, `lecture_faculty` (the faculty of each slot) and `lectures_per_day`,
   - each lecture also in its faculty's timetable in `faculty_timetable`.
   A faculty's existing name is never changed.
7. A lecture is stored as `{branch}-{division}-Sem{sem}-Time Slot {N}-{subject}-{room}`. A free slot is `free`.

## 12. Lecture changes on a date (replace and rearrange)

There are only two kinds of change. The user can pick one from the full list of options, or use auto mode, which picks for them.

1. A change applies to one date only, and is stored in `temp_faculty_timetable`. The permanent timetable isn't touched.
2. The class must have a lecture at that slot. An empty slot can't be replaced (404).
3. A class slot can be changed only once per date. To change it again, delete the existing change first (409).
4. **Replace**: the list shows every faculty in the class's allowed list who is free at that slot on that date. The chosen faculty takes the lecture.
5. **Rearrange**: the list shows every pair (primary, secondary) where:
   - the primary is in the target class's allowed list and teaches another class at that slot,
   - the primary has no other change at that slot on that date,
   - that other class's slot hasn't already been changed on that date,
   - the secondary is in that other class's allowed list, is free at that slot on that date, and isn't the primary.
   The primary takes the target class, and the secondary takes the primary's class.
6. Every class keeps its own lecture, meaning the same subject and room. Only the faculty changes.
7. All conditions are checked again when the change is saved, so an option that is no longer valid is refused (403 or 409).
8. **Auto replace** applies the first option from the Replace list.
9. **Auto rearrange** applies the first option from the Replace list if there is one. Otherwise it applies the first option from the Rearrange list.
10. Auto mode uses the same lists and checks as manual mode, so it follows every rule above.

## 13. Known limits

1. Class timetables saved before this version have no `lecture_faculty`. For those, faculty slots come only from `faculty_timetable`.
2. Manual edits and swaps (`/api/timetable` save, swap endpoints) don't take the generation lock. Avoid editing while a generation is running.
3. The generator can fail on a very tight but possible request, for example when most days need exactly one particular block. It then saves nothing and explains which rule couldn't be met.
