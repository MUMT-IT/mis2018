# -*- coding:utf-8 -*-

from flask_wtf import FlaskForm
from wtforms import widgets, FieldList, FormField, FileField, StringField, IntegerField, DecimalField, SelectField, SubmitField, BooleanField, TextAreaField
from wtforms_alchemy import (model_form_factory, QuerySelectField, QuerySelectMultipleField)
from .models import (StaffSeminar, StaffSeminarMission, StaffSeminarAttend, StaffSeminarObjective, StaffLeaveApprover
, StaffAccount, StaffGroupPosition, StaffGroupDetail, StaffGroupAssociation, StaffHeadPosition)
from ..models import Org
from app.main import db
from wtforms.validators import DataRequired, Length, NumberRange, Optional, URL

BaseModelForm = model_form_factory(FlaskForm)


class ModelForm(BaseModelForm):
    @classmethod
    def get_session(self):
        return db.session


class StaffSeminarForm(ModelForm):
    class Meta:
        model = StaffSeminar


def create_seminar_attend_form(current_user, selected_approver_account_id=None):
    def get_seminar_approvers():
        active_approvers = StaffLeaveApprover.query.filter_by(
            staff_account_id=current_user.id,
            is_active=True
        ).all()
        if len(active_approvers) == 2:
            approvers = [approver for approver in active_approvers if approver.is_middle_level]
            if selected_approver_account_id and not any(
                    approver.approver_account_id == selected_approver_account_id
                    for approver in approvers):
                selected_approver = next((
                    approver for approver in active_approvers
                    if approver.approver_account_id == selected_approver_account_id
                ), None)
                if selected_approver:
                    approvers.append(selected_approver)
            return approvers
        return active_approvers

    class StaffSeminarAttendForm(ModelForm):
        class Meta:
            model = StaffSeminarAttend
            exclude = ['deduct_transfer']

        missions = QuerySelectMultipleField(u'เพื่อพัฒนาในด้าน', get_label='mission',
                                              query_factory=lambda: StaffSeminarMission.query.filter_by(is_active=True).all(),
                                              widget=widgets.ListWidget(prefix_label=False),
                                              option_widget=widgets.CheckboxInput(),
                                              validators=[DataRequired()]
                                              )
        approver = QuerySelectField(u'ผู้บังคับบัญชา',
                                    get_label='approver_name',
                                    allow_blank=False,
                                    blank_text=u'กรุณาเลือก',
                                    query_factory=get_seminar_approvers)

    return StaffSeminarAttendForm


class QuerySelectFieldAppendable(QuerySelectField):
    def __init__(self, label, validators=None, **kwargs):
        super(QuerySelectFieldAppendable, self).__init__(label, validators, **kwargs)

    def process_formdata(self, valuelist):
        if valuelist:
            if self.allow_blank and valuelist[0] == '__None':
                self.data = None
            else:
                self._data = None
                value = valuelist[0]
                if not value.isdigit():
                    position = StaffGroupPosition.query.filter_by(position=value).first()
                    if not position:
                        position = StaffGroupPosition(position=value)
                        db.session.add(position)
                        db.session.commit()
                    self._formdata = str(position.id)
                else:
                    self._formdata = value


class StaffPositionForm(ModelForm):
    class Meta:
        model = StaffGroupAssociation

    staff = QuerySelectField('ชื่อ', query_factory=lambda: StaffAccount.get_active_accounts(), get_label='fullname',
                             allow_blank=True, blank_text='กรุณาเลือกชื่อ',
                             validators=[DataRequired(message='กรุณาเลือกชื่อกรรมการ')])
    position = QuerySelectFieldAppendable('ตำแหน่ง', query_factory=lambda: StaffGroupPosition.query.all(),
                                allow_blank=True, blank_text='กรุณาเลือกตำแหน่ง', get_label='position',
                                validators=[DataRequired(message='กรุณาเลือกตำแหน่งกรรมการ')])


class StaffGroupDetailForm(ModelForm):
    class Meta:
        model = StaffGroupDetail

    file_upload = FileField('File Upload')
    group_members = FieldList(FormField(StaffPositionForm, default=StaffGroupAssociation), min_entries=0)


class HeadPositionForm(ModelForm):
    class Meta:
        model = StaffHeadPosition

    staff = QuerySelectField('ชื่อ', query_factory=lambda: StaffAccount.get_active_accounts(), get_label='fullname',
                             allow_blank=True, blank_text='กรุณาเลือกชื่อ')
    org = QuerySelectField(
                             allow_blank=True,
                             blank_text='ไม่ระบุหน่วยงาน',
                             query_factory=lambda: Org.query.all())


class StaffLuckyDrawRoundForm(FlaskForm):
    name = StringField('ชื่อรอบ', validators=[DataRequired(), Length(max=255)])
    start_at = StringField('วันและเวลาเริ่มต้น', validators=[Optional(), Length(max=16)])
    end_at = StringField('วันและเวลาสิ้นสุด', validators=[Optional(), Length(max=16)])
    submit = SubmitField('สร้างรอบ')


class StaffLuckyDrawPrizeForm(FlaskForm):
    name = StringField('ชื่อรางวัล', validators=[DataRequired(), Length(max=255)])
    value = DecimalField('มูลค่า (บาท)', validators=[Optional(), NumberRange(min=0)], places=2)
    image_url = StringField('URL รูปภาพ', validators=[Optional(), Length(max=2048), URL()])
    quantity = IntegerField('จำนวนรางวัล', validators=[DataRequired(), NumberRange(min=1)])
    submit = SubmitField('เพิ่มรางวัล')


class StaffLuckyDrawStatusForm(FlaskForm):
    status = SelectField(
        'สถานะรอบ',
        choices=[('draft', 'ฉบับร่าง'), ('open', 'เปิดให้จับรางวัล'), ('closed', 'ปิดรอบ')],
        validators=[DataRequired()],
    )
    submit = SubmitField('บันทึกสถานะ')


class StaffLuckyDrawSettingsForm(FlaskForm):
    max_prizes_per_person = IntegerField(
        'จำนวนรางวัลสูงสุดต่อคน',
        validators=[DataRequired(), NumberRange(min=1)],
    )
    draw_mechanism = SelectField(
        'กลไกการสุ่มรางวัล',
        choices=[
            ('random', 'สุ่มปกติ'),
            ('medal_weighted', 'ถ่วงน้ำหนักตามเหรียญเช็กอิน'),
        ],
        validators=[DataRequired()],
    )
    notify_participants_by_line = BooleanField('แจ้งผลการจับรางวัลทาง LINE ให้ผู้ได้รับรางวัล')
    line_message_template = TextAreaField(
        'ข้อความ LINE',
        validators=[DataRequired(), Length(max=5000)],
    )
    submit = SubmitField('บันทึกการตั้งค่า')


class StaffLuckyDrawInstructionForm(FlaskForm):
    participant_instruction = TextAreaField(
        'คำแนะนำสำหรับผู้เข้าร่วม',
        validators=[Optional(), Length(max=5000)],
    )
    submit = SubmitField('บันทึกคำแนะนำ')
