# Desk on deskn.in (HTTPS + login)

1. In `C:\Desk\.env` add (no quotes):
   DESK_ALLOWED_HOSTS=deskn.in,www.deskn.in
   DESK_LOGIN_USER=<the user name you choose>
   DESK_LOGIN_HASH=<line printed by scripts\make_login_hash.py>
   DESK_SECURE_COOKIES=true
2. Restart Desk (close its window, run run_desk.bat again).
3. Install Caddy, save deploy\Caddyfile as C:\Caddy\Caddyfile, run `caddy run --config C:\Caddy\Caddyfile`.
4. Windows Firewall: allow inbound TCP 80 and 443. Do NOT open 8765.
5. Open https://deskn.in and log in.
