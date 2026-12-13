# Контракт JSON API INOM

Здесь описан формат запросов клиента к контроллеру PWA. Примеры синтетические. Они показывают структуру данных и не гарантируют, что сервер примет конкретные значения.

## Транспорт и сессия

Адрес по умолчанию — `https://taskusers.ru/index.php?route=inom/controller`. Клиент отправляет `POST` с `Content-Type: application/json` и объектом `info` в UTF-8. Действие задаёт поле `info.action`. Тайм-аут по умолчанию — 30 секунд.

При входе клиент берёт логин из десяти цифр и пароль из `INOM_PASSWORD` или первой строки записи `pass`. Имя записи задаётся через `pass_entry` в закрытом файле `~/.config/inom/config.json`, `INOM_PASS_ENTRY` или `--pass-entry`. Пример имени записи — `lk.inom.online/+79001234567`.

```json
{
  "info": {
    "action": "GetTokenNew",
    "login": "9001234567",
    "password": "[REDACTED]"
  }
}
```

Для входа нужен `account_id` верхнего уровня и непустая строка `token` или `access_token`. Клиент ищет токен также во вложенных объектах `data`, `result`, `response`. В последующих запросах к `info` добавляются `token` и `account_id`. Кэш по умолчанию — `~/.cache/inom/session.json` с правами `0600`. Конфигурация может переопределить `cache_path` и `endpoint`.

## Действия

В таблице указаны дополнительные поля `info`. Поля `action`, `token` и `account_id` общие для всех строк.

| Команда | Действие | Дополнительные поля |
| --- | --- | --- |
| `profile` | `GetProfile` | — |
| `dict delivery` | `getDeliveryTypes` | — |
| `dict visitor-types` | `getVisitorTypes` | — |
| `dict transport-types` | `getTypesTransport` | — |
| `dict brands` | `getBrand2` | `transport_type: 0`, `bool: false` |
| `dict trucks` | `getTruck` | `type` равен 1 или 5 |
| `passes list` | `TicketsAllNew` | `page` от 1, `type: 1`, `boolListType: false` |
| `passes show` | `viewRepeatUpdateTicket` | `ticket_id` |
| `passes create` | `CreateTicketPass` | `data` |
| `passes repeat` | `repeatTicket` | `ticket_id`, `data` |
| `passes cancel` | `DeleteTicket` | `ticket_id` |
| `visitors list` | `getVisitors` | — |
| `visitors quota` | `getAllowVisitors` | — |
| `visitors history` | `getHistoryVisitors` | — |
| `visitors add` | `postVisitorsCheckData`, затем `postVisitorsCreate` | Один и тот же объект `data` |
| `visitors remove` | `deleteVisitors` | `guest_id` |
| `cars list` | `getIndexCars` | — |
| `bills list` | `Bills` | — |
| `bills detail` | `GetBillDetail` | `bill_id` |
| `bills payments` | `GetPayments1` | — |
| `meetings list` | `GetMeetingsNew` | — |
| `news list` | `GetData` | Ограничение `--limit` применяется локально |

## Создание пропуска

Пример результата `inom passes create --plate А123ВС777 --start '2030-05-01 10:30' --hours 3 --dry-run --json`

```json
{
  "info": {
    "action": "CreateTicketPass",
    "token": "[REDACTED]",
    "account_id": 10001,
    "data": {
      "ticket_type": "1",
      "lc_id": 10001,
      "description": "",
      "type": "0",
      "date_start": "01.05.2030 10:30",
      "date_end": "01.05.2030 13:30",
      "comment": "",
      "brand": 0,
      "type_truck": 0,
      "tarif_ticket_id": null,
      "seriaFirst": "А",
      "transport_number": "123",
      "seriaSecond": "ВС",
      "region": "777",
      "type_visitor": 0,
      "car_number": "",
      "car_number_other": "",
      "fio": "",
      "delivery": "",
      "value": "",
      "status": 0,
      "multi": 0,
      "show_type_transport": false
    }
  }
}
```

- При создании `lc_id` берётся из `account_id` сессии. Тип `type` передаётся строкой. Допустимы `car=0`, `truck=1`, `pedestrian=2`, `taxi=3`, `foreign=4`, `special=5`, `moto=6`, `diplo=7`, `other=8`, `delivery=9`, `moped=10`. Без явного типа приоритет имеют доставка, затем номер машины, затем ФИО.
- Даты передаются в формате `DD.MM.YYYY HH:MM` по Москве. `multi` равен 1 для многократного пропуска и 0 по умолчанию.
- Для стандартного российского номера клиент разбивает строку на четыре поля, преобразует похожие латинские буквы в кириллические и сохраняет ведущие нули. Для другого формата он передаёт нормализованный `car_number` и исходный `car_number_other` без крайних пробелов.
- Служба доставки задаётся идентификатором из `getDeliveryTypes` в `delivery`. При отсутствии совпадения используются `delivery: 0` и название в `value`. Марка задаётся числом или ищется в `getBrand2`. Неизвестная марка попадает в `comment`.
- `--truck-class` задаёт `type_truck` явно. Без него тип 1 или флаг `--cargo` дают 118, тип 5 без `--cargo` даёт 120. `--cargo` включает `show_type_transport`.
- После создания CLI помещает ответ в `created`. Если идентификатор не найден, клиент запрашивает первую страницу `TicketsAllNew` и добавляет `recent_passes`. Ошибка чтения списка после записи даёт `recent_passes: null` и `note`. Перед повторной отправкой проверь результат первой попытки.

## Повтор и отмена

Для повтора сначала вызывается `viewRepeatUpdateTicket`. В ответе вида `data[0].Ticket` и `data[0].Visitor` клиент берёт `ticket_type` и `lc_id` из `Ticket`, сведения о посетителе и автомобиле из `Visitor`. Ключи `"1"`…`"4"` в `Visitor.arrNumber` соответствуют четырём частям номера. Даты рассчитываются заново. Можно заменить номер и комментарий. Проверь подготовленный объект через `--dry-run`, особенно для нестандартного номера или службы доставки.

`DeleteTicket` сразу отменяет пропуск. Передавай `ticket_id` нужного пропуска в самом `info`, как в этом примере.

```json
{
  "info": {
    "action": "DeleteTicket",
    "token": "[REDACTED]",
    "account_id": 10001,
    "ticket_id": "12345"
  }
}
```

## Ответы и ошибки

- Для счетов, детализации, платежей и собраний CLI возвращает ответ соответствующего действия после маскирования секретов. Идентификатор для `GetBillDetail` выбирай из результата `Bills`.
- Для новостей клиент ищет в ответе `GetData` поле `news` или `novosti`, в том числе во вложенных объектах. Поддерживаются массив и объект с массивом `data`. В полях `Header`, `Intro`, `Text` декодируются HTML-сущности. По умолчанию возвращается до десяти новостей.
- Перед JSON иногда идёт PHP Notice или HTML с предупреждением. Если весь ответ не разбирается, клиент ищет корректный объект или массив, после которого остались только пробельные символы. При отсутствии такого документа операция завершается ошибкой.
- При HTTP 401/403 или распознанной ошибке авторизации в JSON клиент обновляет токен и повторяет запрос один раз. `success: false`, непустое `error` и статусы `error`, `failed`, `failure` считаются ошибками. При обрыве связи результат записи может остаться неизвестным.
- Клиент рекурсивно маскирует поля с `password`, `passwd`, `token`, `secret` в имени и известные значения секретов в строках. В предпросмотре токен заменён на `[REDACTED]`. Номера, ФИО, идентификаторы и текст комментариев могут остаться видимыми.
