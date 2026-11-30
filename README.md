# X Checker

Check X (Twitter) usernames as LIVE, SUSPENDED, NOT_FOUND, UNKNOWN or ERROR.

## Files

- `frontend/index.html` — the frontend. Paste usernames (one per line), press Start Check.
- `backend/backend.py` — the Flask API backend. Same logic as the original Python checker: Syndication API first (`syndication.twitter.com`), then an HTML check on `x.com`.

## How frontend and backend connect

The frontend does not check usernames by itself — X blocks direct browser checks (CORS / login wall), so most results would show UNKNOWN. The frontend calls the backend, and the backend does the real checking.

1. Run the backend (on a phone in Termux, or on a computer):
   ```bash
   pip install flask requests
   python backend/backend.py
   ```
   It serves `http://127.0.0.1:5000`.
2. Open `frontend/index.html` in a browser on the same device.
3. The Backend API box is already set to `http://127.0.0.1:5000/check?username=` — leave it as is on the same device, or change it to the backend's address (for example `http://192.168.0.105:5000/check?username=` on the same Wi-Fi).
4. Paste usernames and press Start Check.

Endpoints:

- `GET /check?username=Siamqllk` — check one username, returns JSON `{username, status, detail}`.
- `POST /check-batch` with `{"usernames": ["a", "b"]}` — check many at once.
- `GET /` — health check.

## Note

GitHub Pages can host the frontend only. It cannot run the Flask backend — the backend must keep running in Termux or on a server while the frontend is used.
