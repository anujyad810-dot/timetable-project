"""
Idempotent Database Seeder for MITS Gwalior Smart Timetable Generator
Session: July–December 2026 (Odd Semesters: 1, 3, 5, 7)

Usage:
    python seed_data.py                  # Master data only (NO pre-generated timetables)
    python seed_data.py --reset          # Wipe all data and seed master data only
    python seed_data.py --with-mappings  # Seed master data + recommended single-input mappings synced to A & B
"""

import argparse
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.contrib.auth.models import Group, User
from django.db import transaction

from accounts.models import (
    Branch,
    BranchSemesterAssignment,
    Program,
    Room,
    ScheduleSettings,
    ScheduleSlot,
    Subject,
    Teacher,
    TimetableEntry,
)
from accounts.schedule_config import DEFAULT_NEC_TIME_SLOT, default_nec_day_by_year
from accounts.sync import sync_branch_semester_to_sections

ROOMS_DATA = [
    # CSE Lecture Classrooms (5): 113A, 113B, SH1, 105, 119
    ("113A", "THEORY", 70, "CSE"),
    ("113B", "THEORY", 70, "CSE"),
    ("SH1", "THEORY", 70, "CSE"),
    ("105", "THEORY", 70, "CSE"),
    ("119", "THEORY", 70, "CSE"),
    # CSD Lecture Classrooms (3): SH8, 004, LT2
    ("SH8", "THEORY", 70, "CSD"),
    ("004", "THEORY", 70, "CSD"),
    ("LT2", "THEORY", 140, "CSD"),
    # CSE Laboratories (3): PL3, PL4, CCL
    ("PL3-LAB", "LAB", 35, "CSE"),
    ("PL4-LAB", "LAB", 35, "CSE"),
    ("CC-LAB", "LAB", 40, "CSE"),
    # CSD Laboratories (3): PL1, PL2, PL5
    ("PL1-LAB", "LAB", 35, "CSD"),
    ("PL2-LAB", "LAB", 40, "CSD"),
    ("PL5-LAB", "LAB", 35, "CSD"),
    # Dedicated Digital Circuit / Foundation Lab (shared only when explicitly preferred)
    ("DCD-LAB", "LAB", 35, "ALL"),
]

FACULTY_DATA = [
    # CSD Department (11)
    ("Dr. Mahesh Parmar", "Assistant Professor & Head CSD", "CSD", "7987537703"),
    ("Dr. Rohit Agrawal", "Assistant Professor", "CSD", "8505821983"),
    ("Dr. Kuldeep Narayan Tripathi", "Assistant Professor", "CSD", "8889951188"),
    ("Dr. Gagandeep Kaur", "Assistant Professor", "CSD", "6265610262"),
    ("Dr. Devesh Kumar Lal", "Assistant Professor", "CSD", "9407100266"),
    ("Dr. Rahul Dubey", "Assistant Professor", "CSD", "8871658241"),
    ("Dr. Nishant Jain", "Assistant Professor", "CSD", "7000525970"),
    ("Dr. Ashish Tomar", "Assistant Professor", "CSD", "8839837532"),
    ("Dr. Manojeet Roy", "Assistant Professor", "CSD", "9993649781"),
    ("Jigyasa Mishra", "Assistant Professor", "CSD", "9584011118"),
    ("Arti Ahirwar", "Assistant Professor", "CSD", "9479876325"),
    # CSE Department (15)
    ("Dr. Manish Dixit", "Professor & Dean, School of CSE", "CSE", "0751-2409356"),
    ("Dr. R. K. Gupta", "Professor", "CSE", None),
    ("Dr. Khushboo Agarwal", "Assistant Professor & Head CSE", "CSE", None),
    ("Jaimala Jha", "Assistant Professor", "CSE", "9907313413"),
    ("Amit Kumar Manjhvar", "Assistant Professor", "CSE", "7987704987"),
    ("Dr. Ranjeet Kumar Singh", "Assistant Professor", "CSE", "6201037963"),
    ("Dr. Smita Parte", "Assistant Professor", "CSE", "9907525480"),
    ("Dr. Praphula Kumar Jain", "Assistant Professor", "CSE", "+91-9752450951"),
    ("Dr. Kirti Raj Bhatele", "Assistant Professor", "CSE", "918823872288"),
    ("Dr. Saurabh Agarwal", "Assistant Professor", "CSE", "8109964724"),
    ("Dr. Pooja Mishra", "Assistant Professor", "CSE", "8959613395"),
    ("Dr. Lalita Agrawal", "Assistant Professor", "CSE", "9479809326"),
    ("Mona Pandey Sharma", "Assistant Professor", "CSE", "9340999410"),
    ("Manisha Pathak", "Assistant Professor", "CSE", "9691206039"),
    ("Yamini Richhariya", "Assistant Professor", "CSE", "9754656068"),
]

# Tuple: (branch, semester, code, name, short_code, type, weekly_lectures, session_duration, preferred_room_name, is_nec)
# Theory = 1h/session; Labs, Projects, and Workshops = 2 consecutive hours/session.
SUBJECTS_DATA = [
    # ================= CSE — 1st Semester (Year 1) =================
    ("CSE", 1, "15261101", "Emerging Technologies in Computer Science", "ETCS", "THEORY", 3, 1, None, False),
    ("CSE", 1, "15261102", "Computer Programming", "CP", "THEORY", 3, 1, None, False),
    ("CSE", 1, "15261103", "Digital Electronics", "DIG ELEC", "THEORY", 3, 1, None, False),
    ("CSE", 1, "15261104", "Cyber World and Security Concern", "CWSC", "THEORY", 3, 1, None, False),
    ("CSE", 1, "15261105", "Engineering Mathematics - I", "MATHS", "THEORY", 3, 1, None, False),
    ("CSE", 1, "15261106", "Computer Programming Lab", "CP Lab", "LAB", 2, 2, None, False),
    ("CSE", 1, "15261107", "CS Foundation Lab / Digital Electronics Lab", "DIG ELEC Lab", "LAB", 2, 2, "DCD-LAB", False),
    ("CSE", 1, "15261110", "Language Lab", "Language Lab", "LAB", 2, 2, None, False),
    ("CSE", 1, "15261108", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 1, "15261109", "Micro Project - I", "MICRO PRO-1", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 1, "CSE1-MWS", "Mandatory Workshop on Report Writing", "MWS", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 1, "CSE1-IND", "Induction Programme", "Induction", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 1, "CSE1-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSE — 3rd Semester (Year 2) =================
    ("CSE", 3, "15252101", "Engineering Mathematics - III", "MF31", "THEORY", 3, 1, None, False),
    ("CSE", 3, "15252102", "Data Structures", "DS", "THEORY", 3, 1, None, False),
    ("CSE", 3, "15252103", "Database Management Systems", "DBMS", "THEORY", 3, 1, None, False),
    ("CSE", 3, "15252104", "Software Engineering", "SE", "THEORY", 3, 1, None, False),
    ("CSE", 3, "15252105", "Computer Networks", "CN", "THEORY", 3, 1, None, False),
    ("CSE", 3, "15252112", "Cyber Security", "CYBERSEC", "THEORY", 3, 1, None, False),
    ("CSE", 3, "15252106", "Data Structures Lab", "DSTR", "LAB", 2, 2, None, False),
    ("CSE", 3, "15252107", "Database Management Systems Lab", "DBMS Lab", "LAB", 2, 2, None, False),
    ("CSE", 3, "15252108", "Python Programming Lab", "PYTHON", "LAB", 2, 2, None, False),
    ("CSE", 3, "15252109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 3, "15252110", "Macro Project - I", "MACRO PRO-1", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 3, "15252111", "Self-Learning / Presentation", "SELFLEARN", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 3, "CSE3-MWS", "Mandatory Workshop on IoT", "Workshop", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 3, "CSE3-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSE — 5th Semester (Year 3) =================
    ("CSE", 5, "15243101", "Compiler Design", "CD", "THEORY", 3, 1, None, False),
    ("CSE", 5, "15243102", "Optimization Techniques", "OTS", "THEORY", 3, 1, None, False),
    ("CSE", 5, "15243103", "Artificial Intelligence & Machine Learning", "AIML", "THEORY", 3, 1, None, False),
    ("CSE", 5, "15243104", "Blockchain Technology & Cryptography", "BTC", "THEORY", 3, 1, None, False),
    ("CSE", 5, "15243105", "Departmental Elective", "DE-1", "THEORY", 3, 1, None, False),
    ("CSE", 5, "15243111", "Supply Chain Management", "SCMGNT", "THEORY", 3, 1, None, False),
    ("CSE", 5, "15243106", "Blockchain Technology & Cryptography Lab", "BTC LAB", "LAB", 2, 2, None, False),
    ("CSE", 5, "15243107", "Artificial Intelligence & Machine Learning Lab", "AIML LAB", "LAB", 2, 2, None, False),
    ("CSE", 5, "15243108", "Java Programming Lab", "JAVA LAB", "LAB", 2, 2, None, False),
    ("CSE", 5, "15243109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 5, "15243110", "Cornerstone Project", "CORSTONEPROJ", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 5, "15243112", "Mandatory Workshop as per Annexure", "Workshop", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 5, "CSE5-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSE — 7th Semester (Year 4) =================
    ("CSE", 7, "3150701", "Departmental Elective - II", "DE-2", "THEORY", 3, 1, None, False),
    ("CSE", 7, "3150702", "Departmental Elective - III", "DE-3", "THEORY", 3, 1, None, False),
    ("CSE", 7, "3150703", "Open Category - II", "OC-2", "THEORY", 3, 1, None, False),
    ("CSE", 7, "1000008", "Universal Human Values / Mentoring", "UHV", "THEORY", 2, 1, None, False),
    ("CSE", 7, "CSE7-MH", "Minor / Honour", "Minor/Honour", "THEORY", 3, 1, None, False),
    ("CSE", 7, "CSE7-CPS", "Creative Problem Solving", "CPS / Lab", "LAB", 2, 2, None, False),
    ("CSE", 7, "CSE7-PSC", "Professional Skills & Competencies Lab", "PSC Lab", "LAB", 2, 2, None, False),
    ("CSE", 7, "CSE7-INT", "Summer Internship Project - III Evaluation", "Internship", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 7, "CSE7-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSE — 2nd Semester (Year 1, Even) =================
    ("CSE", 2, "15261201", "Computer System & Organization", "CSO", "THEORY", 3, 1, None, False),
    ("CSE", 2, "15261202", "Object Oriented Programming", "OOP", "THEORY", 3, 1, None, False),
    ("CSE", 2, "15261203", "Computer Graphics", "CG", "THEORY", 3, 1, None, False),
    ("CSE", 2, "15261204", "Operating System", "OS", "THEORY", 3, 1, None, False),
    ("CSE", 2, "15261205", "Basic Electrical & Electronics Engineering", "BEEE", "THEORY", 3, 1, None, False),
    ("CSE", 2, "15261206", "Computer Graphics & Modelling Lab", "CGM Lab", "LAB", 2, 2, None, False),
    ("CSE", 2, "15261207", "Object Oriented Programming Lab", "OOP Lab", "LAB", 2, 2, None, False),
    ("CSE", 2, "15261208", "Electrical & Electronics Engineering Lab", "BEEE Lab", "LAB", 2, 2, None, False),
    ("CSE", 2, "15261209", "Universal Human Values", "UHV", "THEORY", 2, 1, None, False),
    ("CSE", 2, "15261210", "Semester Proficiency", "Sem Prof", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 2, "15261211", "Micro Project-II", "Micro Proj", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 2, "15261212", "Sustainability & Environmental Science", "SES", "THEORY", 2, 1, None, False),
    ("CSE", 2, "CSE2-NEC", "Novel Engaging Course (Activity Based Learning)", "NEC", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSE — 4th Semester (Year 2, Even) =================
    ("CSE", 4, "15252201", "Discrete Structure", "DS (Discrete)", "THEORY", 3, 1, None, False),
    ("CSE", 4, "15252202", "Networking with TCP/IP", "TCP/IP", "THEORY", 3, 1, None, False),
    ("CSE", 4, "15252203", "Design & Analysis of Algorithm", "DAA", "THEORY", 3, 1, None, False),
    ("CSE", 4, "15252204", "Automata Theory", "AT", "THEORY", 3, 1, None, False),
    ("CSE", 4, "15252205", "Data Science", "Data Science", "THEORY", 3, 1, None, False),
    ("CSE", 4, "15252206", "Data Science Lab", "DS Lab", "LAB", 2, 2, None, False),
    ("CSE", 4, "15252207", "Design & Analysis of Algorithm Lab", "DAA Lab", "LAB", 2, 2, None, False),
    ("CSE", 4, "15252208", "Competitive Programming", "CP Lab", "LAB", 2, 2, None, False),
    ("CSE", 4, "15252209", "Indian Knowledge System", "IKS", "THEORY", 2, 1, None, False),
    ("CSE", 4, "15252210", "Semester Proficiency", "Sem Prof", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 4, "15252211", "Macro Project-II", "Macro Proj", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 4, "15252212", "Project Management, Economics & Financing", "PMEF", "THEORY", 3, 1, None, False),
    ("CSE", 4, "CSE4-NEC", "Novel Engaging Course (Activity Based Learning)", "NEC", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSE — 6th Semester (Year 3, Even) =================
    ("CSE", 6, "15243201", "Digital Image Processing", "DIP", "THEORY", 3, 1, None, False),
    ("CSE", 6, "15243202", "Cryptography and Network Security", "CNS", "THEORY", 3, 1, None, False),
    ("CSE", 6, "15243203", "Cloud Computing & Virtualization", "CCV", "THEORY", 3, 1, None, False),
    ("CSE", 6, "15243204", "Digital Image Processing Lab", "DIP Lab", "LAB", 2, 2, None, False),
    ("CSE", 6, "15243205", "Cloud Computing Lab", "CC Lab", "LAB", 2, 2, None, False),
    ("CSE", 6, "15243206", "Semester Proficiency", "Sem Prof", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSE", 6, "15243208", "Professional Skills & Competencies", "PSC", "LAB", 2, 2, None, False),
    ("CSE", 6, "15243209", "Capstone Project", "Capstone", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSE", 6, "15243210", "Disaster Management and Preparedness", "DMP", "THEORY", 2, 1, None, False),

    # ================= CSD — 1st Semester (Year 1) =================
    ("CSD", 1, "29261101", "Virtual Design & Graphics", "VDG", "THEORY", 3, 1, None, False),
    ("CSD", 1, "29261102", "Computer Programming", "CP", "THEORY", 3, 1, None, False),
    ("CSD", 1, "29261103", "Digital Circuit Design", "DIG CD", "THEORY", 3, 1, None, False),
    ("CSD", 1, "29261104", "Cyber World and Security Concern", "CWSC", "THEORY", 3, 1, None, False),
    ("CSD", 1, "29261105", "Linear Algebra", "LA", "THEORY", 3, 1, None, False),
    ("CSD", 1, "29261106", "Computer Programming Lab", "CP Lab", "LAB", 2, 2, None, False),
    ("CSD", 1, "29261107", "Virtual Design & Graphics Lab", "VDG LAB", "LAB", 2, 2, None, False),
    ("CSD", 1, "29261110", "Language Lab", "Language Lab", "LAB", 2, 2, None, False),
    ("CSD", 1, "29261108", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSD", 1, "29261109", "Micro Project - I", "MICRO PRO-1", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSD", 1, "CSD1-MWS", "Mandatory Workshop / Induction Programme", "MWS/Induction", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSD", 1, "CSD1-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSD — 3rd Semester (Year 2) =================
    ("CSD", 3, "29252101", "Probability and Random Process", "PROBARANPROC", "THEORY", 3, 1, None, False),
    ("CSD", 3, "29252102", "Data Structures", "DS", "THEORY", 3, 1, None, False),
    ("CSD", 3, "29252103", "Software Engineering", "SE", "THEORY", 3, 1, None, False),
    ("CSD", 3, "29252104", "Web Technology", "WT", "THEORY", 3, 1, None, False),
    ("CSD", 3, "29252105", "Database Management Systems", "DBMS", "THEORY", 3, 1, None, False),
    ("CSD", 3, "29252112", "Cyber Security", "CYBERSEC", "THEORY", 3, 1, None, False),
    ("CSD", 3, "29252106", "Data Structures Lab", "DSTRUC", "LAB", 2, 2, None, False),
    ("CSD", 3, "29252107", "Database Management Systems Lab / Python Lab", "DBMS/PYTHON", "LAB", 2, 2, None, False),
    ("CSD", 3, "29252108", "Data Structures / Python Lab (via Python)", "DS/PYTHON Lab", "LAB", 2, 2, None, False),
    ("CSD", 3, "29252109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSD", 3, "29252110", "Macro Project - I", "MACRO PRO-1", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSD", 3, "29252111", "Self-Learning / Presentation", "SELFLEARN", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSD", 3, "29252114", "Novel Engaging Course (Activity Based Learning)", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSD — 5th Semester (Year 3) =================
    ("CSD", 5, "29243101", "Compiler Design", "CD", "THEORY", 3, 1, None, False),
    ("CSD", 5, "29243102", "IoT System Design", "IoT", "THEORY", 3, 1, None, False),
    ("CSD", 5, "29243103", "Artificial Intelligence & Machine Learning", "AIML", "THEORY", 3, 1, None, False),
    ("CSD", 5, "29243104", "Microprocessor & Interfacing", "MICROPROC", "THEORY", 3, 1, None, False),
    ("CSD", 5, "29243105", "Departmental Elective", "DE-1", "THEORY", 3, 1, None, False),
    ("CSD", 5, "29243111", "Supply Chain Management", "SCMGNT", "THEORY", 3, 1, None, False),
    ("CSD", 5, "29243106", "IoT System Design Lab", "IOT LAB", "LAB", 2, 2, None, False),
    ("CSD", 5, "29243107", "Artificial Intelligence & Machine Learning Lab", "AIML LAB", "LAB", 2, 2, None, False),
    ("CSD", 5, "29243108", "Java Programming Lab", "JAVA LAB", "LAB", 2, 2, None, False),
    ("CSD", 5, "29243109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, 1, None, False),
    ("CSD", 5, "29243110", "Cornerstone Project", "CORNSTONEPROJ", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSD", 5, "29243112", "Mandatory Workshop as per Annexure", "Workshop", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSD", 5, "CSD5-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),

    # ================= CSD — 7th Semester (Year 4) =================
    ("CSD", 7, "CSD7-DE2", "Departmental Elective - II", "DE-2", "THEORY", 3, 1, None, False),
    ("CSD", 7, "CSD7-DE3", "Departmental Elective - III", "DE-3", "THEORY", 3, 1, None, False),
    ("CSD", 7, "CSD7-OC2", "Open Category - II", "OC-2", "THEORY", 3, 1, None, False),
    ("CSD", 7, "1000008", "Universal Human Values / Mentoring", "UHV", "THEORY", 2, 1, None, False),
    ("CSD", 7, "CSD7-MH", "Minor / Honour", "Minor/Honour", "THEORY", 3, 1, None, False),
    ("CSD", 7, "CSD7-CPS", "Departmental Lab / Creative Problem Solving", "CPS / Lab", "LAB", 2, 2, None, False),
    ("CSD", 7, "CSD7-PSC", "Professional Skills & Competencies Lab", "PSC Lab", "LAB", 2, 2, None, False),
    ("CSD", 7, "CSD7-INT", "Internship Project - III", "Internship", "PROJECT_WORKSHOP", 2, 2, None, False),
    ("CSD", 7, "CSD7-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, 1, None, True),
]

# Single-input assignment per (branch, semester, code): (primary_teacher, optional_co_instructor_for_sec_B)
# Automatically synced to both Section A and Section B.
TEACHING_ASSIGNMENTS = {
    # CSE Sem 1 (Year 1)
    ("CSE", 1, "15261101"): ("Dr. Praphula Kumar Jain", None),
    ("CSE", 1, "15261102"): ("Mona Pandey Sharma", None),
    ("CSE", 1, "15261103"): ("Dr. Lalita Agrawal", None),
    ("CSE", 1, "15261104"): ("Dr. Pooja Mishra", None),
    ("CSE", 1, "15261105"): ("Dr. Ranjeet Kumar Singh", None),
    ("CSE", 1, "15261106"): ("Mona Pandey Sharma", None),
    ("CSE", 1, "15261107"): ("Dr. Lalita Agrawal", None),
    ("CSE", 1, "15261110"): ("Dr. Pooja Mishra", None),
    ("CSE", 1, "15261108"): ("Dr. Praphula Kumar Jain", None),
    ("CSE", 1, "15261109"): ("Manisha Pathak", None),
    ("CSE", 1, "CSE1-MWS"): ("Yamini Richhariya", None),
    ("CSE", 1, "CSE1-IND"): ("Dr. Khushboo Agarwal", None),
    ("CSE", 1, "CSE1-NEC"): (None, None),

    # CSE Sem 3 (Year 2)
    ("CSE", 3, "15252101"): ("Dr. Ranjeet Kumar Singh", None),
    ("CSE", 3, "15252102"): ("Dr. Kirti Raj Bhatele", None),
    ("CSE", 3, "15252103"): ("Jaimala Jha", None),
    ("CSE", 3, "15252104"): ("Dr. Khushboo Agarwal", None),
    ("CSE", 3, "15252105"): ("Dr. Saurabh Agarwal", None),
    ("CSE", 3, "15252112"): ("Manisha Pathak", None),
    ("CSE", 3, "15252106"): ("Dr. Kirti Raj Bhatele", None),
    ("CSE", 3, "15252107"): ("Jaimala Jha", None),
    ("CSE", 3, "15252108"): ("Yamini Richhariya", None),
    ("CSE", 3, "15252109"): ("Dr. Kirti Raj Bhatele", None),
    ("CSE", 3, "15252110"): ("Dr. Saurabh Agarwal", None),
    ("CSE", 3, "15252111"): ("Manisha Pathak", None),
    ("CSE", 3, "CSE3-MWS"): ("Dr. Smita Parte", None),
    ("CSE", 3, "CSE3-NEC"): (None, None),

    # CSE Sem 5 (Year 3)
    ("CSE", 5, "15243101"): ("Amit Kumar Manjhvar", None),
    ("CSE", 5, "15243102"): ("Dr. R. K. Gupta", None),
    ("CSE", 5, "15243103"): ("Dr. Manish Dixit", None),
    ("CSE", 5, "15243104"): ("Dr. Smita Parte", None),
    ("CSE", 5, "15243105"): ("Dr. Khushboo Agarwal", None),
    ("CSE", 5, "15243111"): ("Yamini Richhariya", None),
    ("CSE", 5, "15243106"): ("Dr. Smita Parte", None),
    ("CSE", 5, "15243107"): ("Dr. Manish Dixit", None),
    ("CSE", 5, "15243108"): ("Amit Kumar Manjhvar", None),
    ("CSE", 5, "15243109"): ("Amit Kumar Manjhvar", None),
    ("CSE", 5, "15243110"): ("Dr. R. K. Gupta", None),
    ("CSE", 5, "15243112"): ("Dr. Saurabh Agarwal", None),
    ("CSE", 5, "CSE5-NEC"): (None, None),

    # CSE Sem 7 (Year 4)
    ("CSE", 7, "3150701"): ("Dr. R. K. Gupta", None),
    ("CSE", 7, "3150702"): ("Jaimala Jha", None),
    ("CSE", 7, "3150703"): ("Dr. Pooja Mishra", None),
    ("CSE", 7, "1000008"): ("Dr. Lalita Agrawal", None),
    ("CSE", 7, "CSE7-MH"): ("Dr. Manish Dixit", None),
    ("CSE", 7, "CSE7-CPS"): ("Manisha Pathak", None),
    ("CSE", 7, "CSE7-PSC"): ("Dr. R. K. Gupta", None),
    ("CSE", 7, "CSE7-INT"): ("Dr. Khushboo Agarwal", None),
    ("CSE", 7, "CSE7-NEC"): (None, None),

    # CSD Sem 1 (Year 1)
    ("CSD", 1, "29261101"): ("Jigyasa Mishra", None),
    ("CSD", 1, "29261102"): ("Dr. Rohit Agrawal", None),
    ("CSD", 1, "29261103"): ("Dr. Devesh Kumar Lal", None),
    ("CSD", 1, "29261104"): ("Dr. Nishant Jain", None),
    ("CSD", 1, "29261105"): ("Dr. Kuldeep Narayan Tripathi", None),
    ("CSD", 1, "29261106"): ("Dr. Rohit Agrawal", None),
    ("CSD", 1, "29261107"): ("Jigyasa Mishra", None),
    ("CSD", 1, "29261110"): ("Dr. Ashish Tomar", None),
    ("CSD", 1, "29261108"): ("Dr. Praphula Kumar Jain", None),
    ("CSD", 1, "29261109"): ("Arti Ahirwar", None),
    ("CSD", 1, "CSD1-MWS"): ("Dr. Mahesh Parmar", None),
    ("CSD", 1, "CSD1-NEC"): (None, None),

    # CSD Sem 3 (Year 2)
    ("CSD", 3, "29252101"): ("Dr. Kuldeep Narayan Tripathi", None),
    ("CSD", 3, "29252102"): ("Dr. Gagandeep Kaur", None),
    ("CSD", 3, "29252103"): ("Dr. Mahesh Parmar", None),
    ("CSD", 3, "29252104"): ("Arti Ahirwar", None),
    ("CSD", 3, "29252105"): ("Dr. Nishant Jain", None),
    ("CSD", 3, "29252112"): ("Dr. Rahul Dubey", None),
    ("CSD", 3, "29252106"): ("Dr. Gagandeep Kaur", None),
    ("CSD", 3, "29252107"): ("Dr. Nishant Jain", None),
    ("CSD", 3, "29252108"): ("Arti Ahirwar", None),
    ("CSD", 3, "29252109"): ("Dr. Gagandeep Kaur", None),
    ("CSD", 3, "29252110"): ("Dr. Manojeet Roy", None),
    ("CSD", 3, "29252111"): ("Jigyasa Mishra", None),
    ("CSD", 3, "29252114"): (None, None),

    # CSD Sem 5 (Year 3)
    ("CSD", 5, "29243101"): ("Dr. Manojeet Roy", None),
    ("CSD", 5, "29243102"): ("Dr. Devesh Kumar Lal", None),
    ("CSD", 5, "29243103"): ("Dr. Mahesh Parmar", None),
    ("CSD", 5, "29243104"): ("Dr. Rahul Dubey", None),
    ("CSD", 5, "29243105"): ("Dr. Rohit Agrawal", None),
    ("CSD", 5, "29243111"): ("Dr. Ashish Tomar", None),
    ("CSD", 5, "29243106"): ("Dr. Devesh Kumar Lal", None),
    ("CSD", 5, "29243107"): ("Dr. Mahesh Parmar", None),
    ("CSD", 5, "29243108"): ("Dr. Ashish Tomar", None),
    ("CSD", 5, "29243109"): ("Dr. Devesh Kumar Lal", None),
    ("CSD", 5, "29243110"): ("Dr. Manojeet Roy", None),
    ("CSD", 5, "29243112"): ("Dr. Kuldeep Narayan Tripathi", None),
    ("CSD", 5, "CSD5-NEC"): (None, None),

    # CSD Sem 7 (Year 4)
    ("CSD", 7, "CSD7-DE2"): ("Dr. Mahesh Parmar", None),
    ("CSD", 7, "CSD7-DE3"): ("Dr. Rahul Dubey", None),
    ("CSD", 7, "CSD7-OC2"): ("Dr. Nishant Jain", None),
    ("CSD", 7, "1000008"): ("Jigyasa Mishra", None),
    ("CSD", 7, "CSD7-MH"): ("Dr. Manojeet Roy", None),
    ("CSD", 7, "CSD7-CPS"): ("Dr. Rahul Dubey", None),
    ("CSD", 7, "CSD7-PSC"): ("Dr. Gagandeep Kaur", None),
    ("CSD", 7, "CSD7-INT"): ("Dr. Kuldeep Narayan Tripathi", None),
    ("CSD", 7, "CSD7-NEC"): (None, None),
}


@transaction.atomic
def seed_recommended_mappings() -> int:
    """
    Populates single-input BranchSemesterAssignment records (1 per branch-semester-subject)
    and automatically syncs them to Section A and Section B TimetableEntry rows.
    Does NOT generate or publish ScheduleSlots.
    """
    teacher_map = {t.name: t for t in Teacher.objects.all()}
    subject_map = {
        (s.branch.name, s.semester_id, s.code): s
        for s in Subject.objects.select_related("branch").all()
        if s.branch
    }

    created_entries = 0
    for (br_code, sem, code), (primary_name, co_name) in TEACHING_ASSIGNMENTS.items():
        subj = subject_map.get((br_code, sem, code))
        teacher = teacher_map.get(primary_name) if primary_name else None
        co_inst = teacher_map.get(co_name) if co_name else None
        if not subj or (not subj.is_nec and not teacher):
            continue

        _, created = BranchSemesterAssignment.objects.update_or_create(
            branch=br_code,
            semester=sem,
            subject=subj,
            defaults={
                "teacher": teacher,
                "lab_instructor": co_inst,
                "room": None,
                "room_sec_b": None,
                "weekly_hours": subj.weekly_lectures,
            },
        )
        if created:
            created_entries += 1

    sync_branch_semester_to_sections()
    return created_entries


@transaction.atomic
def seed_all(reset: bool = False, include_mappings: bool = False):
    if reset:
        ScheduleSlot.objects.all().delete()
        TimetableEntry.objects.all().delete()
        BranchSemesterAssignment.objects.all().delete()
        Subject.objects.all().delete()
        Teacher.objects.all().delete()
        Room.objects.all().delete()
        Branch.objects.all().delete()
        Program.objects.all().delete()

    settings_obj = ScheduleSettings.get_solo()
    settings_obj.session_name = "July–December 2026 (Odd Semester)"
    if not settings_obj.nec_day_by_year:
        settings_obj.nec_day_by_year = default_nec_day_by_year()
    if not settings_obj.nec_time_slot:
        settings_obj.nec_time_slot = DEFAULT_NEC_TIME_SLOT
    if not settings_obj.teacher_max_weekly_hours:
        settings_obj.teacher_max_weekly_hours = 25
    settings_obj.save()

    btech, _ = Program.objects.get_or_create(name="B.Tech")
    Program.objects.get_or_create(name="M.Tech")

    cse_branch, _ = Branch.objects.update_or_create(
        name="CSE",
        defaults={"full_name": "Computer Science & Engineering", "program": btech},
    )
    csd_branch, _ = Branch.objects.update_or_create(
        name="CSD",
        defaults={"full_name": "Computer Science & Design", "program": btech},
    )
    branch_map = {"CSE": cse_branch, "CSD": csd_branch}

    room_map = {}
    for room_name, room_type, capacity, room_branch in ROOMS_DATA:
        rm, _ = Room.objects.update_or_create(
            room_name=room_name,
            defaults={"room_type": room_type, "capacity": capacity, "branch": room_branch},
        )
        room_map[room_name] = rm

    for idx, (name, designation, dept, phone) in enumerate(FACULTY_DATA, start=1):
        Teacher.objects.update_or_create(
            name=name,
            defaults={
                "teacher_code": f"T{idx:02d}",
                "designation": designation,
                "department": dept,
                "phone": phone,
                "max_hours_per_day": 7,
            },
        )

    for br_code, sem, code, name, short_code, stype, hrs, dur, pref_room_name, is_nec in SUBJECTS_DATA:
        br_obj = branch_map[br_code]
        pref_room = room_map.get(pref_room_name) if pref_room_name else None
        Subject.objects.update_or_create(
            branch=br_obj,
            semester_id=sem,
            code=code,
            defaults={
                "name": name,
                "short_code": short_code,
                "type": stype,
                "weekly_lectures": hrs,
                "session_duration": dur,
                "preferred_room": pref_room,
                "is_nec": is_nec,
            },
        )

    created_entries = seed_recommended_mappings() if include_mappings else 0

    teacher_password = os.environ.get("TEACHER_ADMIN_PASSWORD", "mits@2026")
    teacher_group, _ = Group.objects.get_or_create(name="teacher_role")

    coord_user, _ = User.objects.get_or_create(
        username="teacher",
        defaults={
            "first_name": "Timetable",
            "last_name": "Coordinator",
            "email": "coordinator@mitsgwalior.in",
            "is_staff": True,
        },
    )
    coord_user.set_password(teacher_password)
    coord_user.is_staff = True
    coord_user.save()
    coord_user.groups.add(teacher_group)

    admin_user, _ = User.objects.get_or_create(
        username="admin",
        defaults={
            "first_name": "MITS",
            "last_name": "Admin",
            "email": "admin@mitsgwalior.in",
            "is_staff": True,
            "is_superuser": True,
        },
    )
    admin_user.set_password(teacher_password)
    admin_user.is_staff = True
    admin_user.is_superuser = True
    admin_user.save()
    admin_user.groups.add(teacher_group)

    print("=== MITS Gwalior Master Seed Complete ===")
    print(f"Programs:  {Program.objects.count()}")
    print(f"Branches:  {Branch.objects.count()} (CSE, CSD)")
    print(f"Rooms:     {Room.objects.count()} (Theory: {Room.objects.filter(room_type='THEORY').count()}, Lab: {Room.objects.filter(room_type='LAB').count()})")
    print(f"Faculty:   {Teacher.objects.count()} (CSE: {Teacher.objects.filter(department='CSE').count()}, CSD: {Teacher.objects.filter(department='CSD').count()})")
    print(f"Subjects:  {Subject.objects.count()}")
    print(f"Single Inputs: {BranchSemesterAssignment.objects.count()} (new this run: {created_entries}) -> Synced Section Entries: {TimetableEntry.objects.count()}")
    print(f"Published: {ScheduleSlot.objects.count()} slots (Teacher-initiated generation required)")
    print("Login Accounts (Group: teacher_role): username='teacher' / username='admin'")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed MITS Gwalior Timetable Database")
    parser.add_argument("--reset", action="store_true", help="Wipe timetable tables before seeding master data")
    parser.add_argument("--with-mappings", action="store_true", help="Also populate recommended single-input mappings synced to A & B")
    args = parser.parse_args()
    seed_all(reset=args.reset, include_mappings=args.with_mappings)
