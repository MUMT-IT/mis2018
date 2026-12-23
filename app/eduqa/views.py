# -*- coding:utf-8 -*-
import io
import time
from uuid import uuid4
from collections import defaultdict

import pandas as pd
import json

import arrow
from psycopg2.extras import DateTimeRange
from flask import render_template, request, flash, redirect, url_for, session, jsonify, make_response, send_file, abort
from flask_login import current_user, login_required
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT, TA_CENTER
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Image, TableStyle, Table, KeepTogether, Spacer
from reportlab.pdfbase.ttfonts import TTFont
from sqlalchemy.orm import make_transient, selectinload, joinedload
from sqlalchemy import extract, or_, func

from . import eduqa_bp as edu
from app.eduqa.forms import *
from app.room_scheduler.models import EventCategory
from app.staff.models import StaffAccount, StaffPersonalInfo, StaffAcademicPositionRecord
from app.roles import education_permission
from app.dynamic_forms.forms import create_assignment_form
from app.dynamic_forms.models import (DynamicForm, DynamicFormAssignment,
                                      DynamicFormVersion, DynamicFormSubmission,
                                      DynamicFormAnswer)
from app.dynamic_forms.scoring import score_is_in_range
from app.eduqa.student_evidence import get_or_create_student_evidence

from pytz import timezone

localtz = timezone('Asia/Bangkok')


def is_datetime_valid(start, end):
    if start is None or end is None:
        return True
    if start > end:
        flash(u'วันเริ่มกิจกรรมมาหลังวันสิ้นสุดกิจกรรมโปรดแก้ไขข้อมูล', 'warning')
        return False
    elif start == end:
        flash(u'เวลาในกิจกรรมการสอนเป็นศูนย์ชั่วโมง กรุณาตรวจสอบข้อมูล', 'warning')
        return False
    else:
        return True


def instructor_total_hours(instructor, course_id):
    total_seconds = 0
    for teaching_session in instructor.sessions.filter_by(course_id=course_id):
        detail = EduQACourseSessionDetail.query.filter_by(
            session_id=teaching_session.id, staff_id=instructor.account.id
        ).first()
        factor = detail.factor if detail and detail.factor else 1
        total_seconds += teaching_session.total_seconds * factor
    return u'{} ชม. {} นาที'.format(total_seconds // 3600, (total_seconds // 60) % 60)


@edu.route('/qa/')
def index():
    return render_template('eduqa/QA/index.html')


@edu.route('/qa/mtc/criteria1')
@login_required
def criteria1_index():
    return render_template('eduqa/QA/mtc/criteria1.html')


# TODO(student-outcome): Support multiple evaluation results for each student.
# TODO(student-outcome): Record repeated evaluation results and provide browsable
# attempt history for students who fail an evaluation.
# TODO(student-outcome): Add a dashboard summarizing each student's performance
# for each skill.
@edu.route('/qa/student-outcome-monitoring')
@login_required
def student_outcome_monitoring():
    programs = EduQAProgram.query.order_by(EduQAProgram.name.asc()).all()
    return render_template('eduqa/QA/staff/student_outcome_monitoring.html',
                           programs=programs)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/plos')
@login_required
def student_outcome_monitoring_plos(revision_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    plos = EduQAPLO.query.filter_by(revision_id=revision.id).order_by(
        EduQAPLO.number.asc(), EduQAPLO.id.asc()).all()
    skills = EduQASkill.query.filter_by(revision_id=revision.id).order_by(
        EduQASkill.code.asc(), EduQASkill.id.asc()).all()
    plo_course_counts = {
        plo.id: len({clo.course_id for clo in plo.clos.all()})
        for plo in plos
    }
    yearly_outcomes = EduQAYearLearningOutcome.query.filter_by(
        revision_id=revision.id).order_by(
        EduQAYearLearningOutcome.year_level.asc(),
        EduQAYearLearningOutcome.number.asc(),
        EduQAYearLearningOutcome.id.asc()).all()
    total_courses = revision.courses.count()
    return render_template('eduqa/QA/staff/student_outcome_monitoring_plos.html',
                           revision=revision, plos=plos,
                           yearly_outcomes=yearly_outcomes,
                           plo_course_counts=plo_course_counts,
                           total_courses=total_courses,
                           skills=skills)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/yearly-outcomes')
@login_required
def manage_student_outcome_yearly_outcomes(revision_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    yearly_outcomes = EduQAYearLearningOutcome.query.filter_by(
        revision_id=revision.id).order_by(
        EduQAYearLearningOutcome.year_level.asc(),
        EduQAYearLearningOutcome.number.asc(),
        EduQAYearLearningOutcome.id.asc()).all()
    return render_template('eduqa/QA/staff/student_outcome_yearly_outcomes.html',
                           revision=revision, yearly_outcomes=yearly_outcomes)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/yearly-outcomes/add',
           methods=['GET', 'POST'])
@login_required
def add_student_outcome_yearly_outcome(revision_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    OutcomeForm = create_year_learning_outcome_form(revision.id)
    form = OutcomeForm()
    if form.validate_on_submit():
        year_level = int(form.year_level.data)
        latest_number = db.session.query(func.max(EduQAYearLearningOutcome.number)).filter_by(
            revision_id=revision.id,
            year_level=year_level,
        ).scalar()
        yearly_outcome = EduQAYearLearningOutcome(
            revision_id=revision.id,
            year_level=year_level,
            number=(latest_number or 0) + 1,
        )
        form.populate_obj(yearly_outcome)
        yearly_outcome.year_level = year_level
        db.session.add(yearly_outcome)
        db.session.commit()
        flash(u'บันทึกผลลัพธ์การเรียนรู้รายปีเรียบร้อย', 'success')
        return redirect(url_for('eduqa.student_outcome_monitoring_plos',
                                revision_id=revision.id))
    return render_template('eduqa/QA/staff/student_outcome_yearly_outcome_edit.html',
                           form=form, revision=revision)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/yearly-outcomes/<int:yearly_outcome_id>/edit',
           methods=['GET', 'POST'])
@login_required
def edit_student_outcome_yearly_outcome(revision_id, yearly_outcome_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    yearly_outcome = EduQAYearLearningOutcome.query.filter_by(
        id=yearly_outcome_id, revision_id=revision.id).first_or_404()
    OutcomeForm = create_year_learning_outcome_form(revision.id)
    form = OutcomeForm(obj=yearly_outcome)
    if form.validate_on_submit():
        form.populate_obj(yearly_outcome)
        yearly_outcome.year_level = int(form.year_level.data)
        db.session.add(yearly_outcome)
        db.session.commit()
        flash(u'บันทึกผลลัพธ์การเรียนรู้รายปีเรียบร้อย', 'success')
        return redirect(url_for('eduqa.manage_student_outcome_yearly_outcomes',
                                revision_id=revision.id))
    return render_template('eduqa/QA/staff/student_outcome_yearly_outcome_edit.html',
                           form=form, revision=revision, yearly_outcome=yearly_outcome)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/yearly-outcomes/<int:yearly_outcome_id>/dashboard')
@login_required
def student_outcome_yearly_outcome_dashboard(revision_id, yearly_outcome_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    yearly_outcome = EduQAYearLearningOutcome.query.filter_by(
        id=yearly_outcome_id, revision_id=revision.id).first_or_404()
    skills = sorted(
        yearly_outcome.skills, key=lambda skill: (skill.code or '', skill.id))

    academic_years = sorted({
        clo.course.academic_year for skill in skills for clo in skill.clos
        if clo.course.academic_year
    }, reverse=True)
    requested_academic_year = request.args.get('academic_year', '').strip()
    if requested_academic_year and requested_academic_year not in academic_years:
        abort(404)
    academic_year = (requested_academic_year or
                     (academic_years[0] if academic_years else None))

    course_ids = {
        clo.course_id for skill in skills for clo in skill.clos
        if clo.course_id is not None
        and clo.course.academic_year == academic_year
    }
    enrollments = []
    if course_ids:
        enrollments = EduQAEnrollment.query.filter(
            EduQAEnrollment.course_id.in_(list(course_ids))
        ).all()
    student_ids_by_course = defaultdict(set)
    course_ids_by_student = defaultdict(set)
    for enrollment in enrollments:
        student_ids_by_course[enrollment.course_id].add(enrollment.student_id)
        course_ids_by_student[enrollment.student_id].add(enrollment.course_id)

    evidence = [item for skill in skills for item in skill.evidence]
    evidence_ids = [item.id for item in evidence]
    student_evidence = []
    if evidence_ids:
        student_evidence = EduQAStudentSkillEvidence.query.filter(
            EduQAStudentSkillEvidence.evidence_id.in_(evidence_ids)
        ).all()
    endorsed_by_evidence_and_student = defaultdict(bool)
    for record in student_evidence:
        if record.endorsed:
            endorsed_by_evidence_and_student[
                (record.evidence_id, record.student_id)] = True

    skill_stats = []
    for skill in skills:
        skill_course_ids = {clo.course_id for clo in skill.clos
                            if clo.course_id is not None
                            and clo.course.academic_year == academic_year}
        skill_student_ids = set().union(*(
            student_ids_by_course[course_id]
            for course_id in skill_course_ids
        )) if skill_course_ids else set()
        applicable_evidence = [
            item for item in skill.evidence
            if item.clo.course.academic_year == academic_year
        ]
        passing_count = 0
        partial_count = 0
        not_passing_count = 0
        for student_id in skill_student_ids:
            expected_evidence = [
                item for item in applicable_evidence
                if item.clo.course_id in course_ids_by_student[student_id]
            ]
            endorsed_count = sum(
                1 for item in expected_evidence
                if endorsed_by_evidence_and_student[(item.id, student_id)]
            )
            if expected_evidence and endorsed_count == len(expected_evidence):
                passing_count += 1
            elif endorsed_count:
                partial_count += 1
            else:
                not_passing_count += 1
        total_students = len(skill_student_ids)
        skill_stats.append({
            'skill': skill,
            'course_count': len(skill_course_ids),
            'evidence_count': len(applicable_evidence),
            'total_students': total_students,
            'passing_count': passing_count,
            'partial_count': partial_count,
            'not_passing_count': not_passing_count,
            'passing_percent': (
                passing_count / total_students * 100 if total_students else 0),
            'partial_percent': (
                partial_count / total_students * 100 if total_students else 0),
        })

    return render_template(
        'eduqa/QA/staff/student_outcome_yearly_outcome_dashboard.html',
        revision=revision, yearly_outcome=yearly_outcome,
        skill_stats=skill_stats, academic_years=academic_years,
        academic_year=academic_year,
        total_student_skill_results=sum(
            stat['total_students'] for stat in skill_stats),
        total_passing=sum(stat['passing_count'] for stat in skill_stats),
        total_partial=sum(stat['partial_count'] for stat in skill_stats),
        total_not_passing=sum(
            stat['not_passing_count'] for stat in skill_stats))


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills')
@login_required
def manage_student_outcome_skills(revision_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skills = EduQASkill.query.filter_by(revision_id=revision.id).order_by(
        EduQASkill.code.asc(), EduQASkill.id.asc()).all()
    return render_template('eduqa/QA/staff/student_outcome_skills.html',
                           revision=revision, skills=skills)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>')
@login_required
def view_student_outcome_skill(revision_id, skill_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    ylos = sorted(skill.ylos, key=lambda ylo: (ylo.year_level, ylo.number, ylo.id))
    clos = sorted(
        skill.clos,
        key=lambda clo: (clo.course.en_code or '', clo.number or 0, clo.id),
    )
    academic_years = sorted({
        clo.course.academic_year for clo in clos
        if clo.course.academic_year
    }, reverse=True)
    return render_template('eduqa/QA/staff/student_outcome_skill.html',
                           revision=revision, skill=skill,
                           ylos=ylos, clos=clos,
                           academic_years=academic_years)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/students')
@login_required
def student_outcome_skill_students(revision_id, skill_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(
        id=skill_id, revision_id=revision.id).first_or_404()
    academic_year = request.args.get('academic_year', '').strip()
    related_courses = {
        clo.course.id: clo.course for clo in skill.clos
        if clo.course.academic_year == academic_year
    }
    if not academic_year or not related_courses:
        abort(404)

    enrollments = EduQAEnrollment.query.options(
        joinedload(EduQAEnrollment.student),
        joinedload(EduQAEnrollment.course),
    ).filter(
        EduQAEnrollment.course_id.in_(list(related_courses))
    ).join(EduQAStudent).order_by(
        EduQAStudent.student_id.asc(), EduQAEnrollment.course_id.asc()
    ).all()
    students_by_id = {}
    student_ids_by_course = defaultdict(set)
    for enrollment in enrollments:
        student_ids_by_course[enrollment.course_id].add(enrollment.student_id)
        entry = students_by_id.setdefault(enrollment.student_id, {
            'student': enrollment.student,
            'courses': [],
        })
        if enrollment.course not in entry['courses']:
            entry['courses'].append(enrollment.course)
    for entry in students_by_id.values():
        entry['courses'].sort(key=lambda course: (
            course.en_code or '', course.semester or '', course.id))

    student_rows = list(students_by_id.values())
    related_clo_ids = {
        clo.id for clo in skill.clos
        if clo.course.academic_year == academic_year
    }
    related_evidence = [
        evidence for evidence in skill.evidence
        if evidence.clo_id in related_clo_ids
    ]
    student_evidence_records = []
    if related_evidence and students_by_id:
        student_evidence_records = EduQAStudentSkillEvidence.query.options(
            joinedload(EduQAStudentSkillEvidence.evidence)
            .joinedload(EduQASkillEvidence.clo)
            .joinedload(EduQACourseLearningOutcome.course)
        ).filter(
            EduQAStudentSkillEvidence.evidence_id.in_([
                evidence.id for evidence in related_evidence
            ]),
            EduQAStudentSkillEvidence.student_id.in_(list(students_by_id)),
        ).all()
        student_evidence_records = [
            record for record in student_evidence_records
            if record.student_id in student_ids_by_course[
                record.evidence.clo.course_id]
        ]

    student_evidence_by_id = {
        record.id: record for record in student_evidence_records
    }
    latest_submission_by_student = {}
    latest_by_evaluation_student = {}
    submissions = []
    if student_evidence_by_id:
        submissions = DynamicFormSubmission.query.options(
            selectinload(DynamicFormSubmission.answers)
            .joinedload(DynamicFormAnswer.field),
            joinedload(DynamicFormSubmission.version)
            .joinedload(DynamicFormVersion.form),
        ).filter(
            DynamicFormSubmission.subject_type == 'eduqa_student_skill_evidence',
            DynamicFormSubmission.subject_id.in_(list(student_evidence_by_id)),
        ).order_by(
            DynamicFormSubmission.submitted_at.desc(),
            DynamicFormSubmission.id.desc(),
        ).all()
        for submission in submissions:
            record = student_evidence_by_id[submission.subject_id]
            latest_submission_by_student.setdefault(record.student_id, {
                'submission': submission,
                'student_evidence': record,
            })
            latest_by_evaluation_student.setdefault(
                (record.evidence_id, submission.version_id, record.student_id),
                submission)

    for row in student_rows:
        row['latest'] = latest_submission_by_student.get(row['student'].id)
        row['passed'] = (
            row['latest']['student_evidence'].effective_passed(
                row['latest']['submission']) if row['latest'] else None)

    evaluated_count = len(latest_submission_by_student)
    evidence_by_id = {evidence.id: evidence for evidence in related_evidence}
    assignments = []
    if evidence_by_id:
        assignments = DynamicFormAssignment.query.options(
            joinedload(DynamicFormAssignment.version)
            .joinedload(DynamicFormVersion.form)
        ).filter(
            DynamicFormAssignment.subject_type == 'eduqa_skill_evidence',
            DynamicFormAssignment.subject_id.in_(list(evidence_by_id)),
        ).all()

    evaluation_stats_by_key = {}
    for assignment in assignments:
        evidence = evidence_by_id[assignment.subject_id]
        key = (evidence.id, assignment.version_id)
        evaluation_stats_by_key.setdefault(key, {
            'evidence': evidence,
            'version': assignment.version,
            'submissions': [],
            'total_students': len(student_ids_by_course[evidence.clo.course_id]),
        })
    for (evidence_id, version_id, _student_id), submission in \
            latest_by_evaluation_student.items():
        key = (evidence_id, version_id)
        evidence = evidence_by_id[evidence_id]
        stat = evaluation_stats_by_key.setdefault(key, {
            'evidence': evidence,
            'version': submission.version,
            'submissions': [],
            'total_students': len(student_ids_by_course[evidence.clo.course_id]),
        })
        stat['submissions'].append(submission)

    evaluation_stats = []
    for stat in evaluation_stats_by_key.values():
        scored = [submission for submission in stat['submissions']
                  if submission.maximum_score]
        stat['evaluated_count'] = len(stat['submissions'])
        stat['waiting_count'] = max(
            stat['total_students'] - stat['evaluated_count'], 0)
        stat['average_score'] = (
            sum(submission.weighted_score for submission in scored) /
            len(scored) if scored else None)
        stat['average_maximum'] = (
            sum(submission.maximum_score for submission in scored) /
            len(scored) if scored else None)
        decisions = [student_evidence_by_id[submission.subject_id].effective_passed(
            submission) for submission in stat['submissions']]
        classified = [decision for decision in decisions if decision is not None]
        stat['passing_percentage'] = stat['version'].passing_percentage
        stat['passed_count'] = sum(
            1 for decision in classified if decision)
        stat['failed_count'] = len(classified) - stat['passed_count']
        stat['pass_rate'] = (
            stat['passed_count'] / len(classified) * 100
            if classified else None)
        stat['completion_percent'] = (
            min(stat['evaluated_count'] / stat['total_students'] * 100, 100)
            if stat['total_students'] else 0)
        evaluation_stats.append(stat)
    evaluation_stats.sort(key=lambda stat: (
        stat['evidence'].clo.course.en_code or '',
        stat['evidence'].title or '', stat['version'].form.name or ''))

    status_filter = request.args.get('status', '').strip()
    if status_filter not in ('passed', 'failed'):
        status_filter = ''
    filtered_student_rows = student_rows
    if status_filter:
        expected_passed = status_filter == 'passed'
        filtered_student_rows = [
            row for row in student_rows
            if row['latest'] and
            row['passed'] is expected_passed
        ]

    return render_template(
        'eduqa/QA/staff/student_outcome_skill_students.html',
        revision=revision, skill=skill, academic_year=academic_year,
        student_rows=student_rows, evaluated_count=evaluated_count,
        filtered_student_rows=filtered_student_rows,
        status_filter=status_filter,
        evaluation_stats=evaluation_stats)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/students/evaluations/<int:evidence_id>/<int:version_id>/download')
@login_required
def download_student_outcome_evaluation_scores(revision_id, skill_id, evidence_id, version_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(
        id=skill_id, revision_id=revision.id).first_or_404()
    academic_year = request.args.get('academic_year', '').strip()
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id).first_or_404()
    if (not academic_year or evidence.clo.course.academic_year != academic_year):
        abort(404)
    version = DynamicFormVersion.query.filter_by(id=version_id).first_or_404()
    assignment = DynamicFormAssignment.query.filter_by(
        subject_type='eduqa_skill_evidence', subject_id=evidence.id,
        version_id=version.id).first()
    if not assignment:
        abort(404)

    output = io.BytesIO()
    bundle_item = EduQAEvaluationBundleItem.query.filter_by(
        assignment_id=assignment.id).first()
    if bundle_item:
        bundle = EduQAEvaluationBundle.query.get_or_404(bundle_item.bundle_id)
        sections = _evaluation_bundle_sections(bundle)
        section_assignments = {item.id: (item, section_evidence)
                               for item, section_evidence in sections}
        enrollments = EduQAEnrollment.query.options(
            joinedload(EduQAEnrollment.student)
        ).filter_by(course_id=bundle.course_id).join(EduQAStudent).order_by(
            EduQAStudent.student_id.asc()).all()
        evidence_ids = {section_evidence.id for _, section_evidence in sections}
        records = EduQAStudentSkillEvidence.query.filter(
            EduQAStudentSkillEvidence.evidence_id.in_(evidence_ids),
            EduQAStudentSkillEvidence.student_id.in_(
                [enrollment.student_id for enrollment in enrollments]),
        ).all()
        record_by_id = {record.id: record for record in records}
        record_by_student_evidence = {
            (record.student_id, record.evidence_id): record for record in records
        }
        sessions = EduQAEvaluationSession.query.options(
            selectinload(EduQAEvaluationSession.results)
            .joinedload(EduQAEvaluationSessionResult.submission)
            .selectinload(DynamicFormSubmission.answers)
            .joinedload(DynamicFormAnswer.field)
        ).filter_by(bundle_id=bundle.id).order_by(
            EduQAEvaluationSession.created_at.desc(),
            EduQAEvaluationSession.id.desc()).all()
        submission_by_session_assignment = {}
        # The evidence record owns the student identity for a submission. Use
        # it as the row key instead of trusting the session's student_id, so a
        # mismatched or legacy session cannot put a score on another student.
        for session_item in sessions:
            for result in session_item.results:
                submission = result.submission
                record = record_by_id.get(submission.subject_id) if submission else None
                if not record:
                    continue
                assignment_match = next((assignment_item for assignment_item, section_evidence
                                         in sections
                                         if section_evidence.id == record.evidence_id
                                         and assignment_item.version_id == submission.version_id), None)
                if assignment_match:
                    key = (record.student_id, assignment_match.id)
                    current = submission_by_session_assignment.get(key)
                    if current is None or submission.weighted_score > current.weighted_score:
                        submission_by_session_assignment[key] = submission

        total_rows = []
        for enrollment in enrollments:
            total_score = 0
            total_maximum = 0
            has_score = False
            for assignment_item, _section_evidence in sections:
                submission = submission_by_session_assignment.get(
                    (enrollment.student_id, assignment_item.id))
                if submission:
                    total_score += submission.weighted_score
                    total_maximum += submission.maximum_score
                    has_score = True
            total_rows.append({
                'รหัสนักศึกษา': enrollment.student.student_id,
                'ชื่อ-นามสกุล': f'{enrollment.student.th_title or ""}{enrollment.student.th_name or ""}',
                'คะแนนรวม': total_score if has_score else None,
                'คะแนนเต็มรวม': total_maximum if has_score else None,
            })

        with pd.ExcelWriter(output, engine='xlsxwriter') as writer:
            for assignment_item, section_evidence in sections:
                sheet_name = f'{section_evidence.skill.code}_{assignment_item.version.form.name}'[:31]
                # Excel sheet names must not contain these characters and must be unique.
                for char in '[]:*?/\\':
                    sheet_name = sheet_name.replace(char, '_')
                base_name = sheet_name or f'Form_{assignment_item.id}'
                sheet_name = base_name
                suffix = 2
                while sheet_name in writer.sheets or sheet_name == 'คะแนนรวม':
                    tail = f'_{suffix}'
                    sheet_name = f'{base_name[:31-len(tail)]}{tail}'
                    suffix += 1
                form_rows = []
                for enrollment in enrollments:
                    submission = submission_by_session_assignment.get(
                        (enrollment.student_id, assignment_item.id))
                    form_rows.append({
                        'รหัสนักศึกษา': enrollment.student.student_id,
                        'ชื่อ-นามสกุล': f'{enrollment.student.th_title or ""}{enrollment.student.th_name or ""}',
                        'คะแนน': submission.weighted_score if submission else None,
                        'คะแนนเต็ม': submission.maximum_score if submission else None,
                    })
                pd.DataFrame(form_rows).to_excel(writer, sheet_name=sheet_name, index=False)
            pd.DataFrame(total_rows).to_excel(writer, sheet_name='คะแนนรวม', index=False)
    else:
        enrollments = EduQAEnrollment.query.options(
            joinedload(EduQAEnrollment.student)
        ).filter_by(course_id=evidence.clo.course_id).join(EduQAStudent).order_by(
            EduQAStudent.student_id.asc()).all()
        student_evidence = {
            record.student_id: record
            for record in EduQAStudentSkillEvidence.query.filter_by(
                evidence_id=evidence.id).filter(
                    EduQAStudentSkillEvidence.student_id.in_(
                        [enrollment.student_id for enrollment in enrollments])).all()
        }
        submissions = DynamicFormSubmission.query.options(
            selectinload(DynamicFormSubmission.answers).joinedload(DynamicFormAnswer.field)
        ).filter(
            DynamicFormSubmission.version_id == version.id,
            DynamicFormSubmission.subject_type == 'eduqa_student_skill_evidence',
            DynamicFormSubmission.subject_id.in_([record.id for record in student_evidence.values()]),
        ).order_by(DynamicFormSubmission.submitted_at.desc(),
                   DynamicFormSubmission.id.desc()).all() if student_evidence else []
        latest_by_record = {}
        for submission in submissions:
            current = latest_by_record.get(submission.subject_id)
            if current is None or submission.weighted_score > current.weighted_score:
                latest_by_record[submission.subject_id] = submission
        rows = []
        for enrollment in enrollments:
            record = student_evidence.get(enrollment.student_id)
            submission = latest_by_record.get(record.id) if record else None
            rows.append({
                'รหัสนักศึกษา': enrollment.student.student_id,
                'ชื่อ-นามสกุล': f'{enrollment.student.th_title or ""}{enrollment.student.th_name or ""}',
                'คะแนน': submission.weighted_score if submission else None,
                'คะแนนเต็ม': submission.maximum_score if submission else None,
            })
        with pd.ExcelWriter(output, engine='xlsxwriter') as writer:
            sheet_name = version.form.name[:31]
            if sheet_name == 'คะแนนรวม':
                sheet_name = 'แบบประเมิน'
            for char in '[]:*?/\\':
                sheet_name = sheet_name.replace(char, '_')
            pd.DataFrame(rows).to_excel(writer, sheet_name=sheet_name or 'แบบประเมิน', index=False)
            pd.DataFrame([{
                'รหัสนักศึกษา': row['รหัสนักศึกษา'],
                'ชื่อ-นามสกุล': row['ชื่อ-นามสกุล'],
                'คะแนนรวม': row['คะแนน'],
                'คะแนนเต็มรวม': row['คะแนนเต็ม'],
            } for row in rows]).to_excel(writer, sheet_name='คะแนนรวม', index=False)
    output.seek(0)
    filename = f'{evidence.clo.course.en_code}_{evidence.id}_v{version.version}_scores.xlsx'
    return send_file(output, download_name=filename, as_attachment=True)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/students/<int:student_id>')
@login_required
def student_outcome_skill_student_summary(revision_id, skill_id, student_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(
        id=skill_id, revision_id=revision.id).first_or_404()
    academic_year = request.args.get('academic_year', '').strip()
    related_courses = {
        clo.course.id: clo.course for clo in skill.clos
        if clo.course.academic_year == academic_year
    }
    if not academic_year or not related_courses:
        abort(404)

    enrollments = EduQAEnrollment.query.options(
        joinedload(EduQAEnrollment.course)
    ).filter(
        EduQAEnrollment.student_id == student_id,
        EduQAEnrollment.course_id.in_(list(related_courses)),
    ).all()
    if not enrollments:
        abort(404)
    student = EduQAStudent.query.get_or_404(student_id)
    enrolled_course_ids = {enrollment.course_id for enrollment in enrollments}
    enrolled_courses = sorted(
        {enrollment.course_id: enrollment.course
         for enrollment in enrollments}.values(),
        key=lambda course: (course.en_code or '', course.semester or '', course.id))

    related_evidence = [
        evidence for evidence in skill.evidence
        if evidence.clo.course_id in enrolled_course_ids
        and evidence.clo.course.academic_year == academic_year
    ]
    evidence_by_id = {evidence.id: evidence for evidence in related_evidence}
    student_evidence_records = []
    if evidence_by_id:
        student_evidence_records = EduQAStudentSkillEvidence.query.options(
            joinedload(EduQAStudentSkillEvidence.evidence)
            .joinedload(EduQASkillEvidence.clo)
            .joinedload(EduQACourseLearningOutcome.course),
            joinedload(EduQAStudentSkillEvidence.endorsed_by)
            .joinedload(StaffAccount.personal_info),
        ).filter(
            EduQAStudentSkillEvidence.student_id == student.id,
            EduQAStudentSkillEvidence.evidence_id.in_(list(evidence_by_id)),
        ).all()
    student_evidence_by_id = {
        record.id: record for record in student_evidence_records
    }
    student_evidence_by_evidence_id = {
        record.evidence_id: record for record in student_evidence_records
    }

    submissions = []
    if student_evidence_by_id:
        submissions = DynamicFormSubmission.query.options(
            selectinload(DynamicFormSubmission.answers)
            .joinedload(DynamicFormAnswer.field),
            joinedload(DynamicFormSubmission.version)
            .joinedload(DynamicFormVersion.form),
        ).filter(
            DynamicFormSubmission.subject_type == 'eduqa_student_skill_evidence',
            DynamicFormSubmission.subject_id.in_(list(student_evidence_by_id)),
        ).order_by(
            DynamicFormSubmission.submitted_at.desc(),
            DynamicFormSubmission.id.desc(),
        ).all()

    assignments = []
    if evidence_by_id:
        assignments = DynamicFormAssignment.query.options(
            joinedload(DynamicFormAssignment.version)
            .joinedload(DynamicFormVersion.form)
        ).filter(
            DynamicFormAssignment.subject_type == 'eduqa_skill_evidence',
            DynamicFormAssignment.subject_id.in_(list(evidence_by_id)),
        ).all()

    summaries_by_key = {}
    for assignment in assignments:
        evidence = evidence_by_id[assignment.subject_id]
        summaries_by_key.setdefault((evidence.id, assignment.version_id), {
            'evidence': evidence,
            'version': assignment.version,
            'latest_submission': None,
            'result_count': 0,
        })
    for submission in submissions:
        record = student_evidence_by_id[submission.subject_id]
        key = (record.evidence_id, submission.version_id)
        summary = summaries_by_key.setdefault(key, {
            'evidence': record.evidence,
            'version': submission.version,
            'latest_submission': None,
            'result_count': 0,
        })
        summary['result_count'] += 1
        if summary['latest_submission'] is None:
            summary['latest_submission'] = submission

    for item in summaries_by_key.values():
        record = student_evidence_by_evidence_id.get(item['evidence'].id)
        item['passed'] = (record.effective_passed(item['latest_submission'])
                          if record else None)
        item['approved'] = bool(record and record.endorsed
                                and record.endorsed_passed is not None)

    evaluation_summaries = sorted(summaries_by_key.values(), key=lambda item: (
        item['evidence'].clo.course.en_code or '',
        item['evidence'].title or '', item['version'].form.name or ''))
    evidence_groups_by_id = {}
    for item in evaluation_summaries:
        group = evidence_groups_by_id.setdefault(item['evidence'].id, {
            'evidence': item['evidence'],
            'student_evidence': student_evidence_by_evidence_id.get(
                item['evidence'].id),
            'evaluations': [],
        })
        group['evaluations'].append(item)
    evidence_groups = list(evidence_groups_by_id.values())
    evaluated_count = sum(
        1 for item in evaluation_summaries if item['latest_submission'])
    passed_count = sum(
        1 for item in evaluation_summaries
        if item['latest_submission'] and item['passed'] is True)
    failed_count = sum(
        1 for item in evaluation_summaries
        if item['latest_submission'] and item['passed'] is False)

    return render_template(
        'eduqa/QA/staff/student_outcome_skill_student_summary.html',
        revision=revision, skill=skill, student=student,
        academic_year=academic_year, enrolled_courses=enrolled_courses,
        evaluation_summaries=evaluation_summaries,
        evidence_groups=evidence_groups,
        evaluated_count=evaluated_count, passed_count=passed_count,
        failed_count=failed_count)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/add',
           methods=['GET', 'POST'])
@login_required
def add_student_outcome_skill_evidence(revision_id, skill_id, clo_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)
    EvidenceForm = create_skill_evidence_form(skill.id, clo.id)
    form = EvidenceForm()
    if form.validate_on_submit():
        evidence = EduQASkillEvidence(
            skill=skill,
            clo=clo,
            assessment_pair=form.assessment_pair.data,
            title=form.title.data,
            description=form.description.data,
            created_by=current_user,
        )
        db.session.add(evidence)
        db.session.commit()
        flash(u'บันทึกหลักฐานเรียบร้อย', 'success')
        return redirect(url_for('eduqa.view_student_outcome_skill',
                                revision_id=revision.id, skill_id=skill.id))
    return render_template('eduqa/QA/staff/student_outcome_skill_evidence_edit.html',
                           form=form, revision=revision, skill=skill, clo=clo)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/add',
           methods=['GET', 'POST'])
@login_required
def add_student_skill_evidence(revision_id, skill_id, clo_id, evidence_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)
    assignment = None
    assignment_id = request.args.get('assignment_id', type=int)
    if assignment_id:
        assignment = DynamicFormAssignment.query.filter_by(
            id=assignment_id, subject_type='eduqa_skill_evidence', subject_id=evidence.id).first_or_404()
    EvidenceForm = create_student_skill_evidence_form(clo.course.id)
    form = EvidenceForm()
    student_id = request.args.get('student_id', type=int)
    selected_student = None
    if student_id:
        selected_student = EduQAStudent.query.join(EduQAEnrollment).filter(
            EduQAStudent.id == student_id,
            EduQAEnrollment.course_id == clo.course.id).first_or_404()
        if request.method == 'GET':
            form.student.data = selected_student
    if form.validate_on_submit():
        student_evidence = get_or_create_student_evidence(
            evidence, form.student.data, current_user)
        student_evidence.url = form.url.data
        db.session.commit()
        flash(u'บันทึกหลักฐานของนักศึกษาเรียบร้อย', 'success')
        return redirect(url_for('eduqa.manage_student_outcome_skill_evidence',
                                revision_id=revision.id, skill_id=skill.id, clo_id=clo.id))
    return render_template('eduqa/QA/staff/student_outcome_student_evidence_edit.html',
                           form=form, revision=revision, skill=skill,
                           clo=clo, evidence=evidence, assignment=assignment,
                           selected_student=selected_student)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/forms')
@login_required
def student_skill_evidence_forms(revision_id, skill_id, clo_id, evidence_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)

    assignments = DynamicFormAssignment.query.filter_by(
        subject_type='eduqa_skill_evidence', subject_id=evidence.id).all()
    assignments.sort(key=lambda assignment: (
        assignment.version.form.name.lower(), -assignment.version.version))
    return render_template('eduqa/QA/staff/student_outcome_skill_evidence_forms.html',
                           revision=revision, skill=skill, clo=clo,
                           evidence=evidence, assignments=assignments)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/forms/<int:assignment_id>')
@login_required
def student_skill_evidence_students(revision_id, skill_id, clo_id, evidence_id, assignment_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    assignment = DynamicFormAssignment.query.filter_by(
        id=assignment_id, subject_type='eduqa_skill_evidence', subject_id=evidence.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)

    students = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAEnrollment.course_id == clo.course.id).distinct().order_by(
        EduQAStudent.student_id.asc()).all()
    student_evidence = {item.student_id: item for item in evidence.student_evidence}
    submissions = DynamicFormSubmission.query.filter_by(
        version_id=assignment.version_id,
        subject_type='eduqa_student_skill_evidence',
    ).options(
        selectinload(DynamicFormSubmission.answers)
        .joinedload(DynamicFormAnswer.field)
    ).filter(DynamicFormSubmission.subject_id.in_([
        item.id for item in student_evidence.values()
    ] or [-1])).order_by(
        DynamicFormSubmission.submitted_at.desc(),
        DynamicFormSubmission.id.desc()).all()
    student_id_by_evidence_id = {
        item.id: student_id for student_id, item in student_evidence.items()
    }
    submissions_by_student = {}
    submission_counts = defaultdict(int)
    for submission in submissions:
        student_id = student_id_by_evidence_id.get(submission.subject_id)
        if student_id is not None:
            submission_counts[student_id] += 1
            submissions_by_student.setdefault(student_id, submission)
    return render_template('eduqa/QA/staff/student_outcome_skill_evidence_students.html',
                           revision=revision, skill=skill, clo=clo,
                           evidence=evidence, assignment=assignment,
                           students=students, submissions_by_student=submissions_by_student,
                           submission_counts=submission_counts,
                           student_evidence=student_evidence)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/forms/<int:assignment_id>/<int:student_id>',
           methods=['GET', 'POST'])
@login_required
def fill_student_skill_evidence_form(revision_id, skill_id, clo_id, evidence_id,
                                     assignment_id, student_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    assignment = DynamicFormAssignment.query.filter_by(
        id=assignment_id, subject_type='eduqa_skill_evidence', subject_id=evidence.id).first_or_404()
    student = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAStudent.id == student_id, EduQAEnrollment.course_id == clo.course.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)

    student_evidence = EduQAStudentSkillEvidence.query.filter_by(
        evidence_id=evidence.id, student_id=student.id).first()
    if student_evidence is None and request.method == 'POST':
        student_evidence = get_or_create_student_evidence(
            evidence, student, current_user)

    if request.method == 'POST':
        missing = [field.label for field in assignment.version.fields
                   if field.required and not request.form.getlist('field_{}'.format(field.id))]
        invalid_scores = []
        for field in assignment.version.fields:
            values = request.form.getlist('field_{}'.format(field.id))
            value = values[0] if values else None
            if value not in (None, '') and not score_is_in_range(value, field.config):
                invalid_scores.append(field.label)
        if missing:
            flash('กรุณากรอกข้อมูล: {}'.format(', '.join(missing)), 'warning')
        elif invalid_scores:
            flash('คะแนนต้องเป็นตัวเลขระหว่าง 0 และคะแนนดิบสูงสุด: {}'.format(
                ', '.join(invalid_scores)), 'warning')
        else:
            submission = DynamicFormSubmission(
                version=assignment.version,
                respondent_type='staff_account', respondent_id=current_user.id,
                subject_type='eduqa_student_skill_evidence', subject_id=student_evidence.id,
                status='Submitted', submitted_at=db.func.now())
            db.session.add(submission)
            for field in assignment.version.fields:
                values = request.form.getlist('field_{}'.format(field.id))
                if field.field_type == 'multiselect':
                    value = values
                elif field.field_type == 'boolean':
                    value = bool(values and values[0] == 'true')
                else:
                    value = values[0] if values else None
                submission.answers.append(DynamicFormAnswer(field=field, value=value))
            db.session.commit()
            flash('บันทึกผลการประเมินของนักศึกษาเรียบร้อย', 'success')
            return redirect(url_for('eduqa.student_skill_evidence_students',
                                    revision_id=revision.id, skill_id=skill.id,
                                    clo_id=clo.id, evidence_id=evidence.id,
                                    assignment_id=assignment.id))

    return render_template('eduqa/QA/staff/student_outcome_skill_evidence_form_fill.html',
                           revision=revision, skill=skill, clo=clo, evidence=evidence,
                           assignment=assignment, student=student,
                           existing_answers={})


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/<int:student_id>/submissions/<int:submission_id>/edit',
           methods=['GET', 'POST'])
@login_required
def edit_student_skill_evidence_submission(revision_id, skill_id, clo_id,
                                           evidence_id, student_id,
                                           submission_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(
        id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    student = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAStudent.id == student_id,
        EduQAEnrollment.course_id == clo.course.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)

    student_evidence = EduQAStudentSkillEvidence.query.filter_by(
        evidence_id=evidence.id, student_id=student.id).first_or_404()
    submission = DynamicFormSubmission.query.filter_by(
        id=submission_id,
        subject_type='eduqa_student_skill_evidence',
        subject_id=student_evidence.id).first_or_404()
    assignment = DynamicFormAssignment.query.filter_by(
        version_id=submission.version_id,
        subject_type='eduqa_skill_evidence',
        subject_id=evidence.id).first_or_404()

    if request.method == 'POST':
        missing = [field.label for field in submission.version.fields
                   if field.required and not request.form.getlist(
                       'field_{}'.format(field.id))]
        invalid_scores = []
        for field in submission.version.fields:
            values = request.form.getlist('field_{}'.format(field.id))
            value = values[0] if values else None
            if value not in (None, '') and not score_is_in_range(
                    value, field.config):
                invalid_scores.append(field.label)
        if missing:
            flash('กรุณากรอกข้อมูล: {}'.format(', '.join(missing)), 'warning')
        elif invalid_scores:
            flash('คะแนนต้องเป็นตัวเลขระหว่าง 0 และคะแนนดิบสูงสุด: {}'.format(
                ', '.join(invalid_scores)), 'warning')
        else:
            submission.answers.clear()
            for field in submission.version.fields:
                values = request.form.getlist('field_{}'.format(field.id))
                if field.field_type == 'multiselect':
                    value = values
                elif field.field_type == 'boolean':
                    value = bool(values and values[0] == 'true')
                else:
                    value = values[0] if values else None
                submission.answers.append(DynamicFormAnswer(
                    field=field, value=value))
            db.session.commit()
            flash('แก้ไขผลการประเมินเรียบร้อย', 'success')
            return redirect(url_for(
                'eduqa.view_student_skill_evidence_results',
                revision_id=revision.id, skill_id=skill.id, clo_id=clo.id,
                evidence_id=evidence.id, student_id=student.id))

    existing_answers = {
        answer.field_id: answer.value for answer in submission.answers
    }
    return render_template(
        'eduqa/QA/staff/student_outcome_skill_evidence_form_fill.html',
        revision=revision, skill=skill, clo=clo, evidence=evidence,
        assignment=assignment, student=student,
        existing_answers=existing_answers, editing_submission=submission)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/<int:student_id>/results')
@login_required
def view_student_skill_evidence_results(revision_id, skill_id, clo_id, evidence_id, student_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    student = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAStudent.id == student_id, EduQAEnrollment.course_id == clo.course.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)

    student_evidence = EduQAStudentSkillEvidence.query.filter_by(
        evidence_id=evidence.id, student_id=student.id).first()
    submissions = []
    evaluator_names = {}
    if student_evidence:
        submissions = DynamicFormSubmission.query.filter_by(
            subject_type='eduqa_student_skill_evidence',
            subject_id=student_evidence.id,
        ).order_by(DynamicFormSubmission.submitted_at.desc()).all()
        evaluator_ids = {
            submission.respondent_id for submission in submissions
            if submission.respondent_type == 'staff_account'
        }
        if evaluator_ids:
            evaluators = StaffAccount.query.options(
                joinedload(StaffAccount.personal_info)
            ).filter(StaffAccount.id.in_(evaluator_ids)).all()
            evaluator_names = {
                evaluator.id: (
                    evaluator.personal_info.fullname
                    if evaluator.personal_info
                    else (evaluator.email or 'Staff #{}'.format(evaluator.id))
                )
                for evaluator in evaluators
            }
    related_bundles = EduQAEvaluationBundle.query.filter_by(course_id=clo.course_id).order_by(
        EduQAEvaluationBundle.id.desc()).all()
    related_bundles = [bundle for bundle in related_bundles if any(
        item.assignment.subject_type == 'eduqa_skill_evidence'
        and item.assignment.subject_id == evidence.id for item in bundle.items)]
    requested_bundle_id = request.args.get('bundle_id', type=int)
    return_bundle = next((bundle for bundle in related_bundles
                          if bundle.id == requested_bundle_id), None)
    if return_bundle is None and related_bundles:
        return_bundle = related_bundles[0]
    back_url = (url_for('eduqa.evaluation_bundle_students', bundle_id=return_bundle.id)
                if return_bundle else url_for('eduqa.manage_student_outcome_skill_evidence',
                    revision_id=revision.id, skill_id=skill.id, clo_id=clo.id))
    return render_template('eduqa/QA/staff/student_outcome_skill_evidence_results.html',
                           revision=revision, skill=skill, clo=clo, evidence=evidence,
                           student=student, student_evidence=student_evidence,
                           submissions=submissions,
                           evaluator_names=evaluator_names, back_url=back_url)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/<int:student_id>/submissions/<int:submission_id>/delete',
           methods=['POST'])
@login_required
def delete_student_skill_evidence_submission(revision_id, skill_id, clo_id,
                                             evidence_id, student_id, submission_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    student = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAStudent.id == student_id,
        EduQAEnrollment.course_id == clo.course.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)
    student_evidence = EduQAStudentSkillEvidence.query.filter_by(
        evidence_id=evidence.id, student_id=student.id).first_or_404()
    submission = DynamicFormSubmission.query.filter_by(
        id=submission_id, subject_type='eduqa_student_skill_evidence',
        subject_id=student_evidence.id).first_or_404()
    session_results = EduQAEvaluationSessionResult.query.filter_by(
        submission_id=submission.id).all()
    session_ids = {result.session_id for result in session_results}
    try:
        for result in session_results:
            db.session.delete(result)
        # Remove references before deleting the submission and its answers.
        db.session.flush()
        db.session.delete(submission)
        student_evidence.endorsed_passed = None
        student_evidence.endorsed = False
        student_evidence.endorsed_by = None
        student_evidence.endorsed_at = None
        db.session.flush()
        for session_id in session_ids:
            if not EduQAEvaluationSessionResult.query.filter_by(session_id=session_id).first():
                evaluation = EduQAEvaluationSession.query.get(session_id)
                if evaluation:
                    db.session.delete(evaluation)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    flash('ลบผลการประเมินเรียบร้อย กรุณาตรวจสอบผลที่เหลือก่อนรับรองอีกครั้ง', 'success')
    return redirect(url_for('eduqa.view_student_skill_evidence_results',
                            revision_id=revision.id, skill_id=skill.id, clo_id=clo.id,
                            evidence_id=evidence.id, student_id=student.id,
                            bundle_id=request.args.get('bundle_id', type=int)))


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence/<int:evidence_id>/students/<int:student_id>/endorse',
           methods=['POST'])
@login_required
def endorse_student_skill_evidence(revision_id, skill_id, clo_id, evidence_id, student_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    evidence = EduQASkillEvidence.query.filter_by(
        id=evidence_id, skill_id=skill.id, clo_id=clo.id).first_or_404()
    student = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAStudent.id == student_id, EduQAEnrollment.course_id == clo.course.id).first_or_404()
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)
    student_evidence = EduQAStudentSkillEvidence.query.filter_by(
        evidence_id=evidence.id, student_id=student.id).first_or_404()
    decision = request.form.get('decision')
    if decision not in ('passed', 'failed'):
        abort(400)
    submission_exists = DynamicFormSubmission.query.filter_by(
        subject_type='eduqa_student_skill_evidence',
        subject_id=student_evidence.id, status='Submitted').first()
    if not submission_exists:
        flash('ยังไม่สามารถรับรองได้ เนื่องจากยังไม่มีผลการประเมินที่บันทึกไว้', 'warning')
    elif not student_evidence.endorsed:
        student_evidence.endorsed_passed = decision == 'passed'
        student_evidence.endorsed = True
        student_evidence.endorsed_by = current_user
        student_evidence.endorsed_at = db.func.now()
        db.session.commit()
        flash('รับรองผลการประเมินของนักศึกษาเรียบร้อย', 'success')
    return redirect(url_for('eduqa.view_student_skill_evidence_results',
                            revision_id=revision.id, skill_id=skill.id,
                            clo_id=clo.id, evidence_id=evidence.id,
                            student_id=student.id))


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/evidence')
@login_required
def manage_student_outcome_skill_evidence(revision_id, skill_id, clo_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)
    evidence = EduQASkillEvidence.query.filter_by(
        skill_id=skill.id, clo_id=clo.id).order_by(
        EduQASkillEvidence.created_at.desc(), EduQASkillEvidence.id.desc()).all()
    assignments = DynamicFormAssignment.query.filter_by(
        subject_type='eduqa_skill_evidence').filter(
        DynamicFormAssignment.subject_id.in_([item.id for item in evidence])).all()
    assignments_by_evidence = {}
    for assignment in assignments:
        assignments_by_evidence.setdefault(assignment.subject_id, []).append(assignment)
    assignment_form = create_assignment_form()()
    available_form_versions = DynamicFormVersion.query.join(DynamicForm).filter(
        DynamicForm.status != 'Archived').order_by(
        DynamicForm.name.asc(), DynamicFormVersion.version.desc()).all()
    bundles = EduQAEvaluationBundle.query.filter_by(course_id=clo.course_id).order_by(
        EduQAEvaluationBundle.id.desc()).all()
    return render_template('eduqa/QA/staff/student_outcome_skill_evidence.html',
                           revision=revision, skill=skill, clo=clo, evidence=evidence,
                           assignments_by_evidence=assignments_by_evidence, bundles=bundles,
                           assignment_form=assignment_form,
                           available_form_versions=available_form_versions)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/add',
           methods=['GET', 'POST'])
@login_required
def add_student_outcome_skill(revision_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    SkillForm = create_skill_form(revision.id)
    form = SkillForm()
    if form.validate_on_submit():
        skill = EduQASkill(revision=revision, code=f'SKL-PENDING-{uuid4().hex}')
        form.populate_obj(skill)
        db.session.add(skill)
        db.session.flush()
        skill.code = f'SKL-{skill.id:03d}'
        db.session.commit()
        flash(u'บันทึกทักษะเรียบร้อย', 'success')
        return redirect(url_for('eduqa.manage_student_outcome_skills', revision_id=revision.id))
    return render_template('eduqa/QA/staff/student_outcome_skill_edit.html',
                           form=form, revision=revision)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/edit',
           methods=['GET', 'POST'])
@login_required
def edit_student_outcome_skill(revision_id, skill_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    SkillForm = create_skill_form(revision.id)
    form = SkillForm(obj=skill)
    if form.validate_on_submit():
        form.populate_obj(skill)
        db.session.add(skill)
        db.session.commit()
        flash(u'บันทึกทักษะเรียบร้อย', 'success')
        return redirect(url_for('eduqa.manage_student_outcome_skills', revision_id=revision.id))
    return render_template('eduqa/QA/staff/student_outcome_skill_edit.html',
                           form=form, revision=revision, skill=skill)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/plos/<int:plo_id>/clos/edit',
           methods=['GET', 'POST'])
@login_required
def edit_student_outcome_plo_clos(revision_id, plo_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    plo = EduQAPLO.query.filter_by(id=plo_id, revision_id=revision.id).first_or_404()
    courses = EduQACourse.query.filter_by(revision_id=revision.id).order_by(
        EduQACourse.en_code.asc(), EduQACourse.id.asc()).all()
    available_clos = [clo for course in courses for clo in sorted(
        course.outcomes, key=lambda outcome: (outcome.number or 0, outcome.id))]
    available_clo_ids = {clo.id for clo in available_clos}

    if request.method == 'POST':
        selected_clo_ids = set()
        for value in request.form.getlist('clo_ids'):
            try:
                selected_clo_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        selected_clo_ids &= available_clo_ids
        for clo in available_clos:
            is_selected = clo.id in selected_clo_ids
            is_linked = plo in clo.plos
            if is_selected and not is_linked:
                clo.plos.append(plo)
            elif not is_selected and is_linked:
                clo.plos.remove(plo)
            db.session.add(clo)
        db.session.commit()
        flash(u'บันทึกความสัมพันธ์ระหว่าง PLO และ CLO เรียบร้อย', 'success')
        return redirect(url_for('eduqa.student_outcome_monitoring_plos',
                                revision_id=revision.id))

    selected_clo_ids = {clo.id for clo in plo.clos.all()}
    total_clos = sum(len(course.outcomes) for course in courses)
    return render_template('eduqa/QA/staff/student_outcome_plo_clos_edit.html',
                           revision=revision, plo=plo, courses=courses,
                           selected_clo_ids=selected_clo_ids,
                           total_clos=total_clos)


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/plos/<int:plo_id>/clos')
@login_required
def student_outcome_plo_clos(revision_id, plo_id):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    plo = EduQAPLO.query.filter_by(id=plo_id, revision_id=revision.id).first_or_404()
    clos = sorted(
        plo.clos.all(),
        key=lambda clo: (clo.course.en_code or '', clo.number or 0, clo.id),
    )
    return render_template('eduqa/QA/staff/student_outcome_plo_clos.html',
                           revision=revision, plo=plo, clos=clos)


@edu.route('/qa/academic-staff/')
@login_required
def academic_staff_info_main():
    return render_template('eduqa/QA/staff/index.html')


@edu.route('/qa/academic-staff/academic-position/edit', methods=['GET', 'POST'])
@login_required
def academic_position_edit():
    form = AcademicPositionRecordForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            record = StaffAcademicPositionRecord()
            form.populate_obj(record)
            record.personal_info = current_user.personal_info
            db.session.add(record)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.academic_staff_info_main'))
        else:
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/staff/academic_position_edit.html', form=form)


@edu.route('/qa/academic-staff/academic-position/remove/<int:record_id>')
@login_required
def academic_position_remove(record_id):
    record = StaffAcademicPositionRecord.query.get(record_id)
    if record:
        db.session.delete(record)
        db.session.commit()
        flash(u'ลบรายการเรียบร้อย', 'success')
    else:
        flash(u'ไม่พบรายการในระบบ', 'warning')
    return redirect(url_for('eduqa.academic_staff_info_main'))


@edu.route('/qa/academic-staff/education-record/add', methods=['GET', 'POST'])
@login_required
def add_education_record():
    form = EduDegreeRecordForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            record = StaffEduDegree()
            form.populate_obj(record)
            record.personal_info = current_user.personal_info
            db.session.add(record)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.academic_staff_info_main'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/staff/education_edit.html', form=form)


@edu.route('/qa/academic-staff/education-record/edit/<int:record_id>', methods=['GET', 'POST'])
@login_required
def edit_education_record(record_id):
    record = StaffEduDegree.query.get(record_id)
    form = EduDegreeRecordForm(obj=record)
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(record)
            record.personal_info = current_user.personal_info
            db.session.add(record)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.academic_staff_info_main'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/staff/education_edit.html', form=form)


@edu.route('/qa/academic-staff/education-record/remove/<int:record_id>', methods=['GET', 'POST'])
@login_required
def remove_education_record(record_id):
    record = StaffEduDegree.query.get(record_id)
    if record:
        db.session.delete(record)
        db.session.commit()
        flash(u'ลบรายการเรียบร้อย', 'success')
    else:
        flash(u'ไม่พบรายการในระบบ', 'warning')
    return redirect(url_for('eduqa.academic_staff_info_main'))


@edu.route('/qa/program')
@login_required
def show_programs():
    programs = EduQAProgram.query.all()
    return render_template('eduqa/QA/program.html', programs=programs)


@edu.route('/qa/programs/add', methods=['POST', 'GET'])
@login_required
def add_program():
    form = EduProgramForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            program = EduQAProgram()
            form.populate_obj(program)
            db.session.add(program)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.index'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/program_edit.html', form=form)


@edu.route('/qa/programs/edit/<int:program_id>', methods=['POST', 'GET'])
@login_required
def edit_program(program_id):
    program = EduQAProgram.query.get(program_id)
    form = EduProgramForm(obj=program)
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(program)
            db.session.add(program)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.index'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/program_edit.html', form=form)


@edu.route('/qa/curriculums')
@login_required
def show_curriculums():
    programs = EduQAProgram.query.all()
    return render_template('eduqa/QA/curriculums.html', programs=programs)


@edu.route('/qa/staff/curricula')
@login_required
def manage_curricula():
    programs = EduQAProgram.query.order_by(EduQAProgram.name.asc()).all()
    return render_template('eduqa/QA/staff/curriculum_management.html', programs=programs)


@edu.route('/qa/curriculums/add', methods=['POST', 'GET'])
@login_required
def add_curriculum():
    form = EduCurriculumnForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            curriculum = EduQACurriculum()
            form.populate_obj(curriculum)
            db.session.add(curriculum)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.manage_curricula'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/curriculumn_edit.html', form=form)


@edu.route('/qa/curriculums/<int:curriculum_id>/edit', methods=['POST', 'GET'])
@login_required
def edit_curriculum(curriculum_id):
    curriculum = EduQACurriculum.query.get_or_404(curriculum_id)
    form = EduCurriculumnForm(obj=curriculum)
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(curriculum)
            db.session.add(curriculum)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.manage_curricula'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/curriculumn_edit.html', form=form,
                           curriculum=curriculum)


@edu.route('/qa/curriculums/list')
@login_required
def list_curriculums():
    programs = EduQAProgram.query.all()
    return render_template('eduqa/QA/curriculum_list.html', programs=programs)


@edu.route('/backoffice/qa/curriculums/list')
def backoffice_list_curriculums():
    programs = EduQAProgram.query.all()
    return render_template('eduqa/QA/backoffice/curriculum_list.html', programs=programs)


@edu.route('/qa/curriculums/<int:curriculum_id>/revisions')
@login_required
def show_revisions(curriculum_id):
    curriculum = EduQACurriculum.query.get(curriculum_id)
    return render_template('eduqa/QA/curriculum_revisions.html', curriculum=curriculum)


@edu.route('/qa/backoffice/curriculums/<int:curriculum_id>/revisions')
def backoffice_show_revisions(curriculum_id):
    curriculum = EduQACurriculum.query.get(curriculum_id)
    return render_template('eduqa/QA/backoffice/curriculum_revisions.html', curriculum=curriculum)


@edu.route('/qa/curriculums/<int:curriculum_id>/revisions/add', methods=['GET', 'POST'])
@login_required
def add_revision(curriculum_id):
    curriculum = EduQACurriculum.query.get_or_404(curriculum_id)
    form = EduCurriculumnRevisionForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            revision = EduQACurriculumnRevision()
            form.populate_obj(revision)
            db.session.add(revision)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.show_revisions', curriculum_id=curriculum_id))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/curriculum_revision_edit.html', form=form,
                           curriculum=curriculum,
                           back_url=url_for('eduqa.show_revisions', curriculum_id=curriculum.id))


@edu.route('/qa/curriculums/<int:curriculum_id>/revisions/<int:revision_id>/edit',
           methods=['GET', 'POST'])
@login_required
def edit_revision(curriculum_id, revision_id):
    revision = EduQACurriculumnRevision.query.filter_by(
        id=revision_id, curriculum_id=curriculum_id).first_or_404()
    form = EduCurriculumnRevisionForm(obj=revision)
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(revision)
            db.session.add(revision)
            db.session.commit()
            flash(u'บันทึกข้อมูลเรียบร้อย', 'success')
            return redirect(url_for('eduqa.manage_curricula'))
        else:
            print(form.errors)
            flash(u'ข้อมูลไม่ถูกต้อง กรุณาตรวจสอบ', 'danger')
    return render_template('eduqa/QA/curriculum_revision_edit.html',
                           form=form, revision=revision,
                           back_url=url_for('eduqa.manage_curricula'))


@edu.route('/qa/curriculums/<int:curriculum_id>/revisions/<int:revision_id>/delete',
           methods=['POST'])
@login_required
def delete_revision(curriculum_id, revision_id):
    revision = EduQACurriculumnRevision.query.filter_by(
        id=revision_id, curriculum_id=curriculum_id).first_or_404()

    linked_courses = revision.courses.count()
    linked_plos = len(revision.plos)
    linked_staff = len(revision.staff)
    if linked_courses or linked_plos or linked_staff:
        flash(u'ไม่สามารถลบฉบับปรับปรุงที่มีข้อมูลเชื่อมโยงอยู่ได้', 'warning')
        return redirect(url_for('eduqa.edit_revision', curriculum_id=curriculum_id,
                                revision_id=revision_id))

    db.session.delete(revision)
    db.session.commit()
    flash(u'ลบฉบับปรับปรุงเรียบร้อย', 'success')
    return redirect(url_for('eduqa.manage_curricula'))


@edu.route('/qa/backoffice/revisions/<int:revision_id>')
def backoffice_show_revision_detail(revision_id):
    revision = EduQACurriculumnRevision.query.get(revision_id)
    courses = revision.courses
    return render_template('eduqa/QA/backoffice/curriculum_revision_detail.html',
                           revision=revision,
                           courses=courses)


@edu.route('/qa/revisions/<int:revision_id>')
@login_required
def show_revision_detail(revision_id):
    display_my_courses_only = request.args.get('display_my_courses_only')
    if not display_my_courses_only:
        display_my_courses_only = session.get('display_my_courses_only', 'false')
    else:
        session['display_my_courses_only'] = display_my_courses_only
    revision = EduQACurriculumnRevision.query.get(revision_id)
    instructor = EduQAInstructor.query.filter_by(account=current_user).first()
    if instructor and display_my_courses_only == 'true':
        display_my_courses_only = True
        courses = [c.course for c in EduQACourseInstructorAssociation.query.filter_by(instructor=instructor)
                   if c.course in revision.courses]
    elif not instructor or display_my_courses_only == 'false':
        display_my_courses_only = False
        courses = revision.courses

    my_courses = [c.course for c in EduQACourseInstructorAssociation.query.filter_by(instructor=instructor)
                  if c.course in revision.courses]
    return render_template('eduqa/QA/curriculum_revision_detail.html',
                           revision=revision,
                           display_my_course_only=display_my_courses_only,
                           instructor=instructor,
                           my_courses=my_courses,
                           courses=courses)


@edu.route('/qa/courses/add', defaults={'revision_id': None}, methods=['GET', 'POST'])
@edu.route('/qa/revisions/<int:revision_id>/courses/add', methods=['GET', 'POST'])
@login_required
def add_course(revision_id=None):
    form = EduCourseForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            course = EduQACourse()
            form.populate_obj(course)
            course.en_code = course.en_code.replace(' ', '')
            course.th_code = course.th_code.replace(' ', '')
            if revision_id is not None:
                course.revision_id = revision_id
            revision_id = course.revision_id
            course.creator = current_user
            course.created_at = arrow.now('Asia/Bangkok').datetime
            course.updater = current_user
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(course)
            db.session.commit()
            flash(u'บันทึกข้อมูลรายวิชาเรียบร้อย', 'success')
            if revision_id is not None:
                return redirect(url_for('eduqa.show_revision_detail', revision_id=revision_id))
            return redirect(url_for('eduqa.index'))
        else:
            flash(u'เกิดความผิดพลาดบางประการ กรุณาตรวจสอบข้อมูล', 'warning')
    return render_template('eduqa/QA/course_edit.html', form=form, revision_id=revision_id)


@edu.route('/qa/courses/<int:course_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_course(course_id):
    course = EduQACourse.query.get(course_id)
    form = EduCourseForm(obj=course)
    refresh = request.args.get('refresh', 'false')
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(course)
            course.updater = current_user
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(course)
            db.session.commit()
            resp = make_response()
            resp.headers['HX-Swap'] = 'none'
            resp.headers['HX-Trigger'] = json.dumps(
                {'loadData': '', 'closeModal': '', 'successAlert': 'บันทึกข้อมูลแล้ว'})
            resp.headers['HX-Refresh'] = refresh
            return resp
        else:
            resp = make_response()
            resp.headers['HX-Swap'] = 'none'
            resp.headers['HX-Trigger'] = json.dumps({'closeModal': '', 'dangerAlert': 'เกิดข้อผิดพลาด'})
            resp.headers['HX-Refresh'] = refresh
            if refresh == 'true':
                flash('เกิดข้อผิดพลาด กรุณาตรวจสอบข้อมูล', 'danger')
            return resp
    return render_template('eduqa/partials/course_info_form.html',
                           form=form, course_id=course_id, refresh=refresh)


@edu.route('/qa/courses/<int:course_id>/delete')
@login_required
def delete_course(course_id):
    course = EduQACourse.query.get(course_id)
    revision_id = course.revision_id
    if course:
        db.session.delete(course)
        db.session.commit()
        flash(u'ลบรายวิชาเรียบร้อยแล้ว', 'success')
    else:
        flash(u'ไม่พบรายการนี้', 'warning')
    return redirect(url_for('eduqa.show_revision_detail', revision_id=revision_id))


@edu.route('/qa/courses/<int:course_id>/copy', methods=['GET', 'POST'])
@login_required
def copy_course(course_id):
    course = EduQACourse.query.get(course_id)
    db.session.expunge(course)
    make_transient(course)
    course.th_name = course.th_name + '(copy)'
    course.th_code = course.th_code + '(copy)'
    course.academic_year = None
    course.creator = current_user
    course.created_at = arrow.now('Asia/Bangkok').datetime
    course.updater = current_user
    course.updated_at = arrow.now('Asia/Bangkok').datetime
    course.id = None
    the_course = EduQACourse.query.get(course_id)
    for instructor in the_course.instructors:
        course.instructors.append(instructor)
    for ss in the_course.sessions:
        s = EduQACourseSession(
            start=ss.start,
            end=ss.end,
            course=course,
            type_=ss.type_,
            desc=ss.desc,
        )
        for instructor in ss.instructors:
            s.instructors.append(instructor)
        course.sessions.append(s)
    try:
        db.session.add(course)
        db.session.commit()
    except:
        flash(u'ไม่สามารถคัดลอกรายวิชาได้', 'warning')
    else:
        flash(u'รายวิชาได้รับการคัดลอกเรียบร้อยแล้ว', 'success')
    return redirect(url_for('eduqa.show_course_detail', course_id=course.id))


@edu.route('/qa/courses/<int:course_id>', methods=['GET', 'POST'])
@login_required
def show_course_detail(course_id):
    course = EduQACourse.query.get(course_id)
    grading_form = EduGradingSchemeForm()
    grading_form.grading_scheme.data = course.grading_scheme
    admin = None
    instructor = None
    instructor_role = None
    for asc in course.course_instructor_associations:
        if asc.role and asc.role.admin:
            admin = asc.instructor
        if asc.instructor.account == current_user:
            instructor = asc.instructor
            instructor_role = asc.role
    return render_template('eduqa/QA/course_detail.html', course=course,
                           instructor=instructor,
                           grading_form=grading_form,
                           admin=admin,
                           instructor_role=instructor_role)


@edu.route('/qa/courses/<int:course_id>/public')
def show_course_detail_public(course_id):
    course = EduQACourse.query.get(course_id)
    source = request.args.get('source')
    grading_form = EduGradingSchemeForm()
    grading_form.grading_scheme.data = course.grading_scheme
    admin = None
    instructor = None
    instructor_role = None
    for asc in course.course_instructor_associations:
        if asc.role and asc.role.admin:
            admin = asc.instructor
        if asc.instructor.account == current_user:
            instructor = asc.instructor
            instructor_role = asc.role
    return render_template('eduqa/QA/course_detail_public.html', course=course,
                           instructor=instructor,
                           grading_form=grading_form,
                           admin=admin,
                           source=source,
                           instructor_role=instructor_role)


@edu.route('/qa/courses/<int:course_id>/report', methods=['GET', 'POST'])
@login_required
def report_course_detail(course_id):
    course = EduQACourse.query.get(course_id)
    grading_form = EduGradingSchemeForm()
    grading_form.grading_scheme.data = course.grading_scheme
    admin = None
    instructor = None
    instructor_role = None
    for asc in course.course_instructor_associations:
        if asc.role and asc.role.admin:
            admin = asc.instructor
        if asc.instructor.account == current_user:
            instructor = asc.instructor
            instructor_role = asc.role
    return render_template('eduqa/QA/course_report.html', course=course,
                           instructor=instructor,
                           grading_form=grading_form,
                           admin=admin,
                           instructor_role=instructor_role)


@edu.route('/qa/courses/<int:course_id>/report/public', methods=['GET', 'POST'])
def report_course_detail_public(course_id):
    course = EduQACourse.query.get(course_id)
    grading_form = EduGradingSchemeForm()
    grading_form.grading_scheme.data = course.grading_scheme
    admin = None
    instructor = None
    instructor_role = None
    for asc in course.course_instructor_associations:
        if asc.role and asc.role.admin:
            admin = asc.instructor
        if asc.instructor.account == current_user:
            instructor = asc.instructor
            instructor_role = asc.role
    return render_template('eduqa/QA/backoffice/course_report_public.html', course=course,
                           instructor=instructor,
                           grading_form=grading_form,
                           admin=admin,
                           instructor_role=instructor_role)


@edu.route('/qa/courses/<int:course_id>/instructors/add', methods=['GET', 'POST'])
@login_required
def add_instructor(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'POST':
        for pid in request.form.getlist('employees'):
            p = StaffPersonalInfo.query.get(pid)
            instructor = EduQAInstructor.query.filter_by(account_id=p.staff_account.id).first()
            if not instructor:
                instructor = EduQAInstructor(account_id=p.staff_account.id)
            course.course_instructor_associations.append(
                EduQACourseInstructorAssociation(instructor=instructor)
            )
            course.updater = current_user
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(instructor)
        db.session.add(course)
        db.session.commit()
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    return render_template('eduqa/partials/instructor_add_form.html', course_id=course_id)


@edu.route('/qa/courses/<int:course_id>/instructors/roles/assignment', methods=['GET', 'POST'])
@login_required
def assign_roles(course_id):
    course = EduQACourse.query.get(course_id)
    form = EduCourseInstructorRoleForm()
    if form.validate_on_submit():
        for form_field in form.roles:
            course_inst = EduQACourseInstructorAssociation.query \
                .filter_by(course_id=course_id).filter_by(instructor_id=int(form_field.instructor_id.data)).first()
            course_inst.role = form_field.role.data
            db.session.add(course_inst)
        db.session.commit()
        return redirect(url_for('eduqa.show_course_detail', course_id=course_id))

    for asc in course.course_instructor_associations:
        form.roles.append_entry(asc)
        if asc.instructor.account == current_user:
            instructor = asc.instructor
            instructor_role = asc.role
        else:
            instructor = None
            instructor_role = None
    return render_template('eduqa/QA/role_edit.html', course=course, instructor=instructor, form=form)


@edu.route('/qa/courses/<int:course_id>/instructors/remove/<int:instructor_id>')
@login_required
def remove_instructor_from_list(course_id, instructor_id):
    course = EduQACourse.query.get(course_id)
    instructor = EduQAInstructor.query.get(instructor_id)
    for s in course.sessions:
        if instructor in s.instructors:
            s.instructors.remove(instructor)
            db.session.add(s)
    course.instructors.remove(instructor)
    course.updater = current_user
    course.updated_at = arrow.now('Asia/Bangkok').datetime
    db.session.add(course)
    db.session.commit()
    flash(u'ลบรายชื่อผู้สอนเรียบร้อยแล้ว', 'success')
    return redirect(url_for('eduqa.show_course_detail', course_id=course_id))


@edu.route('/qa/courses/<int:course_id>/sessions/add', methods=['GET', 'POST'])
@login_required
def add_session(course_id):
    course = EduQACourse.query.get(course_id)
    InstructorForm = create_instructors_form(course)
    event_category = EventCategory.query.filter_by(category='การเรียนการสอน').first()
    form = InstructorForm()
    if request.method == 'GET' and request.headers.get('HX-Request'):
        return render_template('eduqa/partials/session_add_modal.html', form=form, course=course)
    if request.method == 'POST':
        for event_form in form.events:
            if form.start.data and form.end.data:
                event_form.start.data = arrow.get(form.start.data, 'Asia/Bangkok').datetime
                event_form.end.data = arrow.get(form.end.data, 'Asia/Bangkok').datetime
                event_form.category.data = event_category
                event_form.title.data = f'{course.en_code}'
                event_form.datetime.data = DateTimeRange(lower=event_form.start.data,
                                                         upper=event_form.end.data,
                                                         bounds='[]')
        if form.validate_on_submit():
            new_session = EduQACourseSession()
            form.populate_obj(new_session)
            new_session.course = course
            new_session.start = arrow.get(form.start.data, 'Asia/Bangkok').datetime if form.start.data else None
            new_session.end = arrow.get(form.end.data, 'Asia/Bangkok').datetime if form.end.data else None
            if not is_datetime_valid(new_session.start, new_session.end):
                form.start.data = new_session.start
                form.end.data = new_session.end
                if request.headers.get('HX-Request'):
                    return render_template('eduqa/partials/session_add_modal.html', form=form, course=course)
                return render_template('eduqa/QA/session_edit.html',
                                       form=form, course=course, localtz=localtz)
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            course.updater = current_user
            db.session.add(new_session)
            db.session.commit()
            flash(u'เพิ่มรายการสอนเรียบร้อยแล้ว', 'success')
            if request.headers.get('HX-Request'):
                response = make_response(show_course_detail(course.id))
                response.headers['HX-Reswap'] = 'none'
                return response
            return redirect(url_for('eduqa.show_course_detail', course_id=course.id) + '#classroom-teaching')
        else:
            flash(u'เกิดปัญหาในการบันทึกข้อมูล', 'warning')
            if request.headers.get('HX-Request'):
                return render_template('eduqa/partials/session_add_modal.html', form=form, course=course)
    return render_template('eduqa/QA/session_edit.html', form=form, course=course, localtz=localtz)


@edu.route('/qa/courses/<int:course_id>/sessions/<int:session_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_session(course_id, session_id):
    course = EduQACourse.query.get(course_id)
    event_category = EventCategory.query.filter_by(category='การเรียนการสอน').first()
    a_session = EduQACourseSession.query.get(session_id)
    InstructorForm = create_instructors_form(course)
    form = InstructorForm(obj=a_session)
    if request.method == 'GET' and request.headers.get('HX-Request'):
        return render_template('eduqa/partials/session_add_modal.html', form=form, course=course,
                               session_id=session_id)
    if request.method == 'POST':
        for event_form in form.events:
            if event_form.room.data:
                event_form.category.data = event_category
                if form.start.data and form.end.data:
                    event_form.start.data = arrow.get(form.start.data, 'Asia/Bangkok').datetime
                    event_form.end.data = arrow.get(form.end.data, 'Asia/Bangkok').datetime
                    event_form.title.data = f'{course.en_code}'
                    event_form.datetime.data = DateTimeRange(lower=event_form.start.data,
                                                             upper=event_form.end.data,
                                                             bounds='[]')
        if form.validate_on_submit():
            form.populate_obj(a_session)
            a_session.course = course
            course.updater = current_user
            a_session.start = arrow.get(form.start.data, 'Asia/Bangkok').datetime if form.start.data else None
            a_session.end = arrow.get(form.end.data, 'Asia/Bangkok').datetime if form.end.data else None
            if not is_datetime_valid(a_session.start, a_session.end):
                form.start.data = a_session.start
                form.end.data = a_session.end
                if request.headers.get('HX-Request'):
                    return render_template('eduqa/partials/session_add_modal.html', form=form, course=course,
                                           session_id=session_id)
                return render_template('eduqa/QA/session_edit.html',
                                       form=form, course=course, localtz=localtz)
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(a_session)
            db.session.commit()
            flash(u'แก้ไขรายการสอนเรียบร้อยแล้ว', 'success')
            if request.headers.get('HX-Request'):
                response = make_response(show_course_detail(course.id))
                response.headers['HX-Reswap'] = 'none'
                return response
            return redirect(url_for('eduqa.show_course_detail', course_id=course.id) + '#classroom-teaching')
        else:
            for field, error in form.errors.items():
                flash('{}: {}'.format(field, error), 'danger')
            if request.headers.get('HX-Request'):
                return render_template('eduqa/partials/session_add_modal.html', form=form, course=course,
                                       session_id=session_id)
    return render_template('eduqa/QA/session_edit.html', form=form, course=course, session_id=session_id,
                           localtz=localtz)


@edu.route('/qa/courses/<int:course_id>/sessions/<int:session_id>/report', methods=['GET', 'POST'])
@login_required
def report_session(course_id, session_id):
    session = EduQACourseSession.query.get(session_id)
    form = EduCourseSessionReportForm(obj=session)
    if not form.duration.data:
        form.duration.data = session.total_minutes
    if form.validate_on_submit():
        form.populate_obj(session)
        db.session.add(session)
        db.session.commit()
        return redirect(url_for('eduqa.report_course_detail', course_id=course_id, _anchor='section-4'))
    else:
        for field, error in form.errors.items():
            flash(f'{field}: {error}', 'danger')
    return render_template('eduqa/QA/session_report.html', form=form, session=session)


@edu.route('/qa/courses/<int:course_id>/sessions/<int:session_id>/duplicate', methods=['GET', 'POST'])
@login_required
def duplicate_session(course_id, session_id):
    course = EduQACourse.query.get(course_id)
    a_session = EduQACourseSession.query.get(session_id)
    new_session = EduQACourseSession(
        course_id=course_id,
        start=a_session.start,
        end=a_session.end,
        type_=a_session.type_,
        desc=a_session.desc,
        instructors=a_session.instructors,
        format=a_session.format,
        duration=a_session.duration,
        clos=a_session.clos,
    )
    for topic in a_session.topics:
        new_topic = EduQACourseSessionTopic(
            topic=topic.topic,
            method=topic.method,
        )
        new_session.topics.append(new_topic)
        db.session.add(new_topic)

    db.session.add(new_session)
    db.session.commit()
    flash(u'เพิ่มรายการสอนเรียบร้อยแล้ว', 'success')
    if request.method == 'POST' and request.headers.get('HX-Request'):
        instructor_hours = {
            str(association.instructor.id): instructor_total_hours(association.instructor, course.id)
            for association in course.course_instructor_associations
        }
        response = make_response(render_template('eduqa/partials/session_table_row.html',
                                                 s=new_session, course=course))
        response.headers['HX-Trigger-After-Swap'] = json.dumps({
            'updateInstructorHours': instructor_hours,
        })
        return response
    return redirect(url_for('eduqa.show_course_detail', course_id=course.id))


@edu.route('/qa/sessions/<int:session_id>', methods=['GET', 'DELETE'])
@login_required
def delete_session(session_id):
    a_session = EduQACourseSession.query.get(session_id)
    if not a_session:
        if request.method == 'DELETE' and request.headers.get('HX-Request'):
            return make_response('', 404)
        abort(404)
    course = a_session.course
    course_id = course.id
    instructors_to_refresh = list(a_session.instructors)
    db.session.delete(a_session)
    db.session.commit()
    flash(u'ลบรายการเรียบร้อยแล้ว', 'success')
    if request.method == 'DELETE' and request.headers.get('HX-Request'):
        instructor_hours = {
            str(association.instructor.id): instructor_total_hours(association.instructor, course_id)
            for association in course.course_instructor_associations
            if association.instructor in instructors_to_refresh
        }
        response = make_response('')
        response.headers['HX-Reswap'] = 'delete'
        response.headers['HX-Trigger-After-Swap'] = json.dumps({
            'updateInstructorHours': instructor_hours,
        })
        return response
    return redirect(url_for('eduqa.show_course_detail', course_id=course_id))


@edu.route('/qa/courses/<int:course_id>/sessions/<int:session_id>/detail/add', methods=['GET', 'POST'])
@login_required
def add_session_detail(course_id, session_id):
    course = EduQACourse.query.get(course_id)
    a_session = EduQACourseSession.query.get(session_id)
    session_detail = EduQACourseSessionDetail.query \
        .filter_by(session_id=session_id, staff_id=current_user.id).first()
    EduCourseSessionDetailForm = CourseSessionDetailFormFactory(a_session.type_)
    factor = 1
    if session_detail:
        form = EduCourseSessionDetailForm(obj=session_detail)
        factor = session_detail.factor if session_detail.factor else 1
    else:
        form = EduCourseSessionDetailForm()

    if form.validate_on_submit():
        if session_detail:
            form.populate_obj(session_detail)
            db.session.add(session_detail)
            db.session.commit()
            flash(u'แก้ไขรายละเอียดการสอนเรียบร้อยแล้ว', 'success')
        else:
            new_detail = EduQACourseSessionDetail()
            form.populate_obj(new_detail)
            new_detail.session_id = session_id
            new_detail.staff_id = current_user.id
            db.session.add(new_detail)
            db.session.commit()
            flash(u'เพิ่มรายละเอียดการสอนเรียบร้อยแล้ว', 'success')
        return redirect(url_for('eduqa.show_course_detail', course_id=course_id))
    return render_template('eduqa/QA/staff/session_detail_edit.html',
                           form=form, course=course, a_session=a_session, factor=factor)


@edu.route('/qa/courses/<int:course_id>/sessions/<int:session_id>/instructor/<int:instructor_id>/detail')
@login_required
def view_session_detail(session_id, course_id, instructor_id):
    instructor = EduQAInstructor.query.get(instructor_id)
    a_session = EduQACourseSession.query.get(session_id)
    course = EduQACourse.query.get(course_id)
    session_detail = EduQACourseSessionDetail.query.filter_by(staff_id=current_user.id, session_id=session_id).first()
    return render_template('eduqa/QA/staff/session_detail_view.html',
                           instructor=instructor,
                           course=course,
                           session_detail=session_detail, a_session=a_session)


@edu.route('/api/qa/courses/<int:course_id>/sessions/topics', methods=['POST'])
@login_required
def add_session_topic(course_id):
    course = EduQACourse.query.get(course_id)
    EduCourseSessionForm = create_instructors_form(course)
    form = EduCourseSessionForm()
    form.topics.append_entry()
    topic_form = form.topics[-1]
    template = u"""
        <div class="field">
            <label class="label">{} {}</label>
            <div class="control">
                {}
            </div>
        </div>
    """
    return template.format(topic_form.topic.label,
                           len(form.topics),
                           topic_form.topic(class_="input"))


@edu.route('/api/qa/courses/<int:course_id>/sessions/topics', methods=['DELETE'])
@login_required
def delete_session_topic(course_id):
    course = EduQACourse.query.get(course_id)
    EduCourseSessionForm = create_instructors_form(course)
    form = EduCourseSessionForm()
    if len(form.topics) > 1:
        form.topics.pop_entry()
    template = ''
    for n, topic in enumerate(form.topics, start=1):
        template += u"""
            <div class="field">
                <label class="label">{} {}</label>
                <div class="control">
                    {}
                </div>
            </div>
        """.format(topic.topic.label, n, topic.topic(class_="input"))
    return template


@edu.route('/api/qa/courses/<int:course_id>/sessions/rooms', methods=['POST'])
@login_required
def add_session_room_event(course_id):
    course = EduQACourse.query.get(course_id)
    EduCourseSessionForm = create_instructors_form(course)
    form = EduCourseSessionForm()
    form.events.append_entry()
    event_form = form.events[-1]
    template = u"""
    <div id="{}">
        <div class="field">
            <label class="label">{}</label>
            {}
            <span id="availability-{}"></span>
        </div>
        <div class="field">
            <label class="label">{}</label>
            <div class="control">
            {}
            </div>
        </div>
    <div>
    """
    resp = template.format(event_form.name,
                           event_form.room.label,
                           event_form.room(class_="js-example-basic-single"),
                           event_form.room.name,
                           event_form.request.label,
                           event_form.request(class_="input"),
                           )
    resp = make_response(resp)
    resp.headers['HX-Trigger-After-Swap'] = 'activateSelect2js'
    return resp


@edu.route('/api/qa/courses/<int:course_id>/sessions/rooms', methods=['DELETE'])
@login_required
def remove_session_room_event(course_id):
    course = EduQACourse.query.get(course_id)
    EduCourseSessionForm = create_instructors_form(course)
    form = EduCourseSessionForm()
    form.events.pop_entry()
    resp = ''
    for event_form in form.events:
        template = u"""
        <div id="{}" hx-preserve>
            <div class="field">
                <label class="label">{}</label>
                {}
                <span id="availability-{}"></span>
            </div>
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                {}
                </div>
            </div>
        </div>
        """.format(event_form.name,
                   event_form.room.label,
                   event_form.room(class_="js-example-basic-single"),
                   event_form.room.name,
                   event_form.request.label,
                   event_form.request(class_="input")
                   )
        resp += template
    if len(form.events.entries) == 0:
        resp = '<p>ไม่มีการใช้ห้องสำหรับกิจกรรม</p>'
    resp = make_response(resp)
    return resp


@edu.route('/api/qa/courses/<int:course_id>/sessions/<int:session_id>/roles', methods=['POST'])
@login_required
def add_session_role(course_id, session_id):
    session = EduQACourseSession.query.get(session_id)
    EduCourseSessionDetailForm = CourseSessionDetailFormFactory(session.type_)
    form = EduCourseSessionDetailForm()
    form.roles.append_entry()
    role_form = form.roles[-1]
    template = u"""
        <div class="field">
            <label class="label">{}</label>
            <div class="select">
                {}
            </div>
        </div>
        <div class="field">
            <label class="label">{}</label>
            <div class="control">
                {}
            </div>
        </div>
    """
    return template.format(role_form.role_item.label,
                           role_form.role_item(),
                           role_form.detail.label,
                           role_form.detail(class_="input"))


@edu.route('/api/qa/courses/<int:course_id>/sessions/<int:session_id>/roles', methods=['DELETE'])
@login_required
def delete_session_role(course_id, session_id):
    session = EduQACourseSession.query.get(session_id)
    EduCourseSessionDetailForm = CourseSessionDetailFormFactory(session.type_)
    form = EduCourseSessionDetailForm()
    if len(form.roles) > 1:
        form.roles.pop_entry()

    template = ''
    for n, role_form in enumerate(form.roles, start=1):
        template += u"""
            <div class="field">
                <label class="label">{}</label>
                <div class="select">
                    {}
                </div>
            </div>
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                    {}
                </div>
            </div>
        """.format(role_form.role_item.label,
                   role_form.role_item(),
                   role_form.detail.label,
                   role_form.detail(class_="textarea"))
    return template


@edu.route('/qa/courses/<int:course_id>/assignments/add', methods=['GET', 'POST'])
@login_required
def add_session_assignment(course_id):
    course = EduQACourse.query.get(course_id)
    AssignmentInstructorForm = create_assignment_instructors_form(course)
    form = AssignmentInstructorForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            new_session = EduQACourseAssignmentSession()
            form.populate_obj(new_session)
            new_session.course = course
            new_session.start = arrow.get(new_session.start, 'Asia/Bangkok').datetime
            new_session.end = arrow.get(new_session.end, 'Asia/Bangkok').datetime
            if not is_datetime_valid(new_session.start, new_session.end):
                form.start.data = new_session.start
                form.end.data = new_session.end
                return render_template('eduqa/QA/assignment_session_edit.html',
                                       form=form, course=course, localtz=localtz)
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            course.updater = current_user
            db.session.add(new_session)
            db.session.commit()
            flash(u'เพิ่มกิจกรรมเรียบร้อยแล้ว', 'success')
            return redirect(url_for('eduqa.show_course_detail', course_id=course.id))
        else:
            flash(u'เกิดปัญหาในการบันทึกข้อมูล', 'warning')
    return render_template('eduqa/QA/assignment_session_edit.html', form=form, course=course, localtz=localtz)


@edu.route('/qa/courses/<int:course_id>/assignments/<int:session_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_session_assignment(course_id, session_id):
    course = EduQACourse.query.get(course_id)
    a_session = EduQACourseAssignmentSession.query.get(session_id)
    AssignmentInstructorForm = create_assignment_instructors_form(course)
    form = AssignmentInstructorForm(obj=a_session)
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(a_session)
            a_session.course = course
            course.updater = current_user
            a_session.start = arrow.get(a_session.start, 'Asia/Bangkok').datetime
            a_session.end = arrow.get(a_session.end, 'Asia/Bangkok').datetime
            if not is_datetime_valid(a_session.start, a_session.end):
                form.start.data = a_session.start
                form.end.data = a_session.end
                return render_template('eduqa/QA/session_edit.html',
                                       form=form, course=course, localtz=localtz)
            course.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(a_session)
            db.session.commit()
            flash(u'แก้ไขรายการสอนเรียบร้อยแล้ว', 'success')
            return redirect(url_for('eduqa.show_course_detail', course_id=course.id))
        else:
            for field, error in form.errors.items():
                flash('{}: {}'.format(field, error), 'danger')
    return render_template('eduqa/QA/assignment_session_edit.html',
                           form=form, course=course, session_id=session_id, localtz=localtz)


@edu.route('/qa/assignments/<int:session_id>')
@login_required
def delete_session_assignment(session_id):
    a_session = EduQACourseAssignmentSession.query.get(session_id)
    course_id = a_session.course.id
    if a_session:
        db.session.delete(a_session)
        db.session.commit()
        flash(u'ลบรายการเรียบร้อยแล้ว', 'success')
    else:
        flash(u'ไม่พบรายการ', 'warning')
    return redirect(url_for('eduqa.show_course_detail', course_id=course_id))


@edu.route('/qa/courses/<int:course_id>/learning-outcomes-form-modal', methods=['GET', 'POST'])
@edu.route('/qa/courses/<int:course_id>/learning-outcomes-form-modal/<int:clo_id>',
           methods=['GET', 'POST', 'DELETE', 'PATCH'])
@login_required
def edit_clo(course_id, clo_id=None):
    course = EduQACourse.query.get(course_id)
    if clo_id:
        clo = EduQACourseLearningOutcome.query.get(clo_id)
        form = EduCourseLearningOutcomeForm(obj=clo)
        max_weight = (100 - course.total_clo_percent) + clo.score_weight
        min_weight = clo.total_score_weight
    else:
        form = EduCourseLearningOutcomeForm()
        max_weight = 100 - course.total_clo_percent
        min_weight = 0
        form.score_weight.data = max_weight
    if request.method == 'GET':
        return render_template('eduqa/partials/clo_form_modal.html',
                               max_weight=max_weight,
                               min_weight=min_weight,
                               form=form, course_id=course_id, clo_id=clo_id)
    elif request.method == 'POST':
        form = EduCourseLearningOutcomeForm()
        if form.validate_on_submit():
            new_clo = EduQACourseLearningOutcome()
            form.populate_obj(new_clo)
            new_clo.course_id = course_id
            db.session.add(new_clo)
            db.session.commit()
        else:
            resp = make_response()
            resp.headers['HX-Reswap'] = 'none'
            resp.headers['HX-Trigger-After-Swap'] = json.dumps({'closeModal': float(clo.course.total_clo_percent),
                                                                'dangerAlert': 'Required inputs not given.'})
            return resp
    elif request.method == 'PATCH':
        form.populate_obj(clo)
        db.session.add(clo)
        db.session.commit()
    elif request.method == 'DELETE':
        db.session.delete(clo)
        db.session.commit()
        resp = make_response()
        resp.headers['HX-Trigger-After-Swap'] = json.dumps({'closeModal': float(course.total_clo_percent)})
        return resp
    resp = make_response()
    resp.headers['HX-Refresh'] = 'true'
    return resp


@edu.route('/qa/clos/<int:clo_id>/learning-activities', methods=['GET', 'POST'])
@edu.route('/qa/clos/<int:clo_id>/learning-activities/<int:pair_id>', methods=['GET', 'PATCH', 'POST', 'DELETE'])
@login_required
def edit_learning_activity(clo_id, pair_id=None):
    clo = EduQACourseLearningOutcome.query.get(clo_id)
    if request.method == 'GET':
        if pair_id:
            pair = EduQALearningActivityAssessmentPair.query.get(pair_id)
            form = EduCourseLearningActivityForm()
            form.learning_activity.data = pair.learning_activity
            form.assessments.choices = [(c.id, str(c)) for c in pair.learning_activity.assessments]
            form.assessments.data = pair.learning_activity_assessment_id
            form.score_weight.data = pair.score_weight
            form.note.data = pair.note
            max_score_weight = (clo.score_weight - clo.total_score_weight) + pair.score_weight
        else:
            form = EduCourseLearningActivityForm()
            form.learning_activity.data = EduQALearningActivity.query.first()
            form.assessments.choices = [(c.id, str(c)) for c in form.learning_activity.data.assessments]
            max_score_weight = clo.score_weight - clo.total_score_weight
            form.score_weight.data = max_score_weight

        return render_template('eduqa/partials/learning_activity_form_modal.html',
                               max_score_weight=max_score_weight,
                               form=form,
                               clo_id=clo_id,
                               pair_id=pair_id)
    elif request.method == 'PATCH':
        form = EduCourseLearningActivityForm()
        if form.validate_on_submit():
            activity = form.learning_activity.data
            assessment_id = form.assessments.data
            pair = EduQALearningActivityAssessmentPair.query.get(pair_id)
            pair.learning_activity_assessment_id = assessment_id
            pair.score_weight = form.score_weight.data
            pair.learning_activity = activity
            pair.note = form.note.data
        else:
            resp = make_response()
            resp.headers['Reswap'] = 'none'
            resp.headers['HX-Trigger-After-Swap'] = json.dumps({'closeModal': float(clo.course.total_clo_percent),
                                                                'dangerAlert': 'Required inputs not given.'})
            return resp
    elif request.method == 'POST':
        form = EduCourseLearningActivityForm()
        pair = EduQALearningActivityAssessmentPair(clo=clo,
                                                   learning_activity=form.learning_activity.data,
                                                   learning_activity_assessment_id=form.assessments.data,
                                                   note=form.note.data,
                                                   score_weight=form.score_weight.data)
    db.session.add(pair)
    db.session.commit()
    template = f'''
        <tr id="pair-id-{pair.id}">
            <td>{pair.learning_activity}
                <p class="help is-info">
                    {pair.note or ''}
                </p>
            </td>
            <td>
                {pair.learning_activity_assessment}
            </td>
            <td>
                {pair.score_weight or 0.0}%
            </td>
            <td>
                <a hx-target="#learning-activity-form"
                   hx-swap="innerHTML"
                   hx-get="{url_for('eduqa.edit_learning_activity', clo_id=clo.id, course_id=clo.course_id, pair_id=pair.id)}">
                   <span class="icon">
                       <i class="fas fa-pencil-alt has-text-primary"></i>
                   </span>
                </a>
                <a hx-delete="{url_for('eduqa.delete_learning_activity_assessment_pair', pair_id=pair.id)}"
                   hx-swap="outerHTML swap:1s"
                   hx-confirm="Are you sure?"
                   hx-target="closest tr">
                   <span class="icon">
                       <i class="far fa-trash-alt has-text-danger"></i>
                   </span>
                </a>
            </td>
        </tr>
        '''
    resp = make_response(template)
    resp.headers['HX-Trigger-After-Swap'] = json.dumps({'closeModal': float(clo.course.total_clo_percent)})
    return resp


@edu.route('/qa/clos/<int:clo_id>/learning-activities/<int:pair_id>/report', methods=['GET', 'PATCH'])
@login_required
def report_learning_activity(clo_id, pair_id=None):
    clo = EduQACourseLearningOutcome.query.get(clo_id)
    pair = EduQALearningActivityAssessmentPair.query.get(pair_id)
    form = EduCourseLearningActivityAssessmentReportForm(obj=pair)
    if request.method == 'GET':
        return render_template('eduqa/partials/learning_activity_report_form_modal.html',
                               form=form,
                               clo_id=clo_id,
                               pair_id=pair_id)
    elif request.method == 'PATCH':
        if form.validate_on_submit():
            form.populate_obj(pair)
            db.session.add(pair)
            db.session.commit()
            template = f'<span class="has-text-info"><strong>การสอน:</strong> {pair.problem_detail or "ไม่มี"}<br><strong>การประเมิน:</strong> {pair.assessment_problem_detail or "ไม่มี"}</span>'
            resp = make_response(template)
            resp.headers['HX-Trigger-After-Swap'] = json.dumps({'closeModal': float(clo.course.total_clo_percent),
                                                                'successAlert': 'Report has been saved.'})
            return resp


@edu.route('/qa/clos/<int:clo_id>/assessment-methods', methods=['POST'])
@edu.route('/qa/clos/<int:clo_id>/activities/<int:activity_id>/assessment-methods', methods=['POST'])
@login_required
def get_assessment_methods(clo_id, activity_id=None):
    form = EduCourseLearningActivityForm()
    activity = form.learning_activity.data
    if activity:
        form.assessments.choices = [(c.id, str(c)) for c in activity.assessments]
        if activity_id:
            form.assessments.data = [c.learning_activity_assessment_id for c in
                                     EduQALearningActivityAssessmentPair.query.filter_by(clo_id=clo_id,
                                                                                         learning_activity=activity)]
        return form.assessments()
    else:
        return ''


@edu.route('/qa/courses/<int:course_id>/grading-schemes', methods=['POST'])
@login_required
def update_grading_scheme(course_id):
    course = EduQACourse.query.get(course_id)
    form = EduGradingSchemeForm()
    resp = make_response()
    template = '''<table class="table pt-1" id="grading_scheme_items">
    <thead>
    <th>สัญลักษณ์</th>
    <th>คำอธิบาย</th>
    <th>เกณฑ์</th>
    </thead>
    <tbody>
    '''
    if form.validate_on_submit():
        form.populate_obj(course)
        db.session.add(course)
        db.session.commit()
        resp.headers['HX-Trigger-After-Swap'] = json.dumps({"successAlert": "Grading scheme has been changed."})
        for item in course.grading_scheme.items:
            criteria_item = item.criteria.filter_by(course_id=course_id).first()
            criteria = criteria_item.criteria if criteria_item else ''
            template += f'''
            <tr>
            <td>{item.symbol}</td>
            <td>{item.detail or ''}</td>
            <td>{criteria}</td>
            <tr>
            '''
    else:
        resp.headers['HX-Trigger-After-Swap'] = json.dumps({"dangerAlert": "Error happened."})
    template += '</tbody></table>'
    template += f'''
            <button class="button is-small is-rounded is-primary"
                    hx-target="#grading-scheme-items"
                    hx-swap="innerHTML"
                    hx-get="{url_for('eduqa.update_grading_scheme_criteria', course_id=course.id)}">
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
                <span>แก้ไขเกณฑ์</span>
            </button>
        '''
    resp.response = template
    return resp


@edu.route('/qa/courses/<int:course_id>/grading-scheme-criteria', methods=['GET', 'POST'])
@login_required
def update_grading_scheme_criteria(course_id):
    course = EduQACourse.query.get(course_id)
    resp = make_response()
    template = f'''<form hx-post='{url_for("eduqa.update_grading_scheme_criteria", course_id=course_id)}'>
    <table class="table pt-1" id="grading_scheme_items">
    <thead>
    <th>สัญลักษณ์</th>
    <th>คำอธิบาย</th>
    <th>เกณฑ์</th>
    </thead>
    <tbody>
    '''
    if request.method == 'GET':
        for item in course.grading_scheme.items:
            c = EduQAGradingSchemeItemCriteria.query.filter_by(course_id=course_id, scheme_item=item).first()
            if not c:
                c = EduQAGradingSchemeItemCriteria(course_id=course_id, scheme_item=item)
                db.session.add(c)
                db.session.commit()
            template += f'''
            <tr>
            <td>{item.symbol}</td>
            <td>{item.detail or ''}</td>
            <td>
                <input type="text" class="input" value="{item.criteria.filter_by(course_id=course_id).first().criteria
                                                         or ''}" name="{item.id}"/>
            </td>
            </tr>
            '''
        template += '</tbody></table>'
        template += '<button type="submit" class="button is-small is-rounded is-success">บันทึก</button></form>'

    if request.method == 'POST':
        for item_id, value in request.form.items():
            criteria_item = EduQAGradingSchemeItemCriteria.query.filter_by(scheme_item_id=int(item_id),
                                                                           course_id=course_id).first()
            criteria_item.criteria = value
            db.session.add(criteria_item)
        db.session.commit()
        for item in course.grading_scheme.items:
            template += f'''
            <tr>
            <td>{item.symbol}</td>
            <td>{item.detail or ''}</td>
            <td>{item.criteria.filter_by(course_id=course_id).first().criteria or ''}</td>
            </tr>
            '''
        template += '</tbody></table>'
        template += f'''
            <button class="button is-small is-rounded is-primary"
                    hx-target="#grading-scheme-items"
                    hx-swap="innerHTML"
                    hx-get="{url_for('eduqa.update_grading_scheme_criteria', course_id=course.id)}">
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
                <span>แก้ไขเกณฑ์</span>
            </button>
        '''
        resp.headers['HX-Trigger-After-Swap'] = json.dumps({"successAlert": "Grading scheme criteria have been saved."})
        # resp.headers['HX-Trigger-After-Swap'] = json.dumps({"dangerAlert": "Error happened."})
    resp.response = template
    return resp


@edu.route('/qa/learning-activity-assessment-method-pair/<int:pair_id>', methods=['DELETE'])
@login_required
def delete_learning_activity_assessment_pair(pair_id):
    pair = EduQALearningActivityAssessmentPair.query.get(pair_id)
    db.session.delete(pair)
    db.session.commit()
    return ''


@edu.route('/qa/course/<int:course_id>/formative-assessments', methods=['GET', 'POST'])
@edu.route('/qa/course/<int:course_id>/formative-assessments/<int:assessment_id>',
           methods=['GET', 'PATCH', 'POST', 'DELETE'])
@login_required
def edit_formative_assessment(course_id, assessment_id=None):
    if request.method == 'GET':
        if assessment_id:
            assessment = EduQAFormativeAssessment.query.get(assessment_id)
            form = EduFormativeAssessmentForm(obj=assessment)

            return render_template('eduqa/partials/formative_assessment_form_modal.html',
                                   form=form, course_id=course_id, assessment_id=assessment_id)
        else:
            form = EduFormativeAssessmentForm()
            return render_template('eduqa/partials/formative_assessment_form_modal.html',
                                   form=form, course_id=course_id)
    if request.method == 'POST':
        form = EduFormativeAssessmentForm()
        if form.validate_on_submit():
            assessment = EduQAFormativeAssessment()
            form.populate_obj(assessment)
            assessment.course_id = course_id
            db.session.add(assessment)
    elif request.method == 'PATCH':
        form = EduFormativeAssessmentForm()
        assessment = EduQAFormativeAssessment.query.get(assessment_id)
        form.populate_obj(assessment)
        db.session.add(assessment)
    elif request.method == 'DELETE':
        assessment = EduQAFormativeAssessment.query.get(assessment_id)
        db.session.delete(assessment)

    db.session.commit()
    resp = make_response()
    resp.headers['HX-Refresh'] = 'true'
    return resp


@edu.route('/qa/course/<int:course_id>/materials/<mtype>', methods=['GET', 'POST'])
@edu.route('/qa/course/<int:course_id>/materials/<int:item_id>/<mtype>',
           methods=['GET', 'PATCH', 'POST', 'DELETE'])
@login_required
def edit_course_material(course_id, mtype, item_id=None):
    material_types = {
        'required': EduQACourseRequiredMaterials,
        'suggested': EduQACourseSuggestedMaterials,
        'resource': EduQACourseResources
    }
    material_forms = {
        'required': EduQACourseRequiredMaterialsForm,
        'suggested': EduQACourseSuggestedMaterialsForm,
        'resource': EduQACourseResourcesForm
    }
    if request.method == 'GET':
        if item_id:
            item = material_types[mtype].query.get(item_id)
            form = material_forms[mtype](obj=item)
            return render_template('eduqa/partials/materials_form_modal.html',
                                   mtype=mtype, form=form, course_id=course_id, item_id=item_id)
        else:
            form = material_forms[mtype]()
            return render_template('eduqa/partials/materials_form_modal.html',
                                   form=form, course_id=course_id, mtype=mtype)
    if request.method == 'POST':
        form = material_forms[mtype]()
        if form.validate_on_submit():
            item = material_types[mtype]()
            form.populate_obj(item)
            item.course_id = course_id
            db.session.add(item)
    elif request.method == 'PATCH':
        form = material_forms[mtype]()
        item = material_types[mtype].query.get(item_id)
        form.populate_obj(item)
        db.session.add(item)
    elif request.method == 'DELETE':
        item = material_types[mtype].query.get(item_id)
        db.session.delete(item)

    db.session.commit()
    resp = make_response()
    resp.headers['HX-Refresh'] = 'true'
    return resp


@edu.route('/qa/course/<int:course_id>/revision-plan', methods=['GET', 'PATCH'])
@login_required
def edit_course_revision_plan(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.revision_plan = request.form.get('revision_plan')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.revision_plan}
            <a hx-get="{url_for('eduqa.edit_course_revision_plan', course_id=course.id)}"
               hx-target="#revision-plan" hx-swap="innerHTML swap:1s"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#revision-plan' hx-swap='innerHTML swap:1s'>
        <textarea name='revision_plan' class='textarea'>{}</textarea>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_revision_plan', course_id=course_id), course.revision_plan)


@edu.route('/qa/course/<int:course_id>/update-plan', methods=['GET', 'PATCH'])
@login_required
def edit_course_update_plan(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.update_plan = request.form.get('update_plan')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.update_plan}
            <a hx-get="{url_for('eduqa.edit_course_update_plan', course_id=course.id)}"
               hx-target="#update-plan" hx-swap="innerHTML swap:1s"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#update-plan' hx-swap='innerHTML swap:1s'>
        <div id="update-plan-input" class="control is-large">
        <textarea name='update_plan' class='textarea'>{}</textarea>
        </div>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_update_plan', course_id=course_id), course.update_plan)


@edu.route('/qa/course/<int:course_id>/student-numbers', methods=['GET', 'PATCH'])
@login_required
def edit_course_student_numbers(course_id):
    course = EduQACourse.query.get(course_id)
    form = EduCourseStudentNumberForm(obj=course)
    if request.method == 'PATCH':
        form.populate_obj(course)
        db.session.add(course)
        db.session.commit()
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    return render_template('eduqa/partials/student_numbers.html', form=form, course_id=course_id)


@edu.route('/qa/course/<int:course_id>/grade-deviation', methods=['GET', 'PATCH'])
@login_required
def edit_course_grade_deviation(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.grade_deviation = request.form.get('grade_deviation')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.grade_deviation}
            <a hx-get="{url_for('eduqa.edit_course_grade_deviation', course_id=course.id)}"
               hx-target="#grade-deviation" hx-swap="innerHTML swap:1s"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#grade-deviation' hx-swap='innerHTML swap:1s'>
        <textarea name='grade_deviation' class='textarea'>{}</textarea>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_grade_deviation', course_id=course_id), course.grade_deviation)


@edu.route('/qa/course/<int:course_id>/suggestion', methods=['GET', 'PATCH'])
@login_required
def edit_course_suggestion(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.course_suggestion = request.form.get('course-suggestion')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.course_suggestion}
            <a hx-get="{url_for('eduqa.edit_course_suggestion', course_id=course.id)}"
               hx-target="#course-suggestion" hx-swap="innerHTML swap:1s"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#course-suggestion' hx-swap='innerHTML swap:1s' hx-indicator="#course-suggestion-input">
        <div class="control is-large" id="course-suggestion-input">
        <textarea name='course-suggestion' class='textarea'>{}</textarea>
        </div>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_suggestion', course_id=course_id), course.course_suggestion)


@edu.route('/qa/course/<int:course_id>/evaluation-plan', methods=['GET', 'PATCH'])
@login_required
def edit_course_evaluation_plan(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.evaluation_plan = request.form.get('evaluation_plan')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.evaluation_plan}
            <a hx-get="{url_for('eduqa.edit_course_evaluation_plan', course_id=course.id)}"
               hx-target="#evaluation-plan" hx-swap="innerHTML"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#evaluation-plan' hx-swap='innerHTML' hx-indicator="evaluation-plan-input">
        <div class="control is-large" id="evaluation-plan-input">
        <textarea name='evaluation_plan' class='textarea'>{}</textarea>
        </div>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_evaluation_plan', course_id=course_id),
               course.evaluation_plan,
               url_for('eduqa.edit_course_evaluation_plan', course_id=course_id)
               )


@edu.route('/qa/course/<int:course_id>/student-eval-major-comment', methods=['GET', 'PATCH'])
@login_required
def edit_student_eval_major_comment(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.student_eval_major_comment = request.form.get('student_eval_major_comment')
        db.session.add(course)
        db.session.commit()
        print('Updated student eval major comment')
        return f'''
            {course.student_eval_major_comment}
            <a hx-get="{url_for('eduqa.edit_student_eval_major_comment', course_id=course.id)}"
               hx-target="#student-eval-major-comment" hx-swap="innerHTML swap:1s"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch="{}" hx-target="#student-eval-major-comment" hx-swap="innerHTML swap:1s" hx-indicator="#student_eval_major_comment_input">
        <div class="control is-large" id="student_eval_major_comment_input">
        <textarea name="student_eval_major_comment" class='textarea'>{}</textarea>
        </div>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
            <span>save</span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_student_eval_major_comment', course_id=course_id),
               course.student_eval_major_comment or '')


@edu.route('/qa/course/<int:course_id>/grade-correction', methods=['GET', 'PATCH'])
@login_required
def edit_course_grade_correction(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.grade_correction = request.form.get('grade_correction')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.grade_correction}
            <a hx-get="{url_for('eduqa.edit_course_grade_correction', course_id=course.id)}"
               hx-target="#grade-correction" hx-swap="innerHTML"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#grade-correction' hx-swap='innerHTML swap:1s' hx-indicator="#grade-correction-input">
        <div class="control is-large" id="grade-correction-input">
        <textarea name='grade_correction' class='textarea'>{}</textarea>
        </div>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_grade_correction', course_id=course_id), course.grade_correction)


@edu.route('/qa/course/<int:course_id>/grade-petition', methods=['GET', 'PATCH'])
@login_required
def edit_course_grade_petition(course_id):
    course = EduQACourse.query.get(course_id)
    if request.method == 'PATCH':
        course.grade_petition = request.form.get('grade_petition')
        db.session.add(course)
        db.session.commit()
        return f'''
            {course.grade_petition}
            <a hx-get="{url_for('eduqa.edit_course_grade_petition', course_id=course.id)}"
               hx-target="#grade-petition" hx-swap="innerHTML"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil has-text-primary"></i>
                </span>
            </a>
        '''

    return '''
    <form hx-patch='{}' hx-target='#grade-petition' hx-swap='innerHTML swap:1s' hx-indicator="#grade-petition-input">
        <div class="control is-large" id="grade-petition-input">
        <textarea name='grade_petition' class='textarea'>{}</textarea>
        </div>
        <button type=submit class='button is-success mt-2' >
            <span class='icon'>
                <i class="fa-solid fa-floppy-disk"></i>
            </span>
        </button>
    </form>
    '''.format(url_for('eduqa.edit_course_grade_petition', course_id=course_id), course.grade_petition)


@edu.route('/qa/clos/<int:clo_id>/plos', methods=['GET', 'PATCH'])
@login_required
def edit_clo_plo(clo_id):
    clo = EduQACourseLearningOutcome.query.get(clo_id)
    EduQACLOAndPLOForm = create_clo_plo_form(clo.course.revision_id)
    form = EduQACLOAndPLOForm(obj=clo)
    if request.method == 'PATCH':
        form.populate_obj(clo)
        db.session.add(clo)
        db.session.commit()
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    return render_template('eduqa/partials/clo_plo_form_modal.html', form=form, clo_id=clo_id)


def _get_teaching_hours_summary_rows(revision_id, year=None):
    query = EduQACourseSession.query.join(EduQACourseSession.course).filter(
        EduQACourse.revision_id == revision_id
    ).options(
        joinedload(EduQACourseSession.course),
        selectinload(EduQACourseSession.instructors)
        .joinedload(EduQAInstructor.account)
        .joinedload(StaffAccount.personal_info)
        .joinedload(StaffPersonalInfo.job_position),
        selectinload(EduQACourseSession.instructors)
        .joinedload(EduQAInstructor.account)
        .joinedload(StaffAccount.personal_info)
        .selectinload(StaffPersonalInfo.academic_positions)
        .joinedload(StaffAcademicPositionRecord.position)
    )
    if year is not None:
        query = query.filter(EduQACourse.academic_year == year)

    sessions = query.all()
    if not sessions:
        return []

    session_ids = [session.id for session in sessions]
    factors = {}
    for detail in EduQACourseSessionDetail.query.filter(
            EduQACourseSessionDetail.session_id.in_(session_ids)
    ).order_by(EduQACourseSessionDetail.id).all():
        factors.setdefault((detail.session_id, detail.staff_id), detail.factor or 1)

    rows = []
    for course_session in sessions:
        for instructor in course_session.instructors:
            rows.append({
                'course': course_session.course.en_code,
                'instructor': instructor.account.personal_info.fullname,
                'seconds': course_session.total_seconds * factors.get(
                    (course_session.id, instructor.account_id), 1
                )
            })
    return rows


def _build_teaching_hours_summary(rows, per_40_hours=False):
    if not rows:
        return pd.DataFrame()
    summary = pd.DataFrame(rows).pivot_table(
        index='instructor',
        columns='course',
        values='seconds',
        aggfunc='sum',
        margins=True
    )
    if per_40_hours:
        return summary.apply(lambda column: (column // 3600) / 40.0).fillna('')
    return summary.apply(lambda column: column // 3600).fillna('')


def _get_course_credits(revision_id, year=None):
    courses = EduQACourse.query.filter_by(revision_id=revision_id)
    if year is not None:
        courses = courses.filter_by(academic_year=year)
    return {
        course.en_code: (course.lecture_credit or 0, course.lab_credit or 0)
        for course in courses.with_entities(
            EduQACourse.en_code,
            EduQACourse.lecture_credit,
            EduQACourse.lab_credit
        ).all()
    }


@edu.route('/qa/revisions/<int:revision_id>/summary/hours')
@login_required
def show_hours_summary_all(revision_id):
    revision = EduQACurriculumnRevision.query.get(revision_id)
    rows = _get_teaching_hours_summary_rows(revision_id)
    sum_hours = _build_teaching_hours_summary(rows, per_40_hours=True)
    return render_template('eduqa/QA/mtc/summary_hours_all_courses.html',
                           sum_hours=sum_hours,
                           course_credits=_get_course_credits(revision_id),
                           revision_id=revision_id)


@edu.route('/qa/teaching-hours-summary')
@login_required
def teaching_hours_index():
    records = EduQACurriculumnRevision.query.all()
    return render_template('eduqa/QA/teaching_hours_index.html', records=records)


@edu.route('/qa/revisions/<int:revision_id>/summary/yearly')
@login_required
def show_hours_summary_by_year(revision_id):
    year = request.args.get('year')
    revision = EduQACurriculumnRevision.query.get(revision_id)
    all_years = EduQACourse.query.filter_by(revision_id=revision_id) \
        .filter(EduQACourse.academic_year.isnot(None), EduQACourse.academic_year != '') \
        .with_entities(EduQACourse.academic_year).distinct()
    all_years = sorted(str(y[0]) for y in all_years)
    if all_years:
        if year not in all_years:
            year = all_years[0]
        data = _get_teaching_hours_summary_rows(revision_id, year=year)
        if data:
            sum_hours = _build_teaching_hours_summary(data)
        else:
            sum_hours = pd.DataFrame()
        return render_template('eduqa/QA/mtc/summary_hours_all_courses.html',
                               sum_hours=sum_hours,
                               course_credits=_get_course_credits(revision_id, year=year),
                               year=year,
                               years=all_years,
                               revision=revision,
                               revision_id=revision_id)
    return 'No data available.'


@edu.route('/qa/backoffice/students', methods=['GET', 'POST'])
@login_required
def manage_student_list():
    form_data = request.form
    revision_id = request.args.get('revision_id', type=int)
    if request.method == 'POST':
        program_id = form_data.get('program_id')
        curriculum_id = form_data.get('curriculum_id')
        revision_id = form_data.get('revision_id')
        if program_id and curriculum_id and revision_id:
            resp = make_response()
            resp.headers['HX-Redirect'] = url_for('eduqa.list_all_courses', revision_id=revision_id)
            return resp
    return render_template('eduqa/QA/backoffice/student_list_index.html', revision_id=revision_id)


@edu.route('/qa/backoffice/revisions/<int:revision_id>/courses')
@login_required
def list_all_courses(revision_id):
    revision = EduQACurriculumnRevision.query.get(revision_id)
    return render_template('eduqa/QA/backoffice/course_list.html', revision=revision)


@edu.route('/htmx/qa/programs', methods=['GET', 'POST'])
@login_required
def htmx_programs():
    form_data = request.form
    program_id = int(form_data.get('program_id')) if form_data.get('program_id') else None
    curriculum_id = int(form_data.get('curriculum_id')) if form_data.get('curriculum_id') else None
    revision_id = int(form_data.get('revision_id')) if form_data.get('revision_id') else None
    template = ''
    selector = request.headers.get('HX-Trigger')
    if selector == 'program-select':
        revision_id = request.args.get('revision_id', type=int)
        if not program_id and revision_id:
            rev = EduQACurriculumnRevision.query.get(revision_id)
            curr = rev.curriculum
            prog = curr.program
        else:
            prog = EduQAProgram.query.get(program_id) if program_id else EduQAProgram.query.first()
            curr = prog.curriculums[0] if prog.curriculums else None
            rev = curr.revisions[0] if curr and curr.revisions else None
    if selector == 'curriculum-select':
        curr = EduQACurriculum.query.get(curriculum_id)
        prog = EduQAProgram.query.get(program_id)
        rev = curr.revisions[0] if curr.revisions else None
    if selector == 'revision-select':
        rev = EduQACurriculumnRevision.query.get(revision_id)
        curr = rev.curriculum
        prog = curr.program

    for p in EduQAProgram.query:
        selected = 'selected' if p.id == prog.id else ''
        template += f'<option value={p.id} {selected}>{p.name}</option>'

    template += '<select id="curriculum-select" name="curriculum_id" hx-swap-oob="true" hx-post="{}" hx-trigger="change">' \
        .format(url_for('eduqa.htmx_programs'))
    for c in prog.curriculums:
        selected = 'selected' if curr and c.id == curr.id else ''
        template += f'<option value={c.id} {selected}>{c.th_name}</option>'
    template += '</select>'

    template += '<select id="revision-select" name="revision_id" hx-swap-oob="true" hx-post="{}" hx-trigger="change">' \
        .format(url_for('eduqa.htmx_programs'))
    if curr and curr.revisions:
        for r in curr.revisions:
            selected = 'selected' if rev and r.id == rev.id else ''
            template += f'<option value={r.id} {selected}>{r.revision_year.year + 543}</option>'
    template += '</select>'

    resp = make_response(template)
    if rev:
        resp.headers['HX-Trigger-After-Swap'] = json.dumps(
            {'reloadDataTable':
                {
                    'url': url_for('eduqa.get_all_courses_for_the_revision', revision_id=rev.id)
                }
            })
    return resp


@edu.route('/api/revisions/courses')
@edu.route('/api/revisions/<int:revision_id>/courses')
@login_required
def get_all_courses_for_the_revision(revision_id=None):
    data = []
    if revision_id:
        revision = EduQACurriculumnRevision.query.get(revision_id)
        for course in revision.courses:
            grade_reports = 0
            for en in course.enrollments:
                if en.latest_grade_record:
                    if en.latest_grade_record.grade and en.latest_grade_record.submitted_at:
                        grade_reports += 1
            data.append({
                'th_code': f'{course.th_code} ({course.en_code})',
                'th_name': course.th_name,
                'en_name': course.en_name,
                'student_year': course.student_year,
                'semester': course.semester,
                'academic_year': course.academic_year,
                'enrollments': len(course.enrollments),
                'grade_reports': grade_reports,
                'id': course.id,
            })
    return {'data': data}


@edu.route('/courses/<int:course_id>/enrollments', methods=['GET', 'POST'])
@education_permission.require()
@login_required
def list_all_enrollments(course_id):
    course = EduQACourse.query.get(course_id)
    return render_template('eduqa/QA/backoffice/enrollments.html', course=course)


@edu.route('/revisions/<int:revision_id>/students', methods=['POST', 'GET'])
@login_required
def upload_students(revision_id):
    form = StudentUploadForm()
    revision = EduQACurriculumnRevision.query.get(revision_id)
    if form.validate_on_submit():
        f = form.upload_file.data
        df = pd.read_excel(f, skiprows=3, engine='openpyxl')
        if request.args.get('preview', 'no') == 'yes':
            en_code = df['Subject Code'][0]
            course = EduQACourse.query.filter_by(en_code=en_code,
                                                 academic_year=form.academic_year.data,
                                                 revision_id=revision_id).first()
            create_class = 'It will be created per your request.' if form.create_class.data else 'It will not be created.'
            template = ''
            if not course:
                template += f'<h1 class="title is-size-4 has-text-danger">{en_code} for year {form.academic_year.data} does not exists. {create_class}</h1>'
            else:
                template += f'<h1 class="title is-size-4 has-text-info">Subject code={en_code} for year {form.academic_year.data} exists.</h1>'
            template += df.to_html()
            return template
        else:
            row = df.iloc[0]
            course = EduQACourse.query.filter_by(en_code=row[2],
                                                 academic_year=form.academic_year.data,
                                                 revision_id=revision_id).first()
            if not course:
                if form.create_class.data:
                    course = EduQACourse(en_code=row[2],
                                         th_code=row[2],
                                         en_name=row[4],
                                         th_name=row[5],
                                         student_year=form.student_year.data,
                                         semester=form.semester.data,
                                         revision_id=revision_id,
                                         academic_year=form.academic_year.data,
                                         creator=current_user,
                                         )
                    db.session.add(course)
            enrollments = []
            new_students = 0
            for idx, row in df.iterrows():
                if not pd.isna(row[1]):
                    student = EduQAStudent.query.filter_by(student_id=row[1]).first()
                    if not student:
                        student = EduQAStudent(
                            student_id=row[1],
                            en_title=row[7],
                            en_name=row[8],
                            th_title=row[9],
                            th_name=row[10],
                            status=row[11]
                        )
                        db.session.add(student)
                        new_students += 1
                    enrollments.append(student)
            db.session.commit()
            new_enrolls = 0
            for student in enrollments:
                enroll_ = EduQAEnrollment.query.filter_by(student=student, course=course).first()
                if not enroll_:
                    EduQAEnrollment(student=student, course=course)
                    new_enrolls += 1
                    db.session.add(course)
            db.session.commit()
            flash(f'{new_students} students have been uploaded and {new_enrolls} enrolled to the course.', 'success')
            resp = make_response()
            resp.headers['HX-Redirect'] = url_for('eduqa.upload_students', revision_id=revision_id)
            return resp
    if form.errors:
        return '<h1 class="title is-size-4 has-text-danger">Data file is required.</h1>'
    return render_template('eduqa/QA/backoffice/student_list_upload_form.html',
                           form=form, revision_id=revision_id, revision=revision)


@edu.route('/courses/<int:course_id>/grade', methods=['POST', 'GET'])
@login_required
def upload_grades(course_id):
    form = StudentGradeReportUploadForm()
    course = EduQACourse.query.get(course_id)
    if form.validate_on_submit():
        f = form.upload_file.data
        df = pd.read_excel(f, sheet_name='Sheet1')
        if request.args.get('preview', 'no') == 'yes':
            template = ''
            template += df.to_html()
            return template
        else:
            for idx, row in df.iterrows():
                student = EduQAStudent.query.filter_by(student_id=row[0]).first()
                if student:
                    enrollment = EduQAEnrollment.query.filter_by(student=student, course_id=course.id).first()
                    if enrollment:
                        grade_report = EduQAStudentGradeReport(enrollment=enrollment,
                                                               grade=row[2],
                                                               creator=current_user,
                                                               )
                        db.session.add(grade_report)
                else:
                    print(f'Student with ID={row[0]} is not found.')
            db.session.commit()
            flash(f'Grade have been reported.', 'success')
            resp = make_response()
            resp.headers['HX-Redirect'] = url_for('eduqa.upload_grades', course_id=course_id)
            return resp
    if form.errors:
        return '<h1 class="title is-size-4 has-text-danger">Data file is required.</h1>'
    return render_template('eduqa/QA/student_grade_upload_form.html',
                           form=form, course=course)


@edu.route('/courses/<int:course_id>/grades/submit', methods=['POST'])
@login_required
def submit_grades(course_id):
    for en in EduQAEnrollment.query.filter_by(course_id=course_id):
        if en.latest_grade_record:
            if en.latest_grade_record.grade and not en.latest_grade_record.submitted_at:
                en.latest_grade_record.submitted_at = arrow.now('Asia/Bangkok').datetime
                db.session.add(en)
    db.session.commit()
    flash('Grades have been submitted.', 'success')
    resp = make_response()
    resp.headers['HX-Redirect'] = url_for('eduqa.upload_grades', course_id=course_id)
    return resp


@edu.route('/courses/<int:course_id>/students/download', methods=['POST', 'GET'])
@login_required
def download_students(course_id):
    name_only = request.args.get('nameonly', 'false')
    course = EduQACourse.query.get(course_id)
    data = []
    for student in course.students:
        if name_only == 'false':
            data.append({
                'studentID': student.student_id,
                'name': f'{student.th_title}{student.th_name}',
                'grade': '',
            })
        elif name_only == 'true':
            data.append({
                'studentID': student.student_id,
                'th_title': f'{student.th_title}',
                'th_name': f'{student.th_name}',
                'en_title': f'{student.en_title.upper()}',
                'en_name': f'{student.en_name}',
            })

    df = pd.DataFrame(data)
    output = io.BytesIO()
    df.to_excel(output, index=False)
    output.seek(0)
    suffix = 'grades' if name_only == 'false' else 'students'
    return send_file(output, download_name=f'{course.en_code}_{suffix}.xlsx')


@edu.route('/courses/<int:course_id>/students/show', methods=['GET'])
@login_required
def show_students(course_id):
    course = EduQACourse.query.get(course_id)
    data = []
    for student in course.students:
        data.append({
            'studentID': student.student_id,
            'คำนำหน้า': f'{student.th_title}',
            'ชื่อ': f'{student.th_name}',
            'Title': f'{student.en_title.upper()}',
            'Name': f'{student.en_name}',
        })

    df = pd.DataFrame(data)
    if request.args.get('hide') is None:
        url = url_for('eduqa.show_students', course_id=course_id, hide='true')
        return df.to_html() + f'<a class="button is-small is-info is-rounded" hx-target="#student-list" hx-get="{url}" hx-swap-oob="true" id="hide-btn"><span class="icon"><i class="fas fa-chevron-up"></i></span><span>hide</span></a>'
    else:
        url = url_for('eduqa.show_students', course_id=course_id)
        template = f'<a class="button is-info is-small is-rounded" hx-target="#student-list" hx-get="{url}" hx-swap-oob="true" id="hide-btn"><span class="icon"><i class="fas fa-chevron-down"></i></span><span>show</span></a>'
        resp = make_response(template)
        return resp


@edu.route('/backoffice/courses/<int:course_id>/grades/download')
@education_permission.require()
@login_required
def download_grade_report(course_id):
    course = EduQACourse.query.get(course_id)
    data = []
    for en in course.enrollments:
        if en.latest_grade_record and en.latest_grade_record.submitted_at:
            grade_report = en.latest_grade_record.grade or None
        else:
            grade_report = None
        data.append({
            'studentID': en.student.student_id,
            'grade': grade_report,
        })

    df = pd.DataFrame(data)
    output = io.BytesIO()
    df.to_excel(output, index=False)
    output.seek(0)
    return send_file(output, download_name=f'{course.en_code}_grades.xlsx')


@edu.route('/courses/<int:course_id>/enrollments/<int:enroll_id>/grade/edit', methods=['PATCH', 'GET'])
@login_required
def edit_grade_report(course_id, enroll_id):
    form = StudentGradeEditForm()
    course = EduQACourse.query.get(course_id)
    enrollment = EduQAEnrollment.query.get(enroll_id)
    if course.grading_scheme:
        form.grade.choices = [('', 'No grade')] + [(c.symbol, c.symbol) for c in course.grading_scheme.items]
    else:
        form.grade.choices = [('', 'No grade')] + [(c.symbol, c.symbol) for c in EduQAGradingSchemeItem.query]

    if enrollment.latest_grade_record:
        form.grade.default = enrollment.latest_grade_record.grade

    if request.method == 'PATCH':
        grade_record = EduQAStudentGradeReport(grade=form.grade.data,
                                               enrollment=enrollment,
                                               updater=current_user,
                                               creator=current_user,
                                               )
        db.session.add(grade_record)
        db.session.commit()
        template = f'''
        <td>{enrollment.student.student_id}</td>
        <td>{enrollment.student.th_name}</td>
        <td>{grade_record.grade or 'No grade'}</td>
        <td>ยังไม่ได้ส่ง</td>
        <td>
            <a hx-get="{url_for('eduqa.edit_grade_report', course_id=course.id, enroll_id=enrollment.id)}"
               hx-swap="innerHTML"
               hx-target="#grade-edit-modal-container"
            >
                <span class="icon">
                    <i class="fa-solid fa-pencil"></i>
                </span>
            </a>
        </td>
        '''
        print(template)
        resp = make_response(template)
        resp.headers['HX-Trigger-After-Swap'] = 'closeModal'
        resp.headers['HX-Reswap'] = 'innerHTML'
        resp.headers['HX-Retarget'] = f'#grade-record-{enroll_id}'
        return resp

    return render_template('eduqa/partials/grade_edit_form.html',
                           form=form, course_id=course_id, enroll_id=enroll_id)


@edu.route('/backoffice/courses/<int:course_id>/grades')
@education_permission.require()
@login_required
def show_grade_report(course_id):
    course = EduQACourse.query.get(course_id)
    grade_counts = defaultdict(int)
    for en in course.enrollments:
        if en.latest_grade_record and en.latest_grade_record.submitted_at:
            grade_report = en.latest_grade_record.grade or 'No grade'
        else:
            grade_report = 'No grade'
        grade_counts[grade_report] += 1

    if course.grading_scheme:
        grade_items = [item.symbol for item in course.grading_scheme.items]
    else:
        grade_items = sorted([symbol or 'No grade' for symbol in grade_counts.keys()])

    return render_template('eduqa/partials/student_grade_modal.html',
                           course=course, grade_items=grade_items, grade_counts=grade_counts)


@edu.route('/courses/<int:course_id>/import')
@login_required
def import_course_data(course_id):
    course = EduQACourse.query.get(course_id)
    return render_template('eduqa/partials/course_data_import.html', course=course)


@edu.route('/coures/<int:course_id>/instructor-evaluation')
def instructor_evaluation(course_id):
    course = EduQACourse.query.get(course_id)
    return render_template('eduqa/QA/instructor_evaluation.html', course=course)


@edu.route('/courses/<int:course_id>/instructors/<int:instructor_id>/sessions')
def list_instructor_sessions(course_id, instructor_id):
    instructor = EduQAInstructor.query.get(instructor_id)
    return render_template('eduqa/partials/instructor_topics.html',
                           instructor=instructor, course_id=course_id)


@edu.route('/courses/<int:course_id>/instructors/<int:instructor_id>/evaluation-form', methods=['GET', 'POST'])
def instructor_evaluation_form(course_id, instructor_id):
    categories = EduQAInstructorEvaluationCategory.query.all()
    choices = EduQAInstructorEvaluationChoice.query.order_by(EduQAInstructorEvaluationChoice.score.desc())
    if request.method == 'POST':
        form = request.form
        eval = EduQAInstructorEvaluation(course_id=course_id, instructor_id=instructor_id)
        for field, value in form.items():
            if field.startswith('item'):
                _, item_id = field.split('-')
                eval_result = EduQAInstructorEvaluationResult(evaluation_item_id=int(item_id), evaluation=eval)
                eval_result.choice_id = int(value)
                db.session.add(eval_result)
            elif field == 'suggestion':
                eval.suggestion = value
        db.session.add(eval)
        db.session.commit()
        resp = make_response()
        resp.headers['HX-Trigger'] = 'closeModal'
        return resp
    return render_template('eduqa/partials/instructor_evaluation_form.html',
                           categories=categories,
                           choices=choices,
                           course_id=course_id,
                           instructor_id=instructor_id)


@edu.route('/courses/<int:course_id>/instructors/<int:instructor_id>/evaluation-result')
@login_required
def instructor_evaluation_result(course_id, instructor_id):
    course = EduQACourse.query.get(course_id)
    categories = EduQAInstructorEvaluationCategory.query.all()
    return render_template('eduqa/partials/instructor_evaluation_result.html',
                           categories=categories, course=course, instructor_id=instructor_id)


@edu.route('/courses/search')
def search_course():
    course_code = request.args.get('course_code')
    source = request.args.get('source')
    display_revision = request.args.get('display_revision') == 'true'
    if course_code:
        courses = EduQACourse.query.filter(or_(EduQACourse.en_code.like('%{}%'.format(course_code)),
                                               EduQACourse.th_code.like('%{}%'.format(course_code))))
        template = '<table class="table is-fullwidth">'
        if display_revision:
            template += '<thead><th>Course</th><th>Curriculum revision</th><th>Semester</th><th>Year</th></thead>'
        else:
            template += '<thead><th>Course</th><th>Semester</th><th>Year</th></thead>'
        for c in courses:
            if source == 'backoffice':
                course_url = url_for('eduqa.show_course_detail_public', course_id=c.id,
                                     source=source, _anchor='section-4')
            else:
                course_url = url_for('eduqa.show_course_detail', course_id=c.id,
                                     _anchor='section-4')
            if display_revision:
                revision = c.revision
                curriculum_revision = str(revision) if revision else '-'
                template += '<tr><td><a href="{}">{} ({})</a></td><td>{}</td><td>{}</td><td>{}</td>'.format(
                    course_url, c.th_name, c.en_code, curriculum_revision, c.semester, c.academic_year)
            else:
                template += '<tr><td><a href="{}">{} ({})</a></td><td>{}</td><td>{}</td>'.format(course_url,
                                                                                                 c.th_name,
                                                                                                 c.en_code,
                                                                                                 c.semester,
                                                                                                 c.academic_year)
        if not courses.count():
            template += '<tbody><tr><td colspan="{}">หากไม่พบรายวิชา คลิก เพิ่มรายวิชาเพื่อสร้างใหม่</td></tr></tbody>'.format(
                4 if display_revision else 3)
        template += '</table>'
        return template
    return ''


sarabun_font = TTFont('Sarabun', 'app/static/fonts/THSarabunNew.ttf')
bold_sarabun_font = TTFont('SarabunBold', 'app/static/fonts/THSarabunNewBold.ttf')
pdfmetrics.registerFont(sarabun_font)
pdfmetrics.registerFont(bold_sarabun_font)
style_sheet = getSampleStyleSheet()
style_sheet.add(ParagraphStyle(name='ThaiStyle', fontName='Sarabun', fontSize=14))
style_sheet.add(ParagraphStyle(name='ThaiStyleSmall', fontName='Sarabun', fontSize=9))
style_sheet.add(ParagraphStyle(name='ThaiStylePageHeader',
                               fontName='Sarabun',
                               fontSize=9,
                               borderWidth=0.5,
                               borderColor='#000000',
                               borderPadding=(7, 2, 10)
                               ))
style_sheet.add(ParagraphStyle(name='ThaiStyleNumber', fontName='Sarabun', fontSize=14, alignment=TA_RIGHT))
style_sheet.add(ParagraphStyle(name='ThaiStyleCenter', fontName='Sarabun', fontSize=14, alignment=TA_CENTER))
style_sheet.add(ParagraphStyle(name='ThaiStyleHeaderCenter',
                               fontName='SarabunBold',
                               fontSize=16,
                               leading=18,
                               alignment=TA_CENTER))
style_sheet.add(ParagraphStyle(name='ThaiStyleTableHeaderCenter',
                               fontName='SarabunBold',
                               fontSize=14,
                               leading=15,
                               alignment=TA_CENTER))


@edu.route('/courses/<int:course_id>/export-pdf')
@login_required
def export_pdf(course_id):
    # TODO: export to MS Word
    course = EduQACourse.query.get(course_id)
    logo = Image('app/static/img/logo-MU_black-white-2-1.png', 30, 30)

    def _header_footer(canvas, doc):
        canvas.saveState()
        # Header
        header = Paragraph((f'{course.revision.curriculum} ระดับ {course.revision.curriculum.program.degree}'
                            f'<br/>ชื่อรายวิชา {course.th_name} รหัส {course.th_code} ปรับปรุงล่าสุดวันที่ {updated_date}'
                            f'<br/>คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล'),
                           style_sheet['ThaiStylePageHeader'])
        w, h = header.wrap(doc.width, doc.topMargin)
        header.drawOn(canvas, doc.leftMargin, doc.height + doc.topMargin - h)

        # Footer
        footer = Paragraph('This is a multi-line footer.  It goes on every page.   ' * 5, style_sheet['ThaiStyle'])
        w, h = footer.wrap(doc.width, doc.bottomMargin)
        footer.drawOn(canvas, doc.leftMargin, h)

        logo_image = ImageReader('app/static/img/mu-watermark.png')
        canvas.drawImage(logo_image, 140, 265, mask='auto')

        canvas.restoreState()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer,
                            rightMargin=20,
                            leftMargin=20,
                            topMargin=20,
                            bottomMargin=10,
                            )
    data = []
    affiliation = '''<para align=center><font size=10>
            คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล<br/></font></para>
            '''
    program_info = f'''<para align=left>
    {course.revision.curriculum.program} สาขา {course.revision.curriculum}
    </para>
    '''
    course_name_th = f'''{course.th_name} ({course.th_code})'''
    course_name_en = f'''{course.en_name} ({course.en_code})'''

    updated_date = arrow.get(course.updated_at.astimezone(bangkok)).format(fmt='DD MMMM YYYY', locale='th-th')
    revision_info = f'''<font size=16>วันที่ {updated_date}</font>'''

    header_styles = TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
    ])

    data.append(logo)
    data.append(Paragraph(affiliation, style=style_sheet['ThaiStyle']))

    data.append(Paragraph('รายละเอียดของรายวิชา', style=style_sheet['ThaiStyleHeaderCenter']))
    data.append(Paragraph('หมวดที่ 1 ข้อมูลทั่วไป', style=style_sheet['ThaiStyleHeaderCenter']))

    doc.build(data, onLaterPages=_header_footer, onFirstPage=_header_footer)
    buffer.seek(0)
    return send_file(buffer, download_name=f'{course.en_code}_มม3.pdf')


class PageNumCanvas(canvas.Canvas):
    """
    http://code.activestate.com/recipes/546511-page-x-of-y-with-reportlab/
    http://code.activestate.com/recipes/576832/
    """

    # ----------------------------------------------------------------------
    def __init__(self, *args, **kwargs):
        """Constructor"""
        canvas.Canvas.__init__(self, *args, **kwargs)
        self.pages = []

    # ----------------------------------------------------------------------
    def showPage(self):
        """
        On a page break, add information to the list
        """
        self.pages.append(dict(self.__dict__))
        self._startPage()

    # ----------------------------------------------------------------------
    def save(self):
        """
        Add the page number to each page (page x of y)
        """
        page_count = len(self.pages)

        for page in self.pages:
            self.__dict__.update(page)
            self.draw_page_number(page_count)
            canvas.Canvas.showPage(self)

        canvas.Canvas.save(self)

    # ----------------------------------------------------------------------
    def draw_page_number(self, page_count):
        """
        Add the page number
        """
        page = "%s/%s" % (self._pageNumber, page_count)
        self.setFont("Sarabun", 12)
        self.drawRightString(195 * mm, 290 * mm, page)


@edu.route('/courses/<int:course_id>/export-grade-pdf')
@login_required
def export_grade_pdf(course_id):
    course = EduQACourse.query.get(course_id)
    logo = Image('app/static/img/logo-MU_black-white-2-1.png', 30, 30)

    def _header_footer(canvas, doc):
        canvas.saveState()
        # Footer
        print_datetime = arrow.now('Asia/Bangkok').format(fmt='DD MMMM YYYY HH:MM:SS', locale='th-th')
        footer = Paragraph(
            f'พิมพ์เมื่อ {print_datetime}&nbsp&nbsp&nbsp;ตรวจสอบและรับรองโดย {current_user.fullname} ..............................................',
            style_sheet['ThaiStyle'])
        w, h = footer.wrap(doc.width, doc.bottomMargin)
        footer.drawOn(canvas, doc.leftMargin, h)

        logo_image = ImageReader('app/static/img/mu-watermark.png')
        canvas.drawImage(logo_image, 140, 265, mask='auto')

        canvas.restoreState()

    items = [[Paragraph('ลำดับ', style=style_sheet['ThaiStyleTableHeaderCenter']),
              Paragraph('รหัส', style=style_sheet['ThaiStyleTableHeaderCenter']),
              Paragraph('คำนำหน้า', style=style_sheet['ThaiStyleTableHeaderCenter']),
              Paragraph('ชื่อ', style=style_sheet['ThaiStyleTableHeaderCenter']),
              Paragraph('ผลการเรียน', style=style_sheet['ThaiStyleTableHeaderCenter']),
              ]]
    grade_counts = defaultdict(int)
    for n, en in enumerate(course.enrollments, start=1):
        if en.latest_grade_record and en.latest_grade_record.submitted_at:
            items.append([
                Paragraph(f'<para align=center>{n}</para>', style=style_sheet['ThaiStyle']),
                Paragraph(f'<para align=center>{en.student.student_id}</para>', style=style_sheet['ThaiStyle']),
                Paragraph(f'<para align=center>{en.student.th_title}</para>', style=style_sheet['ThaiStyle']),
                Paragraph(en.student.th_name, style=style_sheet['ThaiStyle']),
                Paragraph(f'<para align=center>{en.latest_grade_record.grade or "No grade"}</para>',
                          style=style_sheet['ThaiStyle'])
            ])
            grade_report = en.latest_grade_record.grade or 'No grade'
        else:
            items.append([
                Paragraph(f'<para align=center>{n}</para>', style=style_sheet['ThaiStyle']),
                Paragraph(f'<para align=center>{en.student.student_id}</para>', style=style_sheet['ThaiStyle']),
                Paragraph(f'<para align=center>{en.student.th_title}</para>', style=style_sheet['ThaiStyle']),
                Paragraph(en.student.th_name, style=style_sheet['ThaiStyle']),
                Paragraph(f'<para align=center>"No grade"</para>', style=style_sheet['ThaiStyle'])
            ])
            grade_report = 'No grade'
        grade_counts[grade_report] += 1

    if course.grading_scheme:
        grade_items = [item.symbol for item in course.grading_scheme.items]
    else:
        grade_items = sorted([symbol or 'No grade' for symbol in grade_counts.keys()])
    item_table = Table(items, colWidths=[40, 60, 60, 200, 70], repeatRows=1)
    item_table.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, 0), 0.25, colors.black),
        ('BOX', (0, 0), (0, -1), 0.25, colors.black),
        ('BOX', (1, 0), (1, -1), 0.25, colors.black),
        ('BOX', (2, 0), (2, -1), 0.25, colors.black),
        ('BOX', (3, 0), (3, -1), 0.25, colors.black),
        ('BOX', (4, 0), (4, -1), 0.25, colors.black),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 10),
    ]))
    item_table.setStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE')])

    grade_count_items = [[
        Paragraph('สัญลักษณ์', style=style_sheet['ThaiStyleTableHeaderCenter']),
        Paragraph('จำนวน', style=style_sheet['ThaiStyleTableHeaderCenter']),
    ]]
    for s in grade_items:
        grade_count_items.append([
            Paragraph(f'<para align=center>{s}</para>', style=style_sheet['ThaiStyle']),
            Paragraph(f'<para align=center>{grade_counts[s]}</para>', style=style_sheet['ThaiStyleNumber']),
        ])
    grade_count_item_table = Table(grade_count_items, colWidths=[70, 60], repeatRows=1)
    grade_count_item_table.setStyle(TableStyle([
        ('BOX', (0, 0), (-1, 0), 0.25, colors.black),
        ('BOX', (0, 0), (0, -1), 0.25, colors.black),
        ('BOX', (1, 0), (1, -1), 0.25, colors.black),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 10),
    ]))
    grade_count_item_table.setStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE')])

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer,
                            rightMargin=20,
                            leftMargin=20,
                            topMargin=20,
                            bottomMargin=40,
                            )
    data = [
        Paragraph(f'รายงานผลการเรียนวิชา{course.th_name}', style=style_sheet['ThaiStyleHeaderCenter']),
        Paragraph(f'{course.en_name}&nbsp({course.en_code})', style=style_sheet['ThaiStyleHeaderCenter']),
        Paragraph(f'ปีการศึกษา&nbsp;{course.academic_year}', style=style_sheet['ThaiStyleHeaderCenter']),
        Paragraph(f'{course.revision}', style=style_sheet['ThaiStyleHeaderCenter']),
        Spacer(1, 12),
        grade_count_item_table,
        Spacer(1, 12),
        item_table,
    ]
    doc.build(data, onLaterPages=_header_footer, onFirstPage=_header_footer, canvasmaker=PageNumCanvas)
    buffer.seek(0)
    return send_file(buffer, download_name=f'{course.en_code}_grade.pdf')


@edu.route('/courses/<int:course_id>/students/<int:student_id>', methods=['DELETE'])
@login_required
def withdraw_enrollment(course_id, student_id):
    enrollment = EduQAEnrollment.query.filter_by(course_id=course_id, student_id=student_id).first()
    if enrollment:
        db.session.delete(enrollment)
        db.session.commit()
        flash('Enrollment has been withdrawn', 'success')
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    else:
        resp = make_response()
        return resp, 400


# Bundles group existing evidence assignments; submissions retain their skill links.
from app.eduqa.models import (EduQAEvaluationBundle, EduQAEvaluationBundleItem,
                             EduQAEvaluationSession, EduQAEvaluationSessionResult)
from app.eduqa.evaluation_bundles import bundle_answers


def _evaluation_bundle_sections(bundle):
    sections = []
    for item in bundle.items:
        assignment = item.assignment
        if assignment.subject_type != 'eduqa_skill_evidence':
            abort(404)
        evidence = EduQASkillEvidence.query.get_or_404(assignment.subject_id)
        if (evidence.clo.course_id != bundle.course_id
                or evidence.skill.revision_id != bundle.course.revision_id
                or evidence.clo not in evidence.skill.clos):
            abort(404)
        sections.append((assignment, evidence))
    if len(sections) < 2:
        abort(404)
    return sections


@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/bundles/<int:bundle_id>/edit', methods=['GET', 'POST'], endpoint='edit_evaluation_bundle')
@edu.route('/qa/student-outcome-monitoring/revisions/<int:revision_id>/skills/<int:skill_id>/clos/<int:clo_id>/bundles/add', methods=['GET', 'POST'])
@login_required
def create_evaluation_bundle(revision_id, skill_id, clo_id, bundle_id=None):
    revision = EduQACurriculumnRevision.query.get_or_404(revision_id)
    skill = EduQASkill.query.filter_by(id=skill_id, revision_id=revision.id).first_or_404()
    clo = EduQACourseLearningOutcome.query.get_or_404(clo_id)
    if clo not in skill.clos or clo.course.revision_id != revision.id:
        abort(404)
    bundle = (EduQAEvaluationBundle.query.filter_by(
        id=bundle_id, course_id=clo.course_id).first_or_404()
        if bundle_id is not None else None)
    evidence = EduQASkillEvidence.query.join(EduQACourseLearningOutcome).filter(
        EduQACourseLearningOutcome.course_id == clo.course_id).all()
    evidence_by_id = {e.id: e for e in evidence
                      if e.skill.revision_id == revision.id and e.clo in e.skill.clos}
    assignments = DynamicFormAssignment.query.filter_by(subject_type='eduqa_skill_evidence').filter(
        DynamicFormAssignment.subject_id.in_(list(evidence_by_id))).all()
    selected = (set(request.form.getlist('assignments')) if request.method == 'POST'
                else {str(item.assignment_id) for item in bundle.items} if bundle else set())
    if request.method == 'POST':
        chosen = [a for a in assignments if str(a.id) in selected]
        name = request.form.get('name', '').strip()
        chosen_evidence = [evidence_by_id[a.subject_id] for a in chosen]
        valid = (name and len(name) <= 255 and len(chosen) == len(selected)
                 and len(chosen) >= 2
                 and len({e.skill_id for e in chosen_evidence}) == len(chosen)
                 and (bundle is not None or any(e.skill_id == skill.id and e.clo_id == clo.id for e in chosen_evidence)))
        if not valid:
            flash('กรุณาระบุชื่อและเลือกแบบประเมินอย่างน้อย 2 ทักษะ โดยมีทักษะปัจจุบันและเลือกหนึ่งแบบต่อทักษะ', 'warning')
        else:
            if bundle is None:
                bundle = EduQAEvaluationBundle(name=name, course_id=clo.course_id, created_by_id=current_user.id)
            bundle.name = name
            # Retain existing items to avoid duplicate assignment constraints.
            for item in list(bundle.items):
                if str(item.assignment_id) not in selected:
                    bundle.items.remove(item)
            existing_ids = {item.assignment_id for item in bundle.items}
            for assignment in chosen:
                if assignment.id not in existing_ids:
                    bundle.items.append(EduQAEvaluationBundleItem(assignment=assignment))
            db.session.add(bundle)
            db.session.commit()
            flash('บันทึกชุดแบบประเมินเรียบร้อย', 'success')
            return redirect(url_for('eduqa.evaluation_bundle_students', bundle_id=bundle.id))
    return render_template('eduqa/QA/staff/evaluation_bundle_create.html', revision=revision,
                           skill=skill, clo=clo, assignments=assignments,
                           evidence_by_id=evidence_by_id, selected=selected, bundle=bundle)


@edu.route('/qa/student-outcome-monitoring/bundles/<int:bundle_id>/students')
@login_required
def evaluation_bundle_students(bundle_id):
    bundle = EduQAEvaluationBundle.query.get_or_404(bundle_id)
    sections = _evaluation_bundle_sections(bundle)
    students = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAEnrollment.course_id == bundle.course_id).distinct().order_by(EduQAStudent.student_id).all()
    sessions = EduQAEvaluationSession.query.filter_by(bundle_id=bundle.id).order_by(
        EduQAEvaluationSession.created_at.desc(), EduQAEvaluationSession.id.desc()).all()
    latest = {}
    for evaluation in sessions:
        latest.setdefault(evaluation.student_id, evaluation)
    evaluator_ids = {evaluation.created_by_id for evaluation in latest.values()}
    evaluator_names = {}
    if evaluator_ids:
        evaluators = StaffAccount.query.options(
            joinedload(StaffAccount.personal_info)
        ).filter(StaffAccount.id.in_(evaluator_ids)).all()
        evaluator_names = {
            evaluator.id: (evaluator.personal_info.fullname
                           if evaluator.personal_info
                           else (evaluator.email or 'Staff #{}'.format(evaluator.id)))
            for evaluator in evaluators
        }
    return render_template('eduqa/QA/staff/evaluation_bundle_students.html',
                           bundle=bundle, sections=sections, students=students, latest=latest,
                           evaluator_names=evaluator_names)


@edu.route('/qa/student-outcome-monitoring/bundles/<int:bundle_id>/students/<int:student_id>', methods=['GET', 'POST'])
@login_required
def fill_evaluation_bundle(bundle_id, student_id):
    bundle = EduQAEvaluationBundle.query.get_or_404(bundle_id)
    sections = _evaluation_bundle_sections(bundle)
    student = EduQAStudent.query.join(EduQAEnrollment).filter(
        EduQAStudent.id == student_id, EduQAEnrollment.course_id == bundle.course_id).first_or_404()
    if request.method == 'POST':
        answers, errors = bundle_answers(sections, request.form)
        if errors:
            for error in errors:
                flash(error, 'warning')
        else:
            try:
                evaluation = EduQAEvaluationSession(bundle_id=bundle.id, student_id=student.id,
                                                   created_by_id=current_user.id)
                db.session.add(evaluation)
                for assignment, evidence, fields in answers:
                    student_evidence = get_or_create_student_evidence(
                        evidence, student, current_user)
                    submission = DynamicFormSubmission(version=assignment.version,
                        respondent_type='staff_account', respondent_id=current_user.id,
                        subject_type='eduqa_student_skill_evidence', subject_id=student_evidence.id,
                        status='Submitted', submitted_at=db.func.now())
                    submission.answers = [DynamicFormAnswer(field=field, value=value) for field, value in fields]
                    evaluation.results.append(EduQAEvaluationSessionResult(submission=submission))
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            flash('บันทึกผลประเมินทุกทักษะเรียบร้อย', 'success')
            return redirect(url_for('eduqa.evaluation_bundle_students', bundle_id=bundle.id))
    return render_template('eduqa/QA/staff/evaluation_bundle_fill.html',
                           bundle=bundle, sections=sections, student=student)
