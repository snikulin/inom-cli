"""Command line interface for the INOM homeowner API."""
import argparse
import html
import json
import math
import re
import sys
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .api import InomClient, InomError
from .plates import normalize_other_plate, normalize_plate, parse_plate

try:
    MOSCOW = ZoneInfo('Europe/Moscow')
except (ZoneInfoNotFoundError, KeyError):
    MOSCOW = timezone(timedelta(hours=3), 'MSK')

TYPES = {'car': 0, 'truck': 1, 'pedestrian': 2, 'taxi': 3, 'foreign': 4,
         'special': 5, 'moto': 6, 'diplo': 7, 'other': 8, 'delivery': 9, 'moped': 10}
ALIASES = [
    ('яндекс еда', 'yandex eda', 'yandex food', 'еда'),
    ('яндекс маркет', 'yandex market', 'яндексмаркет'),
    ('озон', 'ozon'), ('wb', 'вб', 'wildberries', 'вайлдберриз'),
    ('вкусвилл', 'vkusvill'), ('сдэк', 'cdek'), ('самокат', 'samokat'),
]


def parse_date(value):
    raw = value.strip()
    if not raw:
        raise ValueError('Дата не может быть пустой')
    now = datetime.now(MOSCOW)
    lowered = raw.lower()
    if lowered == 'now':
        return now.replace(second=0, microsecond=0)
    if lowered in ('today', 'tomorrow'):
        return datetime.combine(now.date() + timedelta(days=lowered == 'tomorrow'), time.min, MOSCOW)
    for fmt in ('%d.%m.%Y %H:%M', '%d.%m.%Y', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=MOSCOW)
        except ValueError:
            pass
    raise ValueError('Неверная дата: используйте ДД.ММ.ГГГГ [ЧЧ:ММ], YYYY-MM-DD [HH:MM], today, tomorrow или now')


def dates(start=None, end=None, hours=None):
    if end is not None and hours is not None:
        raise ValueError('Укажите --end или --hours, но не оба параметра')
    start_dt = parse_date('now' if start is None else start)
    if end is not None:
        end_dt = parse_date(end)
    else:
        if hours is None:
            hours = 24
        if not math.isfinite(hours) or hours <= 0:
            raise ValueError('--hours должен быть конечным числом больше нуля')
        try:
            end_dt = start_dt + timedelta(hours=hours)
        except OverflowError:
            raise ValueError('Слишком большое значение --hours') from None
    if end_dt.replace(second=0, microsecond=0) <= start_dt.replace(second=0, microsecond=0):
        raise ValueError('Конец пропуска должен быть позже начала')
    return (start_dt.strftime('%d.%m.%Y %H:%M'), end_dt.strftime('%d.%m.%Y %H:%M'))


def norm(value):
    return re.sub(r'[^\w]+', '', str(value).casefold().replace('ё', 'е'))


def entries(obj):
    """Find catalog records in common API response wrappers."""
    if isinstance(obj, list):
        for item in obj:
            yield from entries(item)
    elif isinstance(obj, dict):
        if (any(k in obj for k in ('id', 'key', 'value_id'))
                and any(k in obj for k in ('name', 'title', 'value', 'label'))
                and not any(isinstance(obj.get(c), list) for c in ('data', 'items', 'result'))):
            yield obj
        else:
            for k, v in obj.items():
                if isinstance(v, (list, dict)):
                    yield from entries(v)
                elif isinstance(v, str) and str(k).isdigit():
                    yield {'id': k, 'name': v}


def resolve_catalog(response, query, aliases=False):
    q = norm(query)
    queries = {q}
    if aliases:
        for group in ALIASES:
            if q in {norm(x) for x in group}:
                queries.update(norm(x) for x in group)
    records = list(entries(response))
    for exact in (True, False):
        for rec in records:
            key = next((rec[k] for k in ('id', 'key', 'value_id') if k in rec), None)
            name = next((rec[k] for k in ('name', 'title', 'label', 'value') if k in rec), '')
            name_norm = norm(name)
            if str(key) == str(query) or (name_norm and name_norm in queries):
                return key
            if not exact and len(name_norm) >= 3 and any(
                    len(x) >= 3 and (x in name_norm or name_norm in x) for x in queries):
                return key
    return None


def set_plate(data, plate):
    parsed = parse_plate(plate)
    for k in ('seriaFirst', 'transport_number', 'seriaSecond', 'region', 'car_number', 'car_number_other'):
        data[k] = ''
    if parsed:
        data.update(parsed)
    else:
        data['car_number'] = normalize_other_plate(plate)
        data['car_number_other'] = plate.strip()


def _require_non_empty(value, label):
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f'{label} не может быть пустым')
    return cleaned


def _clean_optional(value, label):
    return None if value is None else _require_non_empty(value, label)


def make_pass(args, client, account_id=None):
    plate = _clean_optional(args.plate, '--plate')
    fio = _clean_optional(args.fio, '--fio')
    delivery = _clean_optional(args.delivery, '--delivery')
    brand = _clean_optional(args.brand, '--brand')
    truck_class = _clean_optional(args.truck_class, '--truck-class')
    kind = args.type.strip().lower() if args.type is not None else None
    if kind is None:
        kind = 'delivery' if delivery else 'car' if plate else 'pedestrian' if fio else None
    if kind is None:
        raise ValueError('Укажите --type или данные --delivery, --plate, --fio')
    try:
        kind = TYPES[kind] if kind in TYPES else int(kind)
    except (ValueError, TypeError):
        raise ValueError('Неизвестный тип пропуска') from None
    if kind not in TYPES.values():
        raise ValueError('Неизвестный тип пропуска')
    start, end = dates(args.start, args.end, args.hours)
    if account_id is None:
        account_id = (client.session or client.authenticate())['account_id']
    data = dict(ticket_type='1', lc_id=account_id, description='', type=str(kind), date_start=start,
                date_end=end, comment=args.comment or '', brand=0, type_truck=0,
                tarif_ticket_id=None, seriaFirst='', transport_number='', seriaSecond='', region='',
                type_visitor=0, car_number='', car_number_other='', fio=fio or '', delivery='',
                value='', status=0, multi=int(args.multi), show_type_transport=False)
    if plate:
        set_plate(data, plate)
    if delivery:
        found = resolve_catalog(client.request('getDeliveryTypes'), delivery, True)
        data['delivery'] = found if found is not None else 0
        data['value'] = '' if found is not None else delivery
    if brand:
        if brand.isascii() and brand.isdigit():
            data['brand'] = int(brand)
        else:
            found = resolve_catalog(client.request('getBrand2', transport_type=0, bool=False), brand)
            if found is None:
                data['comment'] = '; '.join(x for x in (data['comment'], brand) if x)
            else:
                data['brand'] = found
    if truck_class is not None:
        data['type_truck'] = int(truck_class) if truck_class.isascii() and truck_class.isdigit() else truck_class
    elif kind == 5:
        data['type_truck'] = 120
    elif kind == 1 or args.cargo:
        data['type_truck'] = 118
    data['show_type_transport'] = bool(args.cargo)
    return data


def add_dates(p):
    p.add_argument('--start'); p.add_argument('--end'); p.add_argument('--hours', type=float)


class _PassParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):
        # argparse otherwise treats the literal comment "--json" as an option.
        args = list(sys.argv[1:] if args is None else args)
        if '--comment' in self._option_string_actions:
            limit = args.index('--') if '--' in args else len(args)
            for i in range(limit - 1, 0, -1):
                if args[i - 1] == '--comment' and args[i] == '--json':
                    args[i - 1:i + 1] = ['--comment=--json']
        return super().parse_known_args(args, namespace)


def _add_global_options(p, *, suppress=False):
    default = argparse.SUPPRESS if suppress else None
    p.add_argument('--json', action='store_true', default=argparse.SUPPRESS if suppress else False,
                   help='JSON output')
    p.add_argument('--config', metavar='PATH', default=default, help='Путь к файлу настроек JSON')
    p.add_argument('--login', default=default)
    p.add_argument('--pass-entry', default=default)


def parser():
    common = argparse.ArgumentParser(add_help=False)
    _add_global_options(common, suppress=True)
    p = argparse.ArgumentParser(prog='inom', description='Личный кабинет INOM')
    _add_global_options(p)
    p.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    sub = p.add_subparsers(dest='command', required=True)

    def group(name, parser_class=argparse.ArgumentParser):
        command = sub.add_parser(name, parents=[common])
        return command.add_subparsers(dest='operation', required=True, parser_class=parser_class)

    auth = group('auth')
    auth.add_parser('status', parents=[common])
    auth.add_parser('refresh', parents=[common])
    sub.add_parser('profile', parents=[common])
    d = sub.add_parser('dict', parents=[common])
    d.add_argument('kind', choices=['delivery', 'visitor-types', 'transport-types', 'brands', 'trucks'])
    d.add_argument('--type', type=int, choices=[1, 5], default=1)
    passes = group('passes', _PassParser)
    passes.add_parser('list', parents=[common]).add_argument('--page', type=int, default=1)
    passes.add_parser('show', parents=[common]).add_argument('ticket_id')
    create = passes.add_parser('create', parents=[common])
    for opt in ('type', 'delivery', 'plate', 'brand', 'truck-class', 'fio', 'comment'):
        create.add_argument('--' + opt)
    create.add_argument('--cargo', action='store_true')
    create.add_argument('--multi', action='store_true')
    create.add_argument('--dry-run', action='store_true')
    add_dates(create)
    rep = passes.add_parser('repeat', parents=[common])
    rep.add_argument('ticket_id')
    add_dates(rep)
    rep.add_argument('--plate')
    rep.add_argument('--comment')
    rep.add_argument('--dry-run', action='store_true')
    passes.add_parser('cancel', parents=[common]).add_argument('ticket_id')
    visitors = group('visitors')
    for name in ('list', 'quota', 'history'):
        visitors.add_parser(name, parents=[common])
    add = visitors.add_parser('add', parents=[common])
    add.add_argument('--data', required=True, help='JSON object with visitor details')
    visitors.add_parser('remove', parents=[common]).add_argument('guest_id')
    cars = group('cars')
    cars.add_parser('list', parents=[common])
    cars.add_parser('show', parents=[common]).add_argument('car_id')
    cars_history = cars.add_parser('history', parents=[common])
    cars_history.add_argument('car_id', nargs='?')
    cars_history.add_argument('--plate')
    cars_history.add_argument('--from', dest='date_from')
    cars_history.add_argument('--to', dest='date_to')
    cars_history.add_argument('--limit', type=int, default=50)
    bills = group('bills')
    bills.add_parser('list', parents=[common])
    bills.add_parser('detail', parents=[common]).add_argument('bill_id')
    bills.add_parser('payments', parents=[common])
    group('meetings').add_parser('list', parents=[common])
    news = group('news').add_parser('list', parents=[common])
    news.add_argument('--limit', type=int, default=10)
    return p


def _as_bool(value):
    if isinstance(value, str):
        return value.strip().lower() not in ('', '0', 'false', 'no', 'off')
    return bool(value)


def result_data(response, account_id=None):
    if not isinstance(response, dict):
        raise ValueError('Неожиданный ответ API: отсутствуют данные пропуска')
    raw = response.get('data')
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        entry = raw[0]
        if isinstance(entry.get('Visitor'), dict):
            ticket = entry.get('Ticket') if isinstance(entry.get('Ticket'), dict) else {}
            v = entry['Visitor']
            arr = v.get('arrNumber') if isinstance(v.get('arrNumber'), dict) else {}
            return {
                'ticket_type': str('1' if ticket.get('ticket_type') is None else ticket['ticket_type']),
                'lc_id': account_id if ticket.get('lc_id') is None else ticket['lc_id'],
                'description': v.get('description') or '',
                'type': '' if v.get('type') is None else str(v.get('type')),
                'date_start': v.get('date_start') or '',
                'date_end': v.get('date_end') or '',
                'comment': v.get('comment') or '',
                'brand': 0 if v.get('brand') is None else v.get('brand'),
                'type_truck': 0 if v.get('type_truck') is None else v.get('type_truck'),
                'tarif_ticket_id': v.get('tarif_ticket_id'),
                'seriaFirst': arr.get('1') or '',
                'transport_number': arr.get('2') or '',
                'seriaSecond': arr.get('3') or '',
                'region': arr.get('4') or '',
                'type_visitor': 0 if v.get('type_visitor') is None else v.get('type_visitor'),
                'car_number': v.get('car_number') or '',
                'car_number_other': v.get('car_number_other') or '',
                'fio': v.get('fio') or '',
                'delivery': '' if v.get('delivery') is None else v.get('delivery'),
                'value': v.get('value') or '',
                'status': 0,
                'multi': 0 if v.get('multi') is None else v.get('multi'),
                'show_type_transport': _as_bool(v.get('show_type_transport', False)),
            }
        return dict(entry)
    for key in ('data', 'ticket', 'result'):
        candidate = response.get(key)
        if isinstance(candidate, dict):
            if isinstance(candidate.get('data'), dict):
                candidate = candidate['data']
            return dict(candidate)
    raise ValueError('Не удалось получить данные исходного пропуска для повтора')


def _valid_ticket_id(item):
    if isinstance(item, bool):
        return False
    if isinstance(item, int):
        return item != 0
    if isinstance(item, str):
        return item.strip() not in ('', '0')
    return False


def has_ticket_id(value):
    if isinstance(value, list):
        return any(has_ticket_id(item) for item in value)
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ('ticket_id', 'ticket_number', 'number', 'id') and _valid_ticket_id(item):
                return True
            if has_ticket_id(item):
                return True
    return False


def _parse_history_bound(value, *, end_of_day=False):
    dt = parse_date(value)
    if end_of_day:
        raw = value.strip()
        date_only = raw.lower() != 'now' and ':' not in raw
        if date_only:
            return dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt.replace(second=59, microsecond=999999)
    return dt


def _plate_matches(query, candidate):
    if not isinstance(candidate, str):
        return False
    q = normalize_plate(query)
    return bool(q) and q == normalize_plate(candidate)


def _parse_entry_timestamp(date_str, time_str):
    if date_str and time_str:
        combined = f'{date_str} {time_str}'
        for fmt in ('%d.%m.%Y %H:%M:%S', '%d.%m.%Y %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
            try:
                return datetime.strptime(combined, fmt).replace(tzinfo=MOSCOW)
            except ValueError:
                pass
    elif date_str:
        for fmt in ('%d.%m.%Y', '%Y-%m-%d'):
            try:
                return datetime.strptime(date_str, fmt).replace(tzinfo=MOSCOW)
            except ValueError:
                pass
    return None


def _car_view_record(response):
    if not isinstance(response, dict):
        raise ValueError('Неожиданный ответ API: отсутствуют данные автомобиля')
    raw = response.get('data')
    if isinstance(raw, list):
        if not raw:
            return None
        if isinstance(raw[0], dict):
            return raw[0]
    if isinstance(raw, dict):
        return raw
    raise ValueError('Неожиданный ответ API: отсутствуют данные автомобиля')


def _extract_car_list(response):
    raw = response.get('data') if isinstance(response, dict) else response
    if not isinstance(raw, list):
        raise ValueError('Неожиданный ответ API: отсутствуют данные автомобилей')
    return [item for item in raw if isinstance(item, dict)]


def _valid_car_id(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, str):
        return bool(value.strip())
    return False


def _resolve_car_targets(client, car_id, plate):
    if car_id is not None:
        return [(car_id, {})]
    cars = _extract_car_list(client.request('getIndexCars'))
    if plate is not None:
        selected = [c for c in cars if _plate_matches(plate, c.get('number')) and _valid_car_id(c.get('id'))]
        if not selected:
            raise ValueError(f'Автомобиль с номером {plate} не найден')
    else:
        selected = [c for c in cars if _valid_car_id(c.get('id'))]
    targets = []
    seen = set()
    for car in selected:
        key = str(car['id']).strip()
        if key in seen:
            continue
        seen.add(key)
        targets.append((car['id'], car))
    return targets


def _car_history_entries(record, fallback_car, target_id):
    info = record.get('transportInfo') if isinstance(record.get('transportInfo'), dict) else {}
    if _valid_car_id(info.get('id')):
        resolved_id = info['id']
    elif _valid_car_id(fallback_car.get('id')):
        resolved_id = fallback_car['id']
    else:
        resolved_id = target_id
    number = str(info.get('number') or fallback_car.get('number') or '').strip()
    brand = str(info.get('brand') or fallback_car.get('brand') or '').strip()
    model = str(info.get('modelName') or fallback_car.get('modelName') or '').strip()
    car_label = ' '.join(p for p in (brand, model) if p)
    history = record.get('transportEntriesHistory')
    if not isinstance(history, list):
        return
    for item in history:
        if not isinstance(item, dict):
            continue
        date_str = str(item.get('date') or '').strip()
        time_str = str(item.get('time') or '').strip()
        status = str(item.get('status') or '').strip()
        dt = _parse_entry_timestamp(date_str, time_str)
        yield dt, {
            'date': date_str,
            'time': time_str,
            'timestamp': dt.isoformat() if dt is not None else None,
            'status': status,
            'car_id': resolved_id,
            'number': number,
            'car': car_label,
        }


def _cars_history(args, client):
    car_id = _clean_optional(args.car_id, 'car_id')
    plate = _clean_optional(args.plate, '--plate')
    if car_id is not None and plate is not None:
        raise ValueError('Укажите car_id или --plate, но не оба параметра')
    if plate is not None and not normalize_plate(plate):
        raise ValueError('--plate должен содержать буквы или цифры')
    if args.limit < 0:
        raise ValueError('--limit не может быть отрицательным')
    from_dt = _parse_history_bound(args.date_from) if args.date_from is not None else None
    to_dt = _parse_history_bound(args.date_to, end_of_day=True) if args.date_to is not None else None
    if from_dt is not None and to_dt is not None and from_dt > to_dt:
        raise ValueError('Начальная дата (--from) не может быть позже конечной (--to)')

    targets = _resolve_car_targets(client, car_id, plate)
    collected = []
    idx = 0
    for target_id, fallback_car in targets:
        record = _car_view_record(client.request('getViewCars', id=target_id))
        if record is None:
            continue
        for dt, entry in _car_history_entries(record, fallback_car, target_id):
            if from_dt is not None or to_dt is not None:
                if dt is None:
                    continue
                if from_dt is not None and dt < from_dt:
                    continue
                if to_dt is not None and dt > to_dt:
                    continue
            sort_key = (0, -dt.timestamp(), idx) if dt is not None else (1, 0.0, idx)
            collected.append((sort_key, entry))
            idx += 1

    collected.sort(key=lambda pair: pair[0])
    return [entry for _, entry in collected][:args.limit]


def execute(args, client):
    if args.command == 'auth':
        if args.operation == 'refresh':
            client.authenticate(force=True)
        session = client.session
        return {'authenticated': bool(session), 'account_id': session.get('account_id') if session else None,
                'login': session.get('login', client.login) if session else client.login, 'updated_at': session.get('updated_at') if session else None}
    if args.command == 'profile': return client.request('GetProfile')
    if args.command == 'dict':
        action = {'delivery': 'getDeliveryTypes', 'visitor-types': 'getVisitorTypes', 'transport-types': 'getTypesTransport', 'brands': 'getBrand2', 'trucks': 'getTruck'}[args.kind]
        kw = {'transport_type': 0, 'bool': False} if args.kind == 'brands' else {'type': args.type} if args.kind == 'trucks' else {}
        return client.request(action, **kw)
    if args.command == 'passes':
        if args.operation == 'list':
            if args.page < 1: raise ValueError('--page должен быть больше нуля')
            return client.request('TicketsAllNew', page=args.page, type=1, boolListType=False)
        if args.operation in ('show', 'cancel', 'repeat'):
            ticket_id = _require_non_empty(args.ticket_id, 'ticket_id')
        if args.operation == 'show': return client.request('viewRepeatUpdateTicket', ticket_id=ticket_id)
        if args.operation == 'cancel': return client.request('DeleteTicket', ticket_id=ticket_id)
        if args.operation == 'create':
            data = make_pass(args, client)
            if args.dry_run:
                return {'info': {'action': 'CreateTicketPass', 'token': '[REDACTED]', 'account_id': data['lc_id'], 'data': data}}
            response = client.request('CreateTicketPass', data=data)
            # The list may be the only source of the newly assigned identifier.
            if has_ticket_id(response):
                return {'created': response}
            try:
                latest = client.request('TicketsAllNew', page=1, type=1, boolListType=False)
                return {'created': response, 'recent_passes': latest}
            except (InomError, OSError):
                return {'created': response, 'recent_passes': None, 'note': 'Не удалось получить список пропусков после создания'}
        if args.operation == 'repeat':
            start, end = dates(args.start, args.end, args.hours)
            plate = _clean_optional(args.plate, '--plate')
            response = client.request('viewRepeatUpdateTicket', ticket_id=ticket_id)
            account_id = client.session['account_id'] if client.session else None
            data = result_data(response, account_id=account_id)
            data['date_start'], data['date_end'] = start, end
            if plate: set_plate(data, plate)
            if args.comment is not None: data['comment'] = args.comment
            if args.dry_run:
                return {'info': {'action': 'repeatTicket', 'token': '[REDACTED]', 'account_id': account_id, 'data': data, 'ticket_id': ticket_id}}
            return client.request('repeatTicket', data=data, ticket_id=ticket_id)
    if args.command == 'visitors':
        actions = {'list': 'getVisitors', 'quota': 'getAllowVisitors', 'history': 'getHistoryVisitors', 'remove': 'deleteVisitors'}
        if args.operation == 'add':
            try: data = json.loads(args.data)
            except json.JSONDecodeError: raise ValueError('--data должен содержать JSON-объект') from None
            if not isinstance(data, dict): raise ValueError('--data должен содержать JSON-объект')
            client.request('postVisitorsCheckData', data=data)
            return client.request('postVisitorsCreate', data=data)
        if args.operation == 'remove':
            return client.request(actions['remove'], guest_id=_require_non_empty(args.guest_id, 'guest_id'))
        return client.request(actions[args.operation])
    if args.command == 'cars':
        if args.operation == 'show':
            return client.request('getViewCars', id=_require_non_empty(args.car_id, 'car_id'))
        if args.operation == 'history':
            return _cars_history(args, client)
        return client.request('getIndexCars')
    if args.command == 'bills':
        if args.operation == 'detail':
            return client.request('GetBillDetail', bill_id=_require_non_empty(args.bill_id, 'bill_id'))
        if args.operation == 'payments': return client.request('GetPayments1')
        return client.request('Bills')
    if args.command == 'meetings': return client.request('GetMeetingsNew')
    if args.command == 'news':
        if args.limit < 0: raise ValueError('--limit не может быть отрицательным')
        result = client.request('GetData')
        def find_news(value):
            if isinstance(value, dict):
                for key, val in value.items():
                    if key.lower() in ('news', 'novosti'):
                        if isinstance(val, list):
                            return val[:args.limit]
                        if isinstance(val, dict) and isinstance(val.get('data'), list):
                            return val['data'][:args.limit]
                for val in value.values():
                    found = find_news(val)
                    if found is not None: return found
            return None
        found = find_news(result)
        if found is None: raise ValueError('В ответе GetData не найден список новостей')
        cleaned = []
        for item in found:
            if isinstance(item, dict):
                copy = dict(item)
                for k in ('Header', 'Intro', 'Text'):
                    if isinstance(copy.get(k), str):
                        copy[k] = html.unescape(copy[k])
                cleaned.append(copy)
            else:
                cleaned.append(item)
        return cleaned


def display(value, as_json=False):
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    elif isinstance(value, dict):
        for key, val in value.items():
            if isinstance(val, (dict, list)):
                print(f'{key}:'); print(json.dumps(val, ensure_ascii=False, indent=2))
            else: print(f'{key}: {val}')
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2) if isinstance(value, list) else value)


def _run(argv):
    args = parser().parse_args(argv)
    kwargs = {}
    if args.config is not None: kwargs['config_path'] = args.config
    if args.login is not None: kwargs['login'] = args.login
    if args.pass_entry is not None: kwargs['pass_entry'] = args.pass_entry
    client = InomClient(**kwargs)
    display(execute(args, client), args.json)


def main(argv=None):
    try:
        try:
            _run(argv)
        finally:
            # Flush even when argparse exits for --help or --version.
            try:
                sys.stdout.flush()
            except BrokenPipeError:
                # Prevent a second flush at interpreter shutdown (exit code 120).
                sys.stdout.close()
                raise
        return 0
    except BrokenPipeError:
        return 0
    except (ValueError, OSError, RuntimeError, InomError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        return 1

if __name__ == '__main__':
    sys.exit(main())
