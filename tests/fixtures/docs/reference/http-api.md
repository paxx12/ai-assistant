# HTTP API

api_request reaches Moonraker through the web server, the same URLs the web
interface uses. GET runs at once; POST and DELETE need Confirm.

| What | Request |
|---|---|
| Klipper objects | GET /printer/objects/query?print_stats&toolhead |
| Run G-code | POST /printer/gcode/script {"script": "..."} |
| Print history | GET /server/history/list?limit=5 |
| Spoolman spool | POST /server/spoolman/proxy {"request_method": "GET", "path": "/v1/spool/4"} |
