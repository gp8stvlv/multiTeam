# Развёртывание и демонстрация ГастроГида

[Главная](../README.md) · [Эксперименты](experiments.md) · [Наблюдаемость и нагрузка](observability.md) · [Правила курса](https://github.com/AlgazinovAleksandr/LLM-Agents-Course/blob/main/GROUP_PROJECT.md#final-defense-deadline)

## Обновление существующего VPS

Стенд разворачивается через Docker Compose. В `compose.public.yaml` внешний Nginx слушает 80 и 443, а основной шлюз доступен с хоста только через `127.0.0.1:8080`. PostgreSQL и кэш модели хранятся на отдельных Docker volumes. Внешний Nginx проверяет сертификат и командный ключ. Авторизация пользователя происходит в Users.

1. Включите VPS и убедитесь, что в панели хостинга сохранился адрес `90.156.213.217` и для клиентов доступны TCP 80 и 443. Если адрес изменился, обновите публичный адрес, Nginx `server_name` и сертификат для нового IP.
2. Из корня проверенной версии проекта отправьте исходники. Подставьте пути к ключу SSH и файлу с заранее сверенным ключом хоста. Скрипт сохраняет `.env` и не трогает Docker volumes.

   ```sh
   ./scripts/deploy.sh --host 90.156.213.217 --user ubuntu \
     --key <путь-к-ключу-SSH> --known-hosts <путь-к-known_hosts> --directory gastrogid
   ```

3. На VPS в `/home/ubuntu/gastrogid` проверьте `.env`. Нужны заполненные `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` и сохранённые секреты БД. Для пустого нового стенда сначала выполните `python3 scripts/configure.py`. На существующем стенде используйте прежний `.env` и добавьте `RECOMMENDATIONS_FAST_PATH=true` и `RECOMMENDATIONS_COMPONENT_SEARCH=true`, чтобы показать обновлённые режимы.

   ```sh
   cd /home/ubuntu/gastrogid
   sudo docker compose -f compose.yaml -f compose.public.yaml config --quiet
   sudo docker compose -f compose.yaml -f compose.public.yaml up -d --build
   sudo docker compose -f compose.yaml -f compose.public.yaml ps
   ```

   Файл `compose.web-assets.yaml` из предыдущей ручной выкладки больше не нужен: `admin.js` подключён в основном Compose.

4. Если сертификат истёк за время паузы, восстановите его до прогона демо. На уже настроенном стенде проверьте `sudo systemctl status gastrogid-tls-renew.timer` и `sudo journalctl -u gastrogid-tls-renew.service -n 30`. Для восстановления переключите `edge` на HTTP-конфигурацию, обновите сертификат и верните HTTPS. Для нового адреса выпустите сертификат заново c `certonly --webroot -w /var/www/certbot --ip-address <адрес> --preferred-profile shortlived --cert-name gastrogid-public` через сервис `certbot`. Файлы и адреса описаны в [HTTPS overlay](../compose.public.yaml).

   ```sh
   sudo env PUBLIC_NGINX_CONFIG=./infra/public/nginx-http.conf \
     docker compose -f compose.yaml -f compose.public.yaml up -d --no-deps --force-recreate edge
   sudo docker compose -f compose.yaml -f compose.public.yaml run --rm --no-deps certbot renew
   sudo docker compose -f compose.yaml -f compose.public.yaml up -d --no-deps --force-recreate edge
   sudo docker compose -f compose.yaml -f compose.public.yaml exec -T edge nginx -t
   ```

   На новом VPS создайте каталоги из HTTPS overlay и настройте файлы внешнего доступа через `sudo python3 scripts/configure-public-access.py`. Для уже работающего стенда используйте существующие файлы доступа. HTTPS проверяйте обычным браузером или HTTP-клиентом с проверкой цепочки доверия.

5. После обновления с действующим сертификатом пересоздайте `edge`, чтобы Nginx загрузил обновлённую конфигурацию веб-клиента.

   ```sh
   sudo docker compose -f compose.yaml -f compose.public.yaml up -d --no-deps --force-recreate edge
   curl --fail --silent --show-error https://90.156.213.217/app/config.json
   ```

   В публичной конфигурации должны быть `team_api_key_required=true` и `show_sample_catalog=false`.

## Сквозная проверка

Чтобы расширить каталог на поднятом стенде, подготовьте черновики через локальный шлюз на VPS и опубликуйте их в админке. Ссылки на источники и команды есть в [инструкции импорта](maps-import.md#проверить-и-опубликовать-меню).

Локально используйте [инструкцию запуска](../README.md#запуск-через-docker). На публичном стенде откройте [сайт](https://90.156.213.217/app/) и [Swagger](https://90.156.213.217/docs/). До дедлайна передайте проверяющему командный ключ и отдельную обычную учётную запись приватным каналом. В Swagger логин `team`, пароль совпадает с командным ключом. Для вызовов API добавьте этот ключ и JWT через **Authorize**.

1. Войдите с обычной ролью и откройте каталог. На публичном стенде проверьте, что у выбранного ресторана есть опубликованное меню.
2. Выберите «Собрать приём пищи». Для публичного каталога используйте «Собери обед с хинкали до 900 ₽», для чистого локального запуска — «Собери обед с курицей и рисом до 1500 ₽». Дождитесь результата, откройте источники и покажите цену, КБЖУ и пометку о расчётных значениях, если она есть.
3. Повторите запрос с тем же профилем в отдельном новом задании. На коротком повторе можно показать попадание в кэш и повторную проверку в трассе. Запишите подходящее блюдо в дневник и покажите дневной итог.
4. Покажите официальный источник одного блюда и один проверенный отказ из [эксперимента](experiments.md). Административную трассу открывайте под отдельной ролью. Для короткого выступления достаточно одного успешного маршрута и одного заранее проверенного контрпримера.

Для контрольного прогона API после проверки готовности каталога выполните команду ниже. Укажите `GASTRO_API_KEY` через окружение для внешнего адреса и опустите `--public` для loopback. Каждый прогон создаёт тестовый профиль. `--agents` обращается к настроенному провайдеру.

```sh
.venv/bin/python scripts/smoke.py --url https://90.156.213.217 --public --agents
```

Стенд должен отвечать с момента дедлайна до конца защиты. Выполните сквозную проверку до этого окна и подтвердите, что проверяющий может войти по переданным данным.
