"""
Idempotent Database Seeder for MITS Gwalior Smart Timetable Generator
Session: July–December 2026 (Odd Semesters: 1, 3, 5, 7)

Usage:
    python seed_data.py                  # Master data only (NO pre-generated timetables)
    python seed_data.py --reset          # Wipe all data and seed master data only
    python seed_data.py --with-mappings  # Seed master data + recommended 16-batch faculty mappings (still ungenerated)
"""

import argparse
import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.contrib.auth.models import Group, User
from django.db import transaction

from accounts.models import (
    Branch,
    Program,
    Room,
    ScheduleSettings,
    ScheduleSlot,
    Subject,
    Teacher,
    TimetableEntry,
)

ROOMS_DATA = [
    # Lecture Classrooms (8)
    ("LT2", "THEORY", 70),
    ("004", "THEORY", 70),
    ("113A", "THEORY", 70),
    ("113B", "THEORY", 70),
    ("105", "THEORY", 70),
    ("SH7", "THEORY", 70),
    ("SH8", "THEORY", 70),
    ("103A", "THEORY", 70),
    # Laboratories (7)
    ("PL1-LAB", "LAB", 35),
    ("PL2-LAB", "LAB", 35),
    ("PL3-LAB", "LAB", 35),
    ("PL4-LAB", "LAB", 35),
    ("PL5-LAB", "LAB", 35),
    ("DCD-LAB", "LAB", 35),
    ("CC-LAB", "LAB", 35),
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

# Tuple: (branch, semester, code, name, short_code, type, weekly_lectures, preferred_room_name)
SUBJECTS_DATA = [
    # ================= CSE — 1st Semester =================
    ("CSE", 1, "15261101", "Emerging Technologies in Computer Science", "ETCS", "THEORY", 3, None),
    ("CSE", 1, "15261102", "Computer Programming", "CP", "THEORY", 3, None),
    ("CSE", 1, "15261103", "Digital Electronics", "DIG ELEC", "THEORY", 3, None),
    ("CSE", 1, "15261104", "Cyber World and Security Concern", "CWSC", "THEORY", 3, None),
    ("CSE", 1, "15261105", "Engineering Mathematics - I", "MATHS", "THEORY", 3, None),
    ("CSE", 1, "15261106", "Computer Programming Lab", "CP Lab", "LAB", 2, None),
    ("CSE", 1, "15261107", "CS Foundation Lab / Digital Electronics Lab", "DIG ELEC Lab", "LAB", 2, "DCD-LAB"),
    ("CSE", 1, "15261110", "Language Lab", "Language Lab", "LAB", 2, None),
    ("CSE", 1, "15261108", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, None),
    ("CSE", 1, "15261109", "Micro Project - 1", "MICRO PRO-1", "PROJECT_WORKSHOP", 2, None),
    ("CSE", 1, "CSE1-MWS", "Mandatory Workshop on Report Writing", "MWS", "PROJECT_WORKSHOP", 1, None),
    ("CSE", 1, "CSE1-IND", "Induction Programme", "Induction", "PROJECT_WORKSHOP", 1, None),

    # ================= CSE — 3rd Semester =================
    ("CSE", 3, "15252101", "Engineering Mathematics - III", "MF31", "THEORY", 3, None),
    ("CSE", 3, "15252102", "Data Structures", "DS", "THEORY", 3, None),
    ("CSE", 3, "15252103", "Database Management Systems", "DBMS", "THEORY", 3, None),
    ("CSE", 3, "15252104", "Software Engineering", "SE", "THEORY", 3, None),
    ("CSE", 3, "15252105", "Computer Networks", "CN", "THEORY", 3, None),
    ("CSE", 3, "15252112", "Cyber Security", "CYBERSEC", "THEORY", 3, None),
    ("CSE", 3, "15252106", "Data Structures Lab", "DSTR", "LAB", 2, None),
    ("CSE", 3, "15252107", "Database Management Systems Lab", "DBMS Lab", "LAB", 2, None),
    ("CSE", 3, "15252108", "Python Programming Lab", "PYTHON", "LAB", 2, None),
    ("CSE", 3, "15252109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, None),
    ("CSE", 3, "15252110", "Macro Project - 1", "MACRO PRO-1", "PROJECT_WORKSHOP", 2, None),
    ("CSE", 3, "15252111", "Self-Learning / Presentation", "SELFLEARN", "PROJECT_WORKSHOP", 1, None),
    ("CSE", 3, "CSE3-MWS", "Mandatory Workshop on IoT", "Workshop", "PROJECT_WORKSHOP", 1, None),
    ("CSE", 3, "CSE3-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, None),

    # ================= CSE — 5th Semester =================
    ("CSE", 5, "15243101", "Compiler Design", "CD", "THEORY", 3, None),
    ("CSE", 5, "15243102", "Optimization Techniques", "OTS", "THEORY", 3, None),
    ("CSE", 5, "15243103", "Artificial Intelligence & Machine Learning", "AIML", "THEORY", 3, None),
    ("CSE", 5, "15243104", "Blockchain Technology & Cryptography", "BTC", "THEORY", 3, None),
    ("CSE", 5, "15243105", "Departmental Elective", "DE-1", "THEORY", 3, None),
    ("CSE", 5, "15243111", "Supply Chain Management", "SCMGNT", "THEORY", 3, None),
    ("CSE", 5, "15243106", "Blockchain Technology & Cryptography Lab", "BTC LAB", "LAB", 2, None),
    ("CSE", 5, "15243107", "Artificial Intelligence & Machine Learning Lab", "AIML LAB", "LAB", 2, None),
    ("CSE", 5, "15243108", "Java Programming Lab", "JAVA LAB", "LAB", 2, None),
    ("CSE", 5, "15243109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, None),
    ("CSE", 5, "15243110", "Cornerstone Project", "CORSTONEPROJ", "PROJECT_WORKSHOP", 2, None),
    ("CSE", 5, "CSE5-MWS", "Mandatory Workshop", "Workshop", "PROJECT_WORKSHOP", 1, None),

    # ================= CSE — 7th Semester =================
    ("CSE", 7, "3150701", "Departmental Elective - II", "DE-2", "THEORY", 3, None),
    ("CSE", 7, "3150702", "Departmental Elective - III", "DE-3", "THEORY", 3, None),
    ("CSE", 7, "3150703", "Open Category - II", "OC-2", "THEORY", 3, None),
    ("CSE", 7, "1000008", "Universal Human Values / Mentoring", "UHV", "THEORY", 2, None),
    ("CSE", 7, "CSE7-MH", "Minor / Honour", "Minor/Honour", "THEORY", 3, None),
    ("CSE", 7, "CSE7-CPS", "Creative Problem Solving", "CPS / Lab", "LAB", 2, None),
    ("CSE", 7, "CSE7-PSC", "Professional Skills & Competencies", "PSC", "PROJECT_WORKSHOP", 2, None),
    ("CSE", 7, "CSE7-INT", "Summer Internship Project - III Evaluation", "Internship", "PROJECT_WORKSHOP", 2, None),

    # ================= CSD — 1st Semester =================
    ("CSD", 1, "29261101", "Virtual Design & Graphics", "VDG", "THEORY", 3, None),
    ("CSD", 1, "29261102", "Computer Programming", "CP", "THEORY", 3, None),
    ("CSD", 1, "29261103", "Digital Circuit Design", "DIG CD", "THEORY", 3, None),
    ("CSD", 1, "29261104", "Cyber World and Security Concern", "CWSC", "THEORY", 3, None),
    ("CSD", 1, "29261105", "Linear Algebra", "LA", "THEORY", 3, None),
    ("CSD", 1, "29261106", "Computer Programming Lab", "CP Lab", "LAB", 2, None),
    ("CSD", 1, "29261107", "Virtual Design & Graphics Lab", "VDG LAB", "LAB", 2, None),
    ("CSD", 1, "29261110", "Language Lab", "Language Lab", "LAB", 2, None),
    ("CSD", 1, "29261108", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, None),
    ("CSD", 1, "29261109", "Micro Project - I", "MICRO PRO-1", "PROJECT_WORKSHOP", 2, None),
    ("CSD", 1, "CSD1-MWS", "Mandatory Workshop / Induction Programme", "MWS/Induction", "PROJECT_WORKSHOP", 1, None),

    # ================= CSD — 3rd Semester =================
    ("CSD", 3, "29252101", "Probability and Random Process", "PROBARANPROC", "THEORY", 3, None),
    ("CSD", 3, "29252102", "Data Structures", "DS", "THEORY", 3, None),
    ("CSD", 3, "29252103", "Software Engineering", "SE", "THEORY", 3, None),
    ("CSD", 3, "29252104", "Web Technology", "WT", "THEORY", 3, None),
    ("CSD", 3, "29252105", "Database Management Systems", "DBMS", "THEORY", 3, None),
    ("CSD", 3, "29252112", "Cyber Security", "CYBERSEC", "THEORY", 3, None),
    ("CSD", 3, "29252106", "Data Structures Lab", "DSTRUC", "LAB", 2, None),
    ("CSD", 3, "29252107", "Database Management Systems Lab / Python Lab", "DBMS/PYTHON", "LAB", 2, None),
    ("CSD", 3, "29252108", "Data Structures / Python Lab", "DS/PYTHON Lab", "LAB", 2, None),
    ("CSD", 3, "29252109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, None),
    ("CSD", 3, "29252110", "Macro Project - I", "MACRO PRO-1", "PROJECT_WORKSHOP", 2, None),
    ("CSD", 3, "29252111", "Self-Learning / Presentation", "SELFLEARN", "PROJECT_WORKSHOP", 1, None),
    ("CSD", 3, "CSD3-NEC", "Novel Engaging Course", "NEC-MITDU", "PROJECT_WORKSHOP", 1, None),

    # ================= CSD — 5th Semester =================
    ("CSD", 5, "29243101", "Compiler Design", "CD", "THEORY", 3, None),
    ("CSD", 5, "29243102", "IoT System Design", "IoT", "THEORY", 3, None),
    ("CSD", 5, "29243103", "Artificial Intelligence & Machine Learning", "AIML", "THEORY", 3, None),
    ("CSD", 5, "29243104", "Microprocessor & Interfacing", "MICROPROC", "THEORY", 3, None),
    ("CSD", 5, "29243105", "Departmental Elective", "DE-1", "THEORY", 3, None),
    ("CSD", 5, "29243111", "Supply Chain Management", "SCMGNT", "THEORY", 3, None),
    ("CSD", 5, "29243106", "IoT System Design Lab", "IOT LAB", "LAB", 2, None),
    ("CSD", 5, "29243107", "Artificial Intelligence & Machine Learning Lab", "AIML LAB", "LAB", 2, None),
    ("CSD", 5, "29243108", "Java Programming Lab", "JAVA LAB", "LAB", 2, None),
    ("CSD", 5, "29243109", "Semester Proficiency", "SEM PROF", "PROJECT_WORKSHOP", 1, None),
    ("CSD", 5, "29243110", "Cornerstone Project", "CORNSTONEPROJ", "PROJECT_WORKSHOP", 2, None),
    ("CSD", 5, "CSD5-MWS", "Mandatory Workshop", "Workshop", "PROJECT_WORKSHOP", 1, None),

    # ================= CSD — 7th Semester =================
    ("CSD", 7, "CSD7-DE2", "Departmental Elective - II", "DE-2", "THEORY", 3, None),
    ("CSD", 7, "CSD7-DE3", "Departmental Elective - III", "DE-3", "THEORY", 3, None),
    ("CSD", 7, "CSD7-OC2", "Open Category - II", "OC-2", "THEORY", 3, None),
    ("CSD", 7, "1000008", "Universal Human Values / Mentoring", "UHV", "THEORY", 2, None),
    ("CSD", 7, "CSD7-MH", "Minor / Honour", "Minor/Honour", "THEORY", 3, None),
    ("CSD", 7, "CSD7-CPS", "Departmental Lab / Creative Problem Solving", "CPS / Lab", "LAB", 2, None),
    ("CSD", 7, "CSD7-PSC", "Professional Skills & Competencies", "PSC", "PROJECT_WORKSHOP", 2, None),
    ("CSD", 7, "CSD7-INT", "Internship Project - III", "Internship", "PROJECT_WORKSHOP", 2, None),
]

# Balanced Faculty-to-Subject mapping across all 16 batches (editable via Admin Panel)
# Key: (branch, semester, subject_code) -> (sec_A_teacher, sec_B_teacher)
TEACHING_ASSIGNMENTS = {
    # CSE Sem 1 (Coordinator: Dr. Praphula Kumar Jain)
    ("CSE", 1, "15261101"): ("Dr. Praphula Kumar Jain", "Dr. Praphula Kumar Jain"),
    ("CSE", 1, "15261102"): ("Mona Pandey Sharma", "Manisha Pathak"),
    ("CSE", 1, "15261103"): ("Dr. Lalita Agrawal", "Yamini Richhariya"),
    ("CSE", 1, "15261104"): ("Dr. Pooja Mishra", "Dr. Smita Parte"),
    ("CSE", 1, "15261105"): ("Dr. Ranjeet Kumar Singh", "Dr. Ranjeet Kumar Singh"),
    ("CSE", 1, "15261106"): ("Mona Pandey Sharma", "Manisha Pathak"),
    ("CSE", 1, "15261107"): ("Dr. Lalita Agrawal", "Yamini Richhariya"),
    ("CSE", 1, "15261110"): ("Dr. Pooja Mishra", "Dr. Praphula Kumar Jain"),
    ("CSE", 1, "15261108"): ("Dr. Praphula Kumar Jain", "Mona Pandey Sharma"),
    ("CSE", 1, "15261109"): ("Manisha Pathak", "Yamini Richhariya"),
    ("CSE", 1, "CSE1-MWS"): ("Dr. Praphula Kumar Jain", "Dr. Praphula Kumar Jain"),
    ("CSE", 1, "CSE1-IND"): ("Dr. Khushboo Agarwal", "Dr. Manish Dixit"),

    # CSE Sem 3 (Coordinator: Dr. Kirti Raj Bhatele)
    ("CSE", 3, "15252101"): ("Dr. Ranjeet Kumar Singh", "Dr. Saurabh Agarwal"),
    ("CSE", 3, "15252102"): ("Dr. Kirti Raj Bhatele", "Dr. Kirti Raj Bhatele"),
    ("CSE", 3, "15252103"): ("Jaimala Jha", "Dr. Smita Parte"),
    ("CSE", 3, "15252104"): ("Dr. Khushboo Agarwal", "Dr. Pooja Mishra"),
    ("CSE", 3, "15252105"): ("Dr. Saurabh Agarwal", "Amit Kumar Manjhvar"),
    ("CSE", 3, "15252112"): ("Mona Pandey Sharma", "Manisha Pathak"),
    ("CSE", 3, "15252106"): ("Dr. Kirti Raj Bhatele", "Dr. Kirti Raj Bhatele"),
    ("CSE", 3, "15252107"): ("Jaimala Jha", "Dr. Smita Parte"),
    ("CSE", 3, "15252108"): ("Yamini Richhariya", "Dr. Pooja Mishra"),
    ("CSE", 3, "15252109"): ("Dr. Kirti Raj Bhatele", "Jaimala Jha"),
    ("CSE", 3, "15252110"): ("Dr. Saurabh Agarwal", "Dr. Lalita Agrawal"),
    ("CSE", 3, "15252111"): ("Mona Pandey Sharma", "Manisha Pathak"),
    ("CSE", 3, "CSE3-MWS"): ("Dr. Saurabh Agarwal", "Dr. Smita Parte"),
    ("CSE", 3, "CSE3-NEC"): ("Yamini Richhariya", "Dr. Pooja Mishra"),

    # CSE Sem 5 (Coordinator: Amit Kumar Manjhvar)
    ("CSE", 5, "15243101"): ("Amit Kumar Manjhvar", "Amit Kumar Manjhvar"),
    ("CSE", 5, "15243102"): ("Dr. R. K. Gupta", "Dr. R. K. Gupta"),
    ("CSE", 5, "15243103"): ("Dr. Manish Dixit", "Dr. Saurabh Agarwal"),
    ("CSE", 5, "15243104"): ("Dr. Smita Parte", "Dr. Lalita Agrawal"),
    ("CSE", 5, "15243105"): ("Jaimala Jha", "Dr. Khushboo Agarwal"),
    ("CSE", 5, "15243111"): ("Manisha Pathak", "Yamini Richhariya"),
    ("CSE", 5, "15243106"): ("Dr. Smita Parte", "Dr. Lalita Agrawal"),
    ("CSE", 5, "15243107"): ("Dr. Manish Dixit", "Dr. Saurabh Agarwal"),
    ("CSE", 5, "15243108"): ("Amit Kumar Manjhvar", "Jaimala Jha"),
    ("CSE", 5, "15243109"): ("Amit Kumar Manjhvar", "Dr. Ranjeet Kumar Singh"),
    ("CSE", 5, "15243110"): ("Dr. Khushboo Agarwal", "Dr. R. K. Gupta"),
    ("CSE", 5, "CSE5-MWS"): ("Amit Kumar Manjhvar", "Mona Pandey Sharma"),

    # CSE Sem 7
    ("CSE", 7, "3150701"): ("Dr. R. K. Gupta", "Dr. Manish Dixit"),
    ("CSE", 7, "3150702"): ("Dr. Khushboo Agarwal", "Jaimala Jha"),
    ("CSE", 7, "3150703"): ("Dr. Pooja Mishra", "Dr. Lalita Agrawal"),
    ("CSE", 7, "1000008"): ("Dr. Ranjeet Kumar Singh", "Mona Pandey Sharma"),
    ("CSE", 7, "CSE7-MH"): ("Dr. Kirti Raj Bhatele", "Dr. Praphula Kumar Jain"),
    ("CSE", 7, "CSE7-CPS"): ("Manisha Pathak", "Yamini Richhariya"),
    ("CSE", 7, "CSE7-PSC"): ("Dr. Manish Dixit", "Dr. R. K. Gupta"),
    ("CSE", 7, "CSE7-INT"): ("Dr. Khushboo Agarwal", "Amit Kumar Manjhvar"),

    # CSD Sem 1 (Coordinator: Dr. Praphula Kumar Jain)
    ("CSD", 1, "29261101"): ("Jigyasa Mishra", "Arti Ahirwar"),
    ("CSD", 1, "29261102"): ("Dr. Rohit Agrawal", "Dr. Ashish Tomar"),
    ("CSD", 1, "29261103"): ("Dr. Devesh Kumar Lal", "Dr. Rahul Dubey"),
    ("CSD", 1, "29261104"): ("Dr. Nishant Jain", "Dr. Manojeet Roy"),
    ("CSD", 1, "29261105"): ("Dr. Kuldeep Narayan Tripathi", "Dr. Kuldeep Narayan Tripathi"),
    ("CSD", 1, "29261106"): ("Dr. Rohit Agrawal", "Dr. Ashish Tomar"),
    ("CSD", 1, "29261107"): ("Jigyasa Mishra", "Arti Ahirwar"),
    ("CSD", 1, "29261110"): ("Dr. Praphula Kumar Jain", "Dr. Praphula Kumar Jain"),
    ("CSD", 1, "29261108"): ("Dr. Praphula Kumar Jain", "Jigyasa Mishra"),
    ("CSD", 1, "29261109"): ("Arti Ahirwar", "Dr. Nishant Jain"),
    ("CSD", 1, "CSD1-MWS"): ("Dr. Mahesh Parmar", "Dr. Praphula Kumar Jain"),

    # CSD Sem 3 (Coordinator: Dr. Gagandeep Kaur)
    ("CSD", 3, "29252101"): ("Dr. Kuldeep Narayan Tripathi", "Dr. Manojeet Roy"),
    ("CSD", 3, "29252102"): ("Dr. Gagandeep Kaur", "Dr. Gagandeep Kaur"),
    ("CSD", 3, "29252103"): ("Dr. Mahesh Parmar", "Jigyasa Mishra"),
    ("CSD", 3, "29252104"): ("Arti Ahirwar", "Dr. Ashish Tomar"),
    ("CSD", 3, "29252105"): ("Dr. Rohit Agrawal", "Dr. Nishant Jain"),
    ("CSD", 3, "29252112"): ("Dr. Rahul Dubey", "Dr. Rahul Dubey"),
    ("CSD", 3, "29252106"): ("Dr. Gagandeep Kaur", "Dr. Gagandeep Kaur"),
    ("CSD", 3, "29252107"): ("Dr. Rohit Agrawal", "Dr. Nishant Jain"),
    ("CSD", 3, "29252108"): ("Arti Ahirwar", "Dr. Ashish Tomar"),
    ("CSD", 3, "29252109"): ("Dr. Gagandeep Kaur", "Dr. Rohit Agrawal"),
    ("CSD", 3, "29252110"): ("Dr. Mahesh Parmar", "Dr. Manojeet Roy"),
    ("CSD", 3, "29252111"): ("Jigyasa Mishra", "Arti Ahirwar"),
    ("CSD", 3, "CSD3-NEC"): ("Dr. Kuldeep Narayan Tripathi", "Dr. Rahul Dubey"),

    # CSD Sem 5 (Coordinator: Dr. Devesh Kumar Lal)
    ("CSD", 5, "29243101"): ("Dr. Manojeet Roy", "Dr. Manojeet Roy"),
    ("CSD", 5, "29243102"): ("Dr. Devesh Kumar Lal", "Dr. Devesh Kumar Lal"),
    ("CSD", 5, "29243103"): ("Dr. Mahesh Parmar", "Dr. Gagandeep Kaur"),
    ("CSD", 5, "29243104"): ("Dr. Rahul Dubey", "Dr. Ashish Tomar"),
    ("CSD", 5, "29243105"): ("Dr. Rohit Agrawal", "Jigyasa Mishra"),
    ("CSD", 5, "29243111"): ("Dr. Nishant Jain", "Arti Ahirwar"),
    ("CSD", 5, "29243106"): ("Dr. Devesh Kumar Lal", "Dr. Devesh Kumar Lal"),
    ("CSD", 5, "29243107"): ("Dr. Mahesh Parmar", "Dr. Gagandeep Kaur"),
    ("CSD", 5, "29243108"): ("Dr. Ashish Tomar", "Dr. Rahul Dubey"),
    ("CSD", 5, "29243109"): ("Dr. Devesh Kumar Lal", "Dr. Manojeet Roy"),
    ("CSD", 5, "29243110"): ("Dr. Rohit Agrawal", "Dr. Nishant Jain"),
    ("CSD", 5, "CSD5-MWS"): ("Dr. Devesh Kumar Lal", "Dr. Kuldeep Narayan Tripathi"),

    # CSD Sem 7
    ("CSD", 7, "CSD7-DE2"): ("Dr. Mahesh Parmar", "Dr. Devesh Kumar Lal"),
    ("CSD", 7, "CSD7-DE3"): ("Dr. Kuldeep Narayan Tripathi", "Dr. Rahul Dubey"),
    ("CSD", 7, "CSD7-OC2"): ("Dr. Nishant Jain", "Dr. Manojeet Roy"),
    ("CSD", 7, "1000008"): ("Jigyasa Mishra", "Arti Ahirwar"),
    ("CSD", 7, "CSD7-MH"): ("Dr. Ashish Tomar", "Dr. Rohit Agrawal"),
    ("CSD", 7, "CSD7-CPS"): ("Dr. Rahul Dubey", "Dr. Gagandeep Kaur"),
    ("CSD", 7, "CSD7-PSC"): ("Dr. Devesh Kumar Lal", "Dr. Mahesh Parmar"),
    ("CSD", 7, "CSD7-INT"): ("Dr. Kuldeep Narayan Tripathi", "Dr. Nishant Jain"),
}


@transaction.atomic
def seed_recommended_mappings() -> int:
    """
    Populates the recommended faculty-to-subject-section mappings (TimetableEntry)
    across all 16 CSE & CSD batches. Does NOT generate or publish ScheduleSlots.
    """
    teacher_map = {t.name: t for t in Teacher.objects.all()}
    subject_map = {
        (s.branch.name, s.semester_id, s.code): s
        for s in Subject.objects.select_related("branch").all()
        if s.branch
    }

    created_entries = 0
    for (br_code, sem, code), (t_a_name, t_b_name) in TEACHING_ASSIGNMENTS.items():
        subj = subject_map.get((br_code, sem, code))
        if not subj:
            continue
        for sec, t_name in (("A", t_a_name), ("B", t_b_name)):
            teacher = teacher_map.get(t_name)
            if not teacher:
                continue
            _, created = TimetableEntry.objects.update_or_create(
                branch=br_code,
                semester=sem,
                section=sec,
                subject=subj,
                batch="ALL",
                defaults={
                    "teacher": teacher,
                    "room": None,
                    "weekly_hours": subj.weekly_lectures,
                },
            )
            if created:
                created_entries += 1
    return created_entries


@transaction.atomic
def seed_all(reset: bool = False, include_mappings: bool = False):
    if reset:
        ScheduleSlot.objects.all().delete()
        TimetableEntry.objects.all().delete()
        Subject.objects.all().delete()
        Teacher.objects.all().delete()
        Room.objects.all().delete()
        Branch.objects.all().delete()
        Program.objects.all().delete()

    # 1. Schedule Settings
    settings_obj = ScheduleSettings.get_solo()
    settings_obj.session_name = "July–December 2026 (Odd Semester)"
    settings_obj.save()

    # 2. Programs & Branches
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

    # 3. Rooms (15 Total: 8 Theory, 7 Lab)
    room_map = {}
    for room_name, room_type, capacity in ROOMS_DATA:
        rm, _ = Room.objects.update_or_create(
            room_name=room_name,
            defaults={"room_type": room_type, "capacity": capacity},
        )
        room_map[room_name] = rm

    # 4. Faculty Directory (26 Total: 11 CSD + 15 CSE)
    for name, designation, dept, phone in FACULTY_DATA:
        Teacher.objects.update_or_create(
            name=name,
            defaults={
                "designation": designation,
                "department": dept,
                "phone": phone,
                "max_hours_per_day": 5,
            },
        )

    # 5. Subjects Catalog (July–Dec 2026 Odd Semesters)
    for br_code, sem, code, name, short_code, stype, hrs, pref_room_name in SUBJECTS_DATA:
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
                "preferred_room": pref_room,
            },
        )

    # 6. Optional Faculty-to-Subject-Section Assignments (never auto-generates ScheduleSlots)
    created_entries = seed_recommended_mappings() if include_mappings else 0

    # 7. RBAC: teacher_role Group & Coordinator / Admin Accounts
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
    print(f"Mappings:  {TimetableEntry.objects.count()} (new this run: {created_entries})")
    print(f"Published: {ScheduleSlot.objects.count()} slots (Teacher-initiated generation required)")
    print("Login Accounts (Group: teacher_role): username='teacher' / username='admin'")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed MITS Gwalior Timetable Database")
    parser.add_argument("--reset", action="store_true", help="Wipe timetable tables before seeding master data")
    parser.add_argument("--with-mappings", action="store_true", help="Also populate recommended 16-batch faculty-subject mappings (still requires teacher to generate)")
    args = parser.parse_args()
    seed_all(reset=args.reset, include_mappings=args.with_mappings)
