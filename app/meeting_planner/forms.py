import pytz
from flask_wtf import FlaskForm
from wtforms import FieldList, FormField
from wtforms.validators import DataRequired, Optional, ValidationError
from wtforms_alchemy import model_form_factory, QuerySelectField, QuerySelectMultipleField

from app.main import RoomEvent, RoomResource
from app.meeting_planner.models import *
from app.models import CostCenter, IOCode, ProductCode
local_th = pytz.timezone('Asia/Bangkok')


BaseModelForm = model_form_factory(FlaskForm)


class ModelForm(BaseModelForm):
    @classmethod
    def get_session(self):
        return db.session


class QuerySelectFieldRequired(QuerySelectField):
    def iter_choices(self):
        for value, label, selected in super().iter_choices():
            if value == '__None':
                yield '', label, selected
            else:
                yield value, label, selected

    def process_formdata(self, valuelist):
        if valuelist and valuelist[0] == '':
            valuelist = ['__None']
        return super().process_formdata(valuelist)


def _required_when_refreshment_requested(form, field):
    if form.is_refreshment.data and not field.data:
        raise ValidationError('This field is required when refreshments are requested.')


class RoomEventForm(ModelForm):
    class Meta:
        model = RoomEvent
        field_args = {
            'start': {'validators': [Optional()]},
            'end': {'validators': [Optional()]},
            'title': {'validators': [Optional()]}
        }

    room = QuerySelectFieldRequired('ห้อง', query_factory=lambda: RoomResource.query.all(),
                            allow_blank=True, blank_text='กรุณาเลือกห้อง', render_kw={'required': True})
    cost_center = QuerySelectFieldRequired(query_factory=lambda: CostCenter.query.all(), get_label='cost_center',
                                   allow_blank=True, blank_text='กรุณาเลือกรหัสศูนย์ต้นทุน')
    iocode = QuerySelectFieldRequired(query_factory=lambda: IOCode.query.all(), get_label='io_code',
                              allow_blank=True, blank_text='กรุณาเลือกรหัสใบสั่งงานภายใน')
    product_code = QuerySelectFieldRequired(query_factory=lambda: ProductCode.query.all(), get_label='product_code',
                                    allow_blank=True, blank_text='กรุณาเลือกผลผลิต')


class MeetingAgendaNoteForm(ModelForm):
    class Meta:
        model = MeetingAgendaNote


class MeetingAgendaForm(ModelForm):
    class Meta:
        model = MeetingAgenda
        field_args = {
            'number': {'validators': [DataRequired(message='กรุณากรอกลำดับ')]},
            'detail': {'validators': [DataRequired(message='กรุณากรอกหัวข้อ')]}
        }


class MeetingTaskForm(ModelForm):
    class Meta:
        model = MeetingTask


def create_new_meeting(poll_id=None):
    # if poll_id:
    #     poll = MeetingPoll.query.get(poll_id)

    class MeetingEventForm(ModelForm):
        class Meta:
            model = MeetingEvent
            exclude = ['updated_at', 'created_at', 'cancelled_at']

        meeting_events = FieldList(FormField(RoomEventForm, default=RoomEvent), min_entries=0)
        agendas = FieldList(FormField(MeetingAgendaForm, default=MeetingAgenda), min_entries=0)
        # if poll_id:
        #     participant = QuerySelectMultipleField(query_factory=lambda: poll.participants, get_label='fullname')
    return MeetingEventForm


class MeetingPollItemForm(ModelForm):
    class Meta:
        model = MeetingPollItem


def create_meeting_poll_form(poll_id=None):
    class MeetingPollForm(ModelForm):
        class Meta:
            model = MeetingPoll
        if not poll_id:
            poll_items = FieldList(FormField(MeetingPollItemForm, default=MeetingPollItem), min_entries=1)
    return MeetingPollForm


class MeetingPollItemParticipant(ModelForm):
    class Meta:
        model = MeetingPollItemParticipant


def format_datetime(item):
    start_time = item.start.astimezone(local_th)
    end_time = item.end.astimezone(local_th)
    return f'{start_time.strftime("%d/%m/%Y %H:%M:%S")} - {end_time.strftime("%d/%m/%Y %H:%M:%S")}'


def create_meeting_poll_result_form(poll_id):
    class MeetingPollResultForm(ModelForm):
        class Meta:
            model = MeetingPollResult
        item = QuerySelectField('วัน-เวลาประชุม', query_factory=lambda: MeetingPollItem.query.filter_by(poll_id=poll_id),
                                allow_blank=True, blank_text='กรุณาเลือกวัน-เวลา', get_label=format_datetime)
    return MeetingPollResultForm
