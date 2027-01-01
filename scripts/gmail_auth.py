#!/usr/bin/env python3
"""One-time Gmail sign-in for Albert (read-only).

Put the Desktop OAuth client JSON from your own Google Cloud project at
    ~/.config/hippocampus/gmail_client_secret.json
then run from the project directory:
    .venv/bin/python scripts/gmail_auth.py          (Linux)
    .venv-win/Scripts/python.exe scripts/gmail_auth.py  (Windows)
A browser opens; choose your account and allow "Read your email".
The token is saved to ~/.config/hippocampus/gmail_token.json and
refreshes itself. Scope is gmail.readonly only: nothing can be sent, deleted
or marked read with it. Keep the folder private and restart Albert afterwards.

    --check   just test the saved token (no browser)
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gmail_reader as g          # noqa: E402


def check():
    svc = g._api()
    prof = svc.users().getProfile(userId="me").execute()
    print(f"OK: token works for {prof['emailAddress']} (read-only).")
    for grp in g.GROUPS:
        print(f"  {g.GROUPS[grp][2]}: {len(g._api_list(g.GROUPS[grp][0]))}")


def main():
    if "--check" in sys.argv:
        check()
        return
    client = g.client_file()
    if not os.path.isfile(client):
        sys.exit(f"Missing {client}\nDownload the Desktop OAuth client JSON from "
                 "https://console.cloud.google.com/apis/credentials and save it there.")
    os.chmod(client, 0o600)
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(client, g.SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, access_type="offline", prompt="consent",
                                  success_message="Albert can now read your Gmail (read-only). You can close this tab.")
    if not creds.refresh_token:
        sys.exit("Google returned no refresh token; run this again.")
    g.save_token(creds)
    print(f"Saved {g.token_file()}. Keep this file private.")
    check()
    print("Restart Albert with Start-Albert.ps1." if os.name == "nt"
          else "Now run: systemctl --user restart hippocampus")


if __name__ == "__main__":
    main()
