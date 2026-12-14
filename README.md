# Media downloader bot

Telegram bot: send a link, get the best video (video+audio merged) or audio only.
Uses yt-dlp, so it covers whatever yt-dlp supports.

- Admin-only by default. Admin commands: `/allow <id>`, `/deny <id>`, `/users`. Anyone can read their own id with `/id`.
- Files over `MAX_UPLOAD_MB` (default 50) are refused with a clear message and buttons for audio only or 480p.
- Env: `BOT_TOKEN`, `ADMIN_ID`, `MAX_UPLOAD_MB`, `PUBLIC_URL` (service URL; the bot sets its own webhook on boot).

Deploy (Render free): Web Service from this repo, Python 3,
build `pip install aiohttp yt-dlp imageio-ffmpeg`, start `python app.py`.
