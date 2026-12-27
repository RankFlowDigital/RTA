# Reaching RTA online through Cloudflare

RTA stays on the office PC. Cloudflare Tunnel gives it an HTTPS address (for example
`https://track.example.com`) without opening any router port, and Cloudflare Access asks for a login before
anything reaches the PC.

```
phone / laptop ──HTTPS──> Cloudflare (Access login) ──Tunnel──> cloudflared on the PC ──> RTA (localhost)
```

## Three locks, all required

1. **Cloudflare Access** application for the hostname: only the listed email addresses can sign in
   (one-time code sent by email).
2. **"Protect with Access"** on the tunnel route: `cloudflared` itself refuses requests without a valid
   Access token.
3. **RTA's own check** (`app/cf_access.py`): any request that arrived through Cloudflare must carry a valid
   Access token signed by your team, for this application, not expired. If the two settings below are
   missing, RTA refuses every request that comes through Cloudflare (fail-closed). Office-network requests
   without Cloudflare headers work exactly as before.

## Settings in `.env` on the PC

```
CF_ACCESS_TEAM_DOMAIN=yourteam.cloudflareaccess.com
CF_ACCESS_AUD=<Application Audience (AUD) tag of the Access application>
```

Find the AUD tag in Cloudflare: Zero Trust → Access controls → Applications → the RTA application →
Additional settings. Restart `run.bat` after editing `.env`.

## Connector

Install `cloudflared` as a Windows service with the command Cloudflare shows on the tunnel page
(Networking → Tunnels → the tunnel → Configure). The command contains the tunnel's secret token: copy it
straight from the dashboard into an **administrator** Command Prompt on the PC; do not paste it into chats,
email or files. The service route points to `http://localhost:<PORT>` (7777 on the production PC).

## Checks after setup

* `https://<hostname>` shows Cloudflare's login first; a listed email gets in, any other does not.
* Opening the tunnel without the login (for example with the Access application disabled) shows
  "Access denied" from RTA, not the RTA pages.
* The office address (`http://<PC IP>:<PORT>`) still works on the office network.
