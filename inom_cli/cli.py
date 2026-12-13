"""Command line interface for the INOM homeowner API."""
import argparse
import html
import json
import re
import sys
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .api import InomClient, InomError
from .plates import parse_plate, normalize_plate

MOSCOW = ZoneInfo('Europe/Moscow')
TYPES = {'car': 0, 'truck': 1, 'pedestrian': 2, 'taxi': 3, 'foreign': 4,
         'special': 5, 'moto': 6, 'diplo': 7, 'other': 8, 'delivery': 9, 'moped': 10}
ALIASES = [
    ('яндекс еда', 'yandex eda', 'yandex food', 'еда'),
    ('яндекс маркет', 'yandex market', 'яндексмаркет'),
    ('озон', 'ozon'), ('wb', 'вб', 'wildberries', 'вайлдберриз'),
    ('вкусвилл', 'vkusvill'), ('сдэк', 'cdek'), ('самокат', 'samokat'),
]


def parse_date(value):
    now = datetime.now(MOSCOW)
    lowered = value.strip().lower()
    if lowered == 'now':
        return now.replace(second=0, microsecond=0)
    if lowered in ('today', 'tomorrow'):
        return datetime.combine(now.date() + timedelta(days=lowered == 'tomorrow'), time.min, MOSCOW)
    for fmt in ('%d.%m.%Y %H:%M', '%d.%m.%Y', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=MOSCOW)
        except ValueError:
            pass
    raise ValueError('Неверная дата: используйте ДД.ММ.ГГГГ [ЧЧ:ММ], YYYY-MM-DD [HH:MM], today, tomorrow или now')


def dates(start=None, end=None, hours=None):
    if end is not None and hours is not None:
        raise ValueError('Укажите --end или --hours, но не оба параметра')
    start_dt = parse_date(start or 'now')
    if hours is not None and hours <= 0:
        raise ValueError('--hours должен быть больше нуля')
    end_dt = parse_date(end) if end else start_dt + timedelta(hours=hours if hours is not None else 24)
    if end_dt <= start_dt:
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
        if any(k in obj for k in ('id', 'key', 'value_id')) and any(k in obj for k in ('name', 'title', 'value', 'label')):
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
            if str(key) == str(query) or any(x == name_norm if exact else len(x) >= 3 and (x in name_norm or name_norm in x) for x in queries if name_norm):
                return key
    return None


def set_plate(data, plate):
    parsed = parse_plate(plate)
    for k in ('seriaFirst', 'transport_number', 'seriaSecond', 'region', 'car_number', 'car_number_other'):
        data[k] = ''
    if parsed:
        data.update(parsed)
    else:
        data['car_number'] = normalize_plate(plate)
        data['car_number_other'] = plate.strip()


def make_pass(args, client, account_id):
    kind = args.type
    if kind is None:
        kind = 'delivery' if args.delivery else 'car' if args.plate else 'pedestrian' if args.fio else None
    if kind is None:
        raise ValueError('Укажите --type или данные --delivery, --plate, --fio')
    try:
        kind = TYPES[kind] if kind in TYPES else int(kind)
    except (ValueError, TypeError):
        raise ValueError('Неизвестный тип пропуска') from None
    if kind not in TYPES.values():
        raise ValueError('Неизвестный тип пропуска')
    start, end = dates(args.start, args.end, args.hours)
    data = dict(ticket_type='1', lc_id=account_id, description='', type=str(kind), date_start=start,
                date_end=end, comment=args.comment or '', brand=0, type_truck=0,
                tarif_ticket_id=None, seriaFirst='', transport_number='', seriaSecond='', region='',
                type_visitor=0, car_number='', car_number_other='', fio=args.fio or '', delivery='',
                value='', status=0, multi=int(args.multi), show_type_transport=False)
    if args.plate:
        set_plate(data, args.plate)
    if args.delivery:
        found = resolve_catalog(client.request('getDeliveryTypes'), args.delivery, True)
        data['delivery'] = found if found is not None else 0
        data['value'] = '' if found is not None else args.delivery
    if args.brand:
        if args.brand.isdigit():
            data['brand'] = int(args.brand)
        else:
            found = resolve_catalog(client.request('getBrand2', transport_type=0, bool=False), args.brand)
            if found is None:
                data['comment'] = '; '.join(x for x in (data['comment'], args.brand) if x)
            else:
                data['brand'] = found
    if args.truck_class is not None:
        data['type_truck'] = int(args.truck_class) if args.truck_class.isdigit() else args.truck_class
    elif kind == 1 or args.cargo:
        data['type_truck'] = 118
    elif kind == 5:
        data['type_truck'] = 120
    data['show_type_transport'] = bool(args.cargo)
    return data


def add_dates(p):
    p.add_argument('--start'); p.add_argument('--end'); p.add_argument('--hours', type=float)


def parser():
    p = argparse.ArgumentParser(prog='inom', description='Личный кабинет INOM')
    p.add_argument('--json', action='store_true', help='JSON output')
    p.add_argument('--config', metavar='PATH', help='Путь к файлу настроек JSON')
    p.add_argument('--login'); p.add_argument('--pass-entry')
    sub = p.add_subparsers(dest='command', required=True)
    auth = sub.add_parser('auth').add_subparsers(dest='operation', required=True)
    auth.add_parser('status'); auth.add_parser('refresh')
    sub.add_parser('profile')
    d = sub.add_parser('dict'); d.add_argument('kind', choices=['delivery', 'visitor-types', 'transport-types', 'brands', 'trucks']); d.add_argument('--type', type=int, choices=[1, 5], default=1)
    passes = sub.add_parser('passes').add_subparsers(dest='operation', required=True)
    l = passes.add_parser('list'); l.add_argument('--page', type=int, default=1)
    show = passes.add_parser('show'); show.add_argument('ticket_id')
    create = passes.add_parser('create')
    for opt in ('type', 'delivery', 'plate', 'brand', 'truck-class', 'fio', 'comment'):
        create.add_argument('--' + opt)
    create.add_argument('--cargo', action='store_true'); create.add_argument('--multi', action='store_true'); create.add_argument('--dry-run', action='store_true'); add_dates(create)
    rep = passes.add_parser('repeat'); rep.add_argument('ticket_id'); add_dates(rep); rep.add_argument('--plate'); rep.add_argument('--comment'); rep.add_argument('--dry-run', action='store_true')
    cancel = passes.add_parser('cancel'); cancel.add_argument('ticket_id')
    visitors = sub.add_parser('visitors').add_subparsers(dest='operation', required=True)
    for name in ('list', 'quota', 'history'): visitors.add_parser(name)
    add = visitors.add_parser('add'); add.add_argument('--data', required=True, help='JSON object with visitor details')
    remove = visitors.add_parser('remove'); remove.add_argument('guest_id')
    cars = sub.add_parser('cars').add_subparsers(dest='operation', required=True); cars.add_parser('list')
    bills = sub.add_parser('bills').add_subparsers(dest='operation', required=True)
    bills.add_parser('list')
    bills.add_parser('detail').add_argument('bill_id')
    bills.add_parser('payments')
    meetings = sub.add_parser('meetings').add_subparsers(dest='operation', required=True)
    meetings.add_parser('list')
    news = sub.add_parser('news').add_subparsers(dest='operation', required=True); nl = news.add_parser('list'); nl.add_argument('--limit', type=int, default=10)
    return p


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
                'ticket_type': str(ticket.get('ticket_type', '1')),
                'lc_id': ticket.get('lc_id', account_id),
                'description': '',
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
                'value': '',
                'status': 0,
                'multi': 0 if v.get('multi') is None else v.get('multi'),
                'show_type_transport': False,
            }
        return dict(entry)
    for key in ('data', 'ticket', 'result'):
        candidate = response.get(key)
        if isinstance(candidate, dict):
            if isinstance(candidate.get('data'), dict):
                candidate = candidate['data']
            return dict(candidate)
    raise ValueError('Не удалось получить данные исходного пропуска для повтора')


def ensure_success(response):
    if isinstance(response, dict) and response.get('success') is False:
        raise ValueError('API отклонил запрос')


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
        if args.operation == 'show': return client.request('viewRepeatUpdateTicket', ticket_id=args.ticket_id)
        if args.operation == 'cancel': return client.request('DeleteTicket', ticket_id=args.ticket_id)
        if args.operation == 'create':
            if not client.session: client.authenticate()
            data = make_pass(args, client, client.session['account_id'])
            if args.dry_run:
                return {'info': {'action': 'CreateTicketPass', 'token': '[REDACTED]', 'account_id': client.session['account_id'], 'data': data}}
            response = client.request('CreateTicketPass', data=data)
            ensure_success(response)
            # The list may be the only source of the newly assigned identifier.
            def has_ticket_id(value):
                if isinstance(value, dict):
                    return any(value.get(k) not in (None, '') for k in ('ticket_id', 'ticket_number', 'number', 'id')) or any(has_ticket_id(v) for v in value.values() if isinstance(v, dict))
                return False
            if has_ticket_id(response):
                return {'created': response}
            try:
                latest = client.request('TicketsAllNew', page=1, type=1, boolListType=False)
                return {'created': response, 'recent_passes': latest}
            except Exception:
                return {'created': response, 'recent_passes': None, 'note': 'Не удалось получить список пропусков после создания'}
        if args.operation == 'repeat':
            response = client.request('viewRepeatUpdateTicket', ticket_id=args.ticket_id)
            ensure_success(response)
            account_id = client.session['account_id'] if client.session else None
            data = result_data(response, account_id=account_id)
            data['date_start'], data['date_end'] = dates(args.start, args.end, args.hours)
            if args.plate: set_plate(data, args.plate)
            if args.comment is not None: data['comment'] = args.comment
            if args.dry_run:
                return {'info': {'action': 'repeatTicket', 'token': '[REDACTED]', 'account_id': account_id, 'data': data, 'ticket_id': args.ticket_id}}
            return client.request('repeatTicket', data=data, ticket_id=args.ticket_id)
    if args.command == 'visitors':
        actions = {'list': 'getVisitors', 'quota': 'getAllowVisitors', 'history': 'getHistoryVisitors', 'remove': 'deleteVisitors'}
        if args.operation == 'add':
            try: data = json.loads(args.data)
            except json.JSONDecodeError: raise ValueError('--data должен содержать JSON-объект') from None
            if not isinstance(data, dict): raise ValueError('--data должен содержать JSON-объект')
            check = client.request('postVisitorsCheckData', data=data); ensure_success(check)
            return client.request('postVisitorsCreate', data=data)
        return client.request(actions[args.operation], **({'guest_id': args.guest_id} if args.operation == 'remove' else {}))
    if args.command == 'cars': return client.request('getIndexCars')
    if args.command == 'bills':
        if args.operation == 'detail': return client.request('GetBillDetail', bill_id=args.bill_id)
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


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # argparse global flags normally only work before the first subcommand.
    json_flag = '--json' in argv
    argv = [arg for arg in argv if arg != '--json']
    p = parser()
    args = p.parse_args(argv)
    args.json = json_flag
    try:
        kwargs = {}
        if args.config is not None: kwargs['config_path'] = args.config
        if args.login is not None: kwargs['login'] = args.login
        if args.pass_entry is not None: kwargs['pass_entry'] = args.pass_entry
        client = InomClient(**kwargs)
        display(execute(args, client), args.json)
        return 0
    except (ValueError, OSError, RuntimeError, InomError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        return 1

if __name__ == '__main__':
    sys.exit(main())
