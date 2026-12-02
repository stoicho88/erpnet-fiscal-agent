# Приемник за бутоните на масите (Raspberry Pi)

## Свързване на 433 MHz приемник (RXB6, SRX882, XY-MK-5V…)

| Приемник | Raspberry Pi                |
|----------|-----------------------------|
| VCC      | пин 2 (5V) – за RXB6/XY-MK-5V; пин 1 (3.3V) за SRX882 |
| GND      | пин 6 (GND)                 |
| DATA     | пин 13 (**GPIO27**)         |

> Приемник на 5V дава 5V сигнал на DATA. GPIO на Pi е 3.3V: сложете делител
> (напр. 10kΩ + 20kΩ) или ползвайте 3.3V модул (RXB6 работи и на 3.3V).
> За обхват: антена 17.3 см (¼ вълна) на ANT.

## Инсталация

```bash
scp -r raspberry pi@<ip-на-pi>:~
ssh pi@<ip-на-pi>
cd raspberry && sudo bash install.sh
journalctl -u table-receiver -f        # натиснете бутон – трябва да видите кода му
```

Настройки: `/etc/default/table-receiver` (GPIO, име, порт, ключ), после `sudo systemctl restart table-receiver`.

## Как работи

- Декодира кодовете (EV1527 / PT2262 – протоколи 1–6 на rpi-rf); повторенията от едно
  натискане се обединяват (1.5 сек).
- Обявява се в мрежата с UDP broadcast на порт **47800**; Windows програмата го намира сама.
- Праща натисканията по WebSocket на порт **8770**:
  `{"type":"button","code":"A1B2C4","protocol":1,"pulse":350,"receiverId":"rpi-1a2b3c4d","ts":...}`
- Не знае нищо за масите: обвързването код → маса + действие става в Windows програмата
  (раздел „Бутони на масите“).

## Без хардуер

```bash
pip install websockets
python3 table_receiver.py --source sim              # Enter = натискане на случаен бутон
python3 table_receiver.py --source sim --sim-every 4
```
