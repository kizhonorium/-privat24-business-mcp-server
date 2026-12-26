# Подключение к облачному ChatGPT

Проверено по официальным источникам 26.12.2026:

- [Custom MCP servers in ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)
- [Connect and test your plugin](https://developers.openai.com/plugins/deploy/connect-chatgpt)
- [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
- [MCP and Responses API](https://developers.openai.com/api/docs/guides/tools-connectors-mcp)

В текущей инструкции кастомные MCP заявлены для Business/Enterprise/Edu.
Для Business обычно нужен администратор/владелец, для Enterprise/Edu могут
быть делегированные права. Plus не указан в перечне поддерживаемых планов.
Не проверялось фактическое наличие пункта меню в твоём аккаунте.

## Рекомендуемая схема при наличии доступа

1. На OpenAI Platform создай Secure MCP Tunnel, ассоциированный именно с
   нужным ChatGPT workspace. Проверь разрешения Tunnels Read + Use.
   Скачай официальный tunnel-client по ссылке из документации и проверь
   релиз; настрой учётные данные туннеля по официальному руководству.
   Ключ OpenAI control plane — другой секрет, он не является токеном банка.
2. На Mac настрой туннель на команду stdio. В примере ниже подставь пути
   без пробелов и действительный ID; в противном случае руководствуйся
   синтаксисом командной строки твоей версии tunnel-client.

```sh
tunnel-client init --sample sample_mcp_stdio_local \
  --profile privat24-local \
  --tunnel-id tunnel_REPLACE_ME \
  --mcp-command "/absolute/path/privat24-business-mcp-server/.venv/bin/python /absolute/path/privat24-business-mcp-server/server.py --agent-token /absolute/path/agent-token"

tunnel-client doctor --profile privat24-local --explain
tunnel-client run --profile privat24-local
```

3. В ChatGPT открой Plugins → + → Add custom MCP server. Connection: Tunnel,
   выбери настроенный tunnel. Проверь аутентификацию и разрешения доступа
   рабочего пространства, ограничь использование только своим аккаунтом;
   не публикуй для всей компании. Проверь список из двенадцати инструментов.
   Схема и названия меню зависят от плана/версии. Если workspace не позволяет
   гарантировать изоляцию, не подключай реальные банковские данные.
4. Сначала тестируй get_statement_settings. Только после этого запроси
   минимальную выписку; проверь, какие поля видит модель.

Туннель не требует входящего публичного порта, но подразумевает передачу
результатов в облачный сервис. Управляй доступом на уровне workspace, не
делись банковским токеном с туннелем, настройками MCP или агентом. Не запускай
туннель через agent-token. Реальный туннель здесь не создавался.

## Если доступ к custom MCP отсутствует

Используй локальный stdio-клиент, поддерживающий MCP, и проверяй результаты
локально. Для ChatGPT можно передать только отобранный и обезличенный
экспорт, если согласен на передачу этих данных. Responses API — отдельный
вариант программной интеграции, при поддерживаемом туннеле и учётной записи
Platform, с отдельной оплатой и явным контролем запросов. Не публикуй
неаутентифицированный MCP-сервер через ngrok/Cloudflare и не используй
банковский токен как OAuth/Bearer-креденциал для MCP.
