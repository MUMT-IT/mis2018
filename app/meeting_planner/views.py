import pytz
import arrow
from datetime import datetime
from typing import Union
from flask import (render_template, make_response, request,
                   redirect, url_for, flash, jsonify, current_app)
from flask_login import login_required, current_user
from psycopg2.extras import DateTimeRange
from app.meeting_planner import meeting_planner
from app.meeting_planner.forms import *
from app.meeting_planner.models import *
from app.room_scheduler.models import EventCategory
from app.staff.models import StaffAccount, StaffPersonalInfo
from app.main import mail
from flask_mail import Message
from sqlalchemy import select, update
from app.linebot_compat import LineBotApiError, TextSendMessage
from app.auth.views import line_bot_api

localtz = pytz.timezone('Asia/Bangkok')


def send_mail(recp, title, message):
    message = Message(subject=title, body=message, recipients=recp)
    mail.send(message)


@meeting_planner.route('/')
@login_required
def index():
    return render_template('meeting_planner/index.html')


@meeting_planner.route('/meetings/new', methods=['GET', 'POST'])
@meeting_planner.route('/meetings/edit/<int:meeting_id>', methods=['GET', 'POST'])
@meeting_planner.route('/meetings/new_meeting/<int:poll_id>', methods=['GET', 'POST'])
@login_required
def create_meeting(meeting_id=None, poll_id=None):
    meeting_event = None
    invitations = []
    if poll_id:
        MeetingEventForm = create_new_meeting(poll_id)
        form = MeetingEventForm()
        poll = MeetingPoll.query.get(poll_id)
        invitations = [participant for participant in poll.participants]
    elif meeting_id:
        poll = None
        meeting_event = MeetingEvent.query.get(meeting_id)
        MeetingEventForm = create_new_meeting()
        form = MeetingEventForm(obj=meeting_event)
        invitations = [invitation for invitation in meeting_event.invitations]
    else:
        poll = None
        MeetingEventForm = create_new_meeting()
        form = MeetingEventForm()
    start = form.start.data.astimezone(localtz).isoformat() if form.start.data else None
    end = form.end.data.astimezone(localtz).isoformat() if form.end.data else None
    if poll_id:
        for p in poll.poll_result:
            form.start.data = p.item.start
            form.end.data = p.item.end
        form.title.data = poll.poll_name
    if form.validate_on_submit():
        # if poll_id:
        #     participants = list(form.participant.data or [])
        # else:
        #     participants = []
        #     for staff_id in request.form.getlist('participants'):
        #         staff_personal_info = StaffPersonalInfo.query.get(int(staff_id))
        #         participants.append(staff_personal_info.staff_account)
        participants = []
        for staff_id in request.form.getlist('participants'):
            staff_account = StaffAccount.query.get(int(staff_id))
            if staff_account:
                participants.append(staff_account)

        participant_count = len(participants)
        if not participants:
            flash('กรุณาเลือกรายชื่อผู้เข้าร่วม', 'danger')
            return render_template('meeting_planner/meeting_form.html', form=form, poll_id=poll_id,
                                   meeting_id=meeting_id, invitations=invitations, start=start, end=end)
        startdatetime = arrow.get(form.start.data, 'Asia/Bangkok').datetime
        enddatetime = arrow.get(form.end.data, 'Asia/Bangkok').datetime
        event_category = EventCategory.query.filter_by(category='ประชุมกลุ่มย่อย').first()
        form.meeting_events.entries = [
            event_form for event_form in form.meeting_events.entries
            if event_form.room.data
        ]
        if not meeting_id:
            meeting_event = MeetingEvent()
        form.populate_obj(meeting_event)
        with db.session.no_autoflush:
            for event in meeting_event.meeting_events:
                event.start = startdatetime
                event.end = enddatetime
                event.title = form.title.data
                event.datetime = DateTimeRange(lower=startdatetime, upper=enddatetime, bounds='[]')
                event.created_by = current_user.id
                event.category = event_category
                event.occupancy = participant_count
                event.notify_participants = True
                event.participants = participants
                event.note = event.request
        # if poll_id:
        #     for staff in participants:
        #         invitation = MeetingInvitation(staff_id=staff.id,
        #                                        created_at=startdatetime,
        #                                        meeting=meeting_event)
        #         meeting_event.poll_id = poll_id
        #         db.session.add(invitation)
        if meeting_id:
            staff_ids = {staff.id for staff in participants}
            invitation_staff_ids = {invitation.staff_id for invitation in meeting_event.invitations}

            for invitation in meeting_event.invitations:
                if invitation.staff_id not in staff_ids:
                    db.session.delete(invitation)

            for staff in participants:
                if staff.id not in invitation_staff_ids:
                    invitation = MeetingInvitation(staff_id=staff.id,
                                                   created_at=startdatetime,
                                                   meeting=meeting_event)
                    db.session.add(invitation)
        else:
            for staff in participants:
                invitation = MeetingInvitation(staff_id=staff.id,
                                               created_at=startdatetime,
                                               meeting=meeting_event)
                db.session.add(invitation)
        if meeting_id:
            meeting_event.updated_at = arrow.now('Asia/Bangkok').datetime
            meeting_event.updated_by = current_user.id
        else:
            meeting_event.created_at = arrow.now('Asia/Bangkok').datetime
            meeting_event.creator = current_user
        if poll_id:
            meeting_event.poll_id = poll_id
        meeting_event.start = startdatetime
        meeting_event.end = enddatetime
        db.session.add(meeting_event)
        db.session.commit()
        if form.notify_participants.data and not meeting_id:
            scheme = 'http' if current_app.debug else 'https'
            meeting_invitation_link = url_for('meeting_planner.show_invitation_detail', _scheme=scheme,
                                              meeting_id=meeting_event.id, _external=True)
            message = f'''
            ขอเรียนเชิญเข้าร่วมประชุม{invitation.meeting.title}
            ในวันที่ {form.start.data.strftime('%d/%m/%Y %H:%M')} - {form.end.data.strftime('%d/%m/%Y %H:%M')}
            {invitation.meeting.rooms} 

            ลิงค์การประชุมออนไลน์
            {invitation.meeting.meeting_url or 'ไม่มี'}

            กรุณาตอบรับการประชุมในลิงค์ด้านล่าง

            {meeting_invitation_link}
            '''
            if not current_app.debug:
                send_mail([invitation.staff.email + '@mahidol.ac.th' for invitation in meeting_event.invitations],
                          title=f'MUMT-MIS: เชิญเข้าร่วมประชุม{invitation.meeting.title}',
                          message=message)
            else:
                print(message)
        flash('บันทึกข้อมูลการประชุมแล้ว', 'success')
        return redirect(url_for('meeting_planner.detail_meeting', meeting_id=meeting_event.id))
    else:
        for field, error in form.errors.items():
            flash(f'{field}: {error}', 'danger')
    return render_template('meeting_planner/meeting_form.html', form=form, poll_id=poll_id,
                           meeting_id=meeting_id, invitations=invitations,
                           start=start, end=end)


@meeting_planner.route('/api/meeting_planner/add_event', methods=['POST'])
@login_required
def add_room_event():
    MeetingEventForm = create_new_meeting()
    form = MeetingEventForm()
    form.meeting_events.append_entry()
    event_form = form.meeting_events[-1]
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


@meeting_planner.route('/api/meeting_planner/remove_event', methods=['DELETE'])
@login_required
def remove_room_event():
    MeetingEventForm = create_new_meeting()
    form = MeetingEventForm()
    form.meeting_events.pop_entry()
    resp = ''
    for event_form in form.meeting_events:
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
    if len(form.meeting_events.entries) == 0:
        resp = '<p>ไม่มีการใช้ห้องสำหรับกิจกรรม</p>'
    resp = make_response(resp)
    return resp


@meeting_planner.route('/api/meeting_planner/add_agenda', methods=['POST'])
@login_required
def add_agenda():
    MeetingEventForm = create_new_meeting()
    form = MeetingEventForm()
    form.agendas.append_entry()
    agenda_form = form.agendas[-1]
    template = u"""
        <div id="{}">
            <div class="field">
                <div class="label">{}</div>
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
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                {}
                </div>
            </div>
        </div>
    """
    resp = template.format(agenda_form.id,
                           agenda_form.group.label,
                           agenda_form.group(),
                           agenda_form.number.label,
                           agenda_form.number(class_='input'),
                           agenda_form.detail.label,
                           agenda_form.detail(class_='textarea'),
                           )
    resp = make_response(resp)
    return resp


@meeting_planner.route('/api/meeting_planner/add_agenda', methods=['DELETE'])
@login_required
def remove_agenda():
    MeetingEventForm = create_new_meeting()
    form = MeetingEventForm()
    form.agendas.pop_entry()
    resp = ''
    for agenda_form in form.agendas:
        template = u"""
            <div id="{}">
                <div class="field">
                    <div class="label">{}</div>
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
                <div class="field">
                    <label class="label">{}</label>
                    <div class="control">
                    {}
                    </div>
                </div>
            </div>
        """
        resp += template.format(agenda_form.id,
                                agenda_form.group.label,
                                agenda_form.group(),
                                agenda_form.number.label,
                                agenda_form.number(class_='input'),
                                agenda_form.detail.label,
                                agenda_form.detail(class_='textarea'),
                                )
    resp = make_response(resp)
    return resp


@meeting_planner.route('/meetings/cancel/<int:meeting_id>', methods=['GET', 'POST'])
@login_required
def cancel_meeting(meeting_id):
    meeting = MeetingEvent.query.get(meeting_id)
    if meeting.meeting_events:
        for event in meeting.meeting_events:
            event.cancelled_at = arrow.now('Asia/Bangkok').datetime
            event.cancelled_by = current_user.id
            db.session.add(event)
    meeting.cancelled_at = arrow.now('Asia/Bangkok').datetime
    meeting.cancelled_by = current_user.id
    meeting.poll_id = None
    db.session.add(meeting)
    db.session.commit()
    if meeting.notify_participants:
        message = f'''
        ขอแจ้งยกเลิกการนัดหมายประชุม{meeting.title}
        ในวันที่ {meeting.start.strftime('%d/%m/%Y %H:%M')} - {meeting.end.strftime('%d/%m/%Y %H:%M')}
        {meeting.rooms} 

        ขออภัยในความไม่สะดวก
        '''
        if not current_app.debug:
            send_mail([invitation.staff.email + '@mahidol.ac.th' for invitation in meeting.invitations],
                      title=f'MUMT-MIS: ยกเลิกการนัดหมายประชุม{meeting.title}',
                      message=message)
        else:
            print(message)
    flash('ยกเลิกการนัดมายประชุมสำเร็จ', 'success')
    return redirect(url_for('meeting_planner.list_meetings'))

@meeting_planner.route('/invitations/<int:invitation_id>/rsvp', methods=['PATCH'])
@login_required
def respond(invitation_id):
    response = request.args.get('response')
    keep = request.args.get('keep', 'false')
    invitation = MeetingInvitation.query.get(invitation_id)
    if invitation.meeting.cancelled_at is None:
        invitation.response = response
        invitation.responded_at = arrow.now('Asia/Bangkok').datetime
        if invitation.response == 'เข้าร่วม':
            invitation.note = ''
            resp = '<i class="fas fa-circle-check has-text-success"></i>'
            if keep == 'false':
                resp += f'<div id="target-{invitation.id}" hx-swap-oob="true"></div>'
            else:
                resp += f'<div id="note-target-{invitation.id}" hx-swap-oob="true"></div>'
        elif invitation.response == 'ไม่เข้าร่วม':
            add_note_to_response_url = url_for('meeting_planner.add_note_to_response',
                                               invitation_id=invitation.id,
                                               keep=keep)
            resp = '<i class="fas fa-times-circle has-text-danger"></i>'
            resp += (f'<div id="note-target-{invitation.id}" hx-swap-oob="true">'
                     f'<form class="meeting-rsvp-note-form" hx-patch="{add_note_to_response_url}">'
                     f'<div class="field"><div class="control">'
                     f'<input type="text" placeholder="โปรดระบุเหตุผล" value="{invitation.note}" '
                     f'name="note" class="input is-small meeting-rsvp-note-form__input">'
                     f'</div></div><div class="meeting-rsvp-note-form__actions">'
                     f'<button class="button is-info is-small" type="submit">Send</button>'
                     f'<button class="button is-light is-small" type="button" '
                     f'hx-get="{add_note_to_response_url}" hx-target="#note-target-{invitation.id}" '
                     f'hx-swap="innerHTML">Cancel</button>'
                     f'</div></form></div>'
                     )
            '''
            if keep == 'false':
                resp += f'<div id="target-{invitation.id}" hx-swap-oob="true"></div>'
            '''
        else:
            invitation.note = ''
            resp = '<i class="fas fa-question-circle"></i>'
            if keep == 'false':
                resp += f'<div id="target-{invitation.id}" hx-swap-oob="true"></div>'
            else:
                resp += f'<div id="note-target-{invitation.id}" hx-swap-oob="true"></div>'
        db.session.add(invitation)
        db.session.commit()
        resp += f'<span id="response-time-{invitation_id}" hx-swap-oob="true">{invitation.responded_at.strftime("%d/%m/%Y %H:%M:%S")}</span>'
        resp = make_response(resp)
        return resp
    return f'<div id="target-{invitation.id}" hx-swap-oob="true"></div>'


@meeting_planner.route('/api/invitations/<int:invitation_id>/note', methods=['GET', 'PATCH'])
@login_required
def add_note_to_response(invitation_id):
    keep = request.args.get('keep', 'false')
    if request.method == 'PATCH':
        invitation = MeetingInvitation.query.get(invitation_id)
        invitation.note = request.form.get('note')
        db.session.add(invitation)
        db.session.commit()
        if keep == 'true':
            return f'<div id="note-target-{invitation_id}" hx-swap-oob="true"></div>'
        elif keep == 'detail':
            return '<div id="note-target" hx-swap-oob="true"></div>'
        else:
            return f'<div id="target-{invitation_id}" hx-swap-oob="true"></div>'
    if keep == 'true':
        return f'<div id="note-target-{invitation_id}" hx-swap-oob="true"></div>'
    elif keep == 'detail':
        return '<div id="note-target" hx-swap-oob="true"></div>'
    return f'<div id="target-{invitation_id}" hx-swap-oob="true"></div>'


@meeting_planner.route('/api/invitations/<int:invitation_id>/detail')
@login_required
def invitation_detail(invitation_id):
    invite = MeetingInvitation.query.get(invitation_id)
    return f'''
    <nav class="level is-mobile">
        <div class="level-left">
            <a class="level-item" hx-target="#left-icon-{invite.id}" hx-patch="{url_for('meeting_planner.respond', invitation_id=invite.id, response='เข้าร่วม')}">
                <span class="tag is-success">เข้าร่วม</span>
            </a>
            <a class="level-item" hx-target="#left-icon-{invite.id}" hx-patch="{url_for('meeting_planner.respond', invitation_id=invite.id, response='ไม่เข้าร่วม')}">
                <span class="tag is-danger">ไม่เข้าร่วม</span>
            </a>
            <a class="level-item" hx-target="#left-icon-{invite.id}" hx-patch="{url_for('meeting_planner.respond', invitation_id=invite.id, response='ไม่แน่ใจ')}">
                <span class="tag is-light">ไม่แน่ใจ</span>
            </a>
        </div>
    </nav>
    '''


@meeting_planner.route('/meetings')
@login_required
def list_meetings():
    return render_template('meeting_planner/meetings.html')


@meeting_planner.route('/invitations')
@login_required
def list_invitations():
    cat = request.args.get('cat', 'new')
    now = arrow.now('Asia/Bangkok').datetime
    return render_template('meeting_planner/meeting_invitations.html', cat=cat, now=now)


@meeting_planner.route('/api/meetings')
@login_required
def get_meetings():
    data = []
    # MeetingEvent.query.filter_by(creator=current_user).order_by(MeetingEvent.created_at.desc())
    for meeting in MeetingEvent.query.filter_by(creator=current_user, cancelled_at=None):
        d_ = meeting.to_dict()
        view_meeting_url = url_for('meeting_planner.detail_meeting', meeting_id=d_['id'])
        d_['action'] = f'<a class="tag " href={view_meeting_url}>view</a>'
        data.append(d_)
    return jsonify({'data': data})


@meeting_planner.route('/meetings/<int:meeting_id>/detail', methods=['GET', 'POST'])
@login_required
def detail_meeting(meeting_id):
    form = MeetingAgendaForm()
    if form.validate_on_submit():
        agenda = MeetingAgenda()
        form.populate_obj(agenda)
        agenda.meeting_id = meeting_id
        db.session.add(agenda)
        db.session.commit()
        flash('เพิ่มหัวข้อใหม่แล้ว', 'success')
    meeting = MeetingEvent.query.get(meeting_id)
    return render_template('meeting_planner/meeting_detail.html', meeting=meeting, form=form)


@meeting_planner.route('/meetings/<int:meeting_id>/detail-member')
@login_required
def detail_meeting_member(meeting_id):
    meeting = MeetingEvent.query.get(meeting_id)
    agenda_ids = [agenda.id for agenda in meeting.agendas]
    notes = MeetingAgendaNote.query.filter(
        MeetingAgendaNote.staff_id == current_user.id,
        MeetingAgendaNote.agenda_id.in_(agenda_ids)
    ).all() if agenda_ids else []
    private_notes = {note.agenda_id: note for note in notes}
    return render_template(
        'meeting_planner/meeting_detail_member.html',
        meeting=meeting,
        private_notes=private_notes
    )


@meeting_planner.route('/api/meeting_planner/topics/<int:topic_id>/private-note', methods=['POST'])
@login_required
def save_private_agenda_note(topic_id):
    topic = MeetingAgenda.query.get_or_404(topic_id)
    note = MeetingAgendaNote.query.filter_by(
        agenda_id=topic.id,
        staff_id=current_user.id
    ).first()
    if note is None:
        note = MeetingAgendaNote(agenda=topic, staff=current_user)

    note.note = request.form.get('note', '')
    note.updated_at = arrow.now('Asia/Bangkok').datetime
    db.session.add(note)
    db.session.commit()
    return render_template(
        'meeting_planner/private_agenda_note.html',
        topic=topic,
        private_note=note
    )


@meeting_planner.route('/api/invitations/<int:invitation_id>/notify')
@login_required
def notify_participant(invitation_id):
    invitation = MeetingInvitation.query.get(invitation_id)
    meeting_invitation_link = url_for('meeting_planner.show_invitation_detail',
                                      _external=True,
                                      meeting_id=invitation.meeting.id)
    start = arrow.get(invitation.meeting.start, 'Asia/Bangkok').datetime
    end = arrow.get(invitation.meeting.end, 'Asia/Bangkok').datetime
    message = f'''
    ขอเรียนเชิญเข้าร่วมประชุม{invitation.meeting.title}
    ในวันที่ {start.strftime('%d/%m/%Y %H:%M')} - {end.strftime('%d/%m/%Y %H:%M')}
    {invitation.meeting.rooms}

    ลิงค์การประชุมออนไลน์
    {invitation.meeting.meeting_url}

    กรุณาตอบรับการประชุมในลิงค์ด้านล่าง

    {meeting_invitation_link}
    '''
    if not current_app.debug:
        send_mail([invitation.staff.email + '@mahidol.ac.th'],
                  title=f'MUMT-MIS: เชิญเข้าร่วมประชุม{invitation.meeting.title}',
                  message=message)
    else:
        print(message)
    resp = make_response()
    resp.headers['HX-Trigger-After-Swap'] = 'notifyAlert'
    return resp


@meeting_planner.route('/api/meeting_planner/topics/<int:topic_id>/edit', methods=['GET', 'POST', 'DELETE'])
@login_required
def edit_topic_form(topic_id):
    topic = MeetingAgenda.query.get(topic_id)
    form = MeetingAgendaForm(obj=topic)
    task_html = ''.join(
        render_template(
            'meeting_planner/task_row.html',
            task=task
        )
        for task in sorted(topic.tasks, key=lambda task: task.no)
    )
    if request.method == 'GET':
        template = '''
        <tr>
            <td style="width: 10%">{}</td>
            <td>
                {}
                <hr>
                <label class="label">รายละเอียด</label>{}
                <hr>
                <label class="label">มติที่ประชุม</label>{}
                <label class="label">ผลการดำเนินการ</label>
                <table class="table is-fullwidth">
                    <thead>
                        <th style="width: 10%">ลำดับ</th>
                        <th>รายละเอียด</th>
                        <th></th>
                    </thead>
                    <tbody id="tasks-{}" hx-target="closest tr" hx-swap="outerHTML">
                        {}
                    </tbody>
                </table>
                <div class="meeting-task-add">
                    <button type="button" class="button is-small is-info is-light meeting-table-button"
                        hx-get="{}"
                        hx-target="#tasks-{}"
                        hx-swap="beforeend">
                        <span class="icon"><i class="fa-solid fa-plus" aria-hidden="true"></i></span>
                        <span>เพิ่มงาน</span>
                    </button>
                </div>
            </td>
            <td style="width: 10%">
                <a class="button is-success is-outlined"
                    hx-post="{}" hx-include="closest tr">
                    <span class="icon"><i class="fas fa-save"></i></span>
                </a>
            </td>
        </tr>
        '''.format(form.number(class_="input"),
                   form.detail(class_="textarea"),
                   form.note(class_="textarea"),
                   form.consensus(class_="textarea"),
                   topic_id,
                   task_html,
                   url_for('meeting_planner.add_task_form', topic_id=topic.id),
                   topic_id,
                   url_for('meeting_planner.edit_topic_form', topic_id=topic.id),
                   )
    if request.method == 'POST':
        topic.number = request.form.get('number')
        topic.detail = request.form.get('detail')
        topic.note = request.form.get('note')
        topic.consensus = request.form.get('consensus')
        db.session.add(topic)
        db.session.commit()
        template = '''
        <tr>
            <td style="width: 10%">{}</td>
            <td>
            {}
            <hr>
            <label class="label">รายละเอียด</label>
            <p class="notification">{}</p>
            <hr>
            <label class="label">มติที่ประชุม</label>
            <p class="notification">{}</p>
            <label class="label">ผลการดำเนินการ</label>
                <table class="table is-fullwidth">
                    <thead>
                        <th style="width: 10%">ลำดับ</th>
                        <th>รายละเอียด</th>
                        <th></th>
                    </thead>
                    <tbody id="tasks-{}" hx-target="closest tr" hx-swap="outerHTML">
                        {}
                    </tbody>
                </table>
                <div class="meeting-task-add">
                    <button type="button" class="button is-small is-info is-light meeting-table-button"
                        hx-get="{}"
                        hx-target="#tasks-{}"
                        hx-swap="beforeend">
                        <span class="icon"><i class="fa-solid fa-plus" aria-hidden="true"></i></span>
                        <span>เพิ่มงาน</span>
                    </button>
                </div>
            </td>
            <td style="width: 10%">
                <div class="field has-addons">
                    <div class="control">
                        <a class="button is-light is-outlined"
                           hx-get="{}">
                            <span class="icon">
                               <i class="fas fa-pencil has-text-dark"></i>
                            </span>
                        </a>
                    </div>
                    <div class="control">
                        <a class="button is-light is-outlined"
                            hx-confirm="ท่านต้องการลบหัวข้อนี้จากกำหนดการประชุมหรือไม่"
                            hx-delete="{}"
                        >
                            <span class="icon">
                                <i class="fas fa-trash-alt has-text-danger"></i>
                            </span>
                        </a>
                    </div>
                </div>
            </td>
        </tr>
        '''.format(topic.number,
                   topic.detail,
                   topic.note or '',
                   topic.consensus,
                   topic_id,
                   task_html,
                   url_for('meeting_planner.add_task_form', topic_id=topic.id),
                   topic_id,
                   url_for('meeting_planner.edit_topic_form', topic_id=topic.id),
                   url_for('meeting_planner.edit_topic_form', topic_id=topic.id)
                   )
    if request.method == 'DELETE':
        db.session.delete(topic)
        db.session.commit()
        template = ""

    resp = make_response(template)
    return resp


@meeting_planner.route('/api/meeting_planner/topics/<int:topic_id>/tasks', methods=['GET', 'POST'])
@login_required
def add_task_form(topic_id):
    topic = MeetingAgenda.query.get(topic_id)
    form = MeetingTaskForm()

    if request.method == 'GET':
        return render_template('meeting_planner/task_form_row.html', form=form,
                               topic_id=topic.id, admins=[])
    else:
        no = form.no.data
        detail = form.detail.data
        deadline = arrow.get(form.deadline.data, 'Asia/Bangkok').datetime if form.deadline.data else None
        if not no or not detail:
            resp = make_response()
            resp.headers['HX-Redirect'] = url_for('meeting_planner.detail_meeting', meeting_id=topic.meeting_id)
            flash('กรุณากรอกข้อมูลให้ครบถ้วน', 'danger')
            return resp
        admins = []
        for staff_id in request.form.getlist('admins'):
            staff_account = StaffAccount.query.get(int(staff_id))
            if staff_account:
                admins.append(MeetingAdmin(admin=staff_account))
        task = MeetingTask(no=no, detail=detail, deadline=deadline, agenda_id=topic.id,
                           admins=admins)
        db.session.add(task)
        db.session.commit()
        flash('เพิ่มผลการดำเนินการสำเร็จ', 'success')
        if task.admins:
            scheme = 'http' if current_app.debug else 'https'
            link = url_for("meeting_planner.detail_meeting", meeting_id=task.agenda.meeting_id, _external=True, _scheme=scheme)
            title = 'แจ้งเพิ่มรายการผลดำเนินการจากการประชุม'
            message = ( f'มีการเพิ่มผลดำเนินการสำหรับการประชุม "{task.agenda.meeting.title}"\n' 
                        f'รายละเอียด: {task.detail}\n' 
                        f'วันครบกำหนด: {task.deadline.strftime("%d/%m/%Y") if task.deadline else "-"}\n\n' 
                        f'กรุณาตรวจสอบรายละเอียดและดำเนินการตามรายการที่ได้รับมอบหมายได้ที่ลิงก์ด้านล่าง\n' 
                        f'{link}' )
            if not current_app.debug:
                send_mail([a.admin.email + '@mahidol.ac.th' for a in task.admins], title=title, message=message)
            else:
                print(message)
        resp = make_response()
        resp.headers['HX-Redirect'] = url_for('meeting_planner.detail_meeting', meeting_id=topic.meeting_id)
        return resp


@meeting_planner.route('/api/meeting_planner/tasks/edit/<int:task_id>', methods=['GET', 'POST', 'DELETE'])
@login_required
def edit_task_form(task_id):
    task = MeetingTask.query.get(task_id)
    form = MeetingTaskForm(obj=task)
    meeting_id = task.agenda.meeting_id

    if request.method == 'GET':
        admins = [meeting_admin.admin for meeting_admin in task.admins]
        return render_template('meeting_planner/task_form_row.html', form=form, task_id=task_id,
                               admins=admins)
    if request.method == 'POST':
        no = form.no.data
        detail = form.detail.data
        deadline = arrow.get(form.deadline.data, 'Asia/Bangkok').datetime if form.deadline.data else None
        if not no or not detail:
            resp = make_response()
            resp.headers['HX-Redirect'] = url_for('meeting_planner.detail_meeting', meeting_id=meeting_id)
            flash('กรุณากรอกข้อมูลให้ครบถ้วน', 'danger')
            return resp
        task.no = no
        task.detail = detail
        task.deadline = deadline
        admins = []
        for staff_id in request.form.getlist('admins'):
            staff_account = StaffAccount.query.get(int(staff_id))
            if staff_account:
                admins.append(MeetingAdmin(admin=staff_account))
        task.admins = admins
        db.session.add(task)
        db.session.commit()
        flash('แก้ไขผลการดำเนินการสำเร็จ', 'success')
        if task.admins:
            scheme = 'http' if current_app.debug else 'https'
            link = url_for("meeting_planner.detail_meeting", meeting_id=task.agenda.meeting_id, _external=True,
                           _scheme=scheme)
            title = 'แจ้งแก้ไขรายการผลดำเนินการจากการประชุม'
            message = (f'มีการแก้ไขผลดำเนินการสำหรับการประชุม "{task.agenda.meeting.title}"\n'
                       f'รายละเอียด: {task.detail}\n'
                       f'วันครบกำหนด: {task.deadline.strftime("%d/%m/%Y") if task.deadline else "-"}\n\n'
                       f'กรุณาตรวจสอบรายละเอียดและดำเนินการตามรายการที่ได้รับมอบหมายได้ที่ลิงก์ด้านล่าง\n'
                       f'{link}')
            if not current_app.debug:
                send_mail([a.admin.email + '@mahidol.ac.th' for a in task.admins], title=title, message=message)
            else:
                print(message)
        resp = make_response()
        resp.headers['HX-Redirect'] = url_for('meeting_planner.detail_meeting', meeting_id=meeting_id)
        return resp
    if request.method == 'DELETE':
        if task.admins:
            scheme = 'http' if current_app.debug else 'https'
            link = url_for("meeting_planner.detail_meeting", meeting_id=task.agenda.meeting_id, _external=True,
                           _scheme=scheme)
            title = 'แจ้งยกเลิกรายการผลดำเนินการจากการประชุม'
            message = (f'มีการยกเลิกผลดำเนินการสำหรับการประชุม "{task.agenda.meeting.title}"\n'
                       f'รายละเอียด: {task.detail}\n'
                       f'วันครบกำหนด: {task.deadline.strftime("%d/%m/%Y") if task.deadline else "-"}\n\n'
                       f'ท่านสามารถตรวจสอบรายละเอียดได้ที่ลิงก์ด้านล่าง\n'
                       f'{link}')
            if not current_app.debug:
                send_mail([a.admin.email + '@mahidol.ac.th' for a in task.admins], title=title, message=message)
            else:
                print(message)
        db.session.delete(task)
        db.session.commit()
        flash('ยกเลิกผลการดำเนินการสำเร็จ', 'success')
        resp = make_response()
        resp.headers['HX-Redirect'] = url_for('meeting_planner.detail_meeting', meeting_id=meeting_id)
        return resp


@meeting_planner.route('/api/meeting_planner/invites/<int:invite_id>', methods=['PATCH', 'DELETE'])
@login_required
def checkin_member(invite_id):
    invite = MeetingInvitation.query.get(invite_id)
    if request.method == 'PATCH':
        invite.joined_at = arrow.now('Asia/Bangkok').datetime
        db.session.add(invite)
        db.session.commit()
        template = '''
        <a class="button is-success" hx-delete="{}" hx-target="#checkin-{}">
            <span class="icon">
                <i class="fa-solid fa-user-check"></i>
            </span>
        </a>
        <span class="tag">{}</span>
        '''.format(url_for('meeting_planner.checkin_member', invite_id=invite.id),
                   invite.id,
                   invite.joined_at.strftime('%d/%m/%Y %H:%M:%S')
                   )

    if request.method == 'DELETE':
        invite.joined_at = None
        db.session.add(invite)
        db.session.commit()
        template = '''
        <a class="button is-light" hx-patch="{}" hx-target="#checkin-{}">
            <span class="icon">
                <i class="fa-solid fa-user-clock"></i>
            </span>
        </a>
        '''.format(url_for('meeting_planner.checkin_member', invite_id=invite.id),
                   invite.id)
    resp = make_response(template)
    return resp


@meeting_planner.route('/meetings/<int:meeting_id>/invitation-detail')
def show_invitation_detail(meeting_id=None):
    meeting = MeetingEvent.query.get(meeting_id)
    return render_template('meeting_planner/meeting_invitation_detail.html', meeting=meeting)


@meeting_planner.route('/meetings/<int:meeting_id>/respond', methods=['GET', 'PATCH'])
@login_required
def respond_invitation_detail(meeting_id=None):
    meeting = MeetingEvent.query.get(meeting_id)
    invite = current_user.invitations.filter_by(meeting_event_id=meeting_id).first()

    if request.method == 'GET':
        if invite:
            return render_template('meeting_planner/meeting_invitation_detail.html',
                                   invite=invite, meeting=meeting)
    if request.method == 'PATCH':
        response = request.args.get('response')
        if invite.meeting.cancelled_at is None:
            invite.response = response
            invite.responded_at = arrow.now('Asia/Bangkok').datetime
            if invite.response == 'เข้าร่วม':
                invite.note = ''
                resp = f'''
                <div id="respond-target" hx-swap-oob="true">
                    <span class="icon"><i class="fas fa-circle-check has-text-success"></i></span>
                </div>
                <div id="note-target" hx-swap-oob="true"></div>
                '''
            elif invite.response == 'ไม่เข้าร่วม':
                add_note_to_response_url = url_for('meeting_planner.add_note_to_response',
                                                   invitation_id=invite.id, keep='detail')
                resp = '''
                <div id="respond-target" hx-swap-oob="true">
                    <span class="icon"><i class="fas fa-times-circle has-text-danger"></i></span>
                </div>
                '''
                resp += f'<div id="note-target" hx-swap-oob="true">' \
                        f'<form class="meeting-rsvp-note-form" hx-patch="{add_note_to_response_url}">' \
                        f'<div class="field">' \
                        f'<div class="control">' \
                        f'<input type="text" placeholder="โปรดระบุเหตุผล" value="{invite.note}"' \
                        f' name="note" class="input is-small meeting-rsvp-note-form__input">' \
                        f'</div>' \
                        f'</div>' \
                        f'<div class="meeting-rsvp-note-form__actions">' \
                        f'<button class="button is-info is-small" type="submit">Send</button>' \
                        f'<button hx-target="#note-target" hx-get="{add_note_to_response_url}" hx-swap="innerHTML"' \
                        f'type="button" class="button is-light is-small">Cancel</button></div>' \
                        f'</form></div>'
            else:
                invite.note = ''
                resp = f'''
                <div id="respond-target" hx-swap-oob="true">
                    <span class="icon"><i class="fas fa-question-circle"></i></span>
                </div>
                <div id="note-target" hx-swap-oob="true"></div>
                '''
            db.session.add(invite)
            db.session.commit()
            return resp


@meeting_planner.route('/meetings/poll/list')
@login_required
def list_poll():
    polls = MeetingPoll.query.filter_by(user=current_user)
    return render_template('meeting_planner/meeting_poll_creator.html', polls=polls)


@meeting_planner.route('/meetings/poll/new', methods=['GET', 'POST'])
@meeting_planner.route('/meetings/poll/edit/<int:poll_id>', methods=['GET', 'POST'])
@login_required
def edit_poll(poll_id=None):
    MeetingPollForm = create_meeting_poll_form(poll_id)
    if poll_id:
        poll = MeetingPoll.query.get(poll_id)
        form = MeetingPollForm(obj=poll)
        selected_participants = [participant for participant in poll.participants]
    else:
        form = MeetingPollForm()
        poll = None
        selected_participants = []

    if request.method == 'POST':
        selected_participants = []
        for staff_id in request.form.getlist('participants'):
            staff_account = StaffAccount.query.get(int(staff_id))
            if staff_account:
                selected_participants.append(staff_account)

    start_vote = form.start_vote.data.astimezone(localtz) if form.start_vote.data else None
    close_vote = form.close_vote.data.astimezone(localtz) if form.close_vote.data else None

    if form.validate_on_submit():
        if poll_id is None:
            poll = MeetingPoll()
            for item_form in form.poll_items:
                item_form.start.data = arrow.get(item_form.start.data, 'Asia/Bangkok').datetime
                item_form.end.data = arrow.get(item_form.end.data, 'Asia/Bangkok').datetime
        form.populate_obj(poll)
        poll.participants = selected_participants
        poll.start_vote = arrow.get(form.start_vote.data, 'Asia/Bangkok').datetime
        poll.close_vote = arrow.get(form.close_vote.data, 'Asia/Bangkok').datetime
        poll.user = current_user
        poll.is_closed = False
        for group_id in request.form.getlist('groups'):
            group = StaffGroupDetail.query.get(group_id)
            for g in group.group_members:
                poll.participants.append(g.staff)
        db.session.add(poll)
        db.session.commit()
        scheme = 'http' if current_app.debug else 'https'
        vote_link = url_for('meeting_planner.add_vote', poll_id=poll.id, _external=True, _scheme=scheme)
        start_date = poll.start_vote.astimezone(localtz).strftime('%d/%m/%Y')
        start_time = poll.start_vote.astimezone(localtz).strftime('%H:%M')
        end_date = poll.close_vote.astimezone(localtz).strftime('%d/%m/%Y')
        end_time = poll.close_vote.astimezone(localtz).strftime('%H:%M')
        if poll_id is None:
            title = 'แจ้งนัดหมายสำรวจวันเวลาประชุม'
            message = f'''ขอเรียนเชิญท่านทำการร่วมสำรวจวันและเวลาที่สะดวกเข้าร่วมประชุม{poll.poll_name} ภายในวันที่ {start_date} เวลา {start_time} - วันที่ {end_date} เวลา {end_time}\n\n'''
            message += f'''จึงเรียนมาเพื่อขอความอนุเคราะห์ให้ท่านทำการสำรวจภายในวันและเวลาดังกล่าว\n\n\n'''
            message += f'''ลิงค์สำหรับการเข้าสำรวจวันและเวลาที่สะดวกเข้าร่วมการประชุม\n'''
            message += f'''{vote_link}'''
            msg = ('มีการนัดหมายสำรวจวันเวลาประชุมของ{}' \
                   '\nกรุณาดำเนินการสำรวจวันเวลาประชุม ภายในวันที่ {} เวลา {} - วันที่ {} เวลา {}' \
                   '\nคลิกที่ Link เพื่อดำเนินการ {}'.format(poll.poll_name, start_date, start_time,
                                                                               end_date, end_time, vote_link)
                   )
            if not current_app.debug:
                for p in poll.participants:
                    try:
                        line_bot_api.push_message(to=p.line_id, messages=TextSendMessage(text=msg))
                    except LineBotApiError:
                        pass
                send_mail([p.email + '@mahidol.ac.th' for p in poll.participants], title, message)
            flash('บันทึกข้อมูลสำเร็จ.', 'success')
            return redirect(url_for('meeting_planner.list_poll'))
        else:
            title = 'แจ้งแก้ไขการนัดหมายสำรวจวันเวลาประชุม'
            message = f'''ขอเรียนเชิญท่านทำการร่วมสำรวจวันและเวลาที่สะดวกเข้าร่วมประชุม{poll.poll_name} ภายในวันที่ {start_date} เวลา {start_time} - วันที่ {end_date} เวลา {end_time}\n\n'''
            message += f'''จึงเรียนมาเพื่อขอความอนุเคราะห์ให้ท่านทำการสำรวจภายในวันและเวลาดังกล่าว\n\n\n'''
            message += f'''ลิงค์สำหรับการเข้าสำรวจวันและเวลาที่สะดวกเข้าร่วมการประชุม\n'''
            message += f'''{vote_link}'''
            if not current_app.debug:
                send_mail([p.email + '@mahidol.ac.th' for p in poll.participants], title, message)
            flash('แก้ไขข้อมูลสำเร็จ.', 'success')
            return redirect(url_for('meeting_planner.detail_poll', poll_id=poll_id))
    else:
        for er in form.errors:
            flash(er, 'danger')
    return render_template('meeting_planner/meeting_new_poll.html', form=form, start_vote=start_vote,
                           close_vote=close_vote, poll_id=poll_id, poll=poll,
                           selected_participants=selected_participants)


@meeting_planner.route('/api/meeting_planner/add_poll_item', methods=['POST'])
@login_required
def add_poll_item():
    MeetingPollForm = create_meeting_poll_form(poll_id=None)
    form = MeetingPollForm()
    form.poll_items.append_entry()
    item_form = form.poll_items[-1]
    index = len(form.poll_items)
    template = """
        <div id="{}">
            <hr style="background-color: #F3F3F3">
            <p><strong>รายการที่ {}</strong></p>
            <div class="field-body">
                <div class="field">
                    <label class="label">{}</label>
                    <div class="control">
                        {}
                    </div>
                </div>
                <div class="field">
                    <label class="label">{}</label>
                    <div class="control">
                        {}
                    </div>
                </div>
            </div>    
        </div>
    """
    resp = template.format(item_form.id,
                           index,
                           item_form.start.label,
                           item_form.start(class_='input'),
                           item_form.end.label,
                           item_form.end(class_='input')
                           )
    resp = make_response(resp)
    resp.headers['HX-Trigger-After-Swap'] = 'activateDateRangePickerEvent'
    return resp


@meeting_planner.route('/api/meeting_planner/remove_poll_item', methods=['DELETE'])
@login_required
def remove_poll_item():
    MeetingPollForm = create_meeting_poll_form(poll_id=None)
    form = MeetingPollForm()
    form.poll_items.pop_entry()
    resp = ''
    for i, item_form in enumerate(form.poll_items, start=1):
        hr = '<hr style="background-color: #F3F3F3">' if i > 1 else ''
        template = """
            <div id="{}">
                {}
                <p><strong>รายการที่ {}</strong></p>
                <div class="field-body">
                    <div class="field">
                        <label class="label">{}</label>
                        <div class="control">
                            {}
                        </div>
                    </div>
                    <div class="field">
                        <label class="label">{}</label>
                        <div class="control">
                            {}
                        </div>
                    </div>
                </div>
            </div>
        """
        resp += template.format(item_form.id,
                                hr,
                                i,
                                item_form.start.label,
                                item_form.start(class_='input'),
                                item_form.end.label,
                                item_form.end(class_='input')
                                )
    resp = make_response(resp)
    return resp


@meeting_planner.route('/meetings/poll/delete/<int:poll_id>')
@login_required
def delete_poll(poll_id):
    if poll_id:
        poll = MeetingPoll.query.get(poll_id)
        statement = select(meeting_poll_participant_assoc).filter_by(poll_id=poll_id)
        poll_participant_id = db.session.execute(statement).first()[0]
        poll_participant = MeetingPollItemParticipant.query.filter_by(poll_participant_id=poll_participant_id).first()
        if poll_participant:
            db.session.delete(poll_participant)
            db.session.commit()
        db.session.delete(poll)
        db.session.commit()
        start_vote = arrow.get(poll.start_vote, 'Asia/Bangkok').datetime
        close_vote = arrow.get(poll.close_vote, 'Asia/Bangkok').datetime
        start_date = start_vote.astimezone(localtz).strftime('%d/%m/%Y')
        start_time = start_vote.astimezone(localtz).strftime('%H:%M')
        end_date = close_vote.astimezone(localtz).strftime('%d/%m/%Y')
        end_time = close_vote.astimezone(localtz).strftime('%H:%M')
        title = 'แจ้งยกเลิกการนัดหมายสำรวจวันเวลาประชุม'
        message = f'''ขอแจ้งยกเลิกคำเชิญการร่วมสำรวจวันและเวลาที่สะดวกเข้าร่วมประชุม{poll.poll_name} ในวันที่ {start_date} เวลา {start_time} - วันที่ {end_date} เวลา {end_time}\n\n'''
        message += f'''ขออภัยในความไม่สะดวก'''
        send_mail([p.email + '@mahidol.ac.th' for p in poll.participants], title, message)
        flash(u'The poll has been removed.')
        return redirect(url_for('meeting_planner.list_poll', poll_id=poll_id))


@meeting_planner.route('/meetings/poll/detail/<int:poll_id>', methods=['GET', 'POST'])
@login_required
def detail_poll(poll_id):
    poll = MeetingPoll.query.get(poll_id)
    date_time_now = arrow.now('Asia/Bangkok').datetime
    MeetingPollResultForm = create_meeting_poll_result_form(poll_id)
    poll_result = 'have' if poll.poll_result else None
    if poll.poll_result:
        result = MeetingPollResult.query.filter_by(poll_id=poll_id).first()
        form = MeetingPollResultForm(obj=result)
    else:
        form = MeetingPollResultForm()
    if form.validate_on_submit():
        if not poll.poll_result:
            result = MeetingPollResult()
        form.populate_obj(result)
        result.poll_id = poll_id
        db.session.add(result)
        db.session.commit()
        scheme = 'http' if current_app.debug else 'https'
        meeting_date = result.item.start.astimezone(localtz).strftime('%d/%m/%Y')
        start_time = result.item.start.astimezone(localtz).strftime('%H:%M')
        end_time = result.item.end.astimezone(localtz).strftime('%H:%M')
        link = url_for('meeting_planner.detail_poll_member', tab='all', poll_id=poll_id, _external=True, _scheme=scheme)
        msg = ('แจ้งผลสรุปวัน-เวลาประชุม' \
               '\nตามที่ได้มีการสำรวจวัน-เวลาที่สะดวกเข้าร่วมประชุม{}' \
               '\nขณะนี้ได้มีการสรุปวัน-เวลาในการประชุมเรียบร้อยแล้ว' \
               '\nวันที่ : {}' \
               '\nเวลา : {} - {}' \
               '\nรายละเอียดเพิ่มเติม : {}'.format(poll.poll_name, meeting_date, start_time, end_time, link)
               ) if not poll_result else \
                ('แจ้งแก้ไขผลสรุปวัน-เวลาประชุม{}' \
                 '\nโดยมีรายละเอียดดังนี้'
                 '\nวันที่ : {}' \
                 '\nเวลา : {} - {}' \
                 '\nรายละเอียดเพิ่มเติม : {}'.format(poll.poll_name, meeting_date, start_time, end_time, link)
               )
        if not poll_result:
            title = 'แจ้งผลสรุปวัน-เวลาประชุม'
            message = f'''ตามที่ได้มีการสำรวจวัน-เวลาที่สะดวกเข้าร่วมประชุม{poll.poll_name}\n\n'''
            message += f'''ขณะนี้ได้มีการสรุปวัน-เวลาในการประชุมเรียบร้อยแล้ว\n\n'''
            message += f'''วันที่: {meeting_date}\n\n'''
            message += f'''เวลา: {start_time} - {end_time}\n\n'''
            message += f'''รายละเอียดเพิ่มเติม : {link}\n\n'''
        else:
            title = 'แจ้งแก้ไขผลสรุปวัน-เวลาประชุม'
            message = f'''มีการแก้ไขผลสรุปวัน-เวลาในการประชุม{poll.poll_name}\n\n'''
            message += f'''โดยมีรายละเอียดดังนี้\n\n'''
            message += f'''วันที่: {meeting_date}\n\n'''
            message += f'''เวลา: {start_time} - {end_time}\n\n'''
            message += f'''รายละเอียดเพิ่มเติม : {link}\n\n'''
        send_mail([p.email + '@mahidol.ac.th' for p in poll.participants], title, message)
        if not current_app.debug:
            for p in poll.participants:
                try:
                    line_bot_api.push_message(to=p.line_id, messages=TextSendMessage(text=msg))
                except LineBotApiError:
                    pass
        flash('สรุปวัน-เวลาการประชุมสำเร็จ', 'success')
    voted = set()
    for item in poll.poll_items:
        for voter in item.voters:
            voted.add(voter.participant)
    statement = select(meeting_poll_participant_assoc).filter_by(poll_id=poll_id)
    poll_participant_assoc = db.session.execute(statement)
    poll_participants = []
    for p in poll_participant_assoc:
        poll_participants.append({
            'staff_id': p.staff_id,
            'notification_date': p.notification_date,
        })

    return render_template('meeting_planner/meeting_detail_poll.html', poll=poll, voted=voted,
                           date_time_now=date_time_now, form=form, poll_participants=poll_participants)


@meeting_planner.route('/meetings/poll/list_poll_participant')
@login_required
def list_poll_participant():
    tab = request.args.get('tab', 'new')
    date_time_now = arrow.now('Asia/Bangkok').datetime
    return render_template('meeting_planner/meeting_poll_participant.html', date_time_now=date_time_now
                           , tab=tab)


@meeting_planner.route('/meetings/poll/add_vote/<int:poll_id>', methods=['GET', 'POST'])
@login_required
def add_vote(poll_id):
    tab = request.args.get('tab', 'new')
    poll = MeetingPoll.query.get(poll_id)
    statement = select(meeting_poll_participant_assoc).filter_by(staff_id=current_user.id, poll_id=poll_id)
    poll_participant_id = db.session.execute(statement).first()[0]
    date_time_now = arrow.now('Asia/Bangkok').datetime
    start_vote = arrow.get(poll.start_vote, 'Asia/Bangkok').datetime
    voted = set()
    if date_time_now >= start_vote:
        for item in poll.poll_items:
            for voter in item.voters:
                voted.add(voter.participant)
        vote_results = len(voted)
        total_participants = len(poll.participants)
        if vote_results:
            vote_percentage = (vote_results / total_participants) * 100
        else:
            vote_percentage = 0

        room_events = RoomEvent.query.join(RoomEvent.participants).filter(StaffAccount.id == current_user.id)
        conflict_item_ids = []

        for participant in poll.participants:
            if participant.id == current_user.id:
                for poll_item in poll.poll_items:
                    for event in room_events:
                        if poll_item.start < event.end and poll_item.end > event.start:
                            conflict_item_ids.append(poll_item.id)

        if request.method == 'POST':
            form = request.form
            for item in poll.poll_items:
                poll_participant = item.voters.filter_by(poll_participant_id=poll_participant_id).first()
                if str(item.id) in form.getlist('check_vote'):
                    if not poll_participant:
                        item.voters.append(MeetingPollItemParticipant(poll_participant_id=poll_participant_id))
                else:
                    if poll_participant:
                        db.session.delete(poll_participant)
                db.session.add(item)
            db.session.commit()
            return redirect(url_for('meeting_planner.list_poll_participant'))
        return render_template('meeting_planner/meeting_add_vote.html', poll=poll, tab=tab, voted=voted,
                               poll_participant_id=poll_participant_id, vote_percentage=vote_percentage,
                               conflict_item_ids=conflict_item_ids)
    else:
        return render_template('meeting_planner/notification_page.html', start_vote=poll.start_vote,
                               close_vote=poll.close_vote)


@meeting_planner.route('/meetings/poll/show_vote/<int:poll_id>')
@login_required
def show_vote(poll_id):
    poll = MeetingPoll.query.get(poll_id)
    statement = select(meeting_poll_participant_assoc).filter_by(staff_id=current_user.id, poll_id=poll_id)
    poll_participant_id = db.session.execute(statement).first()[0]
    return render_template('meeting_planner/modal/show_vote_modal.html', poll=poll,
                           poll_participant_id=poll_participant_id)


@meeting_planner.route('/meetings/poll/show_participant_votes/<int:poll_item_id>')
@login_required
def show_participant_vote(poll_item_id):
    poll_item = MeetingPollItem.query.get(poll_item_id)
    voters = poll_item.voters.join(meeting_poll_participant_assoc).join(StaffAccount)
    return render_template('meeting_planner/modal/show_participant_vote_modal.html',
                           poll_item=poll_item, voters=voters)


@meeting_planner.route('/meetings/poll/detail_poll_member/<int:poll_id>', methods=['GET', 'POST'])
@login_required
def detail_poll_member(poll_id):
    tab = request.args.get('tab', 'new')
    poll = MeetingPoll.query.get(poll_id)
    date_time_now = arrow.now('Asia/Bangkok').datetime
    start_vote = arrow.get(poll.start_vote, 'Asia/Bangkok').datetime
    if date_time_now >= start_vote:
        statement = select(meeting_poll_participant_assoc).filter_by(staff_id=current_user.id, poll_id=poll_id)
        poll_participant_id = db.session.execute(statement).first()[0]
        voted = set()
        for item in poll.poll_items:
            for voter in item.voters:
                voted.add(voter.participant)
        vote_results = len(voted)
        total_participants = len(poll.participants)
        if vote_results:
            vote_percentage = (vote_results / total_participants) * 100
        else:
            vote_percentage = 0
        return render_template('meeting_planner/meeting_detail_poll_member.html', poll=poll, tab=tab,
                               voted=voted, date_time_now=date_time_now, poll_participant_id=poll_participant_id,
                               vote_percentage=vote_percentage)
    else:
        return render_template('meeting_planner/notification_page.html', start_vote=poll.start_vote,
                               close_vote=poll.close_vote)


@meeting_planner.route('meeting/poll/notify/<int:poll_id>/<int:participant_id>')
@login_required
def notify_poll_participant(poll_id, participant_id):
    poll = MeetingPoll.query.get(poll_id)
    for p in poll.participants:
        if p.id == participant_id:
            participant = (update(meeting_poll_participant_assoc).where(meeting_poll_participant_assoc.c.poll_id==poll_id,
                          meeting_poll_participant_assoc.c.staff_id==p.id).values(notification_date=arrow.now('Asia/Bangkok').datetime))
            db.session.execute(participant)
            db.session.commit()
            scheme = 'http' if current_app.debug else 'https'
            vote_link = url_for('meeting_planner.add_vote', poll_id=poll_id, _external=True, _scheme=scheme)
            start_vote = arrow.get(poll.start_vote, 'Asia/Bangkok').datetime
            close_vote = arrow.get(poll.close_vote, 'Asia/Bangkok').datetime
            start_date = start_vote.astimezone(localtz).strftime('%d/%m/%Y')
            start_time = start_vote.astimezone(localtz).strftime('%H:%M')
            end_date = close_vote.astimezone(localtz).strftime('%d/%m/%Y')
            end_time = close_vote.astimezone(localtz).strftime('%H:%M')
            title = 'แจ้งนัดหมายสำรวจวันเวลาประชุม'
            message = f'''ขอเรียนเชิญท่านทำการร่วมสำรวจวันและเวลาที่สะดวกเข้าร่วมประชุม{poll.poll_name} ภายในวันที่ {start_date} เวลา {start_time} - วันที่ {end_date} เวลา {end_time}\n\n'''
            message += f'''จึงเรียนมาเพื่อขอความอนุเคราะห์ให้ท่านทำการสำรวจภายในวันและเวลาดังกล่าว\n\n\n'''
            message += f'''ลิงค์สำหรับการเข้าสำรวจวันและเวลาที่สะดวกเข้าร่วมการประชุม\n'''
            message += f'''{vote_link}'''
            send_mail([p.email + '@mahidol.ac.th'], title, message)
            resp = make_response()
            resp.headers['HX-Trigger-After-Swap'] = 'notifyAlert'
            return resp


@meeting_planner.route('meeting/poll/item/delete/<int:poll_id>/<int:poll_item_id>')
@login_required
def delete_poll_item(poll_id, poll_item_id):
    if poll_item_id:
        poll_item = MeetingPollItem.query.get(poll_item_id)
        db.session.delete(poll_item)
        db.session.commit()
        return redirect(url_for('meeting_planner.edit_poll', poll_id=poll_id))


@meeting_planner.route('/meeting/pollitem/add/<int:poll_id>', methods=['GET', 'POST'])
def add_poll_item_form(poll_id):
    form = MeetingPollItemForm()
    if form.validate_on_submit():
        poll_item = MeetingPollItem()
        form.populate_obj(poll_item)
        poll_item.poll_id = poll_id
        poll_item.start = arrow.get(form.start.data, 'Asia/Bangkok').datetime
        poll_item.end = arrow.get(form.end.data, 'Asia/Bangkok').datetime
        db.session.add(poll_item)
        db.session.commit()
        flash('เพิ่มตัวเลือกวัน-เวลาประชุมสำเร็จ', 'success')
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    return render_template('meeting_planner/modal/add_poll_item_modal.html', poll_id=poll_id, form=form)


@meeting_planner.route('/meeting/poll/close/<int:poll_id>', methods=['POST', 'DELETE'])
def close_poll(poll_id):
    poll = MeetingPoll.query.get(poll_id)
    if poll.is_closed == False:
        poll.is_closed = True
        flash('ปิดรายการเรียบร้อย', 'success')
    else:
        poll.is_closed = False
        result = MeetingPollResult.query.filter_by(poll_id=poll_id).first()
        if result:
            db.session.delete(result)
            db.session.commit()
        flash('เปิดรายการอีกครั้งเรียบร้อย', 'success')
    db.session.add(poll)
    db.session.commit()
    scheme = 'http' if current_app.debug else 'https'
    vote_link = url_for('meeting_planner.add_vote', poll_id=poll_id, _external=True, _scheme=scheme)
    start_vote = arrow.get(poll.start_vote, 'Asia/Bangkok').datetime
    close_vote = arrow.get(poll.close_vote, 'Asia/Bangkok').datetime
    start_date = start_vote.astimezone(localtz).strftime('%d/%m/%Y')
    start_time = start_vote.astimezone(localtz).strftime('%H:%M')
    end_date = close_vote.astimezone(localtz).strftime('%d/%m/%Y')
    end_time = close_vote.astimezone(localtz).strftime('%H:%M')
    if not current_app.debug:
        if poll.is_closed == True:
            msg = f'แจ้งปิดโหวตการสำรวจวันเวลาประชุม{poll.poll_name}.'
            title = f'แจ้งปิดโหวตการสำรวจวันเวลาประชุม{poll.poll_name}'
            message = f'ขอแจ้งปิดโหวตการสำรวจวันเวลาประชุม{poll.poll_name}\n\n'
            message += f'ขอบคุณค่ะ'
            send_mail([p.email + '@mahidol.ac.th' for p in poll.participants], title, message)
        else:
            msg = f'แจ้งเปิดโหวตการสำรวจวันเวลาประชุม{poll.poll_name} โดยท่านสามารถดำเนินการโหวตได้ตั้งแต่วันที่ {start_date} เวลา {start_time} - วันที่ {end_date} เวลา {end_time}.'
            title = f'แจ้งเปิดโหวตการสำรวจวันเวลาประชุม{poll.poll_name}'
            message = f'ขอแจ้งเปิดโหวตการสำรวจวันเวลาประชุม{poll.poll_name}อีกครั้ง โดยท่านสามารถดำเนินการโหวตได้ตั้งแต่วันที่ {start_date} เวลา {start_time} - วันที่ {end_date} เวลา {end_time}\n'
            message += f'จึงเรียนมาเพื่อขอความอนุเคราะห์ให้ท่านทำการสำรวจภายในวันและเวลาดังกล่าว\n\n'
            message += f'ลิงค์สำหรับการเข้าสำรวจวันและเวลาที่สะดวกเข้าร่วมการประชุม\n'
            message += f'{vote_link}'
            send_mail([p.email + '@mahidol.ac.th' for p in poll.participants], title, message)
        for p in poll.participants:
            try:
                line_bot_api.push_message(to=p.line_id, messages=TextSendMessage(text=msg))
            except LineBotApiError:
                pass
    resp = make_response()
    resp.headers['HX-Refresh'] = 'true'
    return resp
