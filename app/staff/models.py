# -*- coding:utf-8 -*-
import os
import boto3
from sqlalchemy import func, or_
from ..main import db, ma
from werkzeug.security import generate_password_hash, check_password_hash
from dateutil.relativedelta import relativedelta
from pytz import timezone
from marshmallow import fields
from app.models import Org, OrgSchema, OrgStructure, KPI, StrategyActivity, KPICascade
from datetime import datetime, time

AWS_ACCESS_KEY_ID = os.getenv('BUCKETEER_AWS_ACCESS_KEY_ID')
AWS_SECRET_ACCESS_KEY = os.getenv('BUCKETEER_AWS_SECRET_ACCESS_KEY')
AWS_REGION = os.getenv('BUCKETEER_AWS_REGION')
S3_BUCKET_NAME = os.getenv('BUCKETEER_BUCKET_NAME')

s3 = boto3.client(
    's3',
    region_name=AWS_REGION,
    aws_access_key_id=AWS_ACCESS_KEY_ID,
    aws_secret_access_key=AWS_SECRET_ACCESS_KEY
)

today = datetime.today()

if today.month >= 10:
    START_FISCAL_DATE = datetime(today.year, 10, 1)
    END_FISCAL_DATE = datetime(today.year + 1, 9, 30, 23, 59, 59, 0)
else:
    START_FISCAL_DATE = datetime(today.year - 1, 10, 1)
    END_FISCAL_DATE = datetime(today.year, 9, 30, 23, 59, 59, 0)

# TODO: remove hardcoded annual quota soon
LEAVE_ANNUAL_QUOTA = 10

tz = timezone('Asia/Bangkok')

staff_group_assoc_table = db.Table('staff_group_assoc',
                                   db.Column('staff_id', db.ForeignKey('staff_account.id'),
                                             primary_key=True),
                                   db.Column('group_id', db.ForeignKey('staff_special_groups.id'),
                                             primary_key=True),
                                   )

seminar_approval_attend_assoc_table = db.Table('seminar_approval_attend_assoc',
                                               db.Column('attend_id', db.ForeignKey('staff_seminar_attends.id'),
                                                         primary_key=True),
                                               db.Column('approval_id', db.ForeignKey('staff_seminar_approvals.id'),
                                                         primary_key=True),
                                               )

staff_seminar_mission_assoc_table = db.Table('staff_seminar_mission_assoc',
                                             db.Column('seminar_attend_id', db.ForeignKey('staff_seminar_attends.id')),
                                             db.Column('seminar_mission_id',
                                                       db.ForeignKey('staff_seminar_missions.id')),
                                             )

staff_seminar_objective_assoc_table = db.Table('staff_seminar_objective_assoc',
                                               db.Column('seminar_attend_id',
                                                         db.ForeignKey('staff_seminar_attends.id')),
                                               db.Column('seminar_objective_id',
                                                         db.ForeignKey('staff_seminar_objectives.id')),
                                               )

strategy_activity_staff_assoc = db.Table('strategy_activity_staff_assoc',
                                         db.Column('staff_id',
                                                   db.ForeignKey('staff_account.id'),
                                                   primary_key=True),
                                         db.Column('strategy_activity_id',
                                                   db.ForeignKey('strategy_activities.id'),
                                                   primary_key=True))


def local_datetime(dt):
    bangkok = timezone('Asia/Bangkok')
    datetime_format = u'%d/%m/%Y %H:%M'
    return dt.astimezone(bangkok).strftime(datetime_format)


# Define the Roles data model
class Role(db.Model):
    __tablename__ = 'roles'
    id = db.Column(db.Integer(), primary_key=True)
    role_need = db.Column('role_need', db.String(), nullable=True)
    action_need = db.Column('action_need', db.String())
    resource_id = db.Column('resource_id', db.Integer())

    def to_tuple(self):
        return self.role_need, self.action_need, self.resource_id

    def __str__(self):
        return u'Role {}: can {} -> resource ID {}'.format(self.role_need, self.action_need, self.resource_id)


user_roles = db.Table('user_roles',
                      db.Column('staff_account_id', db.Integer(), db.ForeignKey('staff_account.id')),
                      db.Column('role_id', db.Integer(), db.ForeignKey('roles.id')))


class StaffCheckinReminderDelivery(db.Model):
    __tablename__ = 'staff_checkin_reminder_delivery'
    id = db.Column(db.Integer, primary_key=True)
    staff_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'), nullable=False)
    work_date = db.Column(db.Date, nullable=False)
    mode = db.Column(db.String(10), nullable=False)
    scheduled_time = db.Column(db.Time, nullable=False)
    status = db.Column(db.String(10), nullable=False)
    attempted_at = db.Column(db.DateTime(timezone=True), nullable=False)
    __table_args__ = (
        db.UniqueConstraint('staff_id', 'work_date', 'mode', name='uq_checkin_reminder_mode'),
        db.UniqueConstraint('staff_id', 'work_date', 'scheduled_time', name='uq_checkin_reminder_slot'),
    )


class StaffCheckinReminderSetting(db.Model):
    __tablename__ = 'staff_checkin_reminder_setting'
    staff_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    system_reminder = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    average_reminder = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    reminder_time = db.Column(db.Time, nullable=False, default=lambda: time(8, 29))
    sample_days = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    average_checkin_time = db.Column(db.Time)
    calculated_for = db.Column(db.Date)
    weekdays = db.Column(db.String(13), nullable=False, default='0,1,2,3,4')
    staff = db.relationship('StaffAccount', backref=db.backref('checkin_reminder_setting', uselist=False))


class StaffAccount(db.Model):
    __tablename__ = 'staff_account'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    personal_id = db.Column('personal_id', db.ForeignKey('staff_personal_info.id'))
    email = db.Column('email', db.String(), unique=True)
    external_email = db.Column('external_email', db.String(), unique=True, index=True, nullable=True)
    personal_info = db.relationship("StaffPersonalInfo", backref=db.backref("staff_account", uselist=False))
    line_id = db.Column('line_id', db.String(), index=True, unique=True)
    __password_hash = db.Column('password', db.String(255), nullable=True)
    roles = db.relationship('Role', secondary=user_roles, backref=db.backref('staff_account', lazy='dynamic'))
    strategy_activities = db.relationship(StrategyActivity,
                                          secondary=strategy_activity_staff_assoc,
                                          backref=db.backref('contributors'))
    kpi_cascades = db.relationship('KPICascade', backref=db.backref('staff'))

    @classmethod
    def get_account_by_email(cls, email):
        return cls.query.filter_by(email=email).first()

    @classmethod
    def get_active_accounts(cls):
        return [account for account in cls.query.all() if account.is_active and not account.is_retired]

    @classmethod
    def get_it_unit(cls):
        return [account for account in cls.query.all() if (account.is_active and not account.is_retired and account.personal_info.org.name == 'หน่วยข้อมูลและสารสนเทศ')
                or account.email == 'likit.pre']

    @classmethod
    def get_account_by_external_email(cls, email):
        return cls.query.filter_by(external_email=(email or '').strip().lower()).first()

    @property
    def fullname(self):
        return self.personal_info.fullname

    @property
    def fullname_with_full_position(self):
        return self.personal_info.fullname_with_full_position

    @property
    def en_fullname(self):
        return self.personal_info.en_fullname

    @property
    def has_password(self):
        return self.__password_hash != None

    @property
    def is_retired(self):
        return self.personal_info.retired is True

    @property
    def password(self):
        raise AttributeError('Password attribute is not accessible.')

    @password.setter
    def password(self, password):
        self.__password_hash = generate_password_hash(password)

    def verify_password(self, password):
        if not self.__password_hash:
            return False
        return check_password_hash(self.__password_hash, password)

    @property
    def is_authenticated(self):
        return True

    @property
    def is_active(self):
        return not self.is_retired and self.personal_info.resignation_date is None

    @property
    def is_anonymous(self):
        return False

    def get_id(self):
        return str(self.id)

    def __str__(self):
        return u'{}'.format(self.email)

    @property
    def total_wfh_duration(self):
        approved_requests = sum(
            wfh.duration for wfh in self.wfh_requests
            if not wfh.cancelled_at and wfh.get_approved
        )
        special_days = self.special_wfh_days.count()
        return approved_requests + special_days

    @property
    def new_invitations(self):
        return self.invitations.filter_by(response=None).all()

    @property
    def pending_invitations(self):
        return self.invitations.filter_by(response='ไม่แน่ใจ').all()

    @classmethod
    def get_role(cls, role):
        return cls.query.join(cls.roles).join(cls.personal_info).filter(or_(StaffPersonalInfo.retired == False,
                                                                            StaffPersonalInfo.retired == None),
                                                                        Role.role_need == role)



class StaffPersonalInfo(db.Model):
    __tablename__ = 'staff_personal_info'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    en_title = db.Column('en_title', db.String())
    th_title = db.Column('th_title', db.String())
    en_firstname = db.Column('en_firstname', db.String(), nullable=False)
    en_lastname = db.Column('en_lastname', db.String(), nullable=False)
    th_firstname = db.Column('th_firstname', db.String(), nullable=True)
    th_lastname = db.Column('th_lastname', db.String(), nullable=True)
    org_id = db.Column('orgs_id', db.ForeignKey('orgs.id'))
    org = db.relationship(Org, backref=db.backref('staff'))
    employed_date = db.Column('employed_date', db.Date(), nullable=True)
    employment_id = db.Column('employment_id',
                              db.ForeignKey('staff_employments.id'))
    employment = db.relationship('StaffEmployment',
                                 backref=db.backref('staff'))
    finger_scan_id = db.Column('finger_scan_id', db.Integer)
    academic_staff = db.Column('academic_staff', db.Boolean())
    retired = db.Column('retired', db.Boolean(), default=False)
    job_position_id = db.Column(db.ForeignKey('staff_job_positions.id'))
    job_position = db.relationship('StaffJobPosition',
                                   backref=db.backref('job_position_staff'))
    position = db.Column('position', db.String(), info={'label': u'ตำแหน่ง'})
    position_level = db.Column('position_level', db.String(), info={'label': u'ระดับตำแหน่ง'})
    image_url = db.Column('image_url', db.String(), info={'label': u'ที่อยู่รูปภาพ'})
    mobile_phone = db.Column('mobile_phone', db.String(), info={'label': u'มือถือ'})
    telephone = db.Column('telephone', db.String(), info={'label': u'โทร'})
    retirement_date = db.Column('retirement_date', db.Date(), nullable=True)
    resignation_date = db.Column('resignation_date', db.Date(), nullable=True)
    sap_id = db.Column('sap_id', db.String())

    def __str__(self):
        return self.fullname

    @property
    def fullname(self):
        is_lecturer = (self.job_position is not None and
                       self.job_position.th_title == u'อาจารย์')
        if self.academic_staff and is_lecturer:
            try:
                academic_position = self.academic_positions[0]
            except IndexError:
                th_position = u'อ.'
                en_position = u'Lect.'
            else:
                th_position = academic_position.position.shortname_th
                en_position = academic_position.position.shortname_en
        else:
            th_position = None
            en_position = None

        if self.th_firstname or self.th_lastname:
            if th_position:
                if self.th_title == u'ดร.' or self.th_title == u'พญ.' or self.th_title == u'ดร. พญ.':
                    return u'{} {}{} {}'.format(th_position, self.th_title or '', self.th_firstname, self.th_lastname)
                else:
                    return u'{} {} {}'.format(th_position, self.th_firstname, self.th_lastname)
            else:
                return u'{}{} {}'.format(self.th_title or '', self.th_firstname, self.th_lastname)
        else:
            if en_position:
                if self.en_title == u'Dr.':
                    return u'{} {}{} {}'.format(en_position,
                                                self.en_title or '',
                                                self.en_firstname,
                                                self.en_lastname)
                else:
                    return u'{} {} {}'.format(en_position, self.en_firstname, self.en_lastname)
            else:
                return u'{}{} {}'.format(self.en_title or '', self.en_firstname, self.en_lastname)

    @property
    def fullname_with_full_position(self):
        try:
            academic_position = self.academic_positions[0]
        except IndexError:
            if self.academic_staff:
                th_position = u'อาจารย์'
                en_position = u'Lecturer'
            else:
                th_position = None
                en_position = None
        else:
            th_position = academic_position.position.fullname_th
            en_position = academic_position.position.fullname_en

        if self.th_firstname or self.th_lastname:
            if th_position:
                if self.th_title == u'ดร.' or self.th_title == u'พญ.' or self.th_title == u'ดร. พญ.':
                    return u'{} {}{} {}'.format(th_position, self.th_title or '', self.th_firstname, self.th_lastname)
                else:
                    return u'{} {} {}'.format(th_position, self.th_firstname, self.th_lastname)
            else:
                return u'{}{} {}'.format(self.th_title or '', self.th_firstname, self.th_lastname)
        else:
            if en_position:
                if self.en_title == u'Dr.':
                    return u'{} {}{} {}'.format(en_position,
                                                self.en_title or '',
                                                self.en_firstname,
                                                self.en_lastname)
                else:
                    return u'{} {} {}'.format(en_position, self.en_firstname, self.en_lastname)
            else:
                return u'{}{} {}'.format(self.en_title or '', self.en_firstname, self.en_lastname)

    @property
    def en_fullname(self):
        en_title = (self.en_title or '').strip()
        if en_title.lower() == 'none':
            en_title = ''
        en_firstname = (self.en_firstname or '').strip()
        en_lastname = (self.en_lastname or '').strip()
        try:
            academic_position = self.academic_positions[0]
        except IndexError:
            if self.academic_staff:
                en_position = u'Lecturer'
            else:
                en_position = None
        else:
            en_position = academic_position.position.shortname_en

        if en_position:
            if en_title == u'Dr.':
                return u'{} {}{} {}'.format(en_position,
                                            en_title,
                                            en_firstname,
                                            en_lastname)
            else:
                return u'{} {} {}'.format(en_position, en_firstname, en_lastname)
        else:
            if en_title == u'Dr.':
                return u'{}{} {}'.format(en_title, en_firstname, en_lastname)
            else:
                return u'{}{} {}'.format(en_title, en_firstname, en_lastname)

    def get_employ_period(self):
        today = datetime.now().date()
        period = relativedelta(today, self.employed_date)
        return period

    def get_employ_period_of_current_fiscal_year(self):
        period = relativedelta(START_FISCAL_DATE, self.employed_date)
        return period

    @property
    def is_eligible_for_leave(self, minmonth=6.0):
        period = self.get_employ_period()
        if period.years > 0:
            return True
        elif period.years == 0 and period.months >= minmonth:
            return True
        else:
            return False

    def get_max_cum_quota_per_year(self, leave_quota):
        period = self.get_employ_period()
        if self.is_eligible_for_leave:
            if period.years < 10:
                return leave_quota.cum_max_per_year1
            else:
                return leave_quota.cum_max_per_year2
        else:
            return 0

    def get_total_leaves(self, leave_quota_id, start_date=None, end_date=None):
        total_leaves = []
        for req in self.staff_account.leave_requests:
            if req.quota.id == leave_quota_id:
                if start_date is None or end_date is None:
                    if not req.cancelled_at and req.get_approved:
                        total_leaves.append(req.total_leave_days)
                else:
                    if req.start_datetime >= start_date and req.end_datetime <= end_date:
                        if not req.cancelled_at and req.get_approved:
                            total_leaves.append(req.total_leave_days)

        return sum(total_leaves)
        # return len([req for req in self.staff_account.leave_requests if req.quota_id == leave_quota_id])

    def get_total_pending_leaves_request(self, leave_quota_id, start_date=None, end_date=None):
        total_leaves = []
        for req in self.staff_account.leave_requests:
            if req.quota.id == leave_quota_id:
                if start_date is None or end_date is None and not req.cancelled_at \
                        and not req.get_approved and not req.get_unapproved:
                    total_leaves.append(req.total_leave_days)
                else:
                    if req.start_datetime >= start_date and req.end_datetime <= end_date \
                            and not req.cancelled_at and not req.get_approved and not req.get_unapproved:
                        total_leaves.append(req.total_leave_days)

        return sum(total_leaves)

    def get_remaining_leave_day(self, leave_quota_id):
        if not self.employment:
            remain_days = 0
            return remain_days
        year = START_FISCAL_DATE.year - 1
        last_year = StaffLeaveRemainQuota.query.filter_by(leave_quota_id=leave_quota_id, year=year).first()
        if last_year:
            last_year_quota = last_year.last_year_quota
        else:
            last_year_quota = 0
        delta = self.get_employ_period()
        leave_quota = StaffLeaveQuota.query.get(leave_quota_id)
        max_cum_quota = self.get_max_cum_quota_per_year(leave_quota)
        if delta.years > 0:
            if max_cum_quota:
                before_cut_max_quota = last_year_quota + LEAVE_ANNUAL_QUOTA
                quota_limit = max_cum_quota if max_cum_quota < before_cut_max_quota else before_cut_max_quota
            elif leave_quota.max_per_year:
                quota_limit = leave_quota.max_per_year
            else:
                quota_limit = 0
        else:
            if leave_quota.first_year:
                quota_limit = leave_quota.first_year
            else:
                quota_limit = 0
        remain = quota_limit - self.get_total_leaves(leave_quota_id)
        if remain < 0:
            remain = 0
        return remain


class StaffEduDegree(db.Model):
    __tablename__ = 'staff_edu_degree'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    level = db.Column('level', db.String(), nullable=False,
                      info={'label': u'ระดับ',
                            'choices': [('undergraduate', u'ต่ำกว่าปริญญาตรี'),
                                        ('bachelor', u'ปริญญาตรี'),
                                        ('master', u'ปริญญาโท'),
                                        ('doctorate', u'ปริญญาเอก')]
                            })
    en_title = db.Column('en_title', db.String(), info={'label': u'Title'})
    th_title = db.Column('th_title', db.String(), info={'label': u'ชื่อปริญญา'})
    en_major = db.Column('en_major', db.String(), info={'label': u'Major'})
    th_major = db.Column('th_major', db.String(), info={'label': u'สาขา'})
    en_school = db.Column('en_school', db.String(), info={'label': u'ชื่อสถาบัน'})
    th_country = db.Column('th_country', db.String(), info={'label': u'ประเทศ'})
    received_date = db.Column(db.Date(), info={'label': u'ปีที่จบการศึกษา'})
    personal_info_id = db.Column(db.ForeignKey('staff_personal_info.id'))
    personal_info = db.relationship(StaffPersonalInfo,
                                    backref=db.backref('degrees',
                                                       order_by='StaffEduDegree.received_date.desc()'))


class StaffAcademicPosition(db.Model):
    __tablename__ = 'staff_academic_position'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    fullname_th = db.Column('fullname_th', db.String(), nullable=False)
    shortname_th = db.Column('shortname_th', db.String(), nullable=False)
    fullname_en = db.Column('fullname_en', db.String(), nullable=False)
    shortname_en = db.Column('shortname_en', db.String(), nullable=False)
    level = db.Column('level', db.Integer(), nullable=False,
                      info={'label': u'',
                            'choices': ((0, u'อาจารย์'),
                                        (1, u'ผู้ช่วยศาสตราจารย์'),
                                        (2, u'รองศาสตราจารย์'),
                                        (3, u'ศาสตราจารย์'))
                            })

    def __str__(self):
        return self.shortname_th


class StaffAcademicPositionRecord(db.Model):
    __tablename__ = 'staff_academic_position_records'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    personal_info_id = db.Column(db.ForeignKey('staff_personal_info.id'))
    personal_info = db.relationship(StaffPersonalInfo,
                                    backref=db.backref('academic_positions',
                                                       order_by='StaffAcademicPositionRecord.appointed_at.desc()'))
    appointed_at = db.Column(db.Date(), info={'label': u'แต่งตั้งเมื่อ'})
    updated_at = db.Column(db.DateTime(timezone=True), onupdate=func.now())
    position_id = db.Column(db.ForeignKey('staff_academic_position.id'))
    position = db.relationship(StaffAcademicPosition, backref=db.backref('records'))

    def __str__(self):
        return self.position.fullname_th


class StaffEmployment(db.Model):
    __tablename__ = 'staff_employments'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    title = db.Column('title', db.String(), unique=True, nullable=False)

    def __str__(self):
        return self.title


class StaffJobPosition(db.Model):
    __tablename__ = 'staff_job_positions'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    en_title = db.Column('en_title', db.String())
    th_title = db.Column('th_title', db.String())

    def __str__(self):
        return self.th_title


class StaffSpecialGroup(db.Model):
    __tablename__ = 'staff_special_groups'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    name = db.Column('name', db.String(), unique=True, nullable=False)
    group_code = db.Column('group_code', db.String(), unique=True, nullable=False)
    staffs = db.relationship('StaffAccount', backref=db.backref('groups'),
                             secondary=staff_group_assoc_table)


class StaffHeadPosition(db.Model):
    __tablename__ = 'staff_head_positions'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    position = db.Column('position', db.String(), nullable=False)
    org_id = db.Column('org_id', db.Integer(), db.ForeignKey('orgs.id'))
    org_structure_id = db.Column('org_structure_id', db.Integer(), db.ForeignKey('org_structure.id'))
    org = db.relationship(Org, backref=db.backref('head_position_org'))
    org_structure = db.relationship(OrgStructure, backref=db.backref('head_position_org_structure'))
    staff = db.relationship('StaffAccount', backref=db.backref('head_position_staff'))


class StaffResignation(db.Model):
    __tablename__ = 'staff_resignations'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    staff = db.relationship('StaffAccount', backref=db.backref('resignation'))
    hire_date = db.Column('hire_date', db.Date())
    resign_date = db.Column('resign_date', db.Date())


class StaffLeaveType(db.Model):
    __tablename__ = 'staff_leave_types'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    type_ = db.Column('type', db.String(), nullable=False, unique=True)
    request_in_advance = db.Column('request_in_advance', db.Boolean())
    document_required = db.Column('document_required', db.Boolean(), default=False)
    reason_required = db.Column('reason_required', db.Boolean())
    requester_self_added = db.Column('requester_self_added', db.Boolean())

    def __str__(self):
        return self.type_

    def __repr__(self):
        return self.type_


class StaffLeaveQuota(db.Model):
    __tablename__ = 'staff_leave_quota'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    first_year = db.Column('first_year', db.Integer())
    max_per_leave = db.Column('max_per_leave', db.Integer())
    max_per_year = db.Column('max_per_year', db.Integer())
    cum_max_per_year1 = db.Column('cum_max_per_year1', db.Integer())
    cum_max_per_year2 = db.Column('cum_max_per_year2', db.Integer())
    min_employed_months = db.Column('min_employed_months', db.Integer())
    employment_id = db.Column('employment_id', db.ForeignKey('staff_employments.id'))
    leave_type_id = db.Column('leave_type_id', db.ForeignKey('staff_leave_types.id'))
    leave_type = db.relationship('StaffLeaveType', backref=db.backref('quota'))
    employment = db.relationship('StaffEmployment', backref=db.backref('quota'))

    def __str__(self):
        return u'{}:{}:{}'.format(self.employment.title,
                                  self.leave_type.type_,
                                  self.cum_max_per_year2)


class StaffLeaveUsedQuota(db.Model):
    __tablename__ = 'staff_leave_used_quota'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    leave_type_id = db.Column('leave_type_id', db.ForeignKey('staff_leave_types.id'))
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    fiscal_year = db.Column('fiscal_year', db.Integer())
    used_days = db.Column('used_days', db.Float())
    pending_days = db.Column('pending_days', db.Float(), default=0)
    quota_days = db.Column('quota_days', db.Float())
    staff = db.relationship('StaffAccount', backref=db.backref('leave_used_quota', lazy='dynamic'),
                            foreign_keys=[staff_account_id])
    leave_type = db.relationship('StaffLeaveType', backref=db.backref('type_used_quota'))


class StaffLeaveRequest(db.Model):
    __tablename__ = 'staff_leave_requests'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    leave_quota_id = db.Column('quota_id', db.ForeignKey('staff_leave_quota.id'))
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    # TODO: fixed offset-naive and offset-timezone comparison error.
    start_datetime = db.Column('start_date', db.DateTime(timezone=True))
    end_datetime = db.Column('end_date', db.DateTime(timezone=True))
    start_travel_datetime = db.Column('start_travel_datetime', db.DateTime(timezone=True))
    end_travel_datetime = db.Column('end_travel_datetime', db.DateTime(timezone=True))
    created_at = db.Column('created_at', db.DateTime(timezone=True))
    reason = db.Column('reason', db.String())
    contact_address = db.Column('contact_address', db.String())
    contact_phone = db.Column('contact_phone', db.String())
    # TODO: travel_datetime = db.Column('travel_datetime', db.DateTime(timezone=True))
    staff = db.relationship('StaffAccount', backref=db.backref('leave_requests'), foreign_keys=[staff_account_id])
    quota = db.relationship('StaffLeaveQuota', backref=db.backref('leave_requests'))

    cancelled_at = db.Column('cancelled_at', db.DateTime(timezone=True))
    cancelled_account_id = db.Column('cancelled_account_id', db.ForeignKey('staff_account.id'))
    country = db.Column('country', db.String())
    total_leave_days = db.Column('total_leave_days', db.Float())
    upload_file_url = db.Column('upload_file_url', db.String())
    after_hour = db.Column("after_hour", db.Boolean())
    notify_to_line = db.Column('notify_to_line', db.Boolean(), default=False)
    cancelled_by = db.relationship('StaffAccount', foreign_keys=[cancelled_account_id])
    last_cancel_requested_at = db.Column('last_cancel_requested_at', db.DateTime(timezone=True))

    def get_approved_by(self, approver):
        return [a for a in self.approvals if a.approver.account == approver]

    @property
    def get_approved(self):
        return [a for a in self.approvals if a.is_approved]

    @property
    def get_unapproved(self):
        return [a for a in self.approvals if a.is_approved is False]

    def __str__(self):
        return "{}: {}".format(self.id, self.staff.email)

    @property
    def get_last_cancel_request_from_now(self):
        if self.last_cancel_requested_at:
            delta = datetime.now(tz) - self.last_cancel_requested_at
            days = delta.days
        else:
            days = 0
        return days


class StaffLeaveRemainQuota(db.Model):
    _tablename_ = 'staff_leave_remain_quota'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    leave_quota_id = db.Column('leave_quota_id', db.ForeignKey('staff_leave_quota.id'))
    year = db.Column('year', db.Integer())
    last_year_quota = db.Column('last_year_quota', db.Float())
    staff = db.relationship('StaffAccount',
                            backref=db.backref('remain_quota', uselist=False))
    quota = db.relationship('StaffLeaveQuota', backref=db.backref('leave_quota'))


class StaffLeaveApprover(db.Model):
    __tablename__ = 'staff_leave_approvers'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    # staff account means staff under supervision
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    approver_account_id = db.Column('approver_account_id', db.ForeignKey('staff_account.id'))
    is_active = db.Column('is_active', db.Boolean(), default=True)
    requester = db.relationship('StaffAccount',
                                backref=db.backref('leave_requesters'),
                                foreign_keys=[staff_account_id])
    account = db.relationship('StaffAccount',
                              backref=db.backref('leave_approvers'),
                              foreign_keys=[approver_account_id])
    notified_by_line = db.Column('notified_by_line', db.Boolean(), default=True)
    is_lower_level = db.Column('is_lower_level', db.Boolean(), default=False)
    is_middle_level = db.Column('is_middle_level', db.Boolean(), default=False)

    @property
    def approver_name(self):
        return self.account.personal_info.fullname

    def __str__(self):
        approver = self.account.email if self.account else self.approver_account_id
        requester = self.requester.email if self.requester else self.staff_account_id
        return "{}->{}".format(approver, requester)


class StaffLeaveApproval(db.Model):
    __tablename__ = 'staff_leave_approvals'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    request_id = db.Column('request_id', db.ForeignKey('staff_leave_requests.id'))
    approver_id = db.Column('approver_id', db.ForeignKey('staff_leave_approvers.id'))
    is_approved = db.Column('is_approved', db.Boolean(), default=False)
    updated_at = db.Column('updated_at', db.DateTime(timezone=True))
    request = db.relationship('StaffLeaveRequest',
                              backref=db.backref('approvals', cascade='all, delete-orphan'))
    approval_comment = db.Column('approval_comment', db.String())
    approver = db.relationship('StaffLeaveApprover',
                               backref=db.backref('approved_requests'))


class StaffPersonalInfoSchema(ma.SQLAlchemyAutoSchema):
    org = fields.Nested(OrgSchema)

    class Meta:
        model = StaffPersonalInfo


class StaffAccountSchema(ma.SQLAlchemyAutoSchema):
    personal_info = fields.Nested(StaffPersonalInfoSchema)


class StaffLeaveTypeSchema(ma.SQLAlchemyAutoSchema):
    class Meta:
        model = StaffLeaveType


class StaffLeaveQuotaSchema(ma.SQLAlchemyAutoSchema):
    leave_type = fields.Nested(StaffLeaveTypeSchema)

    class Meta:
        model = StaffLeaveQuota


class StaffLeaveRequestSchema(ma.SQLAlchemyAutoSchema):
    staff = fields.Nested(StaffAccountSchema)
    quota = fields.Nested(StaffLeaveQuotaSchema)

    class Meta:
        model = StaffLeaveRequest

    duration = fields.Float()


class StaffWorkFromHomeRequest(db.Model):
    __tablename__ = 'staff_work_from_home_requests'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    start_datetime = db.Column('start_date', db.DateTime(timezone=True))
    end_datetime = db.Column('end_date', db.DateTime(timezone=True))
    created_at = db.Column('created_at', db.DateTime(timezone=True),
                           default=datetime.now())
    contact_phone = db.Column('contact_phone', db.String())
    # want to change name detail to be topic
    detail = db.Column('detail', db.String())
    deadline_date = db.Column('deadline_date', db.DateTime(timezone=True))
    cancelled_at = db.Column('cancelled_at', db.DateTime(timezone=True))
    staff = db.relationship('StaffAccount', backref=db.backref('wfh_requests'))
    notify_to_line = db.Column('notify_to_line', db.Boolean(), default=False)

    def get_approved_by(self, approver):
        return [a for a in self.wfh_approvals if a.approver_id == approver.id]

    @property
    def duration(self):
        delta = self.end_datetime - self.start_datetime
        return delta.days + 1

    @property
    def get_approved(self):
        return [a for a in self.wfh_approvals if a.is_approved]

    @property
    def get_unapproved(self):
        return [a for a in self.wfh_approvals if a.is_approved == False]


staff_special_wfh_day_staff = db.Table(
    'staff_special_wfh_day_staff',
    db.Column('special_day_id', db.Integer(), db.ForeignKey('staff_special_wfh_days.id'), primary_key=True),
    db.Column('staff_id', db.Integer(), db.ForeignKey('staff_account.id'), primary_key=True),
)


class StaffSpecialWorkFromHomeDay(db.Model):
    __tablename__ = 'staff_special_wfh_days'
    id = db.Column(db.Integer(), primary_key=True, autoincrement=True)
    work_date = db.Column(db.Date(), nullable=False, unique=True)
    name = db.Column(db.String(), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=datetime.now)
    created_by_id = db.Column(db.Integer(), db.ForeignKey('staff_account.id'), nullable=False)
    created_by = db.relationship('StaffAccount', foreign_keys=[created_by_id])
    staff = db.relationship(
        'StaffAccount',
        secondary=staff_special_wfh_day_staff,
        backref=db.backref('special_wfh_days', lazy='dynamic'),
    )


class StaffWorkFromHomeJobDetail(db.Model):
    __tablename__ = 'staff_work_from_home_job_detail'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    # want to change topic to activity and activity to comment(for Approver)
    activity = db.Column('topic', db.String(), nullable=False, unique=False)
    status = db.Column('status', db.Boolean())
    wfh_id = db.Column('wfh_id', db.ForeignKey('staff_work_from_home_requests.id'))


class StaffWorkFromHomeApprover(db.Model):
    __tablename__ = 'staff_work_from_home_approvers'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    # staff account means staff under supervision
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    approver_account_id = db.Column('approver_account_id', db.ForeignKey('staff_account.id'))
    is_active = db.Column('is_active', db.Boolean(), default=True)
    requester = db.relationship('StaffAccount',
                                backref=db.backref('wfh_requesters'),
                                foreign_keys=[staff_account_id])
    account = db.relationship('StaffAccount',
                              backref=db.backref('wfh_approvers'),
                              foreign_keys=[approver_account_id])
    notified_by_line = db.Column('notified_by_line', db.Boolean(), default=True)


class StaffWorkFromHomeApproval(db.Model):
    __tablename__ = 'staff_work_from_home_approvals'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    request_id = db.Column('request_id', db.ForeignKey('staff_work_from_home_requests.id'))
    approver_id = db.Column('approver_id', db.ForeignKey('staff_work_from_home_approvers.id'))
    is_approved = db.Column('is_approved', db.Boolean(), default=False)
    updated_at = db.Column('updated_at', db.DateTime(timezone=True))
    approval_comment = db.Column('approval_comment', db.String())
    request = db.relationship('StaffWorkFromHomeRequest',
                              backref=db.backref('wfh_approvals', cascade='all, delete-orphan'))
    approver = db.relationship('StaffWorkFromHomeApprover',
                               backref=db.backref('wfh_approved_requests'))


class StaffWorkFromHomeCheckedJob(db.Model):
    __tablename__ = 'staff_work_from_home_checked_job'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    overall_result = db.Column('overall_result', db.String())
    request_id = db.Column('request_id', db.ForeignKey('staff_work_from_home_requests.id'))
    finished_at = db.Column('finish_at', db.DateTime(timezone=True))
    request = db.relationship('StaffWorkFromHomeRequest',
                              backref=db.backref('checked_jobs', cascade='all, delete-orphan'))

    def check_comment(self, account_id):
        for approval in self.request.wfh_approvals:
            if approval.approver.account.id == account_id:
                return approval.approval_comment


class StaffWorkFromHomeRequestSchema(ma.SQLAlchemyAutoSchema):
    staff = fields.Nested(StaffAccountSchema)

    class Meta:
        model = StaffWorkFromHomeRequest

    duration = fields.Int()


class StaffSeminar(db.Model):
    __tablename__ = 'staff_seminar'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    start_datetime = db.Column('start_date', db.DateTime(timezone=True), info={'label': u'วันเริ่มต้น'})
    end_datetime = db.Column('end_date', db.DateTime(timezone=True), info={'label': u'วันสิ้นสุด'})
    closed_at = db.Column('closed_at', db.DateTime(timezone=True), info={'label': u'วันที่ปิดรับข้อมูล'})
    created_at = db.Column('created_at', db.DateTime(timezone=True),
                           default=datetime.now())
    topic_type = db.Column('topic_type', db.String(),
                           info={'label': u'ประเภท',
                                 'choices': [(c, c) for c in [u'อบรม', u'สัมมนา', u'ประชุม', u'ประชุมวิชาการ', u'ศึกษาดูงาน', u'ปฏิบัติงานนอกสถานที่']]})
    topic = db.Column('topic', db.String(), info={'label': u'หัวข้อ'})
    organize_by = db.Column('organize_by', db.String(), info={'label': u'หน่วยงานที่จัด'})
    location = db.Column('location', db.String(), info={'label': u'สถานที่จัด'})
    online_detail = db.Column('online_detail', db.String(), info={'label': u'รายละเอียดช่องทางออนไลน์'})
    is_online = db.Column('is_online', db.Boolean(), default=False, info={'label': u'จัดแบบ Online'})
    is_hybrid = db.Column('is_hybrid', db.Boolean(), default=False, info={'label': u'จัดแบบ Hybrid'})
    cancelled_at = db.Column('cancelled_at', db.DateTime(timezone=True))
    upload_file_url = db.Column('upload_file_url', db.String())
    created_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    created_by = db.relationship('StaffAccount', foreign_keys=[created_account_id],
                            backref=db.backref('seminar_created_by', lazy='dynamic',
                                               cascade='all, delete-orphan'))
    require_food = db.Column('require_food', db.Boolean(), default=False)

    def __str__(self):
        return u'{}'.format(self.topic)


class StaffSeminarMission(db.Model):
    __tablename__ = 'staff_seminar_missions'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    mission = db.Column('mission', db.String())
    is_active = db.Column('is_active', db.Boolean(), default=True)


class StaffSeminarObjective(db.Model):
    __tablename__ = 'staff_seminar_objectives'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    objective = db.Column('objective', db.String())


class StaffSeminarPreRegister(db.Model):
    __tablename__ = 'staff_seminar_pre_registers'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    seminar_id = db.Column('seminar_id', db.ForeignKey('staff_seminar.id'))
    created_at = db.Column('created_at', db.DateTime(timezone=True),
                           default=datetime.now())
    attend_online = db.Column('attend_online', db.Boolean(), default=False,
                              info={'label': u'เข้าร่วมผ่านช่องทาง online'})
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    staff = db.relationship('StaffAccount', foreign_keys=[staff_account_id],
                            backref=db.backref('seminar_pre_register_staff', lazy='dynamic',
                                               cascade='all, delete-orphan'))
    seminar = db.relationship('StaffSeminar', backref=db.backref('pre_registers'), foreign_keys=[seminar_id])
    food_type = db.Column('food_type', db.String(), info={'label': 'ประเภทอาหาร', 'choices': [
                        (c, c) for c in ['ปกติ', 'อิสลาม', 'มังสวิรัติ']]})


class StaffSeminarBatch(db.Model):
    __tablename__ = 'staff_seminar_batches'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    seminar_id = db.Column('seminar_id', db.ForeignKey('staff_seminar.id'), nullable=False)
    seminar = db.relationship('StaffSeminar', backref=db.backref('batches', lazy='dynamic'))
    created_by_id = db.Column('created_by_id', db.ForeignKey('staff_account.id'), nullable=False)
    created_by = db.relationship('StaffAccount', foreign_keys=[created_by_id])
    created_at = db.Column('created_at', db.DateTime(timezone=True), default=datetime.now())
    note = db.Column('note', db.String(), nullable=True)


class StaffSeminarAttend(db.Model):
    __tablename__ = 'staff_seminar_attends'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    batch_id = db.Column('batch_id', db.ForeignKey('staff_seminar_batches.id'), nullable=True)
    batch = db.relationship('StaffSeminarBatch', backref=db.backref('attends', lazy='dynamic'))
    created_by_id = db.Column('created_by_id', db.ForeignKey('staff_account.id'), nullable=True)
    created_by = db.relationship('StaffAccount', foreign_keys=[created_by_id])
    seminar_id = db.Column('seminar_id', db.ForeignKey('staff_seminar.id'))
    start_datetime = db.Column('start_date', db.DateTime(timezone=True), info={'label': u'วันเริ่มต้น'})
    end_datetime = db.Column('end_date', db.DateTime(timezone=True), info={'label': u'วันสิ้นสุด'})
    created_at = db.Column('created_at', db.DateTime(timezone=True),
                           default=datetime.now())
    role = db.Column('role', db.String(), info={'label': u'บทบาท', 'choices': [
        (c, c) for c in [u'ผู้เข้าร่วม', u'ศึกษาดูงาน', u'ปฏิบัติงานนอกสถานที่']]})
    registration_fee = db.Column('registration_fee', db.Float(), info={'label': u'ค่าลงทะเบียน (บาท)'})
    invited_document_id = db.Column('document_id', db.String(), info={'label': u'เลขที่หนังสือเชิญ'})
    invited_organization = db.Column('invited_organization', db.String(), info={'label': u'หน่วยงานที่เชิญ'})
    invited_document_date = db.Column('invited_document_date', db.DateTime(timezone=True),
                                      info={'label': u'ลงวันที่หนังสือ'})
    document_title = db.Column('document_title', db.String(), info={'label': u'ชื่อเรื่องหนังสือ'})
    taxi_cost = db.Column('taxi_cost', db.Float(), info={'label': u'ค่า Taxi (บาท)'})
    train_ticket_cost = db.Column('train_ticket_cost', db.Float(), info={'label': u'ค่าตั๋วรถไฟ (บาท)'})
    flight_ticket_cost = db.Column('flight_ticket_cost', db.Float(), info={'label': u'ค่าตั๋วเครื่องบิน (บาท)'})
    fuel_cost = db.Column('fuel_cost', db.Float(), info={'label': u'ค่าน้ำมัน (บาท)'})
    accommodation_cost = db.Column('accommodation_cost', db.Float(), info={'label': u'ค่าที่พัก (บาท)'})
    budget_type = db.Column('budget_type', db.String(), info={'label': u'แหล่งทุน'})
    transaction_fee = db.Column('transaction_fee', db.Float(), info={'label': u'ค่าธรรมเนียมการโอน (บาท)'})
    budget = db.Column('budget', db.Float(), info={'label': u'ค่าใช้จ่ายรวมทั้งหมด (บาท)'})
    deduct_transfer = db.Column('deduct_transfer', db.Boolean(), nullable=False, default=False)
    attend_online = db.Column('attend_online', db.Boolean(), default=False,
                              info={'label': u'เข้าร่วมผ่านช่องทาง online'})
    middle_level_approver_account_id = db.Column('middle_level_approver_account_id', db.ForeignKey('staff_account.id'))
    middle_level_approver = db.relationship('StaffAccount', foreign_keys=[middle_level_approver_account_id],
                                            backref=db.backref('seminar_middle_approver_attends', lazy='dynamic'))
    lower_level_approver_account_id = db.Column('lower_level_approver_account_id', db.ForeignKey('staff_account.id'))
    lower_level_approver = db.relationship('StaffAccount', foreign_keys=[lower_level_approver_account_id],
                                           backref=db.backref('seminar_lower_approver_attends', lazy='dynamic'))
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    document_no = db.Column('document_no', db.String())
    staff = db.relationship('StaffAccount', foreign_keys=[staff_account_id],
                            backref=db.backref('seminar_attends', lazy='dynamic'))
    seminar = db.relationship('StaffSeminar', backref=db.backref('attends'), foreign_keys=[seminar_id])
    objectives = db.relationship('StaffSeminarObjective', secondary=staff_seminar_objective_assoc_table,
                                 backref=db.backref('objective_attends'))
    missions = db.relationship('StaffSeminarMission', secondary=staff_seminar_mission_assoc_table,
                               backref=db.backref('mission_attends'))

    def __str__(self):
        return u'{}'.format(self.seminar)

    def is_approved_by(self, user):
        return self.proposal.filter_by(proposer=user).first()

    @property
    def mission_list(self):
        return [m.mission for m in self.missions]

    @property
    def objective_list(self):
        return [o.objective for o in self.objectives]


class SeminarYearlyBudget(db.Model):
    __tablename__ = 'seminar_yearly_budgets'
    id = db.Column('id', db.Integer, primary_key=True, autoincrement=True)
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    staff = db.relationship('StaffAccount', foreign_keys=[staff_account_id],
                            backref=db.backref('seminar_budgets', lazy='dynamic'))
    year = db.Column('year', db.Integer, nullable=False)
    budget = db.Column('total_budget', db.Float)
    total_used = db.Column('total_used', db.Float)
    remaining = db.Column('remaining', db.Float)


class StaffSeminarDocumentApprover(db.Model):
    __tablename__ = 'staff_seminar_document_approvers'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    seminar_attend_id = db.Column('seminar_attend_id', db.ForeignKey('staff_seminar_attends.id'))
    seminar_attend = db.relationship('StaffSeminarAttend', foreign_keys=[seminar_attend_id],
                                     backref=db.backref('document_approver', lazy='dynamic'))
    position_id = db.Column('position_id', db.ForeignKey('staff_head_positions.id'))
    position = db.relationship('StaffHeadPosition', foreign_keys=[position_id],
                                    backref=db.backref('position_document_approver'))


class StaffSeminarProposal(db.Model):
    __tablename__ = 'staff_seminar_proposals'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    seminar_attend_id = db.Column('seminar_attend_id', db.ForeignKey('staff_seminar_attends.id'))
    seminar_attend = db.relationship('StaffSeminarAttend', foreign_keys=[seminar_attend_id],
                                     backref=db.backref('proposal', lazy='dynamic'))
    approved_at = db.Column('approved_at', db.DateTime(timezone=True))
    is_approved = db.Column('is_approved', db.Boolean(), default=True)
    comment = db.Column('approval_comment', db.String())
    proposer_account_id = db.Column('proposer_account_id', db.ForeignKey('staff_account.id'))
    proposer = db.relationship('StaffAccount', foreign_keys=[proposer_account_id],
                               backref=db.backref('seminar_proposer', lazy='dynamic'))
    previous_proposal_id = db.Column('previous_proposal_id', db.Integer())
    upload_file_url = db.Column('upload_file_url', db.String())
    proposer_head_position_id = db.Column('proposer_head_position_id', db.ForeignKey('staff_head_positions.id'))
    head_position = db.relationship('StaffHeadPosition', foreign_keys=[proposer_head_position_id],
                                    backref=db.backref('proposer_head_position'))


class StaffSeminarDocument(db.Model):
    __tablename__ = 'staff_seminar_documents'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    seminar_proposal_id = db.Column('seminar_proposal_id', db.ForeignKey('staff_seminar_proposals.id'))
    proposal = db.relationship('StaffSeminarProposal', backref=db.backref('seminar_document')
                               , foreign_keys=[seminar_proposal_id])
    document_no = db.Column('document_no', db.String)
    # doc_internal_sending_id = db.Column('doc_internal_sending_id', db.ForeignKey('doc_internal_sending.id'))


class StaffSeminarApproval(db.Model):
    __tablename__ = 'staff_seminar_approvals'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    seminar_attend_id = db.Column('seminar_attend_id', db.ForeignKey('staff_seminar_attends.id'))
    seminar_attend = db.relationship('StaffSeminarAttend', backref=db.backref('seminar_approval')
                                     , foreign_keys=[seminar_attend_id])
    updated_at = db.Column('updated_at', db.DateTime(timezone=True))
    approved_at = db.Column('approved_at', db.Date())
    is_approved = db.Column('is_approved', db.Boolean(), default=True)
    approval_comment = db.Column('approval_comment', db.String())
    final_approver_account_id = db.Column('final_approver_account_id', db.ForeignKey('staff_account.id'))
    recorded_account_id = db.Column('recorded_account_id', db.ForeignKey('staff_account.id'))
    created_at = db.Column('created_at', db.DateTime(timezone=True),
                           default=datetime.now())
    approver = db.relationship('StaffAccount', backref=db.backref('approval_approver'),
                               foreign_keys=[final_approver_account_id])
    recorded_by = db.relationship('StaffAccount', backref=db.backref('approval_recorded_by'),
                                  foreign_keys=[recorded_account_id])
    attend = db.relationship('StaffSeminarAttend',
                             secondary=seminar_approval_attend_assoc_table,
                             backref=db.backref('seminar_approval_attendee', lazy='dynamic'))
    is_final_approved = db.Column('is_final_approved', db.Boolean())

class StaffWorkLogin(db.Model):
    __tablename__ = 'staff_work_logins'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    date_id = db.Column('date_id', db.String())
    staff_id = db.Column('staff_id', db.ForeignKey('staff_account.id'))
    staff = db.relationship('StaffAccount',
                            foreign_keys=[staff_id],
                            backref=db.backref('work_logins', lazy='dynamic'))
    start_datetime = db.Column('start_datetime', db.DateTime(timezone=True))
    end_datetime = db.Column('end_datetime', db.DateTime(timezone=True))
    record_source = db.Column('record_source', db.String(30))
    correction_type = db.Column('correction_type', db.String(20))
    checkin_mins = db.Column('checkin_mins', db.Integer())
    checkout_mins = db.Column('checkout_mins', db.Integer())
    num_scans = db.Column('num_scans', db.Integer(), default=0)
    qrcode_in_exp_datetime = db.Column('qrcode_in_exp_datetime', db.DateTime(timezone=True))
    qrcode_out_exp_datetime = db.Column('qrcode_out_exp_datetime', db.DateTime(timezone=True))
    lat = db.Column('lat', db.Numeric())
    long = db.Column('long', db.Numeric())
    note = db.Column('note', db.Text())
    creator_id = db.Column('creator_id', db.ForeignKey('staff_account.id'))
    creator = db.relationship('StaffAccount', foreign_keys=[creator_id])
    request_id = db.Column('request_id', db.ForeignKey('staff_request_work_logins.id'), nullable=True)
    approved_by_id = db.Column('approved_by_id', db.ForeignKey('staff_account.id'), nullable=True)
    approved_by = db.relationship('StaffAccount', foreign_keys=[approved_by_id])

    @staticmethod
    def generate_date_id(date):
        return date.strftime('%Y%m%d')


class StaffDailyAttendance(db.Model):
    __tablename__ = 'staff_daily_attendance'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_id = db.Column('staff_id', db.ForeignKey('staff_account.id'), nullable=False)
    attendance_date = db.Column('attendance_date', db.Date(), nullable=False)
    status = db.Column('status', db.String(32), nullable=False)
    first_checkin_at = db.Column('first_checkin_at', db.DateTime(timezone=True), nullable=True)
    last_checkout_at = db.Column('last_checkout_at', db.DateTime(timezone=True), nullable=True)
    worked_minutes = db.Column('worked_minutes', db.Integer(), nullable=True)
    source = db.Column('source', db.String(30), nullable=True)
    source_record_id = db.Column('source_record_id', db.Integer(), nullable=True)
    created_by_id = db.Column('created_by_id', db.ForeignKey('staff_account.id'), nullable=True)
    approved_by_id = db.Column('approved_by_id', db.ForeignKey('staff_account.id'), nullable=True)
    calculated_at = db.Column('calculated_at', db.DateTime(timezone=True), nullable=False)
    note = db.Column('note', db.Text(), nullable=True)

    staff = db.relationship('StaffAccount', foreign_keys=[staff_id],
                            backref=db.backref('daily_attendance', lazy='dynamic'))
    created_by = db.relationship('StaffAccount', foreign_keys=[created_by_id])
    approved_by = db.relationship('StaffAccount', foreign_keys=[approved_by_id])

    __table_args__ = (
        db.UniqueConstraint('staff_id', 'attendance_date', name='uq_staff_daily_attendance_staff_date'),
        db.Index('ix_staff_daily_attendance_date_status', 'attendance_date', 'status'),
    )


class StaffRequestWorkLogin(db.Model):
    __tablename__ = 'staff_request_work_logins'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_account_id = db.Column('staff_account_id', db.ForeignKey('staff_account.id'))
    staff = db.relationship('StaffAccount', backref=db.backref('request_work_logins', lazy='dynamic'),
                            foreign_keys=[staff_account_id])
    reason = db.Column('reason', db.String())
    requested_at = db.Column('requested_at', db.DateTime(timezone=True))
    approver_id = db.Column('approver_id', db.ForeignKey('staff_account.id'))
    approver = db.relationship('StaffAccount', backref=db.backref('approver_work_logins', lazy='dynamic'),
                               foreign_keys=[approver_id])
    approved_at = db.Column('approved_at', db.DateTime(timezone=True))
    cancelled_at = db.Column('cancelled_at', db.DateTime(timezone=True))
    revoked_approved_at = db.Column(db.DateTime(timezone=True))
    revoked_by_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'))
    revoked_by = db.relationship('StaffAccount', foreign_keys=[revoked_by_id])
    revocation_reason = db.Column(db.Text())
    date_id = db.Column('date_id', db.String())
    work_datetime = db.Column('work_datetime', db.DateTime(timezone=True))
    is_checkin = db.Column('is_checkin', db.Boolean(), default=True)

    @staticmethod
    def generate_date_id(date):
        return date.strftime('%Y%m%d')


class StaffShiftSchedule(db.Model):
    __tablename__ = 'staff_shift_schedule'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    staff_id = db.Column('staff_id', db.ForeignKey('staff_account.id'))
    staff = db.relationship('StaffAccount', backref=db.backref('shift_schedule'))
    start_datetime = db.Column('start_datetime', db.DateTime(timezone=True))
    end_datetime = db.Column('end_datetime', db.DateTime(timezone=True))
    detail = db.Column('detail', db.String())
    abbr = db.Column('abbr', db.String())


class StaffShiftRole(db.Model):
    __tablename__ = 'staff_shift_role'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    role = db.Column('role', db.String())
    org_id = db.Column('orgs_id', db.ForeignKey('orgs.id'))
    org = db.relationship(Org, backref=db.backref('shift_role'))

    def __str__(self):
        return self.role


class StaffCostCenterAuthority(db.Model):
    __tablename__ = 'staff_cost_center_authorities'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    cost_center = db.Column('cost_center', db.String(), nullable=False)
    secretary_id = db.Column('secretary_id', db.ForeignKey('staff_account.id'))
    secretary = db.relationship(StaffAccount, foreign_keys=[secretary_id])
    head_id = db.Column('head_id', db.ForeignKey('staff_account.id'))
    head = db.relationship(StaffAccount, foreign_keys=[head_id])

    def __str__(self):
        return self.cost_center


class KPIStaffAssociation(db.Model):
    __tablename__ = 'kpi_staff_association'
    kpi_id = db.Column(db.Integer, db.ForeignKey('kpis.id'), primary_key=True)
    staff_account_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'), primary_key=True)
    ratio = db.Column(db.String())
    comment = db.Column(db.String())
    staff = db.relationship('StaffAccount', backref=db.backref('delegated_kpis'))
    kpi = db.relationship('KPI', backref=db.backref('staff'))


# class StaffSapNo(db.Model):
#     __tablename__ = 'staff_sap_no'
#     id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
#     sap_no = db.Column('sap_no', db.Integer)
#     staff_id = db.Column('staff_id', db.ForeignKey('staff_account.id'))
#     created_at = db.Column('created_at',db.DateTime(timezone=True),
#                            default=datetime.now())
#     cancelled_at = db.Column('cancelled_at', db.DateTime(timezone=True))


class StaffGroupAssociation(db.Model):
    __tablename__ = 'staff_group_associations'
    group_detail_id = db.Column(db.ForeignKey('staff_group_details.id'), primary_key=True)
    group_detail = db.relationship('StaffGroupDetail',
                                   backref=db.backref('group_members', cascade='all, delete-orphan'))
    staff_id = db.Column(db.ForeignKey('staff_account.id'), primary_key=True)
    staff = db.relationship(StaffAccount, backref=db.backref('teams'))
    position_id = db.Column(db.ForeignKey('staff_group_positions.id'), primary_key=True)
    position = db.relationship('StaffGroupPosition', backref=db.backref('group_members'))


class StaffGroupDetail(db.Model):
    __tablename__ = 'staff_group_details'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    activity_name = db.Column('activity_name', db.String(), nullable=False, info={'label': 'ชื่อกลุ่ม'})
    appointment_date = db.Column('appointment_date', db.Date(), nullable=True, info={'label': 'วันที่แต่งตั้ง'})
    expiration_date = db.Column('expiration_date', db.Date(), nullable=True, info={'label': 'วันที่หมดวาระ'})
    responsibility = db.Column('responsibility', db.Text(), info={'label': 'หน้าที่ความรับผิดชอบ'})
    public = db.Column('public', db.Boolean(), default=False, info={'label': 'เปิดเผย'})
    official = db.Column('official', db.Boolean(), default=False, info={'label': 'ไม่เปิดเผย'})
    file = db.Column('file', db.String())
    creator_id = db.Column('creator_id', db.ForeignKey('staff_account.id'))
    creator = db.relationship(StaffAccount, backref=db.backref('group_committee'))

    def buddhist_year(self):
        return u'{}'.format(self.appointment_date.year + 543)

    @property
    def to_link(self):
        return self.generate_presigned_url(s3, S3_BUCKET_NAME)

    def generate_presigned_url(self):
        if self.url:
            try:
                return s3.generate_presigned_url(
                    'get_object',
                    Params={'Bucket': S3_BUCKET_NAME, 'Key': self.url},
                    ExpiresIn=3600
                )
            except Exception as e:
                print(f"Error generating presigned URL: {e}")
                return None
        return None

    def __str__(self):
        return f'{self.activity_name}'


class StaffGroupPosition(db.Model):
    __tablename__ = 'staff_group_positions'
    id = db.Column('id', db.Integer(), primary_key=True, autoincrement=True)
    position = db.Column('position', db.String(), nullable=False, info={'label': 'ตำแหน่ง'})

    def __str__(self):
        return f'{self.position}'


class StaffLuckyDrawRound(db.Model):
    """A single lucky draw event managed by staff administrators."""
    __tablename__ = 'staff_lucky_draw_rounds'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(255), nullable=False)
    start_at = db.Column(db.DateTime(timezone=False), nullable=True)
    end_at = db.Column(db.DateTime(timezone=False), nullable=True)
    max_prizes_per_person = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    draw_mechanism = db.Column(db.String(32), nullable=False, default='random', server_default='random')
    notify_participants_by_line = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    line_message_template = db.Column(
        db.Text,
        nullable=False,
        default='ประกาศผล Lucky Draw: {round_name}\nผู้ได้รับรางวัล: {winner}\nรางวัล: {prize_name}',
        server_default='ประกาศผล Lucky Draw: {round_name}\nผู้ได้รับรางวัล: {winner}\nรางวัล: {prize_name}',
    )
    participant_instruction = db.Column(db.Text, nullable=False, default='', server_default='')
    status = db.Column(db.String(16), nullable=False, default='draft', server_default='draft')
    created_by_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=func.now())

    created_by = db.relationship('StaffAccount', foreign_keys=[created_by_id])
    prizes = db.relationship(
        'StaffLuckyDrawPrize', back_populates='round', cascade='all, delete-orphan',
        order_by='StaffLuckyDrawPrize.id',
    )
    draws = db.relationship(
        'StaffLuckyDrawEntry', back_populates='round',
        foreign_keys='StaffLuckyDrawEntry.round_id',
    )
    eligibility = db.relationship(
        'StaffLuckyDrawEligibility', back_populates='round',
        cascade='all, delete-orphan', order_by='StaffLuckyDrawEligibility.id',
    )

    __table_args__ = (
        db.CheckConstraint("status IN ('draft', 'open', 'closed')", name='ck_staff_lucky_draw_round_status'),
    )


class StaffLuckyDrawPrize(db.Model):
    """A prize and its total available quantity within a draw round."""
    __tablename__ = 'staff_lucky_draw_prizes'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    round_id = db.Column(db.Integer, db.ForeignKey('staff_lucky_draw_rounds.id'), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    value = db.Column(db.Numeric(12, 2), nullable=True)
    image_url = db.Column(db.String(2048), nullable=True)
    quantity = db.Column(db.Integer, nullable=False)

    round = db.relationship('StaffLuckyDrawRound', back_populates='prizes')
    draws = db.relationship(
        'StaffLuckyDrawEntry', back_populates='prize',
        foreign_keys='StaffLuckyDrawEntry.prize_id',
    )

    __table_args__ = (
        db.CheckConstraint('quantity > 0', name='ck_staff_lucky_draw_prize_quantity_positive'),
        db.UniqueConstraint('round_id', 'id', name='uq_staff_lucky_draw_prize_round_id'),
    )


class StaffLuckyDrawEntry(db.Model):
    """The immutable result of one user's draw in a round."""
    __tablename__ = 'staff_lucky_draw_entries'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    round_id = db.Column(db.Integer, db.ForeignKey('staff_lucky_draw_rounds.id'), nullable=False, index=True)
    prize_id = db.Column(db.Integer, db.ForeignKey('staff_lucky_draw_prizes.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'), nullable=False, index=True)
    drawn_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=func.now())

    round = db.relationship(
        'StaffLuckyDrawRound', back_populates='draws',
        foreign_keys=[round_id],
    )
    prize = db.relationship(
        'StaffLuckyDrawPrize', back_populates='draws',
        foreign_keys=[prize_id],
    )
    user = db.relationship('StaffAccount', foreign_keys=[user_id])

    __table_args__ = (
        db.ForeignKeyConstraint(
            ['round_id', 'prize_id'],
            ['staff_lucky_draw_prizes.round_id', 'staff_lucky_draw_prizes.id'],
            name='fk_staff_lucky_draw_entry_round_prize',
        ),
    )


class StaffLuckyDrawEligibility(db.Model):
    """Per-round eligibility, retained after admins exclude an employee."""
    __tablename__ = 'staff_lucky_draw_eligibility'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    round_id = db.Column(db.Integer, db.ForeignKey('staff_lucky_draw_rounds.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('staff_account.id'), nullable=False, index=True)
    is_eligible = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())

    round = db.relationship('StaffLuckyDrawRound', back_populates='eligibility')
    user = db.relationship('StaffAccount', foreign_keys=[user_id])

    __table_args__ = (
        db.UniqueConstraint('round_id', 'user_id', name='uq_staff_lucky_draw_eligibility_round_user'),
    )
