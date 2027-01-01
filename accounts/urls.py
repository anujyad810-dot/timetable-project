from django.urls import path
from . import views

urlpatterns = [
    path("", views.splash_page, name="home"),
    path("role-select/", views.role_select_page, name="role_select_page"),
    path("select-role/<str:role>/", views.select_role, name="select_role"),
    path("teacher/login/", views.teacher_login, name="teacher_login"),
    path("teacher/logout/", views.teacher_logout, name="teacher_logout"),
    path("program/select/", views.program_select, name="program_select"),
    path("teacher/input/", views.teacher_input, name="teacher_input"),
    path("teacher/template/<str:template_key>/", views.download_teacher_template, name="download_teacher_template"),
    path("teacher/preview/", views.teacher_preview, name="teacher_preview"),
    path("generate/", views.generate_timetable, name="generate_timetable"),
    path("timetable/", views.timetable_view, name="timetable_view"),
    path("download-pdf/", views.download_timetable_pdf, name="download_pdf"),
    # Faculty / Coordinator Admin Panel
    path("admin-panel/", views.admin_panel, name="admin_panel"),
    path("admin-panel/teachers/save/", views.admin_teacher_save, name="admin_teacher_save"),
    path("admin-panel/teachers/delete/<int:pk>/", views.admin_teacher_delete, name="admin_teacher_delete"),
    path("admin-panel/rooms/save/", views.admin_room_save, name="admin_room_save"),
    path("admin-panel/rooms/delete/<int:pk>/", views.admin_room_delete, name="admin_room_delete"),
    path("admin-panel/branches/save/", views.admin_branch_save, name="admin_branch_save"),
    path("admin-panel/branches/delete/<int:pk>/", views.admin_branch_delete, name="admin_branch_delete"),
    path("admin-panel/subjects/save/", views.admin_subject_save, name="admin_subject_save"),
    path("admin-panel/subjects/delete/<int:pk>/", views.admin_subject_delete, name="admin_subject_delete"),
    path("admin-panel/assignments/save/", views.admin_assignment_save, name="admin_assignment_save"),
    path("admin-panel/assignments/delete/<int:pk>/", views.admin_assignment_delete, name="admin_assignment_delete"),
    # Versioned Rule Engine & Bulk Excel/CSV Import
    path("admin-panel/rules/policy/save/", views.admin_policy_save, name="admin_policy_save"),
    path("admin-panel/rules/save/", views.admin_rule_save, name="admin_rule_save"),
    path("admin-panel/rules/delete/<int:pk>/", views.admin_rule_delete, name="admin_rule_delete"),
    path("admin-panel/import/", views.admin_import_excel, name="admin_import_excel"),
    path("admin-panel/import/template/", views.admin_download_template, name="admin_download_template"),
    path("admin-panel/import/errors/", views.admin_download_import_errors, name="admin_download_import_errors"),
]
