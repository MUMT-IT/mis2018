import calendar
import dateutil.parser
import arrow
import json
import os
import pytz
import re
import requests
from datetime import datetime, timedelta
from dateutil import parser
from flask import (
    abort,
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import login_required, current_user
from flask_admin.helpers import is_safe_url
from app.linebot_compat import LineBotApiError, TextSendMessage
from markupsafe import escape
from psycopg2.extras import DateTimeRange
from sqlalchemy import or_
from sqlalchemy.orm import selectinload
from sqlalchemy.sql import text
from app.main import mail
from .forms import RoomAdminForm, RoomEventForm, RoomParticipantListForm
from ..auth.views import line_bot_api
from ..complaint_tracker.models import ComplaintRecord, ComplaintStatus, ComplaintTopic
from ..main import db
from . import roombp as room
from .models import (
    EventCategory,
    RoomAvailability,
    RoomEvent,
    RoomResource,
    RoomType,
    room_conjoined_assoc,
    room_coordinator_assoc,
)
from .normalizer import normalize_user_request
from ..models import CostCenter, IOCode
from ..roles import admin_permission
from flask_mail import Message

from ..staff.models import StaffAccount, StaffGroupDetail

localtz = pytz.timezone('Asia/Bangkok')


def _event_rooms(event):
    return event.booked_rooms


def _room_names(rooms):
    return ' + '.join(room.number for room in rooms)


def _refreshment_types(event):
    selected_types = [
        label for field, label in ((event.snack, 'อาหารว่าง'), (event.lunch, 'อาหารกลางวัน'))
        if field
    ]
    return 'กับ'.join(selected_types) or '-'


def _selected_rooms(primary_room):
    """Return the primary room plus valid conjoined rooms selected by the user."""
    allowed = {room.id: room for room in primary_room.conjoined_rooms}
    selected_ids = {
        int(value) for value in request.form.getlist('conjoined_room_ids')
        if value.isdigit()
    }
    return [primary_room] + [allowed[room_id] for room_id in sorted(selected_ids) if room_id in allowed]


def _set_event_rooms(event, rooms):
    event.room_id = rooms[0].id
    event.rooms = rooms


def _lock_rooms(rooms):
    """Lock selected room rows in a stable order to serialize competing bookings."""
    room_ids = sorted(room.id for room in rooms)
    locked = (
        RoomResource.query
        .filter(RoomResource.id.in_(room_ids))
        .order_by(RoomResource.id)
        .with_for_update()
        .all()
    )
    locked_by_id = {room.id: room for room in locked}
    return [locked_by_id[room.id] for room in rooms]


def get_room_set_overlaps(rooms, start, end, excluded_event_id=None):
    overlaps = {}
    for booked_room in rooms:
        events = get_overlaps(booked_room.id, start, end)
        if excluded_event_id is not None:
            events = {event for event in events if event.id != excluded_event_id}
        if events:
            overlaps[booked_room] = events
    return overlaps


def _ics_escape(value):
    if not value:
        return ''
    return str(value).replace('\\', '\\\\').replace(';', r'\;').replace(',', r'\,').replace('\n', r'\n')


def _ics_timestamp(dt):
    return dt.astimezone(pytz.utc).strftime('%Y%m%dT%H%M%SZ')


def _ics_param_escape(value):
    if not value:
        return ''
    return str(value).replace('\\', '\\\\').replace(';', r'\;').replace(',', r'\,').replace('"', r'\"')


def build_room_event_ics(events, method='REQUEST'):
    if not events:
        return None

    timestamp = _ics_timestamp(arrow.now('Asia/Bangkok').datetime)
    lines = [
        'BEGIN:VCALENDAR',
        'PRODID:-//MUMT-MIS//Room Scheduler//EN',
        'VERSION:2.0',
        'CALSCALE:GREGORIAN',
        f'METHOD:{method}',
    ]
    system_mail = os.getenv('MAIL_USERNAME') or 'no-reply@mt.mahidol.ac.th'

    for event in events:
        cancelled = method == 'CANCEL' or bool(getattr(event, 'cancelled_at', None))
        start_dt = event.start if event.start.tzinfo else localtz.localize(event.start)
        end_dt = event.end if event.end.tzinfo else localtz.localize(event.end)
        room_name = ' + '.join(f'{room.number} {room.location}' for room in _event_rooms(event))
        organizer = event.creator or current_user
        organizer_email = system_mail
        organizer_name = _ics_param_escape('MUMT-MIS')
        description_parts = []
        if event.note:
            description_parts.append(event.note)
        description_parts.append(f'Room: {room_name}')
        if getattr(organizer, 'fullname', None):
            description_parts.append(f'Booked by: {organizer.fullname}')
        description = _ics_escape('\n'.join(description_parts))

        lines.extend([
            'BEGIN:VEVENT',
            f'UID:room-event-{event.id}@mt.mahidol.ac.th',
            f'DTSTAMP:{timestamp}',
            f'DTSTART:{_ics_timestamp(start_dt)}',
            f'DTEND:{_ics_timestamp(end_dt)}',
            f'SUMMARY:{_ics_escape(event.title)}',
            f'LOCATION:{_ics_escape(room_name)}',
            f'DESCRIPTION:{description}',
            'STATUS:CANCELLED' if cancelled else 'STATUS:CONFIRMED',
            'TRANSP:OPAQUE',
            'SEQUENCE:1' if cancelled else 'SEQUENCE:0',
            f'ORGANIZER;CN={organizer_name}:MAILTO:{organizer_email}',
        ])
        attendees = {}
        for participant in event.participants or []:
            if not getattr(participant, 'email', None):
                continue
            attendee_email = f'{participant.email}@mahidol.ac.th'
            attendees[attendee_email.lower()] = _ics_param_escape(getattr(participant, 'fullname', participant.email))

        for attendee_email, attendee_name in attendees.items():
            lines.append(
                f'ATTENDEE;CN={attendee_name};CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:MAILTO:{attendee_email}'
            )
        lines.append('END:VEVENT')

    lines.append('END:VCALENDAR')
    return '\r\n'.join(lines).encode('utf-8')


def send_mail(recp, title, message, attachments=None):
    message = Message(subject=title, body=message, recipients=recp)
    for attachment in attachments or []:
        message.attach(
            filename=attachment['filename'],
            data=attachment['data'],
            content_type=attachment['content_type'],
            headers=attachment.get('headers'),
        )
    mail.send(message)


def _extract_json_payload(raw_text):
    if not raw_text:
        raise ValueError('Empty Typhoon response.')
    payload = raw_text.strip()
    if payload.startswith('```'):
        payload = re.sub(r'^```(?:json)?\s*', '', payload)
        payload = re.sub(r'\s*```$', '', payload)
    match = re.search(r'\{.*\}', payload, flags=re.DOTALL)
    if match:
        payload = match.group(0)
    return json.loads(payload)


def _normalize_assumptions(value):
    if not value:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        items = []
        for item in value:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                items.append(text)
        return list(dict.fromkeys(items))
    text = str(value).strip()
    return [text] if text else []


def _sanitize_room_query_text(value):
    if not value:
        return ''
    text = re.sub(r'<[^>]+>', ' ', str(value))
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _safe_parse_date(date_value):
    if not date_value:
        return None
    try:
        return datetime.strptime(date_value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _safe_parse_time(time_value):
    if not time_value:
        return None
    cleaned = str(time_value).strip()
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime(cleaned, fmt).time()
        except ValueError:
            continue
    return None


def _parse_thai_relative_date(text_value):
    if not text_value:
        return None
    text_raw = str(text_value)
    text_lower = text_raw.lower()
    today = arrow.now('Asia/Bangkok').date()
    if 'วันนี้' in text_lower:
        return today
    if 'พรุ่งนี้' in text_lower:
        return today + timedelta(days=1)
    if 'มะรืน' in text_lower or 'วันมะรืน' in text_lower:
        return today + timedelta(days=2)
    if 'สัปดาห์หน้า' in text_lower:
        return today + timedelta(days=7)

    weekday_map = {
        0: ['จันทร์', 'จันทร์บดี', 'monday'],
        1: ['อังคาร', 'tuesday'],
        2: ['พุธ', 'wednesday'],
        3: ['พฤหัส', 'พฤหัสบดี', 'thursday'],
        4: ['ศุกร์', 'friday'],
        5: ['เสาร์', 'saturday'],
        6: ['อาทิตย์', 'อาทิตย์์', 'sunday'],
    }
    current_week_start = today - timedelta(days=today.weekday())
    next_week_start = current_week_start + timedelta(days=7)
    for weekday, aliases in weekday_map.items():
        if any((f'วัน{alias}นี้' in text_raw) or (f'{alias}นี้' in text_raw) or (f'this {alias}' in text_lower) for alias in aliases):
            return current_week_start + timedelta(days=weekday)
        if any((f'วัน{alias}หน้า' in text_raw) or (f'{alias}หน้า' in text_raw) or (f'next {alias}' in text_lower) for alias in aliases):
            return next_week_start + timedelta(days=weekday)
        if any((f'วัน{alias}' in text_raw) or re.search(rf'\b{re.escape(alias)}\b', text_lower) for alias in aliases):
            delta = weekday - today.weekday()
            if delta < 0:
                delta += 7
            return today + timedelta(days=delta)
    return None


def _parse_message_date(text_value):
    if not text_value:
        return None
    relative_date = _parse_thai_relative_date(text_value)
    if relative_date:
        return relative_date

    iso_match = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', text_value)
    if iso_match:
        return _safe_parse_date(iso_match.group(1))

    thai_match = re.search(r'\b(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{2,4})\b', text_value)
    if thai_match:
        day, month, year = [int(part) for part in thai_match.groups()]
        if year < 100:
            year += 2000
        if year > 2400:
            year -= 543
        try:
            return datetime(year, month, day).date()
        except ValueError:
            return None
    return None


def _resolve_room_request_date(normalized_text, resolved_date=None, raw_text=None):
    raw_parsed_date = _parse_message_date(raw_text)
    if raw_parsed_date:
        return raw_parsed_date

    parsed_resolved_date = _safe_parse_date(resolved_date) if resolved_date else None
    if parsed_resolved_date:
        return parsed_resolved_date

    return _parse_message_date(normalized_text)


def _contains_relative_or_weekday_reference(text_value):
    if not text_value:
        return False
    text_raw = str(text_value)
    text_lower = text_raw.lower()
    weekday_tokens = [
        'จันทร์', 'อังคาร', 'พุธ', 'พฤหัส', 'พฤหัสบดี', 'ศุกร์', 'เสาร์', 'อาทิตย์',
        'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'
    ]
    relative_tokens = ['วันนี้', 'พรุ่งนี้', 'มะรืน', 'วันมะรืน', 'สัปดาห์หน้า', 'this ', 'next ']
    return any(token in text_raw for token in weekday_tokens) or any(token in text_lower for token in relative_tokens)


def _parse_duration_hours(text_value):
    if not text_value:
        return None
    match = re.search(r'(\d+(?:\.\d+)?)\s*ชั่วโมง', text_value)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    if 'ครึ่งวัน' in text_value:
        return 4.0
    return None


def _default_duration_hours():
    return 3.0


def _time_from_parts(hour_text, minute_text=None):
    hour = int(hour_text)
    minute = int(minute_text) if minute_text is not None else 0
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return datetime.strptime(f'{hour:02d}:{minute:02d}', '%H:%M').time()
    return None


def _parse_message_times(text_value):
    if not text_value:
        return None, None

    range_match = re.search(
        r'(\d{1,2})(?:[:\.](\d{2}))?\s*(?:-|ถึง|to)\s*(\d{1,2})(?:[:\.](\d{2}))?',
        text_value
    )
    if range_match:
        start_time = _time_from_parts(range_match.group(1), range_match.group(2))
        end_time = _time_from_parts(range_match.group(3), range_match.group(4))
        return start_time, end_time

    single_time_match = re.search(r'(?:เวลา|เริ่ม|ตอน)\s*(\d{1,2})(?:[:\.](\d{2}))?', text_value)
    if single_time_match:
        start_time = _time_from_parts(single_time_match.group(1), single_time_match.group(2))
        duration_hours = _parse_duration_hours(text_value) or _default_duration_hours()
        if start_time and duration_hours:
            start_dt = datetime.combine(datetime.today().date(), start_time)
            end_dt = start_dt + timedelta(hours=duration_hours)
            return start_time, end_dt.time()
        return start_time, None

    part_of_day_map = {
        'ตอนเช้า': ('09:00', '12:00'),
        'ช่วงเช้า': ('09:00', '12:00'),
        'เช้า': ('09:00', '12:00'),
        'ตอนบ่าย': ('13:00', '16:00'),
        'ช่วงบ่าย': ('13:00', '16:00'),
        'บ่าย': ('13:00', '16:00'),
        'ตอนเย็น': ('16:00', '19:00'),
        'ช่วงเย็น': ('16:00', '19:00'),
        'เย็น': ('16:00', '19:00'),
    }
    for phrase, (start_text, end_text) in part_of_day_map.items():
        if phrase in text_value:
            return _safe_parse_time(start_text), _safe_parse_time(end_text)
    return None, None


def _parse_capacity_from_message(text_value):
    if not text_value:
        return None
    match = re.search(r'(\d+)\s*(?:คน|ท่าน|ที่นั่ง)', text_value)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def _parse_floor_from_message(text_value):
    if not text_value:
        return None

    digit_match = re.search(r'ชั้น\s*(\d+)', text_value)
    if digit_match:
        return digit_match.group(1)

    thai_number_map = {
        'หนึ่ง': '1',
        'สอง': '2',
        'สาม': '3',
        'สี่': '4',
        'ห้า': '5',
        'หก': '6',
        'เจ็ด': '7',
        'แปด': '8',
        'เก้า': '9',
        'สิบ': '10',
    }
    for thai_word, digit in thai_number_map.items():
        if f'ชั้น{thai_word}' in text_value or f'ชั้น {thai_word}' in text_value:
            return digit

    floor_word_match = re.search(r'floor\s*(\d+)', str(text_value).lower())
    if floor_word_match:
        return floor_word_match.group(1)

    return None


def _infer_location_from_message(text_value, current_location=None):
    if current_location:
        return current_location
    if not text_value:
        return 'ศาลายา'
    text_lower = str(text_value).lower()
    if 'ศิริราช' in text_value or 'siriraj' in text_lower:
        return 'ศิริราช'
    if 'พญาไท' in text_value or 'phayathai' in text_lower or 'phyathai' in text_lower:
        return 'พญาไท'
    if 'ศาลายา' in text_value or 'salaya' in text_lower:
        return 'ศาลายา'
    return 'ศาลายา'


def _location_is_explicitly_mentioned(text_value):
    if not text_value:
        return False
    text_lower = str(text_value).lower()
    return any(keyword in text_lower for keyword in ['ศาลายา', 'salaya', 'ศิริราช', 'siriraj', 'พญาไท', 'phayathai', 'phyathai'])


def _infer_purpose_from_message(text_value, current_purpose=None):
    user_text = (text_value or '').strip()
    if not user_text and not current_purpose:
        return None
    purpose_patterns = [
        ('สอน', r'ห้องเรียน|หาห้องเรียน|classroom'),
        ('สอน', r'ห้องปฏิบัติการ|ห้องแลบ|lab room|laboratory'),
        ('ประชุม', r'ประชุมคณะกรรมการ'),
        ('ประชุมทีมบริหาร', r'ประชุมทีมบริหาร|ทีมบริหาร'),
        ('อบรมเชิงปฏิบัติการ', r'อบรมเชิงปฏิบัติการ|workshop'),
        ('ประชุม', r'ประชุม|meeting'),
        ('สอน', r'สอน|เรียน|class|lecture'),
        ('อบรม', r'อบรม|training'),
        ('สัมมนา', r'สัมมนา|seminar'),
        ('สอบ', r'สอบ|exam'),
        ('นำเสนอ', r'นำเสนอ|presentation|pitch'),
    ]
    for label, pattern in purpose_patterns:
        if re.search(pattern, user_text, flags=re.IGNORECASE):
            return label

    source_text = current_purpose.strip() if current_purpose and len(current_purpose.strip()) <= 40 else user_text
    for label, pattern in purpose_patterns:
        if re.search(pattern, source_text, flags=re.IGNORECASE):
            return label
    return source_text.strip()[:80]


def _normalize_location_terms(location_value):
    location = (location_value or 'ศาลายา').strip() or 'ศาลายา'
    location_lower = location.lower()
    if 'ศาลายา' in location or 'salaya' in location_lower:
        return location, '%ศาลายา%', '%salaya%'
    if 'ศิริราช' in location or 'siriraj' in location_lower:
        return location, '%ศิริราช%', '%siriraj%'
    if 'พญาไท' in location or 'phayathai' in location_lower or 'phyathai' in location_lower:
        return location, '%พญาไท%', '%phayathai%'
    english_pattern = f'%{location}%' if re.search(r'[A-Za-z]', location) else None
    return location, f'%{location}%', english_pattern


def _tokenize_search_text(text_value):
    if not text_value:
        return []
    tokens = []
    for token in re.split(r'[\s,;/()]+', str(text_value).strip()):
        token = token.strip()
        if len(token) >= 2:
            tokens.append(token)
    return tokens[:5]


def _expand_purpose_tokens(purpose):
    tokens = _tokenize_search_text(purpose)
    purpose_lower = (purpose or '').lower()
    expansion_map = {
        'ประชุม': ['meeting', 'conference', 'กรรมการ'],
        'สอน': ['เรียน', 'class', 'lecture'],
        'อบรม': ['training', 'workshop', 'ปฏิบัติการ'],
        'สัมมนา': ['seminar'],
        'สอบ': ['exam', 'test'],
        'นำเสนอ': ['presentation', 'pitch'],
    }
    for key, related_tokens in expansion_map.items():
        if key in (purpose or '') or key in purpose_lower:
            tokens.extend(related_tokens)
    deduped = []
    seen = set()
    for token in tokens:
        normalized = token.lower()
        if normalized not in seen:
            deduped.append(token)
            seen.add(normalized)
    return deduped[:5]


def _is_generic_purpose(purpose):
    purpose_text = (purpose or '').strip().lower()
    generic_purposes = {
        'ประชุม', 'meeting',
        'สอน', 'เรียน', 'class', 'lecture',
        'อบรม', 'training',
        'สัมมนา', 'seminar',
        'สอบ', 'exam', 'test',
        'นำเสนอ', 'presentation', 'pitch',
        'ประชุมทีมบริหาร'
    }
    return purpose_text in generic_purposes


def _derive_required_room_types(purpose):
    purpose_text = (purpose or '').strip().lower()
    if not purpose_text:
        return []

    if any(keyword in purpose for keyword in ['ประชุม']) or 'meeting' in purpose_text:
        return ['%ประชุม%', '%meeting%', '%conference%']

    if any(keyword in purpose for keyword in ['ห้องเรียน']) or 'classroom' in purpose_text:
        return ['%เรียน%', '%class%', '%lecture%']

    if any(keyword in purpose for keyword in ['ห้องปฏิบัติการ', 'ห้องแลบ']) or any(keyword in purpose_text for keyword in ['lab', 'laboratory']):
        return ['%ปฏิบัติการ%', '%lab%', '%laboratory%']

    if any(keyword in purpose for keyword in ['สอน', 'เรียน']) or any(keyword in purpose_text for keyword in ['class', 'lecture']):
        return ['%เรียน%', '%class%', '%lecture%', '%ปฏิบัติการ%', '%lab%']

    return []


def _fallback_room_query_sql():
    return text("""
        SELECT
            r.id,
            r.number,
            r.location,
            r.floor,
            r.occupancy,
            COALESCE(r."desc", '') AS description,
            COALESCE(a.availability, '') AS availability,
            COALESCE(t.type, '') AS room_type,
            r.business_hour_start,
            r.business_hour_end
        FROM scheduler_room_resources AS r
        LEFT JOIN scheduler_room_avails AS a ON a.id = r.availability_id
        LEFT JOIN scheduler_room_types AS t ON t.id = r.type_id
        WHERE r.availability_id IS NOT NULL
          AND (
            :location_keyword IS NULL
            OR COALESCE(r.location, '') ILIKE :location_keyword
            OR COALESCE(r.location, '') ILIKE :location_keyword_en
            OR COALESCE(r."desc", '') ILIKE :location_keyword
            OR COALESCE(r."desc", '') ILIKE :location_keyword_en
          )
          AND (:capacity IS NULL OR r.occupancy >= :capacity)
          AND (
            :floor_keyword IS NULL
            OR COALESCE(r.floor, '') ILIKE :floor_keyword
          )
          AND (
            :start_time IS NULL
            OR r.business_hour_start IS NULL
            OR r.business_hour_start <= :start_time
          )
          AND (
            :end_time IS NULL
            OR r.business_hour_end IS NULL
            OR r.business_hour_end >= :end_time
          )
          AND (
            :purpose_keyword IS NULL
            OR COALESCE(r.number, '') ILIKE :purpose_keyword
            OR COALESCE(r.location, '') ILIKE :purpose_keyword
            OR COALESCE(r."desc", '') ILIKE :purpose_keyword
            OR COALESCE(t.type, '') ILIKE :purpose_keyword
          )
          AND (
            :purpose_token_1 IS NULL
            OR COALESCE(r.number, '') ILIKE :purpose_token_1
            OR COALESCE(r."desc", '') ILIKE :purpose_token_1
            OR COALESCE(t.type, '') ILIKE :purpose_token_1
          )
          AND (
            :purpose_token_2 IS NULL
            OR COALESCE(r.number, '') ILIKE :purpose_token_2
            OR COALESCE(r."desc", '') ILIKE :purpose_token_2
            OR COALESCE(t.type, '') ILIKE :purpose_token_2
          )
          AND (
            :purpose_token_3 IS NULL
            OR COALESCE(r.number, '') ILIKE :purpose_token_3
            OR COALESCE(r."desc", '') ILIKE :purpose_token_3
            OR COALESCE(t.type, '') ILIKE :purpose_token_3
          )
          AND (
            :purpose_token_4 IS NULL
            OR COALESCE(r.number, '') ILIKE :purpose_token_4
            OR COALESCE(r."desc", '') ILIKE :purpose_token_4
            OR COALESCE(t.type, '') ILIKE :purpose_token_4
          )
          AND (
            :purpose_token_5 IS NULL
            OR COALESCE(r.number, '') ILIKE :purpose_token_5
            OR COALESCE(r."desc", '') ILIKE :purpose_token_5
            OR COALESCE(t.type, '') ILIKE :purpose_token_5
          )
          AND (
            :required_room_type_1 IS NULL
            OR COALESCE(t.type, '') ILIKE :required_room_type_1
            OR COALESCE(t.type, '') ILIKE :required_room_type_2
            OR COALESCE(t.type, '') ILIKE :required_room_type_3
            OR COALESCE(t.type, '') ILIKE :required_room_type_4
            OR COALESCE(t.type, '') ILIKE :required_room_type_5
          )
          AND (
            :start_at IS NULL
            OR :end_at IS NULL
            OR NOT EXISTS (
                SELECT 1
                FROM scheduler_room_reservations AS e
                WHERE (
                    e.room_id = r.id
                    OR EXISTS (
                        SELECT 1
                        FROM scheduler_room_reservation_rooms AS err
                        WHERE err.event_id = e.id AND err.room_id = r.id
                    )
                  )
                  AND e.cancelled_at IS NULL
                  AND e.datetime && tsrange(:start_at, :end_at, '[)')
            )
          )
        ORDER BY
            r.occupancy ASC,
            r.location ASC,
            r.number ASC
    """)


def _format_room_rows(rows):
    formatted = []
    for row in rows:
        formatted.append({
            'id': row['id'],
            'number': row['number'],
            'location': row['location'],
            'floor': row['floor'],
            'occupancy': row['occupancy'],
            'description': row['description'],
            'availability': row['availability'],
            'room_type': row['room_type'],
            'business_hour_start': row['business_hour_start'].strftime('%H:%M') if row['business_hour_start'] else None,
            'business_hour_end': row['business_hour_end'].strftime('%H:%M') if row['business_hour_end'] else None,
            'reserve_url': url_for('room.room_reserve', room_id=row['id']),
        })
    return formatted


def _build_reserve_url(room_id, criteria):
    query = {}
    if criteria.get('purpose'):
        query['title'] = criteria.get('purpose')
    if criteria.get('capacity'):
        query['occupancy'] = criteria.get('capacity')
    if criteria.get('date') and criteria.get('start_time'):
        query['start'] = f"{criteria['date']} {criteria['start_time']}"
    if criteria.get('date') and criteria.get('end_time'):
        query['end'] = f"{criteria['date']} {criteria['end_time']}"
    return url_for('room.room_reserve', room_id=room_id, **query)


def _attach_reserve_urls(rooms, criteria):
    for room in rooms:
        room['reserve_url'] = _build_reserve_url(room['id'], criteria)
    return rooms


def _prefill_room_reserve_form(form):
    title = request.args.get('title', '').strip()
    occupancy = request.args.get('occupancy', type=int)
    start_value = request.args.get('start', '').strip()
    end_value = request.args.get('end', '').strip()

    if title:
        form.title.data = title
    if occupancy:
        form.occupancy.data = occupancy

    if start_value:
        try:
            form.start.data = datetime.strptime(start_value, '%Y-%m-%d %H:%M')
        except ValueError:
            pass

    if end_value:
        try:
            form.end.data = datetime.strptime(end_value, '%Y-%m-%d %H:%M')
        except ValueError:
            pass

    category = _infer_event_category(title)
    if category:
        form.category.data = category


def _infer_event_category(purpose):
    if not purpose:
        return None

    purpose_text = str(purpose).strip().lower()
    category_preferences = []

    if any(keyword in purpose for keyword in ['สอน', 'เรียน', 'ห้องเรียน', 'ห้องปฏิบัติการ']) or any(keyword in purpose_text for keyword in ['class', 'lecture', 'classroom', 'lab', 'laboratory']):
        category_preferences = ['การเรียนการสอน', 'เรียน', 'สอน']
    elif any(keyword in purpose for keyword in ['ประชุม']) or 'meeting' in purpose_text:
        category_preferences = ['การประชุม', 'ประชุม']
    elif any(keyword in purpose for keyword in ['อบรม']) or 'training' in purpose_text:
        category_preferences = ['อบรม', 'การฝึกอบรม']
    elif any(keyword in purpose for keyword in ['สัมมนา']) or 'seminar' in purpose_text:
        category_preferences = ['สัมมนา']

    if not category_preferences:
        return None

    categories = EventCategory.query.all()
    for preferred in category_preferences:
        for category in categories:
            if preferred in (category.category or ''):
                return category
    return None


def _parse_room_criteria(normalized_text, resolved_date=None, raw_text=None):
    criteria = {}
    criteria['purpose'] = _infer_purpose_from_message(normalized_text)
    criteria['location'] = _infer_location_from_message(normalized_text)
    criteria['location_explicit'] = _location_is_explicitly_mentioned(normalized_text)
    criteria['floor'] = _parse_floor_from_message(normalized_text)
    criteria['relative_date_explicit'] = _contains_relative_or_weekday_reference(normalized_text)

    parsed_date = _resolve_room_request_date(normalized_text, resolved_date=resolved_date, raw_text=raw_text)
    if parsed_date:
        criteria['date'] = parsed_date.isoformat()

    parsed_start_time, parsed_end_time = _parse_message_times(normalized_text)
    if parsed_start_time:
        criteria['start_time'] = parsed_start_time.strftime('%H:%M')
    if parsed_end_time:
        criteria['end_time'] = parsed_end_time.strftime('%H:%M')

    parsed_capacity = _parse_capacity_from_message(normalized_text)
    if parsed_capacity:
        criteria['capacity'] = parsed_capacity

    if criteria.get('start_time') and not criteria.get('end_time'):
        start_time = _safe_parse_time(criteria.get('start_time'))
        duration_hours = _parse_duration_hours(normalized_text) or _default_duration_hours()
        if start_time and duration_hours:
            start_dt = datetime.combine(datetime.today().date(), start_time)
            criteria['end_time'] = (start_dt + timedelta(hours=duration_hours)).time().strftime('%H:%M')

    assumptions = []
    if not criteria['location_explicit']:
        assumptions.append('ไม่ได้ระบุสถานที่ จึงใช้ศาลายาเป็นค่าเริ่มต้น')
    criteria['assumptions'] = _normalize_assumptions(assumptions)
    return criteria


def _build_room_query_params(criteria):
    normalized_location, location_keyword, location_keyword_en = _normalize_location_terms(criteria.get('location'))
    purpose = (criteria.get('purpose') or '').strip()
    purpose_tokens = _expand_purpose_tokens(purpose)
    required_room_types = _derive_required_room_types(purpose)
    generic_purpose = _is_generic_purpose(purpose)
    floor = str(criteria.get('floor')).strip() if criteria.get('floor') not in (None, '') else None
    meeting_date = _safe_parse_date(criteria.get('date'))
    start_time = _safe_parse_time(criteria.get('start_time'))
    end_time = _safe_parse_time(criteria.get('end_time'))
    capacity = criteria.get('capacity')
    try:
        capacity = int(capacity) if capacity not in (None, '', 0, '0') else None
    except (TypeError, ValueError):
        capacity = None

    start_at = None
    end_at = None
    if meeting_date and start_time and end_time:
        start_at = datetime.combine(meeting_date, start_time)
        end_at = datetime.combine(meeting_date, end_time)

    params = {
        'location_keyword': location_keyword,
        'location_keyword_en': location_keyword_en,
        'purpose_keyword': f'%{purpose}%' if purpose and not generic_purpose else None,
        'capacity': capacity,
        'floor_keyword': f'%{floor}%' if floor else None,
        'start_time': start_time,
        'end_time': end_time,
        'start_at': start_at,
        'end_at': end_at,
        'required_room_type_1': required_room_types[0] if len(required_room_types) > 0 else None,
        'required_room_type_2': required_room_types[1] if len(required_room_types) > 1 else None,
        'required_room_type_3': required_room_types[2] if len(required_room_types) > 2 else None,
        'required_room_type_4': required_room_types[3] if len(required_room_types) > 3 else None,
        'required_room_type_5': required_room_types[4] if len(required_room_types) > 4 else None,
    }
    for idx in range(5):
        token = purpose_tokens[idx] if idx < len(purpose_tokens) and not generic_purpose else None
        params[f'purpose_token_{idx + 1}'] = f'%{token}%' if token else None

    criteria['location'] = normalized_location
    criteria['capacity'] = capacity
    criteria['floor'] = floor
    criteria['date'] = meeting_date.isoformat() if meeting_date else None
    criteria['start_time'] = start_time.strftime('%H:%M') if start_time else None
    criteria['end_time'] = end_time.strftime('%H:%M') if end_time else None
    return params


def _summarize_room_request(criteria, rooms):
    segments = []
    if criteria.get('purpose'):
        segments.append(f"วัตถุประสงค์ '{criteria['purpose']}'")
    if criteria.get('location'):
        segments.append(f"สถานที่ {criteria['location']}")
    if criteria.get('floor'):
        segments.append(f"ชั้น {criteria['floor']}")
    if criteria.get('date'):
        segments.append(f"วันที่ {criteria['date']}")
    if criteria.get('start_time') and criteria.get('end_time'):
        segments.append(f"เวลา {criteria['start_time']}-{criteria['end_time']}")
    if criteria.get('capacity'):
        segments.append(f"รองรับอย่างน้อย {criteria['capacity']} คน")
    criteria_text = ' | '.join(segments) if segments else 'ตามข้อความที่ส่งมา'
    if rooms:
        return f'พบห้องที่ตรงเงื่อนไข {len(rooms)} ห้อง สำหรับ {criteria_text}'
    return f'ไม่พบห้องที่ตรงเงื่อนไข สำหรับ {criteria_text}'


def _execute_ai_room_search(criteria):
    params = _build_room_query_params(criteria)
    rows = db.session.execute(_fallback_room_query_sql(), params).mappings().all()
    rooms = _attach_reserve_urls(_format_room_rows(rows), criteria)
    fallback_used = False

    if not rooms and not criteria.get('location_explicit'):
        relaxed_params = dict(params)
        relaxed_params['location_keyword'] = None
        relaxed_params['location_keyword_en'] = None
        rows = db.session.execute(_fallback_room_query_sql(), relaxed_params).mappings().all()
        rooms = _attach_reserve_urls(_format_room_rows(rows), criteria)
        fallback_used = bool(rooms)

    return rooms, fallback_used


def create_event(startdatetime, enddatetime, repeat_end, master_id, rooms, form):
    event = RoomEvent()
    form.populate_obj(event)
    event.datetime = DateTimeRange(lower=startdatetime, upper=enddatetime, bounds='[)')
    event.start = startdatetime
    event.end = enddatetime
    event.repeat_end = repeat_end
    event.created_at = arrow.now('Asia/Bangkok').datetime
    event.creator = current_user
    _set_event_rooms(event, rooms)
    event.master_id = master_id
    if request.form.getlist('groups'):
        for group_id in request.form.getlist('groups'):
            group = StaffGroupDetail.query.get(group_id)
            for g in group.group_members:
                event.participants.append(g.staff)
    db.session.add(event)
    db.session.commit()
    return event


def _collect_booking_series(event):
    master_id = event.master_id or event.id
    events = RoomEvent.query.filter(
        or_(RoomEvent.master_id == master_id, RoomEvent.id == master_id)
    ).order_by(RoomEvent.start).all()
    return events or [event]


def _build_room_event_attachment(event, method='REQUEST'):
    # Each date has its own UID, so cancel only the selected booking.
    events = [event] if method == 'CANCEL' else _collect_booking_series(event)
    ics_data = build_room_event_ics(events, method=method)
    if not ics_data:
        return []
    return [{
        'filename': f'room-booking-{event.id}.ics',
        'data': ics_data,
        'content_type': f'text/calendar; charset=utf-8; method={method}',
        'headers': [('Content-Class', 'urn:content-classes:calendarmessage')],
    }]

@room.route('/api/iocodes')
@login_required
def get_iocodes():
    codes = []
    for code in IOCode.query.all():
        codes.append(code.to_dict())

    return jsonify(codes)


@room.route('/api/iocodes/by-cost-center')
@login_required
def get_iocodes_by_cost_center():
    cost_center_id = request.args.get('cost_center_id')
    if not cost_center_id:
        return jsonify([])

    codes = (
        IOCode.query
        .join(IOCode.cost_center)
        .filter(CostCenter.id == cost_center_id)
        .order_by(IOCode.id)
        .all()
    )
    if not codes:
        codes = IOCode.query.order_by(IOCode.id).all()
    return jsonify([
        {'id': code.id, 'text': f'{code.id} {code.name}'}
        for code in codes
    ])


@room.route('/api/rooms')
@login_required
def get_rooms():
    query = request.args.get('query', 'all')
    if query == 'coordinators':
        rooms = current_user.rooms
    else:
        rooms = RoomResource.query.all()
    resources = []
    for rm in rooms:
        if query == 'reservable':
            if not rm.availability:
                continue
        resources.append({
            'id': rm.id,
            'location': rm.location,
            'title': rm.number,
            'occupancy': rm.occupancy,
            'businessHours': {
                'start': rm.business_hour_start.strftime('%H:%M') if rm.business_hour_start else None,
                'end': rm.business_hour_end.strftime('%H:%M') if rm.business_hour_end else None,
            }
        })
    return jsonify(resources)


@room.route('/api/events')
@login_required
def get_events():
    cal_query = request.args.get('query', 'all')
    cal_start = request.args.get('start')
    cal_end = request.args.get('end')
    if cal_start:
        cal_start = parser.isoparse(cal_start)
    if cal_end:
        cal_end = parser.isoparse(cal_end)
    all_events = []
    query = RoomEvent.query.filter(RoomEvent.datetime.op('&&')(DateTimeRange(lower=cal_start, upper=cal_end, bounds='[)')))
    text_color = '#000000'
    for event in query.filter_by(cancelled_at=None):
        note = ''
        refreshment = ''
        if cal_query == 'some' and not any(room in current_user.rooms for room in _event_rooms(event)):
            # only return event with the room coordinated by the user.
            continue

        # The event object is a dict object with a 'summary' key.
        start = localtz.localize(event.datetime.lower)
        end = localtz.localize(event.datetime.upper)
        event_rooms = _event_rooms(event)
        room_label = _room_names(event_rooms)
        if event.is_refreshment:
            refreshment = f'{_refreshment_types(event)} {event.refreshment or 0} ชุด'
            if event.refreshment_detail:
                refreshment += f' : {event.refreshment_detail}'
        if event.note:
            note = f'หมายเหตุ : {event.note}'
        for booked_room in event_rooms:
            title = u'({} {})({}) {} ({} คน)'.format(
                room_label,
                booked_room.location,
                event.creator.fullname[:14] + '..' if len(event.creator.fullname) >= 14 else event.creator.fullname,
                event.title,
                event.occupancy if event.occupancy else '0'
            )
            if refreshment:
                title += f' | {refreshment}'
            if note:
                title += f' | {note}'
            evt = {
                'location': booked_room.location,
                'title': title,
                'description': event.note,
                'start': start.isoformat(),
                'end': end.isoformat(),
                'resourceId': booked_room.id,
                'status': event.approved,
                'borderColor': '#000000',
                'backgroundColor': booked_room.type.color if booked_room.type else '#fafbfc',
                'textColor': text_color,
                'id': event.id,
            }
            all_events.append(evt)
    return jsonify(all_events)


@room.route('/')
@login_required
def index():
    cutoff = arrow.now('Asia/Bangkok').shift(days=-30).datetime
    recent_reservations = current_user.room_reservations \
        .filter(RoomEvent.created_at >= cutoff) \
        .order_by(RoomEvent.created_at.desc())
    return render_template(
        'scheduler/room_main.html',
        recent_reservations=recent_reservations,
    )


@room.route('/reservation-history')
@login_required
def reservation_history():
    return render_template('scheduler/reservation_history.html')


@room.route('/api/reservation-history')
@login_required
def get_reservation_history():
    """Return the signed-in user's reservations for server-side DataTables."""
    draw = request.args.get('draw', type=int, default=0)
    start = max(request.args.get('start', type=int, default=0), 0)
    length = request.args.get('length', type=int, default=10)
    length = min(max(length, 1), 100)
    search = (request.args.get('search[value]') or '').strip()

    query = RoomEvent.query.options(
        selectinload(RoomEvent.room),
        selectinload(RoomEvent.rooms),
        selectinload(RoomEvent.category),
    ).filter(RoomEvent.created_by == current_user.id)
    records_total = query.count()

    if search:
        pattern = f'%{search}%'
        query = query.filter(or_(
            RoomEvent.title.ilike(pattern),
            RoomEvent.room.has(RoomResource.number.ilike(pattern)),
            RoomEvent.rooms.any(RoomResource.number.ilike(pattern)),
            RoomEvent.category.has(EventCategory.category.ilike(pattern)),
        ))

    records_filtered = query.count()
    reservations = (
        query
        .order_by(RoomEvent.start.desc(), RoomEvent.end.desc(), RoomEvent.id.desc())
        .offset(start)
        .limit(length)
        .all()
    )

    data = []
    for event in reservations:
        data.append({
            'room_names': event.room_names,
            'title': event.title,
            'category': event.category.category if event.category else '-',
            'start': event.start.isoformat(),
            'end': event.end.isoformat(),
            'created_at': event.created_at.isoformat() if event.created_at else None,
            'detail_url': url_for('room.show_event_detail', event_id=event.id),
            'reserve_url': url_for('room.room_reserve', room_id=event.room_id),
        })

    return jsonify({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data,
    })


@room.route('/ai-room-search')
@login_required
def ai_room_search():
    return render_template(
        'scheduler/ai_room_search.html',
        initial_message=request.args.get('message', ''),
    )


@room.route('/api/ai-room-search', methods=['POST'])
@login_required
def ai_room_search_api():
    payload = request.get_json(silent=True) or {}
    user_message = _sanitize_room_query_text(payload.get('message'))
    if not user_message:
        return jsonify({'error': 'กรุณาระบุรายละเอียดที่ต้องการค้นหาห้อง'}), 400

    try:
        current_app.logger.info('AI_ROOM_SEARCH_RAW_INPUT %s', json.dumps({
            'raw_input': user_message,
        }, ensure_ascii=False))
        normalization_result = normalize_user_request(user_message)
        current_app.logger.info('AI_ROOM_SEARCH_NORMALIZED %s', json.dumps({
            'current_date': normalization_result.get('current_date'),
            'current_day': normalization_result.get('current_day'),
            'normalized_text': normalization_result.get('normalized_text'),
            'resolved_date': normalization_result.get('resolved_date'),
            'inferred_context': normalization_result.get('inferred_context') or [],
            'uncertain_items': normalization_result.get('uncertain_items') or [],
        }, ensure_ascii=False))

        parsed_criteria = _parse_room_criteria(
            normalization_result['normalized_text'],
            resolved_date=normalization_result.get('resolved_date'),
            raw_text=user_message,
        )
        current_app.logger.info('AI_ROOM_SEARCH_PARSER_OUTPUT %s', json.dumps({
            'purpose': parsed_criteria.get('purpose'),
            'location': parsed_criteria.get('location'),
            'location_explicit': parsed_criteria.get('location_explicit'),
            'floor': parsed_criteria.get('floor'),
            'date': parsed_criteria.get('date'),
            'start_time': parsed_criteria.get('start_time'),
            'end_time': parsed_criteria.get('end_time'),
            'capacity': parsed_criteria.get('capacity'),
        }, ensure_ascii=False))
        rooms, fallback_used = _execute_ai_room_search(parsed_criteria)
    except requests.RequestException as exc:
        return jsonify({'error': f'ไม่สามารถเชื่อมต่อ Typhoon API ได้: {exc}'}), 502
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503
    except (KeyError, ValueError, TypeError) as exc:
        return jsonify({'error': f'ระบบตีความคำขอไม่สำเร็จ: {exc}'}), 422

    assumptions = _normalize_assumptions(normalization_result.get('inferred_context'))
    assumptions.extend(_normalize_assumptions(parsed_criteria.get('assumptions')))
    if fallback_used:
        assumptions.append('ไม่พบห้องในศาลายาตามเงื่อนไข จึงขยายผลลัพธ์ไปทุกวิทยาเขต')
    parsed_criteria['assumptions'] = _normalize_assumptions(assumptions)

    return jsonify({
        'assistant_message': _summarize_room_request(parsed_criteria, rooms),
        'requirements': {
            'purpose': parsed_criteria.get('purpose'),
            'location': parsed_criteria.get('location'),
            'date': parsed_criteria.get('date'),
            'start_time': parsed_criteria.get('start_time'),
            'end_time': parsed_criteria.get('end_time'),
            'capacity': parsed_criteria.get('capacity'),
            'floor': parsed_criteria.get('floor'),
        },
        'assumptions': parsed_criteria.get('assumptions') or [],
        'uncertain_items': normalization_result.get('uncertain_items') or [],
        'rooms': rooms,
    })


@room.route('/events/<list_type>')
@login_required
def event_list(list_type='timelineDay'):
    return render_template('scheduler/event_list.html', list_type=list_type)


@room.route('/events/new')
@login_required
def new_event():
    return render_template('scheduler/new_event.html')


@room.route('/events/<int:event_id>', methods=['POST', 'GET'])
@login_required
def show_event_detail(event_id=None):
    if event_id:
        event = RoomEvent.query.get(event_id)
        master_id = event.master_id or event.id
        if event.master_id or event.secondary:
            repeat_events = RoomEvent.query.filter(or_(RoomEvent.master_id == master_id, RoomEvent.id == master_id)).order_by(RoomEvent.start)
        else:
            repeat_events = None
        if event:
            return render_template('scheduler/event_detail.html', event=event, repeat_events=repeat_events,
                                   event_start=localtz.localize(event.datetime.lower),
                                   event_end=localtz.localize(event.datetime.upper),
                                   )
    else:
        return 'No event ID specified.'


@room.route('/events/resend-participant-email/<int:event_id>', methods=['POST'])
@login_required
def resend_participant_email(event_id):
    event = RoomEvent.query.get_or_404(event_id)
    is_htmx = request.headers.get('HX-Request') == 'true'

    def respond(message, category='success', status=200):
        if is_htmx:
            response = make_response(
                render_template('scheduler/partials/resend_email_result.html', message=message, category=category),
                status,
            )
            return response
        flash(message, category)
        return redirect(url_for('room.show_event_detail', event_id=event.id))

    if event.creator != current_user:
        if is_htmx:
            return respond('You are not allowed to resend this email.', 'danger', 403)
        abort(403)

    if not event.participants:
        return respond('รายการนี้ยังไม่มีรายชื่อผู้เข้าร่วม', 'warning', 400)

    if event.cancelled_at:
        return respond('ไม่สามารถส่งอีเมลสำหรับรายการที่ยกเลิกแล้ว', 'warning', 400)

    participant_emails = [
        f'{participant.email}@mahidol.ac.th'
        for participant in event.participants
        if getattr(participant, 'email', None)
    ]
    if not participant_emails:
        return respond('ไม่พบอีเมลของผู้เข้าร่วมที่สามารถส่งได้', 'warning', 400)

    start = event.start if event.start.tzinfo else localtz.localize(event.start)
    end = event.end if event.end.tzinfo else localtz.localize(event.end)
    category = event.category.category if event.category else ''
    title = f'แจ้งนัดหมาย{category}'
    message = f'ท่านได้รับเชิญให้เข้าร่วม {event.title}'
    message += f' เวลา {start.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - {end.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}'
    message += f' ณ ห้อง {_room_names(_event_rooms(event))} {event.room.location}'
    message += '\n\nขอความอนุเคราะห์เข้าร่วมในวันและเวลาดังกล่าว'

    try:
        if current_app.debug:
            print(message)
        else:
            send_mail(
                participant_emails,
                title,
                message,
                attachments=_build_room_event_attachment(event),
            )
    except Exception:
        current_app.logger.exception('Failed to resend participant email for event %s', event.id)
        return respond('ส่งอีเมลไม่สำเร็จ กรุณาลองอีกครั้ง', 'danger', 500)
    return respond('ส่งอีเมลแจ้งผู้เข้าร่วมอีกครั้งเรียบร้อยแล้ว')


def _participant_meeting_title(event):
    meeting_title = (event.title or '').strip()
    if 'ประชุม' not in meeting_title:
        meeting_title = f'ประชุม{meeting_title}'.strip()
    return meeting_title or 'ประชุม'


def _participant_document_download_name(event, extension):
    meeting_title = _participant_meeting_title(event)
    safe_title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', meeting_title)
    safe_title = ' '.join(safe_title.split()).strip(' .')[:100].rstrip(' .')
    return f'ใบรายชื่อ{safe_title or event.id}.{extension}'


def _participant_list_row_names(event):
    participant_names = [participant.fullname or '' for participant in (event.participants or [])]
    try:
        attendee_count = max(int(event.occupancy or 0), 0)
    except (TypeError, ValueError):
        attendee_count = 0

    if attendee_count > 0:
        row_count = max(attendee_count, len(participant_names))
        return participant_names + [''] * (row_count - len(participant_names))
    if participant_names:
        return participant_names
    return [''] * 3


def generate_participant_list_word(event):
    from io import BytesIO

    from docx import Document
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt

    font_name = 'TH SarabunPSK'

    def set_run_font(run, size=16, bold=None):
        run.font.name = font_name
        run.font.size = Pt(size)
        if bold is not None:
            run.bold = bold
        rpr = run._element.get_or_add_rPr()
        rfonts = rpr.rFonts
        if rfonts is None:
            rfonts = OxmlElement('w:rFonts')
            rpr.insert(0, rfonts)
        rfonts.set(qn('w:ascii'), font_name)
        rfonts.set(qn('w:hAnsi'), font_name)
        rfonts.set(qn('w:eastAsia'), font_name)

    def local_datetime(value):
        if value.tzinfo is None:
            return localtz.localize(value)
        return value.astimezone(localtz)

    thai_months = (
        'มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
        'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม',
    )
    thai_weekdays = (
        'วันจันทร์', 'วันอังคาร', 'วันพุธ', 'วันพฤหัสบดี',
        'วันศุกร์', 'วันเสาร์', 'วันอาทิตย์',
    )

    start = local_datetime(event.start)
    end = local_datetime(event.end)

    def thai_date(value):
        return f'{value.day} {thai_months[value.month - 1]} {value.year + 543}'

    if start.date() == end.date():
        date_line = (
            f'ใน{thai_weekdays[start.weekday()]} ที่ {thai_date(start)} '
            f'เวลา {start:%H.%M} - {end:%H.%M} น.'
        )
    else:
        date_line = (
            f'ใน{thai_weekdays[start.weekday()]} ที่ {thai_date(start)} เวลา {start:%H.%M} น. '
            f'ถึง{thai_weekdays[end.weekday()]} ที่ {thai_date(end)} เวลา {end:%H.%M} น.'
        )

    room_location = f'ห้องประชุม {event.room_names}'
    room_floors = list(dict.fromkeys(
        str(booked_room.floor).strip()
        for booked_room in event.booked_rooms
        if booked_room.floor and str(booked_room.floor).strip()
    ))
    if room_floors:
        floor_text = ' / '.join(
            floor if floor.startswith('ชั้น') else f'ชั้น {floor}'
            for floor in room_floors
        )
        room_location += f' {floor_text}'
    campus = (event.room.location or '').strip() if event.room else ''
    campus_lower = campus.lower()
    if 'ศิริราช' in campus or 'siriraj' in campus_lower:
        building_location = 'อาคารคณะเทคนิคการแพทย์ ศิริราช'
    elif 'ศาลายา' in campus or 'salaya' in campus_lower:
        building_location = 'อาคารวิทยาศาสตร์และเทคโนโลยีการแพทย์ คณะเทคนิคการแพทย์ ศาลายา'
    else:
        building_location = campus
    if building_location:
        room_location += f' {building_location}'

    document = Document()
    section = document.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(1.6)
    section.bottom_margin = Cm(1.8)
    section.left_margin = Cm(2)
    section.right_margin = Cm(2)

    normal_style = document.styles['Normal']
    normal_style.font.name = font_name
    normal_style.font.size = Pt(16)
    normal_rpr = normal_style._element.get_or_add_rPr()
    normal_rfonts = normal_rpr.rFonts
    if normal_rfonts is None:
        normal_rfonts = OxmlElement('w:rFonts')
        normal_rpr.insert(0, normal_rfonts)
    normal_rfonts.set(qn('w:ascii'), font_name)
    normal_rfonts.set(qn('w:hAnsi'), font_name)
    normal_rfonts.set(qn('w:eastAsia'), font_name)

    def set_paragraph_mark_font(paragraph, size=16):
        paragraph.style = normal_style
        paragraph_properties = paragraph._p.get_or_add_pPr()
        paragraph_run_properties = paragraph_properties.find(qn('w:rPr'))
        if paragraph_run_properties is None:
            paragraph_run_properties = OxmlElement('w:rPr')
            paragraph_properties.append(paragraph_run_properties)

        run_fonts = paragraph_run_properties.find(qn('w:rFonts'))
        if run_fonts is None:
            run_fonts = OxmlElement('w:rFonts')
            paragraph_run_properties.insert(0, run_fonts)
        for font_attribute in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
            run_fonts.set(qn(f'w:{font_attribute}'), font_name)

        for size_tag in ('w:sz', 'w:szCs'):
            size_element = paragraph_run_properties.find(qn(size_tag))
            if size_element is None:
                size_element = OxmlElement(size_tag)
                paragraph_run_properties.append(size_element)
            size_element.set(qn('w:val'), str(size * 2))

    def add_centered_line(text, size=16, bold=False, space_after=0):
        paragraph = document.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.line_spacing = Pt(size + 2)
        paragraph.paragraph_format.space_after = Pt(space_after)
        paragraph.paragraph_format.keep_with_next = True
        run = paragraph.add_run(text or '')
        set_run_font(run, size=size, bold=bold)
        return paragraph

    add_centered_line('รายชื่อผู้เข้าร่วม', size=16, bold=True)
    add_centered_line(_participant_meeting_title(event), size=16, bold=True)
    add_centered_line(date_line, size=16, bold=True)
    add_centered_line(room_location, size=16, bold=True, space_after=24)

    participant_table = document.add_table(rows=1, cols=2)
    participant_table.style = 'Table Grid'
    participant_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    participant_table.autofit = False
    participant_table.columns[0].width = Cm(2.4)
    participant_table.columns[1].width = Cm(14.6)
    participant_row_height = Pt(32)
    participant_table.rows[0].height = participant_row_height
    participant_table.rows[0].height_rule = WD_ROW_HEIGHT_RULE.EXACTLY

    header_cells = participant_table.rows[0].cells
    for cell, label in zip(header_cells, ('ลำดับ', 'ชื่อ-สกุล')):
        cell.width = Cm(2.4) if label == 'ลำดับ' else Cm(14.6)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        paragraph = cell.paragraphs[0]
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.line_spacing = Pt(20)
        paragraph.paragraph_format.space_before = Pt(0)
        paragraph.paragraph_format.space_after = Pt(0)
        set_run_font(paragraph.add_run(label), size=16, bold=True)

    participant_names = _participant_list_row_names(event)
    for index, participant_name in enumerate(participant_names, start=1):
        row = participant_table.add_row()
        row.height = participant_row_height
        row.height_rule = WD_ROW_HEIGHT_RULE.EXACTLY
        cells = row.cells
        cells[0].width = Cm(2.4)
        cells[1].width = Cm(14.6)
        for cell in cells:
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            cell.paragraphs[0].paragraph_format.line_spacing = Pt(20)
            cell.paragraphs[0].paragraph_format.space_before = Pt(0)
            cell.paragraphs[0].paragraph_format.space_after = Pt(0)
        cells[0].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
        set_paragraph_mark_font(cells[1].paragraphs[0], size=16)
        set_run_font(cells[0].paragraphs[0].add_run(str(index)))
        set_run_font(cells[1].paragraphs[0].add_run(participant_name), size=16)

    document.add_paragraph().paragraph_format.space_after = Pt(4)

    cost_centers = event.cost_center.id if event.cost_center else '-'
    iocode_id = event.iocode.id if event.iocode else '-'
    product_code_name = event.product_code.name if event.product_code else '-'
    organizer_name = event.creator.fullname if event.creator else '-'
    organizer_org = (
        event.creator.personal_info.org.display_name
        if event.creator and event.creator.personal_info and event.creator.personal_info.org
        else '-'
    )
    details = (
        ('รหัสชุดต้นทุน', cost_centers),
        ('รหัสใบสั่งงานภายใน', iocode_id),
        ('ผลผลิต / หมวดค่าใช้จ่าย', product_code_name),
        ('ชื่อผู้จอง', organizer_name),
        ('ชื่อหน่วยงานผู้จอง', organizer_org),
    )

    details_table = document.add_table(rows=0, cols=2)
    details_table.autofit = False
    details_table.columns[0].width = Cm(5.2)
    details_table.columns[1].width = Cm(11.8)
    table_borders = OxmlElement('w:tblBorders')
    for edge in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        border = OxmlElement(f'w:{edge}')
        border.set(qn('w:val'), 'nil')
        table_borders.append(border)
    details_table._tbl.tblPr.append(table_borders)
    for label, value in details:
        cells = details_table.add_row().cells
        cells[0].width = Cm(5.2)
        cells[1].width = Cm(11.8)
        for cell, text in zip(cells, (label, value)):
            cell.paragraphs[0].paragraph_format.space_after = Pt(0)
            set_run_font(cell.paragraphs[0].add_run(text), bold=True)

    buffer = BytesIO()
    document.save(buffer)
    buffer.seek(0)
    return buffer


@room.route('/events/participants/word/<int:event_id>')
@login_required
def download_participant_list_word(event_id):
    event = RoomEvent.query.get(event_id)
    if not event:
        abort(404)

    buffer = generate_participant_list_word(event)
    return send_file(
        buffer,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        as_attachment=True,
        download_name=_participant_document_download_name(event, 'docx'),
    )


def generate_participant_list_pdf(event):
    from io import BytesIO
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font_dir = os.path.join(current_app.root_path, 'static', 'fonts')
    regular_font = 'TH SarabunPSK'
    bold_font = 'TH SarabunPSK-Bold'
    registered_fonts = pdfmetrics.getRegisteredFontNames()
    if regular_font not in registered_fonts:
        pdfmetrics.registerFont(TTFont(regular_font, os.path.join(font_dir, 'THSarabunNew.ttf')))
    if bold_font not in registered_fonts:
        pdfmetrics.registerFont(TTFont(bold_font, os.path.join(font_dir, 'THSarabunNewBold.ttf')))
    pdfmetrics.registerFontFamily(
        regular_font,
        normal=regular_font,
        bold=bold_font,
        italic=regular_font,
        boldItalic=bold_font,
    )

    def local_datetime(value):
        if value.tzinfo is None:
            return localtz.localize(value)
        return value.astimezone(localtz)

    thai_months = (
        'มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
        'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม',
    )
    thai_weekdays = (
        'วันจันทร์', 'วันอังคาร', 'วันพุธ', 'วันพฤหัสบดี',
        'วันศุกร์', 'วันเสาร์', 'วันอาทิตย์',
    )
    start = local_datetime(event.start)
    end = local_datetime(event.end)

    def thai_date(value):
        return f'{value.day} {thai_months[value.month - 1]} {value.year + 543}'

    if start.date() == end.date():
        date_line = (
            f'ใน{thai_weekdays[start.weekday()]} ที่ {thai_date(start)} '
            f'เวลา {start:%H.%M} - {end:%H.%M} น.'
        )
    else:
        date_line = (
            f'ใน{thai_weekdays[start.weekday()]} ที่ {thai_date(start)} เวลา {start:%H.%M} น. '
            f'ถึง{thai_weekdays[end.weekday()]} ที่ {thai_date(end)} เวลา {end:%H.%M} น.'
        )

    room_location = f'ห้องประชุม {event.room_names}'
    room_floors = list(dict.fromkeys(
        str(booked_room.floor).strip()
        for booked_room in event.booked_rooms
        if booked_room.floor and str(booked_room.floor).strip()
    ))
    if room_floors:
        floor_text = ' / '.join(
            floor if floor.startswith('ชั้น') else f'ชั้น {floor}'
            for floor in room_floors
        )
        room_location += f' {floor_text}'
    campus = (event.room.location or '').strip() if event.room else ''
    campus_lower = campus.lower()
    if 'ศิริราช' in campus or 'siriraj' in campus_lower:
        building_location = 'อาคารคณะเทคนิคการแพทย์ ศิริราช'
    elif 'ศาลายา' in campus or 'salaya' in campus_lower:
        building_location = 'อาคารวิทยาศาสตร์และเทคโนโลยีการแพทย์ คณะเทคนิคการแพทย์ ศาลายา'
    else:
        building_location = campus
    if building_location:
        room_location += f' {building_location}'

    title_style = ParagraphStyle(
        'ParticipantPdfTitle', fontName=bold_font, fontSize=16, leading=18,
        alignment=TA_CENTER, spaceAfter=0,
    )
    body_style = ParagraphStyle(
        'ParticipantPdfBody', fontName=regular_font, fontSize=16, leading=18,
    )
    details_style = ParagraphStyle(
        'ParticipantPdfDetails', fontName=bold_font, fontSize=16, leading=18,
    )
    body_center_style = ParagraphStyle(
        'ParticipantPdfBodyCenter', parent=body_style, alignment=TA_CENTER,
    )
    header_style = ParagraphStyle(
        'ParticipantPdfHeader', fontName=bold_font, fontSize=16, leading=18,
        alignment=TA_CENTER,
    )

    story = [
        Paragraph('รายชื่อผู้เข้าร่วม', title_style),
        Paragraph(escape(_participant_meeting_title(event)), title_style),
        Paragraph(escape(date_line), title_style),
        Paragraph(escape(room_location), title_style),
        Spacer(1, 8.5 * mm),
    ]

    participant_names = _participant_list_row_names(event)
    rows = [[Paragraph('ลำดับ', header_style), Paragraph('ชื่อ-สกุล', header_style)]]
    for index, participant_name in enumerate(participant_names, start=1):
        rows.append([
            Paragraph(str(index), body_center_style),
            Paragraph(escape(participant_name) or '&nbsp;', body_style),
        ])
    participant_table = Table(rows, colWidths=[24 * mm, 146 * mm], repeatRows=1)
    participant_table.setStyle(TableStyle([
        ('GRID', (0, 0), (-1, -1), 0.6, colors.black),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.extend([participant_table, Spacer(1, 8 * mm)])

    cost_centers = event.cost_center.id if event.cost_center else '-'
    iocode_id = event.iocode.id if event.iocode else '-'
    product_code_name = event.product_code.name if event.product_code else '-'
    organizer_name = event.creator.fullname if event.creator else '-'
    organizer_org = (
        event.creator.personal_info.org.display_name
        if event.creator and event.creator.personal_info and event.creator.personal_info.org
        else '-'
    )
    details = [
        [Paragraph(label, details_style), Paragraph(escape(str(value)), details_style)]
        for label, value in (
            ('รหัสชุดต้นทุน', cost_centers),
            ('รหัสใบสั่งงานภายใน', iocode_id),
            ('ผลผลิต / หมวดค่าใช้จ่าย', product_code_name),
            ('ชื่อผู้จอง', organizer_name),
            ('ชื่อหน่วยงานผู้จอง', organizer_org),
        )
    ]
    details_table = Table(details, colWidths=[48 * mm, 122 * mm], hAlign='LEFT')
    details_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))
    story.append(details_table)

    buffer = BytesIO()
    pdf = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=20 * mm,
        leftMargin=20 * mm,
        topMargin=16 * mm,
        bottomMargin=18 * mm,
        title=f'ใบรายชื่อ{_participant_meeting_title(event)}',
    )
    pdf.build(story)
    buffer.seek(0)
    return buffer


@room.route('/events/participants/pdf/<int:event_id>')
@login_required
def download_participant_list_pdf(event_id):
    event = RoomEvent.query.get(event_id)
    if not event:
        abort(404)

    buffer = generate_participant_list_pdf(event)
    return send_file(
        buffer,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=_participant_document_download_name(event, 'pdf'),
    )


@room.route('/events/cancel/<int:event_id>')
@login_required
def cancel(event_id=None):
    repeat = request.args.get('repeat', 'false')
    if not event_id:
        return redirect(url_for('room.index'))

    cancelled_datetime = arrow.now('Asia/Bangkok').datetime
    event = RoomEvent.query.get(event_id)
    if not event:
        flash('ไม่พบรายการจองที่ต้องการยกเลิก', 'danger')
        return redirect(url_for('room.index'))

    event.cancelled_at = cancelled_datetime
    event.cancelled_by = current_user.id
    flash('ยกเลิกการจองห้องเรียบร้อยแล้ว', 'success')
    db.session.add(event)
    db.session.commit()

    start = localtz.localize(event.datetime.lower)
    end = localtz.localize(event.datetime.upper)
    event_time = f'{start.strftime("%d/%m/%Y %H:%M")} - {end.strftime("%d/%m/%Y %H:%M")}'
    text = f' เวลา {event_time}'
    event_rooms = _event_rooms(event)
    msg = f'{event.creator.fullname} ได้ยกเลิกการจอง {_room_names(event_rooms)} สำหรับ {event.title} เวลา {event_time}.'
    if not current_app.debug:
        if event.is_refreshment or event.note:
            coordinators = {coord.id: coord for booked_room in event_rooms for coord in booked_room.coordinators}
            for coord in coordinators.values():
                try:
                    line_bot_api.push_message(to=coord.line_id, messages=TextSendMessage(text=msg))
                except LineBotApiError:
                    pass
        if event.participants and event.notify_participants:
            participant_emails = [f'{account.email}@mahidol.ac.th' for account in event.participants]
            title = f'แจ้งยกเลิกการนัดหมาย{event.category}'
            message = f'ขอแจ้งยกเลิกคำเชิญเข้าร่วม {event.title}'
            message += text
            message += f' ณ ห้อง {_room_names(event_rooms)} {event.room.location}'
            message += f'\n\nขออภัยในความไม่สะดวก'
            send_mail(participant_emails, title, message,
                      attachments=_build_room_event_attachment(event, method='CANCEL'))
    else:
        print(msg, event.room.coordinator)
    if repeat == 'true' and event.master_id:
        return redirect(url_for('room.show_event_detail', event_id=event.master_id))
    else:
        return redirect(url_for('room.index'))


@room.route('/events/approve/<int:event_id>')
@login_required
def approve_event(event_id):
    event = RoomEvent.query.get(event_id)
    event.approved = True
    event.approved_by = current_user.id
    event.approved_at = arrow.now('Asia/Bangkok').datetime
    db.session.add(event)
    db.session.commit()
    flash(u'อนุมัติการจองห้องเรียบร้อยแล้ว', 'success')
    return redirect(url_for('room.index'))


@room.route('/events/edit/<int:event_id>', methods=['POST', 'GET'])
@login_required
def edit_detail(event_id):
    new_events = []
    event = RoomEvent.query.get(event_id)
    master_id = event.master_id or event.id
    old_booking = event.booking
    old_start = arrow.get(event.start, 'Asia/Bangkok').datetime
    old_end = arrow.get(event.end, 'Asia/Bangkok').datetime
    old_food_request = (
        event.is_refreshment,
        event.refreshment,
        event.snack,
        event.lunch,
        event.refreshment_detail,
        event.cost_center_id,
        event.iocode_id,
        event.product_code_id,
    )
    old_additional_needs = event.note
    old_repeat_end = arrow.get(event.repeat_end, 'Asia/Bangkok').date() if event.repeat_end else None
    repeat_end = arrow.get(event.repeat_end, 'Asia/Bangkok').date() if event.repeat_end else None
    complaints = ComplaintRecord.query.filter(ComplaintRecord.topic.has(ComplaintTopic.code.in_(['room', 'runied'])),
                                              or_(ComplaintRecord.status.has(ComplaintStatus.code != 'completed'),
                                                  ComplaintRecord.status == None),
                                              or_(ComplaintRecord.room_id == event.room_id,
                                                  ComplaintRecord.procurement_location_id == event.room_id)).all()
    form = RoomEventForm(obj=event)
    start = localtz.localize(event.datetime.lower)
    end = localtz.localize(event.datetime.upper)
    if form.validate_on_submit():
        start = arrow.get(form.start.data, 'Asia/Bangkok')
        end = arrow.get(form.end.data, 'Asia/Bangkok')
        event_start = arrow.get(form.start.data, 'Asia/Bangkok').datetime
        event_end = arrow.get(form.end.data, 'Asia/Bangkok').datetime
        selected_rooms = _lock_rooms(_selected_rooms(event.room))
        overlaps = get_room_set_overlaps(selected_rooms, event_start, event_end, event_id)
        if overlaps:
            flash('ไม่สามารถจองได้ ห้องที่ไม่ว่าง: {}'.format(_room_names(overlaps)), 'danger')
            return redirect(url_for('room.edit_detail', event_id=event_id))

        form.populate_obj(event)
        repeat_end = arrow.get(form.repeat_end.data, 'Asia/Bangkok').date() if form.repeat_end.data else None
        event.datetime = DateTimeRange(lower=event_start, upper=event_end, bounds='[)')
        event.start = event_start
        event.end = event_end
        event.updated_at = arrow.now('Asia/Bangkok').datetime
        event.updated_by = current_user.id
        schedule_changed = event_start != old_start or event_end != old_end
        food_request_changed = old_food_request != (
            event.is_refreshment,
            event.refreshment,
            event.snack,
            event.lunch,
            event.refreshment_detail,
            event.cost_center_id,
            event.iocode_id,
            event.product_code_id,
        )
        additional_needs_changed = event.note != old_additional_needs
        if not form.is_refreshment.data:
            event.refreshment = 0
            event.refreshment_detail = None
            event.snack = False
            event.lunch = False
            event.cost_center_id = None
            event.iocode_id = None
            event.product_code_id = None
        _set_event_rooms(event, selected_rooms)

        if not form.is_repeat_booking.data:
            event.booking = None
            event.repeat_end = None
        else:
            event.booking = form.booking.data
            event.repeat_end = repeat_end

        if request.form.getlist('groups'):
            for group_id in request.form.getlist('groups'):
                group = StaffGroupDetail.query.get(group_id)
                for g in group.group_members:
                    event.participants.append(g.staff)
        db.session.add(event)
        if (form.is_repeat_booking.data and form.booking.data and form.repeat_end.data) and ((form.booking.data != old_booking) or (repeat_end != old_repeat_end) or (event_start != old_start)
            or (event_end != old_end)):
            db.session.commit()
            day = 7 if form.booking.data == 'ทุกสัปดาห์' else 1
            current_start = start.shift(days=day)
            current_end = end.shift(days=day)
            while (current_start.date() <= repeat_end and current_end.date() <= repeat_end):
                if form.booking.data == 'ทุกวัน (ไม่รวมเสาร์-อาทิตย์)':
                    if calendar.weekday(current_start.year, current_start.month, current_start.day) < 5:
                        current_startdatetime = current_start.datetime
                        current_enddatetime = current_end.datetime
                        event_overlaps = get_room_set_overlaps(selected_rooms, current_startdatetime, current_enddatetime)
                        if not event_overlaps:
                            new_evts = create_event(current_startdatetime, current_enddatetime, repeat_end, master_id,
                                                    selected_rooms, form)
                            new_events.append(new_evts)
                else:
                    current_startdatetime = current_start.datetime
                    current_enddatetime = current_end.datetime
                    event_overlaps = get_room_set_overlaps(selected_rooms, current_startdatetime, current_enddatetime)
                    if not event_overlaps:
                        new_evts = create_event(current_startdatetime, current_enddatetime, repeat_end, master_id,
                                                selected_rooms, form)
                        new_events.append(new_evts)
                current_start = current_start.shift(days=day)
                current_end = current_end.shift(days=day)
        else:
            db.session.commit()

        if schedule_changed and event.participants and event.notify_participants:
            participant_emails = [f'{account.email}@mahidol.ac.th' for account in event.participants]
            title = f'แจ้งแก้ไขการนัดหมาย{event.category}'
            message = f'ท่านได้รับเชิญให้เข้าร่วม {event.title}'
            message += f' เวลา {event_start.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - {event_end.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}'
            message += f' ณ ห้อง {_room_names(selected_rooms)} {event.room.location}'
            message += f'\n\nขอความอนุเคราะห์เข้าร่วมในวันและเวลาดังกล่าว'
            if not current_app.debug:
                send_mail(
                    participant_emails,
                    title,
                    message,
                    attachments=_build_room_event_attachment(event),
                )
            else:
                print(message)

        msg = (f'{event.creator.fullname} ได้แก้ไขการจองห้อง {_room_names(selected_rooms)} สำหรับ {event.title} '
                   f'เวลา {event_start.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - '
                   f'{event_end.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}.')
        if event.is_refreshment:
            msg += f'\nขอรับ{_refreshment_types(event)} จำนวน {event.refreshment} ชุด'
        if event.refreshment_detail:
            msg += f'\nข้อมูลเพิ่มเติมคือ {event.refreshment_detail}'
        if event.note:
            msg += f'\nมีความต้องการเพิ่มเติมคือ {event.note}'

        if not current_app.debug:
            coordinators = []
            for booked_room in selected_rooms:
                if booked_room.coordinator:
                    coordinators.append(booked_room.coordinator)
                coordinators.extend(booked_room.coordinators)
            sent_ids = set()
            for coord in coordinators:
                if coord and coord.line_id and coord.id not in sent_ids:
                    try:
                        line_bot_api.push_message(to=coord.line_id, messages=TextSendMessage(text=msg))
                        sent_ids.add(coord.id)
                    except LineBotApiError:
                        pass

            if food_request_changed or additional_needs_changed:
                coordinator_emails = list(dict.fromkeys(
                    f'{coord.email}@mahidol.ac.th'
                    for coord in coordinators
                    if coord and coord.email
                ))
                if coordinator_emails:
                    send_mail(coordinator_emails, f'แจ้งแก้ไขรายละเอียดการจองห้อง {event.title}', msg)
        else:
            print(msg, event.room.coordinator)

        if new_events and new_events[0].participants and new_events[0].notify_participants:
            new_event_times = ', '.join(
                f"{arrow.get(new_event.start, 'Asia/Bangkok').datetime.astimezone(localtz).strftime('%d/%m/%Y %H:%M')} - "
                f"{arrow.get(new_event.end, 'Asia/Bangkok').datetime.astimezone(localtz).strftime('%d/%m/%Y %H:%M')}"
                for new_event in new_events
            )
            participant_emails = [f'{account.email}@mahidol.ac.th' for account in new_events[0].participants]
            msg = (
                f'{new_events[0].creator.fullname} ได้จองห้อง {new_events[0].room.number} สำหรับ {new_events[0].title} '
                f'เวลา {new_event_times}.'
            )
            if new_events[0].is_refreshment:
                msg += f'\nขอรับ{_refreshment_types(new_events[0])} จำนวน {new_events[0].refreshment} ชุด'
            if new_events[0].refreshment_detail:
                msg += f'\nข้อมูลเพิ่มเติมคือ {new_events[0].refreshment_detail}'
            if new_events[0].note:
                msg += f'\nมีความต้องการเพิ่มเติมคือ {new_events[0].note}'
            title = f'แจ้งนัดหมาย{new_events[0].category}'
            message = f'ท่านได้รับเชิญให้เข้าร่วม {new_events[0].title}'
            message += f' เวลา {new_event_times}'
            message += f' ณ ห้อง {new_events[0].room.number} {new_events[0].room.location}'
            message += f'\n\nขอความอนุเคราะห์เข้าร่วมในวันและเวลาดังกล่าว'
            if not current_app.debug:
                if new_events[0].is_refreshment or new_events[0].note:
                    for coord in new_events[0].room.coordinators:
                            try:
                                line_bot_api.push_message(to=coord.line_id, messages=TextSendMessage(text=msg))
                            except LineBotApiError:
                                pass
                send_mail(participant_emails, title, message, attachments=_build_room_event_attachment(new_events[0]))
            else:
                print(msg, [coord.line_id for coord in new_events[0].room.coordinators], new_events[0].refreshment)
                print(message, participant_emails)


        flash(u'อัพเดตรายการเรียบร้อย', 'success')
        return redirect(url_for('room.show_event_detail', event_id=event_id))
    else:
        for field, error in form.errors.items():
            flash(f'{field}: {error}', 'danger')
    return render_template('scheduler/reserve_form.html', event=event, form=form, room=event.room,
                           start=start, end=end, complaints=complaints, repeat_end=repeat_end)


@room.route('/events/participant_list/edit/<int:event_id>', methods=['GET', 'POST'])
@login_required
def edit_participant_list(event_id):
    event = RoomEvent.query.get(event_id)
    form = RoomParticipantListForm(obj=event)
    if form.validate_on_submit():
        form.populate_obj(event)
        if (form.cost_center.data and form.iocode.data and form.product_code.data):
            db.session.add(event)
            db.session.commit()
            flash('อัปเดตข้อมูลสำเร็จ', 'success')
            resp = make_response()
            resp.headers['HX-Refresh'] = 'true'
        else:
            flash('กรุณากรอกข้อมูลให้ครบถ้วน', 'danger')
            resp = make_response(render_template('scheduler/modals/edit_participant_list_modal.html',
                                                 form=form, event_id=event_id))
            resp.headers['HX-Trigger'] = 'closeModal'
        return resp
    return render_template('scheduler/modals/edit_participant_list_modal.html', form=form,
                           event_id=event_id)


@room.route('/list', methods=['POST', 'GET'])
@login_required
def room_list():
    if request.method == 'GET':
        rooms = RoomResource.query.all()
    else:
        room_number = request.form.get('room_number', None)
        users = request.form.get('users', 0)
        if room_number:
            rooms = RoomResource.query.filter(RoomResource.number.like('%{}%'.format(room_number)))
        else:
            rooms = []
        if request.headers.get('HX-Request') == 'true':
            if rooms:
                return render_template('scheduler/partials/room_list.html', rooms=rooms)
            else:
                return ''

    return render_template('scheduler/room_list.html', rooms=rooms)


@room.route('/rooms')
@login_required
def room_directory():
    return render_template(
        'scheduler/room_directory.html',
        room_types=RoomType.query.order_by(RoomType.type).all(),
    )


@room.route('/api/room-directory')
@login_required
def get_room_directory():
    """Return all rooms using the DataTables server-side response format."""
    draw = request.args.get('draw', type=int, default=0)
    start = max(request.args.get('start', type=int, default=0), 0)
    length = min(max(request.args.get('length', type=int, default=10), 1), 100)
    search = (request.args.get('search[value]') or '').strip()
    room_type_id = request.args.get('room_type_id', type=int)

    query = RoomResource.query.options(
        selectinload(RoomResource.availability),
        selectinload(RoomResource.type),
        selectinload(RoomResource.conjoined_rooms_forward),
        selectinload(RoomResource.conjoined_rooms_reverse),
    )
    records_total = RoomResource.query.count()
    if room_type_id:
        query = query.filter(RoomResource.type_id == room_type_id)
    if search:
        pattern = '%{}%'.format(search)
        query = query.outerjoin(RoomAvailability).outerjoin(RoomType).filter(or_(
            RoomResource.number.ilike(pattern),
            RoomResource.location.ilike(pattern),
            RoomResource.floor.ilike(pattern),
            RoomResource.desc.ilike(pattern),
            RoomAvailability.availability.ilike(pattern),
            RoomType.type.ilike(pattern),
        ))
    records_filtered = query.count()

    order_columns = {
        0: RoomResource.number,
        1: RoomResource.location,
        2: RoomResource.floor,
        3: RoomResource.occupancy,
        4: RoomType.type,
        5: RoomAvailability.availability,
    }
    order_index = request.args.get('order[0][column]', type=int, default=0)
    order_direction = request.args.get('order[0][dir]', default='asc')
    order_column = order_columns.get(order_index, RoomResource.number)
    if order_index in (4, 5) and not search:
        query = query.outerjoin(RoomType if order_index == 4 else RoomAvailability)
    query = query.order_by(
        order_column.desc() if order_direction == 'desc' else order_column.asc(),
        RoomResource.location.asc(),
        RoomResource.id.asc(),
    )

    rooms = query.offset(start).limit(length).all()
    return jsonify({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': [{
            'number': listed_room.number or '',
            'location': listed_room.location or '',
            'floor': listed_room.floor or '',
            'occupancy': listed_room.occupancy,
            'room_type': listed_room.type.type if listed_room.type else '',
            'availability': (
                listed_room.availability.availability if listed_room.availability else ''
            ),
            'business_hours': '{} - {}'.format(
                listed_room.business_hour_start.strftime('%H:%M')
                if listed_room.business_hour_start else '-',
                listed_room.business_hour_end.strftime('%H:%M')
                if listed_room.business_hour_end else '-',
            ),
            'conjoined_rooms': ', '.join(
                conjoined.number for conjoined in listed_room.conjoined_rooms
            ),
            'reserve_url': url_for('room.room_reserve', room_id=listed_room.id),
        } for listed_room in rooms],
    })


@room.route('/admin/rooms')
@login_required
@admin_permission.require(http_exception=403)
def admin_room_list():
    return render_template('scheduler/admin_room_list.html')


@room.route('/admin/rooms/<int:room_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_permission.require(http_exception=403)
def edit_admin_room(room_id):
    managed_room = RoomResource.query.get_or_404(room_id)
    form = RoomAdminForm(obj=managed_room)
    if request.method == 'GET':
        form.conjoined_rooms.data = managed_room.conjoined_rooms

    if form.validate_on_submit():
        selected_conjoined_rooms = [
            selected_room for selected_room in form.conjoined_rooms.data
            if selected_room.id != managed_room.id
        ]
        has_custom_error = False
        if len(selected_conjoined_rooms) != len(form.conjoined_rooms.data):
            form.conjoined_rooms.errors.append('ไม่สามารถเชื่อมห้องเข้ากับตัวเองได้')
            has_custom_error = True
        if (form.business_hour_start.data and form.business_hour_end.data
                and form.business_hour_start.data >= form.business_hour_end.data):
            form.business_hour_end.errors.append('เวลาปิดต้องอยู่หลังเวลาเปิด')
            has_custom_error = True
        if not has_custom_error:
            managed_room.number = form.number.data.strip()
            managed_room.location = form.location.data.strip()
            managed_room.floor = form.floor.data.strip() if form.floor.data else None
            managed_room.occupancy = form.occupancy.data
            managed_room.desc = form.desc.data
            managed_room.business_hour_start = form.business_hour_start.data
            managed_room.business_hour_end = form.business_hour_end.data
            managed_room.availability = form.availability.data
            managed_room.type = form.type.data
            managed_room.coordinators = form.coordinators.data

            db.session.execute(room_conjoined_assoc.delete().where(or_(
                room_conjoined_assoc.c.room_id == managed_room.id,
                room_conjoined_assoc.c.conjoined_room_id == managed_room.id,
            )))
            for conjoined_room in selected_conjoined_rooms:
                first_id, second_id = sorted((managed_room.id, conjoined_room.id))
                db.session.execute(room_conjoined_assoc.insert().values(
                    room_id=first_id,
                    conjoined_room_id=second_id,
                ))
            db.session.commit()
            flash('แก้ไขข้อมูลห้องเรียบร้อยแล้ว', 'success')
            return redirect(url_for('room.admin_room_list'))

    return render_template(
        'scheduler/admin_room_edit.html',
        form=form,
        room=managed_room,
    )


@room.route('/api/admin/rooms')
@login_required
@admin_permission.require(http_exception=403)
def get_admin_rooms():
    """Return rooms using the DataTables server-side response format."""
    draw = request.args.get('draw', type=int, default=0)
    start = max(request.args.get('start', type=int, default=0), 0)
    length = request.args.get('length', type=int, default=10)
    length = min(max(length, 1), 100)
    search = (request.args.get('search[value]') or '').strip()

    query = RoomResource.query.options(
        selectinload(RoomResource.availability),
        selectinload(RoomResource.type),
        selectinload(RoomResource.conjoined_rooms_forward),
        selectinload(RoomResource.conjoined_rooms_reverse),
    )
    records_total = RoomResource.query.count()

    if search:
        pattern = '%{}%'.format(search)
        query = query.outerjoin(RoomAvailability).outerjoin(RoomType).filter(or_(
            RoomResource.number.ilike(pattern),
            RoomResource.location.ilike(pattern),
            RoomResource.floor.ilike(pattern),
            RoomResource.desc.ilike(pattern),
            RoomAvailability.availability.ilike(pattern),
            RoomType.type.ilike(pattern),
        ))

    records_filtered = query.count()
    order_columns = {
        0: RoomResource.id,
        1: RoomResource.number,
        2: RoomResource.location,
        3: RoomResource.floor,
        4: RoomResource.occupancy,
        5: RoomType.type,
        6: RoomAvailability.availability,
    }
    order_index = request.args.get('order[0][column]', type=int, default=1)
    order_direction = request.args.get('order[0][dir]', default='asc')
    order_column = order_columns.get(order_index, RoomResource.number)
    if order_index in (5, 6) and not search:
        query = query.outerjoin(
            RoomType if order_index == 5 else RoomAvailability
        )
    query = query.order_by(
        order_column.desc() if order_direction == 'desc' else order_column.asc(),
        RoomResource.id.asc(),
    )

    rooms = query.offset(start).limit(length).all()
    data = []
    for listed_room in rooms:
        data.append({
            'id': listed_room.id,
            'number': listed_room.number or '',
            'location': listed_room.location or '',
            'floor': listed_room.floor or '',
            'occupancy': listed_room.occupancy,
            'room_type': listed_room.type.type if listed_room.type else '',
            'availability': (
                listed_room.availability.availability if listed_room.availability else ''
            ),
            'business_hours': '{} - {}'.format(
                listed_room.business_hour_start.strftime('%H:%M')
                if listed_room.business_hour_start else '-',
                listed_room.business_hour_end.strftime('%H:%M')
                if listed_room.business_hour_end else '-',
            ),
            'conjoined_rooms': ', '.join(
                conjoined.number for conjoined in listed_room.conjoined_rooms
            ),
            'edit_url': url_for('room.edit_admin_room', room_id=listed_room.id),
        })

    return jsonify({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data,
    })


@room.route('/reserve/<room_id>', methods=['GET', 'POST'])
@login_required
def room_reserve(room_id):
    form = RoomEventForm()
    start = None
    end = None
    default_return_url = url_for('room.index')
    if request.method == 'POST':
        return_url = request.form.get('next')
    else:
        return_url = request.args.get('next') or request.referrer
    if (not return_url or not is_safe_url(return_url)
            or return_url.rstrip('/') == request.url.rstrip('/')):
        return_url = default_return_url
    if request.method == 'GET':
        _prefill_room_reserve_form(form)
        start = form.start.data
        end = form.end.data
    room = RoomResource.query.get(room_id)
    complaints = ComplaintRecord.query.filter(ComplaintRecord.topic.has(ComplaintTopic.code.in_(['room', 'runied'])),
                                              or_(ComplaintRecord.status.has(ComplaintStatus.code!='completed'),
                                                  ComplaintRecord.status==None),
                                              or_(ComplaintRecord.room_id==room_id, ComplaintRecord.procurement_location_id==room_id)).all()
    if form.validate_on_submit():
        new_event = RoomEvent()
        if form.start.data:
            start = arrow.get(form.start.data, 'Asia/Bangkok')
            startdatetime = arrow.get(form.start.data, 'Asia/Bangkok').datetime
        else:
            start = None
            startdatetime = None

        if form.end.data:
            end = arrow.get(form.end.data, 'Asia/Bangkok')
            enddatetime = arrow.get(form.end.data, 'Asia/Bangkok').datetime
        else:
            end = None
            enddatetime = None

        if room_id and startdatetime and enddatetime:
            selected_rooms = _lock_rooms(_selected_rooms(room))
            overlaps = get_room_set_overlaps(selected_rooms, startdatetime, enddatetime)
            if overlaps:
                flash('ไม่สามารถจองได้ ห้องที่ไม่ว่าง: {}'.format(_room_names(overlaps)), 'danger')
                return render_template(
                    'scheduler/reserve_form.html',
                    room=room,
                    complaints=complaints,
                    form=form,
                    start=start,
                    end=end,
                    return_url=return_url,
                )

            form.populate_obj(new_event)
            repeat_end = arrow.get(form.repeat_end.data, 'Asia/Bangkok').date() if form.repeat_end.data else None
            new_event.datetime = DateTimeRange(lower=startdatetime, upper=enddatetime, bounds='[)')
            new_event.start = startdatetime
            new_event.end = enddatetime
            new_event.created_at = arrow.now('Asia/Bangkok').datetime
            new_event.creator = current_user
            if not form.is_refreshment.data:
                new_event.refreshment = 0
                new_event.refreshment_detail = None
                new_event.snack = False
                new_event.lunch = False
                new_event.cost_center_id = None
                new_event.iocode_id = None
                new_event.product_code_id = None
            _set_event_rooms(new_event, selected_rooms)

            if not form.is_repeat_booking.data:
                new_event.booking = None
                new_event.repeat_end = None
            else:
                new_event.booking = form.booking.data
                new_event.repeat_end = repeat_end

            if request.form.getlist('groups'):
                for group_id in request.form.getlist('groups'):
                    group = StaffGroupDetail.query.get(group_id)
                    for g in group.group_members:
                        new_event.participants.append(g.staff)
            db.session.add(new_event)

            if form.is_repeat_booking.data and form.booking.data and form.repeat_end.data:
                db.session.commit()
                day = 7 if form.booking.data == 'ทุกสัปดาห์' else 1
                current_start = start.shift(days=day)
                current_end = end.shift(days=day)
                while (current_start.date() <= repeat_end and current_end.date() <= repeat_end):
                    if form.booking.data == 'ทุกวัน (ไม่รวมเสาร์-อาทิตย์)':
                        if calendar.weekday(current_start.year, current_start.month, current_start.day) < 5:
                            current_startdatetime = current_start.datetime
                            current_enddatetime = current_end.datetime
                            event_overlaps = get_room_set_overlaps(selected_rooms, current_startdatetime, current_enddatetime)
                            if not event_overlaps:
                                create_event(current_startdatetime, current_enddatetime, repeat_end, new_event.id,
                                             selected_rooms, form)
                    else:
                        current_startdatetime = current_start.datetime
                        current_enddatetime = current_end.datetime
                        event_overlaps = get_room_set_overlaps(selected_rooms, current_startdatetime, current_enddatetime)
                        if not event_overlaps:
                            create_event(current_startdatetime, current_enddatetime, repeat_end, new_event.id, selected_rooms,
                                         form)
                    current_start = current_start.shift(days=day)
                    current_end = current_end.shift(days=day)
            else:
                db.session.commit()

            if new_event.secondary:
                event_times = ', '.join(
                    f"{arrow.get(other_event.start, 'Asia/Bangkok').datetime.astimezone(localtz).strftime('%d/%m/%Y %H:%M')} - "
                    f"{arrow.get(other_event.end, 'Asia/Bangkok').datetime.astimezone(localtz).strftime('%d/%m/%Y %H:%M')}"
                    for other_event in new_event.secondary
                    )
            else:
                event_times = None

            if new_event.participants and new_event.notify_participants:
                participant_emails = [f'{account.email}@mahidol.ac.th' for account in new_event.participants]
                title = f'แจ้งนัดหมาย{new_event.category}'
                message = f'ท่านได้รับเชิญให้เข้าร่วม {new_event.title}'
                if event_times:
                    message += f' เวลา {startdatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - {enddatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}, {event_times}'
                else:
                    message += f' เวลา {startdatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - {enddatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}'
                message += f' ณ ห้อง {_room_names(selected_rooms)} {room.location}'
                message += f'\n\nขอความอนุเคราะห์เข้าร่วมในวันและเวลาดังกล่าว'
                if not current_app.debug:
                    send_mail(
                        participant_emails,
                        title,
                        message,
                        attachments=_build_room_event_attachment(new_event),
                    )
                else:
                    print(message)
            if event_times:
                msg = (f'{new_event.creator.fullname} ได้จองห้อง {_room_names(selected_rooms)} สำหรับ {new_event.title} '
                       f'เวลา {startdatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - {enddatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}, {event_times}.'
                       )
            else:
                msg = (f'{new_event.creator.fullname} ได้จองห้อง {_room_names(selected_rooms)} สำหรับ {new_event.title} '
                       f'เวลา {startdatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")} - {enddatetime.astimezone(localtz).strftime("%d/%m/%Y %H:%M")}.'
                       )
            if new_event.is_refreshment:
                msg += f'\nขอรับ{_refreshment_types(new_event)} จำนวน {new_event.refreshment} ชุด'
            if new_event.refreshment_detail:
                msg += f'\nข้อมูลเพิ่มเติมคือ {new_event.refreshment_detail}'
            if new_event.note:
                msg += f'\nมีความต้องการเพิ่มเติมคือ {new_event.note}'
            if not current_app.debug:
                if new_event.is_refreshment or new_event.note:
                    coordinators = {
                        coord.id: coord
                        for booked_room in selected_rooms
                        for coord in booked_room.coordinators
                    }
                    for coord in coordinators.values():
                        try:
                            line_bot_api.push_message(to=coord.line_id, messages=TextSendMessage(text=msg))
                        except LineBotApiError:
                            pass
            else:
                print(msg, room.coordinators, new_event.refreshment, new_event.note)
            flash(u'บันทึกการจองห้องเรียบร้อยแล้ว', 'success')
            return redirect(url_for('room.show_event_detail', event_id=new_event.id))
    else:
        for field, error in form.errors.items():
            flash(f'{field}: {error}', 'danger')

    if room:
        return render_template('scheduler/reserve_form.html',
                               room=room, complaints=complaints, form=form, start=start, end=end,
                               return_url=return_url)
    else:
        flash('Room not found.', 'danger')


@room.route('/api/admin/events')
@login_required
def get_room_event_list():
    room_query = request.args.get('query', 'all')
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    query = RoomEvent.query.order_by(RoomEvent.start.desc())
    # search filter
    search = request.args.get('search[value]')
    room = RoomResource.query.filter_by(number=search).first()
    if room_query == 'some':
        query = query.join(RoomResource).join(room_coordinator_assoc).join(StaffAccount).filter_by(email=current_user.email)
    if search:
        room_filters = [RoomEvent.title.like(f'%{search}%')]
        if room:
            room_filters.extend([
                RoomEvent.room_id == room.id,
                RoomEvent.rooms.any(RoomResource.id == room.id),
            ])
        query = query.filter(db.or_(*room_filters))
    total_filtered = query.count()
    query = query.offset(start).limit(length)

    return {
        'data': [d.to_dict() for d in query],
        'recordsFiltered': total_filtered,
        'recordsTotal': RoomEvent.query.count(),
        'draw': request.args.get('draw', type=int),
    }


@room.route('/coordinators')
@login_required
def room_event_list():
    today = datetime.today()
    enddate = today + timedelta(days=7)
    _daterange = DateTimeRange(lower=today, upper=enddate, bounds='[)')
    managed_room_ids = [managed_room.id for managed_room in current_user.rooms]
    query = (
        RoomEvent.query
        .filter(RoomEvent.datetime.op('&&')(_daterange))
        .filter(RoomEvent.cancelled_at.is_(None))
        .filter(or_(
            RoomEvent.room_id.in_(managed_room_ids),
            RoomEvent.rooms.any(RoomResource.id.in_(managed_room_ids)),
        ))
    )
    for event in query:
        if event.is_refreshment or event.note:
            if event.is_refreshment and event.note:
                message = (
                    f'ห้อง{event.room} เวลา{event.start.astimezone(pytz.timezone("Asia/Bangkok")).strftime("%d/%m %H:%M")} '
                    f'ขอรับ{_refreshment_types(event)} จำนวน {event.refreshment} ชุด'
                )
                if event.refreshment_detail:
                    message += f' ข้อมูลเพิ่มเติมคือ {event.refreshment_detail}'
                message += f' มีความต้องการเพิ่มเติมคือ {event.note}'
            if event.is_refreshment and not event.note:
                message = (
                    f'ห้อง{event.room} เวลา{event.start.astimezone(pytz.timezone("Asia/Bangkok")).strftime("%d/%m %H:%M")} '
                    f'ขอรับ{_refreshment_types(event)} จำนวน {event.refreshment} ชุด'
                )
                if event.refreshment_detail:
                    message += f' ข้อมูลเพิ่มเติมคือ {event.refreshment_detail}'
            if not event.is_refreshment and event.note:
                message = (
                    f'ห้อง{event.room} เวลา{event.start.astimezone(pytz.timezone("Asia/Bangkok")).strftime("%d/%m %H:%M")} '
                    f'มีความต้องการเพิ่มเติมคือ {event.note}'
                )
            flash(message, 'warning')
    return render_template('scheduler/room_event_list.html')


@room.route('/coordinators/remove/<int:room_id>', methods=['DELETE'])
@login_required
def remove_coordinated_room(room_id):
    room = RoomResource.query.get(room_id)
    current_user.rooms.remove(room)
    db.session.add(current_user)
    db.session.commit()
    resp = make_response()
    resp.headers['HX-Refresh'] = 'true'
    return resp


def get_overlaps(room_id, start, end, session_id=None, session_attr=None, no_cancellation=True):
    query = RoomEvent.query.filter(or_(
        RoomEvent.room_id == room_id,
        RoomEvent.rooms.any(RoomResource.id == room_id),
    ))
    events = set()
    for evt in query.filter(RoomEvent.datetime.op('&&')(DateTimeRange(lower=start, upper=end, bounds='[)'))):
        events.add(evt)
    if no_cancellation:
        return set([e for e in events if e.cancelled_at is None])
    return events


@room.route('/api/room-availability')
@login_required
def check_room_availability():
    session_attr = request.args.get('session_attr')
    session_id = request.args.get('session_id', type=int)
    room_id = request.args.get('room', type=int)
    conjoined_room_ids = {
        int(value) for value in request.args.get('conjoined_rooms', '').split(',')
        if value.isdigit()
    }
    event_id = request.args.get('event_id', type=int)
    start = request.args.get('start')
    end = request.args.get('end')
    start = dateutil.parser.isoparse(start).astimezone(pytz.timezone('Asia/Bangkok'))
    end = dateutil.parser.isoparse(end).astimezone(pytz.timezone('Asia/Bangkok'))
    if start < end:
        primary_room = RoomResource.query.get(room_id)
        allowed = {room.id: room for room in primary_room.conjoined_rooms}
        rooms = [primary_room] + [allowed[value] for value in sorted(conjoined_room_ids) if value in allowed]
        overlaps_by_room = get_room_set_overlaps(rooms, start, end, event_id)
        overlaps = [
            (booked_room, event)
            for booked_room, events in overlaps_by_room.items()
            for event in events
        ]
    else:
        overlaps = None
    if overlaps:
        temp = (
            '<li class="overlap-item">'
            '<div class="overlap-item-header">'
            '<strong class="overlap-room">ห้อง {}</strong>'
            '<span class="overlap-period">{} {} – {} {}</span>'
            '</div>'
            '<div class="overlap-item-title">{}</div>'
            '</li>'
        )
        template = '<span class="tag is-danger">ห้องไม่ว่าง</span>'
        template += '<ul id="overlaps" hx-swap-oob="true" class="reserve-status-box overlap-list">'
        template += ''.join([temp.format(escape(booked_room.number),
                                         localtz.localize(evt.datetime.lower).strftime('%d/%m/%Y'),
                                         localtz.localize(evt.datetime.lower).strftime('%H:%M'),
                                         localtz.localize(evt.datetime.upper).strftime('%d/%m/%Y'),
                                         localtz.localize(evt.datetime.upper).strftime('%H:%M'),
                                         escape(evt.title)) for booked_room, evt in overlaps])
        template += '</ul>'
    else:
        template = '<span class="tag is-success">ห้องว่าง</span>'
        template += '<ul id="overlaps" hx-swap-oob="true" class="reserve-status-box overlap-list"></ul>'
    resp = make_response(template)
    return resp


@room.route('/api/room-availability/clear')
@login_required
def clear_status():
    template = '<ul id="overlaps" hx-swap-oob="true" class="reserve-status-box overlap-list"></ul>'
    resp = make_response(template)
    return resp


@room.route('/<int:room_id>/scan-qrcode/view', methods=['GET', 'POST'])
def view_feature_after_scan_qrcode_room(room_id):
    room = RoomResource.query.get(room_id)
    return render_template('scheduler/view_feature_after_scan_qrcode_room.html', room=room)
