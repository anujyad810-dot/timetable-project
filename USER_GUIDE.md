# MITS Gwalior Smart Timetable Generator — Plain-Language User Guide

> **Platform:** Django + Python Web Application powered by a Google OR-Tools CP-SAT Solver and `.xlsx` Excel templates.

This guide walks you through setting up sections, splitting students into 8 lab batches (`B1–B4` and `B5–B8`), generating alternating lab rotations, and fixing scheduling conflicts without clashes.

---

## 1. Logging In & Selecting Your Class
1. Open the app in your browser and select **Teacher / Coordinator**.
2. Log in with your faculty username and password.
3. Choose **Program** (`B.Tech`), **Department / Branch** (`CSE` or `CSD`), and **Semester** (`1, 3, 5, 7`), then click **Manage / Generate Timetable**.

---

## 2. Step-by-Step: Entering Batches & Assigning Labs

### Option A — Quick Setup Directly in the Web App
1. On the **Teacher Input** page, open **Manual Single-Input Assignment & Saved Mappings** (or visit **Admin Panel → Overview & Settings**) to verify **Batches / Section** (default `4` per section = **8 batches total**: `B1–B4` for Section A and `B5–B8` for Section B).
2. Assign each Theory subject, Lab subject, and Project/NEC activity to its faculty member (matched by `teacher_id`) and optional preferred room (`PL1-LAB`, `DCD-LAB`, etc.).

### Option B — Bulk Setup via the 4 Excel Templates
1. Click the four download buttons on **Teacher Input** (`01_allocations.xlsx`, `02_constraints.xlsx`, `03_teachers_availability.xlsx`, `04_rooms.xlsx`). Each file is pre-filled from the database for your selected branch and semester.
2. Fill in your sheets using the built-in Excel dropdowns (`section`, `rule_type`, `strength`, `active`). Always match faculty using **`teacher_id`** (such as `T01`, `T02`). You can also include an optional `batch` column (`ALL` or `B1..B8`).
3. Upload all four sheets and click:
   - **Preview & Edit Data** to inspect every allocation, room, teacher availability, and policy rule inline before saving, or
   - **Submit All 4 Sheets & Generate Timetable** to validate, save, and generate immediately.

---

## 3. Generating the 8-Batch Alternating Lab Rotation
1. On the **Teacher Input** page, go to the **8-Batch Alternating Lab Rotation** panel.
2. Choose **4 per section (8 Batches: B1–B4 & B5–B8)**.
3. Click **Generate 8-Batch Alternating Lab Rotation**.
4. What happens automatically:
   - Each section's 4 batches (`B1–B4` in Section A, `B5–B8` in Section B) rotate across all lab rooms in turn across weekly 2-hour lab rounds.
   - In every slot, **only one batch** occupies any lab room, and **no faculty member** teaches two rooms at once.
   - **Uneven labs vs. batches:** If a section has 4 batches (`B1–B4`) and only 3 lab rooms, the fourth batch is **never dropped** — it is placed in an explicit leftover/overflow room (for example, a spare tutorial or project room), and the screen lists each round's leftover batch placement clearly.
   - Every timetable cell shows `Batch, Subject-Code, Faculty Initials, Room` (for example: `B1, CP Lab-15261106, YR, PL1-LAB`) inside the existing 8-slot grid.

---

## 4. Resolving Conflicts & Validation Errors
If a clash or invalid entry prevents a clash-free schedule, **nothing partial is saved** and the page shows an exact report:
- **Upload / Inline Validation Errors (`[Sheet] Row N: ...`):** Fix unknown `teacher_id` values, unknown `room_code`s, wrong section labels (must be `A`, `B`, or `ALL`), or uneven `weekly_slots` on 2-hour labs (`2, 4, 6`).
- **Room / Faculty / Batch Clash:**
  - *Too few active lab rooms:* Enable or add another lab/overflow room in **Admin Panel → Rooms & Labs** or `04_rooms.xlsx`.
  - *Faculty double-booked across simultaneous labs:* Assign a distinct faculty member or a Section B **Lab Co-Instructor**.
  - *Over-constrained HARD rules:* Change non-mandatory `PIN_DAYS` / `PIN_TIME` / `BLOCK_TEACHER` rules from `HARD` to `SOFT`, or enable Saturday in **Admin Panel → Overview & Settings**.
- Verify **0 Clashes** anytime under **Admin Panel → Clash Auditor & Workload**, and export the final grid with **Download PDF**.

---

## 5. Glossary of Terms
- **Section:** A class group of students (typically 40 students, e.g., Section A or Section B).
- **Batch:** A smaller sub-group inside a section (`B1–B4` in Section A, `B5–B8` in Section B — 8 batches total) created so practical labs stay small and hands-on.
- **Lab Room:** A dedicated laboratory (such as `PL1-LAB`, `PL2-LAB`, `DCD-LAB`, or `CC-LAB`) where only one batch is scheduled at a time.
- **Rotation:** A cyclic schedule across multiple 2-hour lab rounds where every batch takes its turn in each lab room while the other batches of the same section use other rooms during the exact same slot.
- **Leftover Assignment:** An explicit room placement (such as a spare project or tutorial room) given to any extra batch when the number of batches does not divide evenly into the available lab rooms, ensuring zero batches are left unplaced.
- **Policy Rule (`HARD` vs. `SOFT`):** A configurable rule from `02_constraints.xlsx` or the Admin Panel (`PIN_DAYS`, `PIN_TIME`, `PIN_DAY_AND_TIME`, `BLOCK_SLOTS`, `AUTO`). `HARD` rules are strictly enforced; `SOFT` rules act as weighted preferences.
