# Radio ingestion bridge

The bridge downloads a track, masters it to -14 LUFS 160k MP3, uploads it to
Cloudflare R2 and posts `/api/webhooks/radio-ingest` so the app updates the
`radio_sets` row.

- Repo source: `home-server/radio-bridge/server.py` (this folder)
- Live file: `/home/khesh/radio-bridge/server.py`
- Service: `goodlife-bridge` (systemd, user `khesh`, `Restart=always`)
- Port: `PORT` in `/home/khesh/radio-bridge/.env` (currently 8283)
- Secrets: `/home/khesh/radio-bridge/.env` only. Never commit that file.

## Apply a repo change to the live service

```sh
# 1. Copy the repo file to the live folder
scp home-server/radio-bridge/server.py khesh@192.168.100.29:/home/khesh/radio-bridge/server.py

# 2. Check the syntax on the server
ssh khesh@192.168.100.29 'python3 -c "import ast;ast.parse(open(\"/home/khesh/radio-bridge/server.py\").read());print(\"syntax ok\")"'

# 3. Restart. Restart=always, so killing the process is enough.
ssh khesh@192.168.100.29 'kill $(pgrep -f radio-bridge/server.py | head -1)'

# 4. Check health
ssh khesh@192.168.100.29 'curl -s http://127.0.0.1:8283/health'
```

A restart stops running ingest jobs. Apply changes when no job is active.
Check with `curl -s http://127.0.0.1:8283/jobs/<job_id>` or wait for the
restore tool to finish.
