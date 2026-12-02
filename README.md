# ErpNet Фискален Агент

Свързва уеб POS система с **всички български касови апарати**, поддържани от
[ErpNet.FP](https://github.com/erpnet/ErpNet.FP): Datecs, Daisy, Eltrade, Incotex, ISL, Tremol и SIS.
Агентът работи на компютъра до касата, държи WebSocket връзка към POS-а и изпълнява командите
(касов бон, сторно, X/Z отчет, служебно въведени/изведени суми…) през локалния ErpNet.FP.

![Касови апарати](docs/screenshot-devices.png)

## Windows приложение

- **Касови апарати**: всички открити от ErpNet.FP апарати с производител, модел, драйвер, порт, ИН на ФУ,
  № ФП и състояние на живо (✓ Готов / ✗ Няма хартия / ! Хартията свършва…). Бутони за статус, X отчет,
  апарат по подразбиране и админ панела на ErpNet.FP.
- **Бутони на масите**: безжични 433 MHz бутони (Сервитьор / Сметка / Отказ) → Raspberry Pi приемник
  (`raspberry/`) → тази програма → POS по същия WebSocket. Приемниците се намират автоматично (UDP 47800).
  Съветникът „Добави маса“ иска номер на масата и после трите ѝ бутона един след друг. Непознат бутон
  се вижда в „Натискания на живо“ с бутон „Обвържи…“. Подробности по-долу.
- **Мрежови апарати**: всички драйвери на ErpNet.FP работят и по мрежа (TCP 9100, SIS – HTTP 5063), но ErpNet.FP
  не ги открива сам. Програмата търси в локалната мрежа при стартиране и с бутон „Търси в мрежата“, показва
  адресите, които **още не са добавени**, и известява за нов апарат. „Добави…“ записва апарата в ErpNet.FP и,
  ако марката не е избрана, пробва драйверите един по един, докато апаратът отговори. „Премахни“ го изтрива.
  Адресите с IPP/LPD портове се маркират като вероятни офис принтери: проба с фискален протокол може да ги накара
  да отпечатат няколко реда символи, затова пробата става само при изрично „Добави“.
- **COM портове**: всички COM портове в Windows (производител, VID:PID, на кой порт е кой апарат) и
  USB устройствата **без драйвер или с грешка** (Get-PnpDevice). Когато не е открит апарат, програмата казва дали
  липсва драйвер, дали няма COM порт или дали портът е там, но апаратът не отговаря.
- **Настройки**: адрес на POS (ws:// или wss://), токен (криптиран с Windows DPAPI), име на агента,
  адрес на ErpNet.FP, стартиране с Windows, стартиране минимизирано.
- **Журнал**: всяка команда и резултат; файловете са в `%APPDATA%\ErpNetFiscalAgent\logs`.
- Иконка до часовника, чийто цвят показва състоянието (зелено/жълто/червено), и известия при грешка от касата.
- Работи само едно копие на програмата. Затварянето на прозореца я скрива до часовника, без да я спира.

### Инсталатор

Готовият `ErpNetFiscalAgent-Setup-X.Y.Z.exe` се сглобява автоматично от GitHub Actions:
- при всеки push в `main` → **Actions → Build & test → Artifacts**;
- при tag `vX.Y.Z` → прикачва се към **Releases**:
  ```bash
  git tag v1.0.0 && git push origin v1.0.0
  ```

Инсталаторът (Inno Setup, на български) е **един файл за всичко**:
- **вграден ErpNet.FP** (официалният `ErpNet.FP.Setup.msi`, версия и SHA256 в `packaging/erpnet.env`).
  Инсталира се тихо като Windows услуга `ErpNetFPServer`, само ако липсва или е по-стар.
  Ако на компютъра има по-нов ErpNet.FP, не се пипа;
- самата програма в `Program Files\ErpNetFiscalAgent`, автостарт с Windows и пряк път към админ панела на ErpNet.FP;
- изисква администраторски права, защото инсталира услуга;
- при деинсталиране пита дали да махне и ErpNet.FP (по подразбиране „Не“, защото други програми може да го ползват).

CI проверява всеки build на Windows: тиха инсталация → услугата работи → ErpNet.FP отговаря на :8001 →
повторна инсталация → деинсталация.

Обновяване на ErpNet.FP: сменете `ERPNET_VERSION` и `ERPNET_SHA256` в `packaging/erpnet.env`.

Ръчно сглобяване на Windows (Python 3.11+ и `winget install JRSoftware.InnoSetup`):
```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

Стартиране от код (за разработка): `pip install -r requirements-app.txt` → `python run_app.py`

![Настройки](docs/screenshot-settings.png)

---

## Връзка с POS

Агентът поддържа два вида POS. Видът се избира по адреса в **Настройки → Адрес на POS**:

| Адрес | Вид | Кога |
|---|---|---|
| `https://pos.example.com` | **HTTP** – агентът пита за команди на ~2 сек | Laravel POS ([restaurant-pos](https://github.com/stoicho88/restaurant-pos)), включително на споделен хостинг без WebSockets |
| `wss://pos.example.com/ws/agent` | **WebSocket** | POS с WebSocket сървър (демото в `backend/main.py`) |

Двата вида пренасят едни и същи съобщения (команди, маси, обвързвания, натискания, потвърждения).

**HTTP API, което POS трябва да има** (Laravel: `routes/web.php` → `AgentController`), с заглавки
`Authorization: Bearer <токен>` и `X-Agent-Id: <име на агента>`:

| Метод и път | Какво прави |
|---|---|
| `POST /api/agent/hello` | агентът, хостът, касовите апарати, състоянието на ErpNet.FP → `{"ok":true,"pollSeconds":2,"tablesVersion":"…"}` |
| `GET /api/agent/tables` | `{"tables":[{"id","name","area","buttons":{…}}],"version":"…"}` |
| `GET /api/agent/commands` | чакащите команди `{"commands":[{"type":"command","id","op","printerId","data"}],"tablesVersion":"…"}`; при нова версия агентът изтегля масите |
| `POST /api/agent/commands/{id}/result` | `{"ok":true,"data":{receiptNumber,…}}` или `{"ok":false,"error":{"code","text"}}` |
| `POST /api/agent/events` | `{"events":[…]}` (`button_binding`, `table_button`) → `{"acks":[{"id","ok","error"}],"tablesVersion"}` |

Грешен токен (401) спира агента и програмата го показва. Ако POS не отговаря, агентът опитва отново:
след 1, 2, 4… до 30 сек.

## Архитектура

```
                     ┌──────────── вариант А: браузър директно ────────────┐
 index.html ── POST /api/prepare-receipt ──► backend/main.py (FastAPI :8000)
     │                                              ▲  WebSocket /ws/agent
     └── POST localhost:8001/printers/{id}/receipt  │
                     │                    agent/fiscal_agent.py   ◄── вариант Б: през агент
                     ▼                              │ HTTP
               ErpNet.FP :8001  ◄───────────────────┘
                     │  COM / TCP / HTTP
        Datecs · Daisy · Eltrade · Incotex · ISL · Tremol · SIS
```

## Файлова структура

```
erpnet-fiscal-agent/
├── backend/
│   ├── main.py            FastAPI: /api/prepare-receipt, WS hub за агенти, CORS, сервира index.html
│   └── fiscal_core.py     Pydantic модели, генератор на УНП (Н-18), JSON за ErpNet.FP
├── common/
│   └── erpnet.py          Каталог на ВСИЧКИ драйвери от ErpNet.FP + async клиент + адаптиране на документа
├── agent/
│   └── fiscal_agent.py    WebSocket агент: POS → команда → ErpNet.FP → касов апарат
├── simulators/
│   ├── erpnet_fp_mock.py  Фалшив ErpNet.FP с 10 виртуални апарата (по един на драйвер)
│   └── pos_simulator.py   Фалшива POS система (WS сървър) – меню или автоматичен тест
├── app/                   Windows приложение (PySide6): gui.py, config.py, autostart.py
├── packaging/             PyInstaller spec, Inno Setup (installer.iss), build.ps1
├── .github/workflows/     CI: тест със симулаторите + сглобяване на инсталатора
├── static/index.html      Тестова страница (vanilla JS)
├── run_app.py             Входна точка на приложението
├── requirements.txt       агент + бекенд + симулатори
└── requirements-app.txt   + PySide6 за приложението
```

## Поддържани апарати (извлечено от github.com/erpnet/ErpNet.FP)

| Драйвер | Производител | Модели | Текст арт. / коментар | Плащания |
|---|---|---|---|---|
| `bg.dt.c.isl` | Datecs | DP-05/05B/05C, DP-15, DP-25, DP-35, DP-150, WP-50 | 22 / 36 | cash, card, coupons, ext-coupons, reserved1 |
| `bg.dt.p.isl` | Datecs | FP-650, FP-800, FP-2000, FMP-10, SK1-21F, SK1-31F | 34 / 46 | всички 11 |
| `bg.dt.x.isl` | Datecs | DP-25X, DP-150X, WP-25X, WP-50X, WP-500X, FP-700X/XR/XE, FMP-350X, FMP-55X | 72 / колони−2 | cash, card, check, coupons, ext-coupons (+ ПОС терминал) |
| `bg.dy.isl` | Daisy | Compact S/M, Perfect S/M/SA, eXpert, eXpert SX, MICRO C, FX 1200C/1300/21 | от апарата | cash, card, check, reserved1 |
| `bg.ed.isl` | Eltrade | A1, A3, A6, B1, B3, PRP 250F KL, EPSON TM-T810F/T81F KL | 30 / 46 | всички 11 |
| `bg.in.isl` | Incotex | 133, 181, 300S, 300SM KL-Q, 777 | от апарата | cash, card, check, reserved1 |
| `bg.is.icp` | ISL | ISL5011S-KL (+ ISL3811/3818/5021/756) | 40 / колони−2 | всички 11 (без парола, без отстъпки на междинна сума) |
| `bg.zk.zfp` | Tremol | A19Plus, S21, S25, M20, M23, FP15, FP24, SB | 32 / 30 | всички 11 |
| `bg.zk.v2.zfp` | Tremol | Z/ZM/ZS/M/S-KL-V2, FP01/03/05/07/15-KL V2, FP01, FP21 | 32 / 30 | cash, card, check |
| `bg.sis.json` | SIS Technology | MF-P1200DN, MF-TH230QR, MF-TH250QR, BULPRINT T2QR/T3QR | 64 / 42 | 9 вида; **единствен с фактури/КИ**, само ръчна конфигурация |

Агентът винаги чете реалните лимити и плащания на апарата от `GET /printers` и според тях
**съкращава текстовете** и **отказва неподдържано плащане локално (E406)**, преди нещо да стигне до касата.
Каталогът в `common/erpnet.py` е резервен вариант и база за симулатора.

## Инсталация

```bash
cd erpnet-fiscal-agent
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Тест без физически апарат

ErpNet.FP **няма вграден dummy принтер**, затова `simulators/erpnet_fp_mock.py` имитира неговото REST API
на същия порт 8001 с по един виртуален апарат за всеки драйвер. Бон­овете се „печатат“ в конзолата му.

**1) Само агент + POS симулатор (най-бързо):**
```bash
python simulators/erpnet_fp_mock.py                           # терминал 1
python simulators/pos_simulator.py --auto                     # терминал 2 (или без --auto за меню)
python agent/fiscal_agent.py --pos ws://localhost:8765/ws/agent   # терминал 3
```
`--auto` проверява: бон на всичките 10 апарата, защита от двоен печат със същия УНП, отказ на
неподдържано плащане, E413 за фактура, отчети, несъществуващ апарат.

**2) Пълен стек с FastAPI и браузъра:**
```bash
python simulators/erpnet_fp_mock.py                           # терминал 1
uvicorn backend.main:app --reload --port 8000                 # терминал 2
python agent/fiscal_agent.py --agent-id kasa1                 # терминал 3 (по подразбиране ws://localhost:8000/ws/agent)
```
Отвори **http://localhost:8000/** (не от file://) → „Зареди апаратите“ → „Издай фискален бон“ (директно)
или „Печат през агент“ (през WebSocket).

**Симулиране на проблеми:**
```bash
curl -X POST localhost:8001/_sim/dt000003/fault   -H 'content-type: application/json' -d '{"code":"E301"}'   # няма хартия
curl -X POST localhost:8001/_sim/dt000003/fault   -H 'content-type: application/json' -d '{"code":null}'     # оправи
curl -X POST localhost:8001/_sim/zk000008/offline -H 'content-type: application/json' -d '{"offline":true}'  # изключен апарат
```
Спри мок сървъра за „ErpNet.FP не е стартиран“, а бекенда, за да видиш как агентът се преконектва сам.

**Команди през API на бекенда:**
```bash
curl localhost:8000/api/agents
curl localhost:8000/api/agents/command -H 'content-type: application/json' \
     -d '{"agent_id":"kasa1","printer_id":"dt000003","op":"z_report"}'
```
`op`: `status, cash, print_receipt, reversal_receipt, invoice, credit_note, deposit, withdraw,
x_report, z_report, period_report, duplicate, set_datetime, reset, list_printers, ping`.

## С реален ErpNet.FP

1. Инсталирай ErpNet.FP от releases в GitHub repo-то; админ панелът е на http://localhost:8001.
2. USB/COM апаратите се откриват автоматично; мрежовите (SIS) се добавят в `appsettings.json`:
   `"Printers": { "si123456": { "Uri": "bg.sis.json.http://192.168.1.50:5063" } }`.
3. CORS за вариант А (браузър → localhost:8001) е в `appsettings.json`:
   ```json
   "ErpNet.FP": { "WebAccess": { "AllowedOrigins": ["https://pos.example.com"], "EnablePrivateNetwork": true } }
   ```
   `EnablePrivateNetwork` е нужно, когато POS-ът е публичен HTTPS сайт, а ErpNet.FP е на localhost.
   Вариант Б (агент) няма нужда от CORS, затова е по-надежден в продукция.
4. Стартирай агента с реален токен: `AGENT_TOKEN=... python agent/fiscal_agent.py --pos wss://pos.example.com/ws/agent`.

## Защита от двоен бон

- УНП се генерира веднъж за продажба. При повторен опит страницата и POS-ът пращат **същия** УНП.
- Агентът пази `agent_journal.json`: УНП, който вече е отпечатан, не се печата втори път (връща се записаният резултат).
- При таймаут УНП-то се маркира като „несигурен“ и следващ опит се отказва (`AGENT_UNCERTAIN`), докато
  операторът не провери касата и не изпрати командата с `"force": true`.
- Един документ наведнъж за всеки апарат (lock), паралелно между различните апарати.

## Бутони на масите

```
бутон ──433 MHz──► Raspberry Pi (raspberry/table_receiver.py) ──WS :8770──► ErpNet Фискален Агент
      ──WS /ws/agent──► POS ──WS /ws/ui──► екраните на сервитьорите (визуални маси)
```

**Raspberry Pi:** вижте [raspberry/README.md](raspberry/README.md) за свързването на приемника (DATA → GPIO27)
и инсталацията с `sudo bash install.sh`. Приемникът не знае нищо за масите: само праща кода на бутона.

**Масите идват от POS.** При всяко свързване (и с бутона „⟳ Масите от POS“) агентът иска списъка. POS отговаря
и праща списъка отново при всяка промяна. Агентът пази последния списък локално
(`%APPDATA%\ErpNetFiscalAgent\table_buttons.json`), за да работи и при кратко прекъсване.

**Обвързване:** раздел „Бутони на масите“ → „+ Обвържи маса“ → изберете маса от POS → натиснете бутоните
СЕРВИТЬОР, СМЕТКА и ОТКАЗ. Всяко обвързване и изчистване се праща към POS, за да се запише в базата.
Колоната „POS“ показва ✓ (потвърдено), ⏳ (чака POS) или ✗ с причината, ако POS откаже.
Обвързванията не изтичат: пазят се в `pending_pos_events.json` до потвърждение, дори агентът да е спрян
или програмата да се рестартира.

### Протокол агент ⇄ POS (за масите)

| Посока | Съобщение |
|---|---|
| агент → POS | `{"type":"get_tables","agentId":"kasa-1"}` – при свързване и при „⟳“ |
| POS → агент | `{"type":"tables","tables":[{"id":"t12","name":"12","area":"Зала","buttons":{"call":"A100C1","bill":"A100C2","cancel":"A100C4"}}]}` – отговор и при всяка промяна. `buttons` е по желание: ако го има, POS е източникът и заменя локалните обвързвания |
| агент → POS | `{"type":"event","event":"button_binding","id":"<uuid>","op":"assign","tableId":"t12","table":"12","action":"bill","actionLabel":"Сметка","buttonId":"A100C2","previous":{"tableId":"t7","action":"call"},"agentId":"kasa-1","ts":...}` – `op`: `assign` / `unassign`; `previous` е там, ако бутонът е бил на друго място |
| POS → агент | `{"type":"event_ack","id":"<uuid>","ok":true}` или `{"ok":false,"error":"няма такава маса"}` – след запис в базата |
| агент → POS | `{"type":"event","event":"table_button","tableId":"t12","table":"12","action":"call","actionLabel":"Сервитьор","buttonId":"A100C1","receiverId":"rpi-…","agentId":"kasa-1","ts":...}` – натиснат бутон |

`action`: `call` (Сервитьор), `bill` (Сметка), `cancel` (Отказ). Натисканията, за разлика от обвързванията,
се пазят само 60 сек при прекъсване, защото повикване отпреди минути вече не е актуално.

**Демо на POS/ERP:** `backend/main.py` пази масите и бутоните в `pos_db.json` (демо „база“), отговаря на
протокола по-горе, а `PUT /api/pos/tables` сменя масите и ги разпраща към агентите. Събитията отиват към
`/ws/ui`, а http://localhost:8000/tables показва всички маси по зони. Повикването свети в оранжево, сметката в синьо, „Отказ“ или клик ги изчистват
(`POST /api/tables/{маса}/ack`).

**Тест без хардуер:** `python raspberry/table_receiver.py --source sim` (Enter = натискане) на същия или друг компютър.
